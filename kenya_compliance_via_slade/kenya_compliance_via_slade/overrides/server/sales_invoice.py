import frappe
from frappe.model.document import Document
from frappe.query_builder import DocType
from frappe.utils import flt

from ...utils import (
    apply_item_taxes_and_codes,
    build_verification_url,
    generate_and_attach_qr_code,
    get_kes_conversion_rate,
    get_settings,
)
from .credit_note import (
    credit_note_requires_review,
    get_credit_note_eligibility,
    mark_pending_review,
    notify_review_required,
)
from .shared_overrides import generic_invoices_on_submit_override


def on_submit(doc: Document, method: str = None) -> None:
    company_name = doc.company
    settings_doc = get_settings(company_name=company_name)
    if not settings_doc:
        return

    apply_item_taxes_and_codes(doc)

    if (
        doc.sent_to_etims == 0
        and doc.prevent_etims_submission == 0
        and doc.is_opening == "No"
    ):
        if settings_doc.sales_auto_submission_enabled:
            try:
                generic_invoices_on_submit_override(doc, "Sales Invoice")
            except frappe.ValidationError as e:
                frappe.log_error(
                    "Sales Invoice Submission Error",
                    f"Error in Sales Invoice submission: {str(e)}",
                )
        elif doc.is_return:
            flag_credit_note_for_review(doc, settings_doc)


def flag_credit_note_for_review(doc: Document, settings_doc: dict) -> None:
    """Auto submission is off: still record that this credit note needs review."""
    if not credit_note_requires_review(doc, settings_doc):
        return
    if not get_credit_note_eligibility(doc)["eligible"]:
        return
    mark_pending_review(doc)
    notify_review_required(doc, stage="manual")


def before_cancel(doc: Document, method: str = None) -> None:
    if doc.doctype == "Sales Invoice" and doc.sent_to_etims:
        frappe.throw(
            "This invoice has already been <b>submitted</b> to eTIMS and cannot be <span style='color:red'>Canceled.</span>\n"
            "If you need to make adjustments, please create a Credit Note instead."
        )
    elif doc.doctype == "Purchase Invoice" and doc.sent_to_etims:
        frappe.throw(
            "This invoice has already been <b>submitted</b> to eTIMS and cannot be <span style='color:red'>Canceled.</span>.\nIf you need to make adjustments, please create a Debit Note instead."
        )


@frappe.whitelist()
def send_invoice_details(name: str, settings_name: str = None) -> dict | None:
    doc = frappe.get_doc("Sales Invoice", name)
    if doc.is_opening == "Yes":
        return
    return generic_invoices_on_submit_override(doc, "Sales Invoice")


@frappe.whitelist()
def regenerate_qr_code(names):
    if isinstance(names, str):
        try:
            names = frappe.parse_json(names)
        except:
            names = [names]

    if not isinstance(names, list):
        names = [names]

    if not names:
        frappe.throw("No invoice names provided")

    results = []
    errors = []

    for name in names:
        try:
            doc = frappe.get_doc("Sales Invoice", name)
            settings_doc = get_settings(company_name=doc.company)

            if doc.sent_to_etims == 0:
                results.append(
                    {
                        "invoice": name,
                        "status": "skipped",
                        "message": "Invoice has not been submitted to eTIMS yet",
                    }
                )
            etims_qr_image = None

            if settings_doc.enable_verification_redirect:
                etims_verification_url = build_verification_url(doc)

                if etims_verification_url:
                    doc.db_set(
                        "etims_verification_url",
                        etims_verification_url,
                        update_modified=False,
                    )

                    etims_qr_image = generate_and_attach_qr_code(
                        etims_verification_url, name, doc.doctype
                    )
            elif doc.etims_qr_code_url:
                etims_qr_image = generate_and_attach_qr_code(
                    doc.etims_qr_code_url, name, doc.doctype
                )

            else:
                results.append(
                    {
                        "invoice": name,
                        "status": "skipped",
                        "message": "No verification URL or QR code available for this invoice",
                    }
                )
                continue

            doc.db_set("etims_qr_image", etims_qr_image, update_modified=False)

            frappe.db.commit()

            results.append(
                {
                    "invoice": name,
                    "status": "success",
                    "message": "Verification URL and QR Code regenerated successfully",
                }
            )

        except Exception as e:
            frappe.db.rollback()
            errors.append({"invoice": name, "error": str(e)})
            results.append({"invoice": name, "status": "error", "message": str(e)})

    return {"results": results, "total": len(results), "errors": len(errors)}


