"""Backfill credit note ledger links and the eTIMS details they change.

Linking runs as a few bulk queries, refreshing invoices
(new QR images, returns matched by amount) is slow per invoice, so
it runs in background batches that commit as they go.
"""

import frappe
from frappe.utils import create_batch
from frappe.utils.background_jobs import get_queue
from redis.exceptions import ConnectionError

from ..utils import link_credit_note_ledger, update_sales_invoice_etims_details

LEDGER = "eTIMS Sales Ledger Entry"
BATCH_SIZE = 100
QUEUE = "long"


def enqueue_credit_note_backfill() -> None:
    credit_notes, returns = relink_credit_note_ledgers()
    frappe.db.commit()

    names = get_invoices_to_refresh(credit_notes, returns)
    if names:
        enqueue_invoice_refresh(names)


def relink_credit_note_ledgers() -> tuple[list, list]:
    """Point every credit note ledger at its return. Same rule as link_credit_note_ledger."""
    credit_notes = frappe.db.sql(
        """
        select cn.name, cn.reference_number, cn.etims_id, cn.sales_invoice,
               p.sales_invoice as original
        from `tabeTIMS Sales Ledger Entry` cn
        left join `tabeTIMS Sales Ledger Entry` p on p.name = cn.etims_invoice
        where cn.type = 'Credit Note'
        """,
        as_dict=True,
    )
    returns = frappe.db.sql(
        """
        select name, return_against, etims_id
        from `tabSales Invoice`
        where return_against > '' and is_return = 1 and docstatus = 1
        """,
        as_dict=True,
    )

    by_name = {r.name: r for r in returns}
    by_etims_id = {}
    for r in returns:
        if r.etims_id:
            by_etims_id.setdefault(r.etims_id, []).append(r)

    updates = {}
    for cn in credit_notes:
        cn.target = (
            _find_return(cn, by_name, by_etims_id) or cn.original or cn.sales_invoice
        )
        if cn.target != cn.sales_invoice:
            updates[cn.name] = {"sales_invoice": cn.target}

    frappe.db.bulk_update(LEDGER, updates, update_modified=False)
    return credit_notes, returns


def _find_return(cn, by_name: dict, by_etims_id: dict) -> str | None:
    def belongs(r):
        return not cn.original or r.return_against == cn.original

    by_reference = by_name.get(cn.reference_number)
    if by_reference and belongs(by_reference):
        return by_reference.name

    for r in by_etims_id.get(cn.etims_id) or []:
        if belongs(r):
            return r.name

    return None


def get_invoices_to_refresh(credit_notes: list, returns: list) -> list[str]:
    """Invoices whose eTIMS id, QR URL or QR image the relinking leaves wrong."""
    cn_etims_ids = {cn.etims_id for cn in credit_notes if cn.etims_id}
    returns_by_name = {r.name: r for r in returns}

    # Originals that took a credit note's id (the old bug). A credit note made
    # from the ledger has no return and links straight to its original.
    candidates = {cn.original for cn in credit_notes if cn.original}
    candidates |= {cn.target for cn in credit_notes if cn.target}
    candidates |= {r.return_against for r in returns}
    originals = []
    for chunk in create_batch(sorted(candidates), 1000):
        originals += [
            row.name
            for row in frappe.get_all(
                "Sales Invoice",
                filters={"name": ["in", chunk], "is_return": 0, "docstatus": 1},
                fields=["name", "etims_id"],
            )
            if row.etims_id in cn_etims_ids
        ]

    linked = {}
    still_on_original = set()
    for cn in credit_notes:
        if cn.target in returns_by_name:
            linked.setdefault(cn.target, cn.etims_id)
        elif cn.target:
            still_on_original.add(cn.target)

    returns_to_refresh = [
        r.name
        for r in returns
        # Linked to its credit note, but holds another id or none.
        if (r.name in linked and r.etims_id != linked[r.name])
        # No credit note by reference or id: it may still match one by amount.
        or (
            r.name not in linked
            and not r.etims_id
            and r.return_against in still_on_original
        )
    ]

    return sorted(set(originals) | set(returns_to_refresh))


def enqueue_invoice_refresh(names: list[str]) -> bool:
    """Queue the first batch; each batch queues the next, so one job waits at a time.

    Never runs the work inline: during a migration frappe.enqueue does that when
    Redis is down, which would make the migration slow again.
    """
    try:
        get_queue(QUEUE)
        frappe.enqueue(
            refresh_invoices,
            queue=QUEUE,
            timeout=1800,
            names=names,
        )
        return True
    except (ConnectionError, frappe.ValidationError):
        frappe.log_error(
            title="eTIMS credit note backfill not queued",
            message=(
                f"{len(names)} invoices still need their eTIMS details refreshed. "
                "Run this when the background queue is up:\n"
                "bench --site <site> execute kenya_compliance_via_slade."
                "kenya_compliance_via_slade.background_tasks.credit_note_backfill."
                "enqueue_credit_note_backfill"
            ),
        )
        return False


def refresh_invoices(names: list[str]) -> None:
    batch, rest = names[:BATCH_SIZE], names[BATCH_SIZE:]
    try:
        for name in batch:
            try:
                update_sales_invoice_etims_details(name)
                _relink_original_credit_notes(name)
                frappe.db.commit()
            except Exception:
                frappe.db.rollback()
                frappe.log_error(title=f"eTIMS credit note backfill failed: {name}")
                frappe.db.commit()
    finally:
        if rest:
            enqueue_invoice_refresh(rest)


def _relink_original_credit_notes(name: str) -> None:
    """A return matched by amount just got its credit note's id: link that credit note."""
    original = frappe.db.get_value(
        "Sales Invoice", {"name": name, "is_return": 1}, "return_against"
    )
    if not original:
        return

    for ledger in frappe.get_all(
        LEDGER,
        filters={"type": "Credit Note", "sales_invoice": original},
        pluck="name",
    ):
        link_credit_note_ledger(ledger)
