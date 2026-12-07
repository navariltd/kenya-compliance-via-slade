"""Credit note (Sales Invoice return) eTIMS rules and review workflow.

Slade signs credit notes on ``CreditNoteSaveReq`` with one of three modes:

* ``create_and_sign`` - create and sign in one call (default behaviour).
* ``create_only``     - create on eTIMS but leave unsigned, for review.
* ``sign_only``       - sign a credit note previously created with
  ``create_only`` (safe to retry; returns the existing signature).

When Settings require review for a credit note (``credit_note_review_required``
or ``credit_note_review_threshold``), automatic paths send ``create_only`` and
mark the credit note *Pending Review*. A user then previews the eTIMS effect and
confirms, which sends ``sign_only`` (or ``create_and_sign`` if nothing was
created yet).
"""

from __future__ import annotations

import json
from collections import defaultdict

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_months, cint, flt, getdate

from ...apis.process_request import process_request
from ...doctype.doctype_names_mapping import SETTINGS_DOCTYPE_NAME
from ...utils import (
    calculate_tax,
    generate_and_attach_qr_code,
    get_invoice_reference_number,
    get_return_rate_fields,
    get_settings,
    prepare_return_invoice_payload,
)

ROUTE_KEY = "CreditNoteSaveReq"
SEARCH_ROUTE_KEY = "SaleSearchReq"
DEFAULT_REFUND_REASON = "13"

MODE_CREATE_AND_SIGN = "create_and_sign"
MODE_CREATE_ONLY = "create_only"
MODE_SIGN_ONLY = "sign_only"

STATUS_PENDING = "Pending Review"
STATUS_APPROVED = "Approved"

APPROVAL_COMMENT_PREFIX = "eTIMS effect reviewed and approved by"

ACTIVE_JOB_STATUSES = ("Pending", "Processing", "Retrying")
AMOUNT_TOLERANCE = 0.01
QTY_TOLERANCE = 0.0001
MAX_CREDIT_NOTES = 2


# --------------------------------------------------------------------------- #
# Eligibility
# --------------------------------------------------------------------------- #


def get_credit_note_eligibility(doc: Document) -> dict:
    """Check whether a return can be transmitted to eTIMS.

    Rules:
        * must be a return with a ``return_against`` that exists;
        * the original must be signed on eTIMS (``sent_to_etims`` and ``etims_id``);
        * posting date within 6 months of the original's posting date;
        * at most one partial return; any later return must credit everything
          that remains (amount within 1% and every remaining item quantity).
    """
    result = {
        "eligible": False,
        "errors": [],
        "original": None,
        "original_signed": False,
        "is_full_return": False,
        "return_index": 1,
        "remaining_before": 0.0,
        "remaining_after": 0.0,
        "deadline": None,
    }
    errors = result["errors"]

    if not doc.get("is_return"):
        errors.append(_("This document is not a return (Credit Note)."))
        return result

    if not doc.get("return_against"):
        errors.append(
            _(
                "A Credit Note must have a Return Against reference to the original "
                "Sales Invoice before it can be sent to eTIMS."
            )
        )
        return result

    original = frappe.db.get_value(
        doc.doctype,
        doc.return_against,
        ["name", "posting_date", "sent_to_etims", "etims_id", "grand_total", "docstatus"],
        as_dict=True,
    )
    if not original:
        errors.append(
            _("The original invoice {0} could not be found.").format(doc.return_against)
        )
        return result

    result["original"] = original
    result["original_signed"] = bool(cint(original.sent_to_etims) and original.etims_id)

    if not result["original_signed"]:
        errors.append(
            _(
                "The original invoice {0} has not been signed by eTIMS. A Credit Note "
                "can only be sent for an invoice that was successfully submitted to eTIMS."
            ).format(original.name)
        )

    deadline = add_months(original.posting_date, 6)
    result["deadline"] = str(getdate(deadline))
    if getdate(doc.posting_date) > getdate(deadline):
        errors.append(
            _(
                "The Credit Note date is outside the 6-month eTIMS credit note period. "
                "The original invoice was posted on {0}; the last allowed date was {1}."
            ).format(original.posting_date, getdate(deadline))
        )

    _check_return_sequence(doc, original, result)

    result["eligible"] = not errors
    return result