@frappe.whitelist()
def get_single_invoice_reconciliation(invoice_name):
    if not invoice_name:
        frappe.throw("Invoice name is required")

    invoice = frappe.get_doc("Sales Invoice", invoice_name)
    company_currency = frappe.db.get_value(
        "Company", invoice.company, "default_currency"
    )

    try:
        revision_count = int(getattr(invoice, "revision_count", 0) or 0)
    except (ValueError, TypeError):
        revision_count = 0

    references = [invoice.name]
    for i in range(1, revision_count + 1):
        references.append(f"{invoice.name}-REV{i}")

    current_reference = references[-1]

    erp_data = _get_erp_metrics(invoice, company_currency)
    etims_data = _get_sequential_etims_data(invoice, references)

    return _compile_advanced_summary(
        invoice, erp_data, etims_data, revision_count, current_reference
    )


def _get_erp_metrics(invoice, company_currency):
    currency = invoice.currency
    conversion_rate = 1
    gross_field, tax_field = "grand_total", "total_taxes_and_charges"

    if currency == "KES":
        gross_field = "grand_total"
        tax_field = "total_taxes_and_charges"
    elif company_currency == "KES":
        gross_field = "base_grand_total"
        tax_field = "base_total_taxes_and_charges"
    else:
        conversion_rate, used_rate = get_kes_conversion_rate(
            currency=currency,
            company_currency=company_currency,
            posting_date=invoice.posting_date,
        )
        if used_rate != "net":
            gross_field = "base_grand_total"
            tax_field = "base_total_taxes_and_charges"

    invoice_amount = flt(invoice.get(gross_field))
    invoice_tax = flt(invoice.get(tax_field))

    if gross_field == "grand_total" and conversion_rate != 1:
        invoice_amount *= conversion_rate
        invoice_tax *= conversion_rate

    credit_notes = frappe.get_all(
        "Sales Invoice",
        filters={"is_return": 1, "return_against": invoice.name, "docstatus": 1},
        fields=[
            "grand_total",
            "base_grand_total",
            "total_taxes_and_charges",
            "base_total_taxes_and_charges",
            "currency",
        ],
    )

    total_erp_credit = 0
    total_erp_credit_tax = 0

    for cn in credit_notes:
        cn_currency = cn.currency
        cn_conversion_rate = 1
        cn_gross_field, cn_tax_field = "grand_total", "total_taxes_and_charges"

        if cn_currency == "KES":
            cn_gross_field = "grand_total"
            cn_tax_field = "total_taxes_and_charges"
        elif company_currency == "KES":
            cn_gross_field = "base_grand_total"
            cn_tax_field = "base_total_taxes_and_charges"
        else:
            cn_conversion_rate, cn_used_rate = get_kes_conversion_rate(
                currency=cn_currency,
                company_currency=company_currency,
                posting_date=invoice.posting_date,
            )
            if cn_used_rate != "net":
                cn_gross_field = "base_grand_total"
                cn_tax_field = "base_total_taxes_and_charges"

        cn_amt = flt(cn.get(cn_gross_field))
        cn_tx = flt(cn.get(cn_tax_field))

        if cn_gross_field == "grand_total" and cn_conversion_rate != 1:
            cn_amt *= cn_conversion_rate
            cn_tx *= cn_conversion_rate

        total_erp_credit -= abs(cn_amt)
        total_erp_credit_tax -= abs(cn_tx)

    return {
        "erp_invoice_gross": invoice_amount,
        "erp_invoice_tax": invoice_tax,
        "erp_credit_gross": total_erp_credit,
        "erp_credit_tax": total_erp_credit_tax,
        "erp_net_gross": invoice_amount + total_erp_credit,
        "erp_net_tax": invoice_tax + total_erp_credit_tax,
    }


