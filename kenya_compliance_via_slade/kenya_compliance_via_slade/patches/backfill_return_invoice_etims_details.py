import frappe

from ..background_tasks.credit_note_backfill import enqueue_credit_note_backfill


def execute():
    """Repair how invoices, returns and credit note ledgers point at each other.

    Only bulk queries run here: credit note ledgers are linked to their returns,
    then the invoices that still need new eTIMS details or QR images are handed
    to background jobs of 100 that commit as they go.
    """
    try:
        enqueue_credit_note_backfill()
    except Exception:
        # A data fix must never fail or hold up the migration.
        frappe.db.rollback()
        frappe.log_error(title="eTIMS credit note backfill failed")