def _check_return_sequence(doc: Document, original: dict, result: dict) -> None:
    errors = result["errors"]

    filters = {
        "return_against": original.name,
        "is_return": 1,
        "docstatus": 1,
        "name": ["!=", doc.name or ""],
    }
    # Only returns made before this one count towards its position in the sequence.
    if doc.get("creation") and not doc.is_new():
        filters["creation"] = ["<", doc.creation]

    prior_returns = frappe.get_all(
        doc.doctype, filters=filters, fields=["name", "grand_total"], order_by="creation asc"
    )

    original_total = abs(flt(original.grand_total))
    returned_total = sum(abs(flt(r.grand_total)) for r in prior_returns)
    remaining_before = max(original_total - returned_total, 0.0)
    current_amount = abs(flt(doc.grand_total))

    result["return_index"] = len(prior_returns) + 1
    result["remaining_before"] = remaining_before
    result["remaining_after"] = max(remaining_before - current_amount, 0.0)

    original_qty = _item_qty_map(doc.doctype, [original.name])
    returned_qty = _item_qty_map(doc.doctype, [r.name for r in prior_returns])
    remaining_qty = {
        code: qty - returned_qty.get(code, 0.0)
        for code, qty in original_qty.items()
        if qty - returned_qty.get(code, 0.0) > QTY_TOLERANCE
    }
    current_qty = defaultdict(float)
    for item in doc.get("items") or []:
        current_qty[item.item_code] += abs(flt(item.qty))

    covers_all_qty = all(
        abs(current_qty.get(code, 0.0) - qty) <= QTY_TOLERANCE
        for code, qty in remaining_qty.items()
    )
    amount_matches = abs(current_amount - remaining_before) <= max(
        remaining_before * AMOUNT_TOLERANCE, 0.01
    )
    result["is_full_return"] = amount_matches and covers_all_qty

    if len(prior_returns) >= MAX_CREDIT_NOTES:
        errors.append(
            _(
                "This invoice already has {0} Credit Notes. eTIMS allows at most one "
                "partial return followed by one return of the remaining balance."
            ).format(len(prior_returns))
        )
        return

    if not prior_returns:
        return

    if remaining_before <= 0.01 or not remaining_qty:
        errors.append(
            _("Invoice {0} has already been fully credited by {1}.").format(
                original.name, prior_returns[0].name
            )
        )
        return

    if not amount_matches:
        errors.append(
            _(
                "Only one partial return is allowed against an invoice. This second "
                "Credit Note must return the remaining balance of {0} (it is {1})."
            ).format(
                frappe.format_value(remaining_before, {"fieldtype": "Currency"}),
                frappe.format_value(current_amount, {"fieldtype": "Currency"}),
            )
        )

    missing = [
        f"{code}: {flt(qty, 4)} remaining, {flt(current_qty.get(code, 0.0), 4)} returned"
        for code, qty in remaining_qty.items()
        if abs(current_qty.get(code, 0.0) - qty) > QTY_TOLERANCE
    ]
    if missing:
        errors.append(
            _(
                "Only one partial return is allowed against an invoice. This second "
                "Credit Note must return every remaining item quantity: {0}"
            ).format("; ".join(missing))
        )


def _item_qty_map(doctype: str, parents: list[str]) -> dict:
    if not parents:
        return {}
    rows = frappe.get_all(
        f"{doctype} Item",
        filters={"parent": ["in", parents], "parenttype": doctype},
        fields=["item_code", "qty"],
    )
    qty = defaultdict(float)
    for row in rows:
        qty[row.item_code] += abs(flt(row.qty))
    return dict(qty)


# --------------------------------------------------------------------------- #
# Review rules and state
# --------------------------------------------------------------------------- #


def credit_note_requires_review(doc: Document, settings: dict | Document | None) -> bool:
    """True when Settings require a preview/confirmation before signing."""
    if not doc.get("is_return") or not settings:
        return False
    if cint(settings.get("credit_note_review_required")):
        return True
    threshold = flt(settings.get("credit_note_review_threshold"))
    return threshold > 0 and abs(flt(doc.get("base_grand_total"))) >= threshold