def _get_sequential_etims_data(invoice, references):
    Ledger = DocType("eTIMS Sales Ledger Entry")

    return_names = frappe.get_all(
        "Sales Invoice",
        filters={"is_return": 1, "return_against": invoice.name, "docstatus": 1},
        pluck="name",
    )
    invoice_ledgers = frappe.get_all(
        "eTIMS Sales Ledger Entry",
        filters={
            "sales_invoice": invoice.name,
            "type": "Sales Invoice",
            "company": invoice.company,
        },
        pluck="name",
    )

    query = (
        frappe.qb.from_(Ledger)
        .select(
            Ledger.name,
            Ledger.sales_invoice,
            Ledger.etims_invoice,
            Ledger.invoice_date,
            Ledger.type,
            Ledger.total_gross_amount,
            Ledger.total_vat,
            Ledger.customer_name,
            Ledger.reference_number,
            Ledger.scu_invoice_number,
            Ledger.scu_receipt_number,
            Ledger.scu_id,
            Ledger.scu_mrc_number,
            Ledger.scu_receipt_signature,
            Ledger.scu_receipt_date,
            Ledger.scu_receipt_time,
            Ledger.scu_internal_data,
            Ledger.etims_qr_code_url,
            Ledger.is_signed,
        )
        .where(Ledger.company == invoice.company)
        .where(
            (Ledger.sales_invoice.isin([invoice.name, *return_names]))
            | (Ledger.etims_invoice.isin(invoice_ledgers or [""]))
        )
    )

    entries = query.run(as_dict=True)

    details = []
    etims_invoice_gross = 0
    etims_invoice_tax = 0
    etims_credit_gross = 0
    etims_credit_tax = 0

    for entry in entries:
        is_invoice = entry.type == "Sales Invoice"
        amt = flt(entry.total_gross_amount)
        tax = flt(entry.total_vat)

        if is_invoice:
            etims_invoice_gross += amt
            etims_invoice_tax += tax
            display_amt = amt
            display_tax = tax
        else:
            etims_credit_gross -= abs(amt)
            etims_credit_tax -= abs(tax)
            display_amt = -abs(amt)
            display_tax = -abs(tax)

        details.append(
            {
                "name": entry.name,
                "invoice_date": entry.invoice_date,
                "customer": entry.customer_name,
                "type": entry.type,
                "reference_number": entry.reference_number,
                "etims_invoice": entry.etims_invoice,
                "scu_invoice_number": entry.scu_invoice_number,
                "scu_receipt_number": entry.scu_receipt_number,
                "scu_id": entry.scu_id,
                "scu_mrc_number": entry.scu_mrc_number,
                "scu_receipt_signature": entry.scu_receipt_signature,
                "scu_receipt_date": entry.scu_receipt_date,
                "scu_receipt_time": entry.scu_receipt_time,
                "scu_internal_data": entry.scu_internal_data,
                "etims_qr_code_url": entry.etims_qr_code_url,
                "is_signed": entry.is_signed,
                "amount": display_amt,
                "tax": display_tax,
                "has_returns": False,
            }
        )

    for detail in details:
        if detail["type"] == "Sales Invoice":
            has_linked_return = any(
                d["type"] == "Credit Note" and d["etims_invoice"] == detail["name"]
                for d in details
            )
            detail["has_returns"] = has_linked_return

    return {
        "details": details,
        "etims_invoice_gross": etims_invoice_gross,
        "etims_invoice_tax": etims_invoice_tax,
        "etims_credit_gross": etims_credit_gross,
        "etims_credit_tax": etims_credit_tax,
        "etims_net_gross": etims_invoice_gross + etims_credit_gross,
        "etims_net_tax": etims_invoice_tax + etims_credit_tax,
    }