def has_active_submission_job(doc: Document) -> bool:
    return bool(
        frappe.db.exists(
            "eTims Job Queue",
            {
                "reference_doctype": doc.doctype,
                "reference_docname": doc.name,
                "route_key": ["in", [SEARCH_ROUTE_KEY, ROUTE_KEY]],
                "status": ["in", list(ACTIVE_JOB_STATUSES)],
            },
        )
    )


def resolve_credit_note_mode(doc: Document, settings: dict | Document | None) -> str | None:
    """Mode to use for the next ``CreditNoteSaveReq``; ``None`` means send nothing."""
    if cint(doc.get("sent_to_etims")):
        return None

    approved = doc.get("etims_review_status") == STATUS_APPROVED
    created = cint(doc.get("etims_credit_note_created"))

    if created:
        return MODE_SIGN_ONLY if approved or not credit_note_requires_review(doc, settings) else None
    if approved:
        return MODE_CREATE_AND_SIGN
    if credit_note_requires_review(doc, settings):
        return MODE_CREATE_ONLY
    return MODE_CREATE_AND_SIGN


def mark_pending_review(doc: Document) -> None:
    if doc.get("etims_review_status") not in (STATUS_PENDING, STATUS_APPROVED):
        doc.db_set("etims_review_status", STATUS_PENDING, update_modified=False)


def _result(status: str, message: str, doc: Document | None = None) -> dict:
    return {
        "status": status,
        "message": message,
        "review_status": doc.get("etims_review_status") if doc else None,
    }


# --------------------------------------------------------------------------- #
# Payloads and submission
# --------------------------------------------------------------------------- #


def build_credit_note_payload(
    doc: Document, kra_invoice_data: dict | None, mode: str
) -> dict:
    """Payload for ``CreditNoteSaveReq`` in the given ``mode``."""
    from ...utils import build_return_invoice_payload

    original = frappe.get_doc(doc.doctype, doc.return_against)
    if mode == MODE_SIGN_ONLY:
        return {
            "document_name": doc.name,
            "invoice_reference": get_invoice_reference_number(original),
            "credit_note_reference": doc.name,
            "mode": MODE_SIGN_ONLY,
        }

    payload = build_return_invoice_payload(doc, kra_invoice_data or {})
    payload["credit_note_reference"] = doc.name
    payload["mode"] = mode
    payload.setdefault("refund_reason", DEFAULT_REFUND_REASON)
    return payload


def enqueue_credit_note_search(doc: Document, settings_name: str) -> None:
    """Fetch the original from eTIMS; ``apis.submit_credit_note`` then sends the CN."""
    from ...apis.apis import submit_credit_note

    frappe.enqueue(
        process_request,
        queue="default",
        is_async=True,
        enqueue_after_commit=True,
        request_data={
            "document_name": doc.name,
            "id": frappe.db.get_value(doc.doctype, doc.return_against, "etims_id"),
        },
        route_key=SEARCH_ROUTE_KEY,
        handler_function=submit_credit_note,
        doctype=doc.doctype,
        document_name=doc.name,
        settings_name=settings_name,
        company=doc.company,
    )


def enqueue_credit_note_save(
    doc: Document, payload: dict, mode: str, settings_name: str
) -> None:
    handler = (
        credit_note_create_only_on_success
        if mode == MODE_CREATE_ONLY
        else credit_note_sign_on_success
    )
    frappe.enqueue(
        process_request,
        queue="default",
        is_async=True,
        enqueue_after_commit=True,
        request_data=payload,
        route_key=ROUTE_KEY,
        handler_function=handler,
        request_method="POST",
        doctype=doc.doctype,
        document_name=doc.name,
        settings_name=settings_name,
        company=doc.company,
        error_callback=credit_note_submission_on_error,
    )


def block_credit_note(doc: Document, errors: list[str]) -> dict:
    """Record why a credit note cannot be transmitted. Nothing is sent to eTIMS."""
    message = _("Credit Note {0} cannot be sent to eTIMS: {1}").format(
        doc.name, " ".join(errors)
    )
    frappe.db.set_value(
        doc.doctype, doc.name, "etims_review_error", message[:1000], update_modified=False
    )
    _add_comment(doc, message, dedupe=True)
    return _result("blocked", message, doc)


def handle_credit_note_submission(doc: Document, settings_doc: dict) -> dict:
    """Return branch of ``generic_invoices_on_submit_override``.

    Assumes eligibility, customer and item registration were already checked.
    """
    doc.update(
        frappe.db.get_value(
            doc.doctype,
            doc.name,
            ["sent_to_etims", "etims_review_status", "etims_credit_note_created"],
            as_dict=True,
        )
        or {}
    )
    if cint(doc.sent_to_etims):
        return _result("signed", _("Credit Note {0} is already signed on eTIMS.").format(doc.name), doc)

    if has_active_submission_job(doc):
        return _result(
            "in_progress",
            _("Credit Note {0} is already being processed on eTIMS.").format(doc.name),
            doc,
        )

    mode = resolve_credit_note_mode(doc, settings_doc)

    if mode is None:
        mark_pending_review(doc)
        notify_review_required(doc, stage="created")
        return _result("review_required", _review_message(doc, "created"), doc)

    if mode == MODE_SIGN_ONLY:
        enqueue_credit_note_save(
            doc, build_credit_note_payload(doc, None, MODE_SIGN_ONLY), MODE_SIGN_ONLY, settings_doc.name
        )
        return _result("queued", _("Credit Note {0} queued for signing on eTIMS.").format(doc.name), doc)

    enqueue_credit_note_search(doc, settings_doc.name)

    if mode == MODE_CREATE_ONLY:
        mark_pending_review(doc)
        notify_review_required(doc, stage="creating")
        return _result("review_required", _review_message(doc, "creating"), doc)

    return _result("queued", _("Credit Note {0} queued for submission to eTIMS.").format(doc.name), doc)


# --------------------------------------------------------------------------- #
# Remote callbacks (module level so the queue can resolve them by dotted path)
# --------------------------------------------------------------------------- #


def credit_note_create_only_on_success(
    response: dict, document_name: str, doctype: str, settings_name: str = None, **kwargs
) -> None:
    response = _as_dict(response)
    if response.get("signature_link"):
        # Already signed on eTIMS (e.g. a retry); treat as a signing response.
        credit_note_sign_on_success(response, document_name, doctype, settings_name, **kwargs)
        return

    credit_note = response.get("credit_note") or {}
    doc = frappe.get_doc(doctype, document_name)

    updates = {
        "etims_credit_note_created": 1,
        "etims_credit_note_snapshot": json.dumps(credit_note, default=str) if credit_note else None,
        "etims_review_error": None,
    }
    if doc.get("etims_review_status") != STATUS_APPROVED:
        updates["etims_review_status"] = STATUS_PENDING
    frappe.db.set_value(doctype, document_name, updates, update_modified=False)

    doc.reload()
    notify_review_required(doc, stage="created")


def credit_note_sign_on_success(
    response: dict, document_name: str, doctype: str, settings_name: str = None, **kwargs
) -> None:
    response = _as_dict(response)
    credit_note = response.get("credit_note") or {}
    doc = frappe.get_doc(doctype, document_name)

    signature_link = response.get("signature_link") or credit_note.get("signature_link")
    etims_id = (
        response.get("sales_invoice_id")
        or response.get("credit_note_id")
        or credit_note.get("id")
        # sign_only responses carry no id: use the one saved by create_only.
        or _as_dict(doc.get("etims_credit_note_snapshot")).get("id")
    )

    updates = {
        "sent_to_etims": 1,
        "etims_credit_note_created": 0,
        "etims_review_error": None,
    }
    if signature_link:
        updates["etims_qr_code_url"] = signature_link
    if etims_id:
        updates["etims_id"] = etims_id

    settings_name = settings_name or kwargs.get("settings")
    if signature_link and settings_name:
        redirect = frappe.db.get_value(
            SETTINGS_DOCTYPE_NAME, settings_name, "enable_verification_redirect"
        )
        if not cint(redirect):
            updates["etims_qr_image"] = generate_and_attach_qr_code(
                signature_link, doc.name, doc.doctype
            )

    frappe.db.set_value(doctype, document_name, updates)

    _add_comment(
        doc,
        _("Credit Note signed on eTIMS{0}.").format(
            f" ({response.get('scu_invoice_number')})" if response.get("scu_invoice_number") else ""
        ),
    )
    _refresh_form(doc)

    frappe.enqueue(
        "kenya_compliance_via_slade.kenya_compliance_via_slade.background_tasks.tasks.fetch_etims_sales_invoices",
        document_name=doc.return_against,
        settings_name=settings_name,
        company=doc.company,
        queue="long",
    )