def _compile_advanced_summary(invoice, erp, etims, revision_count, current_reference):
    details = etims.get("details", [])
    actual_ledger_entries = len(details)

    invoice_entries = [d for d in details if d["type"] == "Sales Invoice"]
    credit_entries = [d for d in details if d["type"] == "Credit Note"]

    has_original_invoice = any(
        d["reference_number"] == invoice.name for d in invoice_entries
    )

    missing_credit_notes = []
    for r_num in range(1, revision_count + 1):
        rev_ref = f"{invoice.name}-REV{r_num}"
        expected_cn_ref = (
            f"{invoice.name}-CN{r_num}"
            if r_num == 1
            else f"{invoice.name}-REV{r_num - 1}-CN"
        )
        has_rev_credit = any(
            d["reference_number"] == expected_cn_ref
            or (
                d["type"] == "Credit Note"
                and invoice.name in str(d["reference_number"])
            )
            for d in credit_entries
        )

        if r_num == 1 and has_original_invoice and not has_rev_credit:
            missing_credit_notes.append(invoice.name)

    gross_difference = erp["erp_net_gross"] - etims["etims_net_gross"]
    tax_difference = erp["erp_net_tax"] - etims["etims_net_tax"]
    has_mismatch = abs(gross_difference) > 0.1 or abs(tax_difference) > 0.1

    compliance_status = "Balanced"
    action_required = "None"
    action_code = "NONE"

    if actual_ledger_entries == 0:
        compliance_status = "Not Submitted"
        action_required = "Submit Original Invoice to eTIMS"
        action_code = "SUBMIT_ORIGINAL"
    elif missing_credit_notes:
        compliance_status = "Missing Offsetting Credit Note"
        action_required = f"Generate compensatory eTIMS Credit Note to neutralize original wrong invoice ({', '.join(missing_credit_notes)})"
        action_code = "TRIGGER_CORRECTION"
    elif has_mismatch:
        compliance_status = "Mismatched Ledger Hierarchy"
        action_required = (
            f"Trigger Corrective Sequence (Will generate Revision {revision_count + 1})"
        )
        action_code = "TRIGGER_CORRECTION"
    elif actual_ledger_entries != ((revision_count * 2) + 1):
        compliance_status = "Structural Inconsistency"
        action_required = "Run Sync or Check Status to synchronize remote ledger items"
        action_code = "SYNC_STATUS"

    for row in details:
        ref_num = row.get("reference_number") or ""
        is_inv = row.get("type") == "Sales Invoice"
        is_cn = row.get("type") == "Credit Note"

        row["row_status"] = "neutral"
        row["status_message"] = "Active Ledger Item Baseline"
        row["action_message"] = (
            "Tax metrics and payload verification hashes align cleanly with the active document context."
        )

        if is_cn:
            if (
                ref_num.endswith("-CN")
                or ref_num.endswith("-REV-CN")
                or "-CN" in ref_num
            ):
                row["row_status"] = "success"
                row["status_message"] = "eTIMS Systematic Reversal Credit Note"
                row["action_message"] = (
                    "Generated to neutralize an obsolete/incorrect structural payload phase upstream."
                )
            elif invoice.is_return and ref_num == invoice.name:
                row["row_status"] = "success"
                row["status_message"] = f"Matched Return Credit Note ({invoice.name})"
                row["action_message"] = (
                    "Reconciliation track valid. Adjusts systemic fiscal valuation safely within KRA rules."
                )
            else:
                row["row_status"] = "warn"
                row["status_message"] = "Compensatory Credit Note Record"
                row["action_message"] = (
                    f"Linked to eTIMS Invoice Reference: {row.get('etims_invoice') or 'Direct Hierarchy'}"
                )
        elif is_inv:
            if row.get("has_returns"):
                row["row_status"] = "warn"
                row["status_message"] = "Invoice with Associated Returns"
                row["action_message"] = (
                    "Active credit notes point to this transaction ledger entry."
                )
            elif "-REV" in ref_num:
                row["row_status"] = "success"
                row["status_message"] = f"Active Revised eTIMS Invoice ({ref_num})"
                row["action_message"] = (
                    "Overwrites previously neutralized structural entries. Marks the active fiscal baseline."
                )
            elif ref_num == invoice.name and missing_credit_notes:
                row["row_status"] = "danger"
                row["status_message"] = (
                    "Wrong Invoice State (Pending Reversal Credit Note)"
                )
                row["action_message"] = (
                    "Required Action: Generate compensatory eTIMS Credit Note to neutralize this baseline entity safely."
                )
            elif ref_num == invoice.name and not row.get("is_signed"):
                row["row_status"] = "danger"
                row["status_message"] = "Unsigned/Failed Submission Stream Reference"
                row["action_message"] = (
                    "Signature verification block absent. Trigger structural sync or manual repair sequence."
                )
            elif ref_num == invoice.name:
                row["row_status"] = "success"
                row["status_message"] = "Active eTIMS Invoice Ledger Baseline"
                row["action_message"] = (
                    "Tax metrics and payload verification hashes align cleanly with the active ERP document status."
                )
            else:
                row["row_status"] = "warn"
                row["status_message"] = f"Mismatched Version Track ({ref_num})"
                row["action_message"] = (
                    "Verify if a balancing credit note entry matches this explicit trace entity."
                )

    return {
        "compliance_status": compliance_status,
        "action_required": action_required,
        "action_code": action_code,
        "revision_count": revision_count,
        "current_reference": current_reference,
        "expected_ledger_entries": (revision_count * 2) + 1,
        "actual_ledger_entries": actual_ledger_entries,
        "metrics": {
            "erp": erp,
            "etims": etims,
            "variance": {
                "gross_difference": gross_difference,
                "tax_difference": tax_difference,
            },
        },
        "details": details,
    }