def credit_note_submission_on_error(
    response, document_name: str, doctype: str, payload: dict | None = None, **kwargs
) -> None:
    detail = _error_detail(response)
    mode = (payload or {}).get("mode")
    doc = frappe.get_doc(doctype, document_name)

    updates = {"etims_review_error": detail[:1000]}
    if "no credit note with reference" in detail.lower():
        # Nothing to sign on eTIMS: drop the stale "created" state so the next
        # confirmation creates and signs it in one call.
        updates.update(
            {
                "etims_credit_note_created": 0,
                "etims_credit_note_snapshot": None,
            }
        )
    frappe.db.set_value(doctype, document_name, updates, update_modified=False)

    action = {
        MODE_CREATE_ONLY: _("creating"),
        MODE_SIGN_ONLY: _("signing"),
    }.get(mode, _("submitting"))
    message = _("eTIMS rejected {0} Credit Note {1}: {2}").format(action, doc.name, detail)
    _add_comment(doc, message)
    _notify_users(doc, message, [_get_approver(doc), doc.owner])
    _refresh_form(doc)


# --------------------------------------------------------------------------- #
# Notifications (never msgprint - see module docstring)
# --------------------------------------------------------------------------- #


def _review_message(doc: Document, stage: str) -> str:
    if stage == "created":
        return _(
            "Credit Note {0} has been created on eTIMS but is not signed. Open it and "
            "use eTims Actions > Preview eTIMS Effect to review and confirm signing."
        ).format(doc.name)
    if stage == "creating":
        return _(
            "Credit Note {0} requires eTIMS review. It is being created on eTIMS but "
            "will not be signed until a user previews and confirms it."
        ).format(doc.name)
    return _(
        "Credit Note {0} requires eTIMS review. Open it and use eTims Actions > "
        "Preview eTIMS Effect to review and submit it."
    ).format(doc.name)


def notify_review_required(doc: Document, stage: str) -> None:
    """Record and announce that a credit note needs review.

    ``stage``: ``"manual"`` (nothing sent yet), ``"creating"`` (``create_only``
    queued) or ``"created"`` (created on eTIMS, waiting to be signed).
    """
    message = _review_message(doc, stage)
    _add_comment(doc, message, dedupe=True)
    _notify_users(doc, message, [doc.owner])
    _refresh_form(doc)


def _get_approver(doc: Document) -> str | None:
    """User who approved the credit note, from the approval timeline comment."""
    return frappe.db.get_value(
        "Comment",
        {
            "reference_doctype": doc.doctype,
            "reference_name": doc.name,
            "comment_type": "Info",
            "content": ["like", f"{APPROVAL_COMMENT_PREFIX}%"],
        },
        "owner",
        order_by="creation desc",
    )


def _add_comment(doc: Document, text: str, dedupe: bool = False) -> None:
    try:
        if dedupe and frappe.db.exists(
            "Comment",
            {
                "reference_doctype": doc.doctype,
                "reference_name": doc.name,
                "comment_type": "Info",
                "content": text,
            },
        ):
            return
        frappe.get_doc(
            {
                "doctype": "Comment",
                "comment_type": "Info",
                "reference_doctype": doc.doctype,
                "reference_name": doc.name,
                "content": text,
            }
        ).insert(ignore_permissions=True)
    except Exception:
        frappe.log_error(frappe.get_traceback(), "eTIMS credit note comment failed")


def _notify_users(doc: Document, subject: str, users: list) -> None:
    for user in {u for u in users if u and u != "Guest"}:
        try:
            if frappe.db.exists(
                "Notification Log",
                {
                    "for_user": user,
                    "document_type": doc.doctype,
                    "document_name": doc.name,
                    "subject": subject,
                    "read": 0,
                },
            ):
                continue
            frappe.get_doc(
                {
                    "doctype": "Notification Log",
                    "for_user": user,
                    "type": "Alert",
                    "document_type": doc.doctype,
                    "document_name": doc.name,
                    "subject": subject,
                    "from_user": "Administrator",
                }
            ).insert(ignore_permissions=True)
        except Exception:
            frappe.log_error(frappe.get_traceback(), "eTIMS credit note notification failed")


def _refresh_form(doc: Document) -> None:
    frappe.publish_realtime("refresh_form", doc.name, after_commit=True)


def _as_dict(response) -> dict:
    if isinstance(response, dict):
        return response
    if isinstance(response, str):
        try:
            parsed = json.loads(response)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def _error_detail(response) -> str:
    data = response
    if isinstance(data, (bytes, bytearray)):
        data = data.decode(errors="replace")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return data
    if isinstance(data, dict):
        detail = data.get("detail") or data.get("message") or data.get("error")
        return str(detail) if detail else json.dumps(data, default=str)
    if isinstance(data, list) and data:
        return str(data[0])
    return str(data or _("Unknown error"))


# --------------------------------------------------------------------------- #
# Whitelisted endpoints
# --------------------------------------------------------------------------- #


@frappe.whitelist()
def get_credit_note_etims_status(name: str) -> dict:
    """Machine-readable eTIMS state of a credit note, for desk and API clients."""
    doc = frappe.get_doc("Sales Invoice", name)
    doc.check_permission("read")

    settings = get_settings(company_name=doc.company)
    requires_review = credit_note_requires_review(doc, settings)
    eligibility = get_credit_note_eligibility(doc) if doc.is_return else None

    if cint(doc.sent_to_etims):
        message = _("Signed on eTIMS.")
    elif eligibility and not eligibility["eligible"]:
        message = " ".join(eligibility["errors"])
    elif cint(doc.get("etims_credit_note_created")):
        message = _review_message(doc, "created")
    elif requires_review and doc.get("etims_review_status") != STATUS_APPROVED:
        message = _review_message(doc, "manual")
    else:
        message = _("Not yet signed on eTIMS.")

    return {
        "is_return": cint(doc.is_return),
        "eligible": bool(eligibility and eligibility["eligible"]),
        "errors": eligibility["errors"] if eligibility else [],
        "requires_review": requires_review,
        "review_status": doc.get("etims_review_status") or None,
        "created_on_etims": bool(cint(doc.get("etims_credit_note_created"))),
        "sent_to_etims": bool(cint(doc.sent_to_etims)),
        "in_progress": has_active_submission_job(doc),
        "error": doc.get("etims_review_error") or None,
        "message": message,
    }


@frappe.whitelist()
def get_credit_note_preview(name: str) -> dict:
    """Expected (or, once created, actual) eTIMS effect of a credit note."""
    doc = frappe.get_doc("Sales Invoice", name)
    doc.check_permission("read")
    if not doc.is_return:
        frappe.throw(_("{0} is not a Credit Note.").format(name))

    settings = get_settings(company_name=doc.company)
    eligibility = get_credit_note_eligibility(doc)
    original = eligibility["original"] or {}

    expected = _expected_lines(doc, eligibility)
    snapshot = _parse_snapshot(doc.get("etims_credit_note_snapshot"))

    preview = {
        "name": doc.name,
        "customer": doc.customer,
        "customer_name": doc.customer_name,
        "posting_date": str(doc.posting_date),
        "currency": "KES",
        "eligible": eligibility["eligible"],
        "errors": eligibility["errors"],
        "original": {
            "name": original.get("name"),
            "posting_date": str(original.get("posting_date") or ""),
            "etims_id": original.get("etims_id"),
            "grand_total": abs(flt(original.get("grand_total"))),
            "deadline": eligibility["deadline"],
        },
        "return_index": eligibility["return_index"],
        "is_full_return": eligibility["is_full_return"],
        "remaining_before": eligibility["remaining_before"],
        "remaining_after": eligibility["remaining_after"],
        "credit_note_reference": doc.name,
        "invoice_reference": (
            get_invoice_reference_number(doc) if doc.return_against else None
        ),
        "refund_reason": DEFAULT_REFUND_REASON,
        "requires_review": credit_note_requires_review(doc, settings),
        "review_status": doc.get("etims_review_status") or None,
        "created_on_etims": bool(cint(doc.get("etims_credit_note_created"))),
        "sent_to_etims": bool(cint(doc.sent_to_etims)),
        "in_progress": has_active_submission_job(doc),
        "error": doc.get("etims_review_error") or None,
        "next_mode": (
            MODE_SIGN_ONLY
            if cint(doc.get("etims_credit_note_created"))
            else (None if cint(doc.sent_to_etims) else MODE_CREATE_AND_SIGN)
        ),
        "expected": expected,
        "etims": snapshot,
    }

    if snapshot and expected["totals"]["gross"]:
        diff = abs(snapshot["totals"]["gross"] - expected["totals"]["gross"])
        preview["etims_mismatch"] = diff > expected["totals"]["gross"] * AMOUNT_TOLERANCE

    return preview


@frappe.whitelist()
def confirm_credit_note_submission(name: str) -> dict:
    """Record the user's approval and submit/sign the credit note on eTIMS."""
    from .shared_overrides import generic_invoices_on_submit_override

    doc = frappe.get_doc("Sales Invoice", name)
    doc.check_permission("submit")

    if not doc.is_return or doc.docstatus != 1:
        frappe.throw(_("Only submitted Credit Notes can be confirmed for eTIMS."))
    if cint(doc.sent_to_etims):
        return _result("signed", _("Credit Note {0} is already signed on eTIMS.").format(name), doc)
    if doc.prevent_etims_submission:
        frappe.throw(_("eTIMS submission is disabled for {0}.").format(name))

    settings = get_settings(company_name=doc.company)
    if not settings:
        frappe.throw(_("No active eTIMS settings found for company {0}.").format(doc.company))

    eligibility = get_credit_note_eligibility(doc)
    if not eligibility["eligible"]:
        frappe.throw("<br>".join(eligibility["errors"]), title=_("Credit Note not eligible"))

    if has_active_submission_job(doc):
        frappe.throw(
            _("Credit Note {0} is already being processed on eTIMS. Try again shortly.").format(name)
        )

    doc.db_set(
        {"etims_review_status": STATUS_APPROVED, "etims_review_error": None},
        update_modified=False,
    )
    _add_comment(doc, f"{APPROVAL_COMMENT_PREFIX} {frappe.session.user}.")

    result = generic_invoices_on_submit_override(doc, doc.doctype)
    if not result:
        return _result(
            "blocked",
            _("Approved, but the Credit Note could not be queued. Check the messages above."),
            doc,
        )
    return result


# --------------------------------------------------------------------------- #
# Preview helpers
# --------------------------------------------------------------------------- #


def _expected_lines(doc: Document, eligibility: dict) -> dict:
    """Lines as ``submit_credit_note`` will send them (KES, tax inclusive)."""
    rate_field, tax_field, conversion_rate = get_return_rate_fields(doc)

    # Mirrors utils.build_return_invoice_payload: a return of the whole original
    # is sent with the original eTIMS lines, anything else with the ERPNext lines.
    original_total = abs(
        flt(frappe.db.get_value(doc.doctype, doc.return_against, "base_grand_total"))
        * conversion_rate
    )
    uses_original_lines = (
        abs(original_total - abs(flt(doc.base_grand_total) * conversion_rate)) < 0.01
    )
    if uses_original_lines:
        ledger_lines = _original_ledger_lines(doc)
        if ledger_lines:
            return _with_totals(ledger_lines, source="etims_original")
    payload = prepare_return_invoice_payload(
        document_name=doc.name,
        reference_number="",
        amount=0,
        invoice=doc,
        kra_invoice_data={},
        is_full_return=False,
        rate_field=rate_field,
        tax_field=tax_field,
        convertion_rate=conversion_rate,
    )
    tax_map = calculate_tax(doc)

    lines = []
    for item, sent in zip(doc.items, payload["items"]):
        qty = flt(sent["quantity"])
        tax_data = tax_map.get(item.name, {})
        line_tax = abs(flt(tax_data.get(tax_field) or item.get(tax_field))) * conversion_rate
        lines.append(
            {
                "item_code": item.item_code,
                "item_name": item.item_name,
                "quantity": qty,
                "unit_price": flt(sent["amount"], 4),
                "tax_code": tax_data.get("taxation_type_code") or item.get("taxation_type_code") or "",
                "tax_amount": flt(line_tax, 2),
                "line_total": flt(sent["amount"] * qty, 2),
            }
        )

    return _with_totals(lines, source="erpnext_fallback" if uses_original_lines else "erpnext")


def _original_ledger_lines(doc: Document) -> list[dict]:
    original = frappe.get_doc(doc.doctype, doc.return_against)
    reference = get_invoice_reference_number(original)
    entry = frappe.db.get_value(
        "eTIMS Sales Ledger Entry",
        {"reference_number": reference, "type": "Sales Invoice"},
        "name",
    ) or frappe.db.get_value(
        "eTIMS Sales Ledger Entry",
        {"sales_invoice": original.name, "type": "Sales Invoice"},
        "name",
        order_by="creation desc",
    )
    if not entry:
        return []

    rows = frappe.get_all(
        "eTIMS Sales Ledger Item",
        filters={"parent": entry, "parenttype": "eTIMS Sales Ledger Entry"},
        fields=["product_name", "quantity", "price_inclusive_tax", "tax_code", "etims_tax_amount"],
        order_by="idx asc",
    )
    return [
        {
            "item_code": row.product_name,
            "item_name": row.product_name,
            "quantity": abs(flt(row.quantity)),
            "unit_price": abs(flt(row.price_inclusive_tax)),
            "tax_code": row.tax_code or "",
            "tax_amount": abs(flt(row.etims_tax_amount)),
            "line_total": flt(abs(flt(row.price_inclusive_tax)) * abs(flt(row.quantity)), 2),
        }
        for row in rows
    ]


def _with_totals(lines: list[dict], source: str) -> dict:
    gross = flt(sum(line["line_total"] for line in lines), 2)
    vat = flt(sum(line["tax_amount"] for line in lines), 2)
    return {
        "source": source,
        "lines": lines,
        "totals": {"gross": gross, "vat": vat, "net": flt(gross - vat, 2)},
    }


def _parse_snapshot(raw: str | None) -> dict | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None

    lines = [
        {
            "item_code": line.get("product_name"),
            "item_name": line.get("product_name"),
            "quantity": abs(flt(line.get("quantity"))),
            "unit_price": abs(flt(line.get("price_inclusive_tax"))),
            "tax_code": line.get("tax_code_description") or line.get("tax_code") or "",
            "tax_amount": abs(flt(line.get("total_tax_amount") or line.get("tax_amount"))),
            "line_total": abs(flt(line.get("total_amount_line") or line.get("gross_line_amount"))),
        }
        for line in data.get("sales_credit_note_lines") or []
    ]

    tax_table = [
        {
            "code": code,
            "description": row.get("tax_description"),
            "rate": flt(row.get("tax_rate")),
            "taxable_amount": flt(row.get("total_taxable_amount")),
            "tax_amount": flt(row.get("total_tax_amount")),
        }
        for code, row in sorted((data.get("sales_credit_note_tax_table") or {}).items())
        if flt(row.get("total_taxable_amount")) or flt(row.get("total_tax_amount"))
    ]

    gross = flt(data.get("total_gross_amount") or data.get("crn_total_amount"))
    vat = flt(data.get("total_vat"))
    return {
        "id": data.get("id"),
        "document_number": data.get("document_number"),
        "invoice_number": data.get("invoice_number"),
        "original_cu_invoice_number": data.get("original_cu_invoice_number"),
        "reason": data.get("kra_reason_code") or data.get("reason"),
        "is_signed": bool(data.get("is_signed")),
        "lines": lines,
        "tax_table": tax_table,
        "totals": {"gross": gross, "vat": vat, "net": flt(gross - vat, 2)},
    }
