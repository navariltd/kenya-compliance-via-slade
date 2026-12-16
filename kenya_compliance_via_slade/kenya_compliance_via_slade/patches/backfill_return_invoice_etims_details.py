import frappe

from ..utils import link_credit_note_ledger, update_sales_invoice_etims_details


def execute():
    """Repair how invoices, returns and credit note ledgers point at each other.

    - Originals that took their credit note's eTIMS id and QR go back to their
      own invoice ledger.
    - Returns get the eTIMS details of their credit note.
    - Credit note ledgers link to their return, so they show in its Connections.
    """
    credit_notes = frappe.get_all(
        "eTIMS Sales Ledger Entry", filters={"type": "Credit Note"}, pluck="name"
    )
    for ledger in credit_notes:
        _safely(link_credit_note_ledger, ledger)

    originals = frappe.db.sql(
        """
        select distinct si.name
        from `tabSales Invoice` si
        join `tabeTIMS Sales Ledger Entry` cn
            on cn.type = 'Credit Note' and cn.etims_id = si.etims_id
        where si.is_return = 0
          and si.docstatus = 1
        """,
        pluck=True,
    )

    returns = frappe.db.sql(
        """
        select distinct r.name
        from `tabSales Invoice` r
        join `tabeTIMS Sales Ledger Entry` cn
            on cn.type = 'Credit Note'
            and cn.sales_invoice in (r.name, r.return_against)
        where r.is_return = 1
          and r.docstatus = 1
          and ifnull(r.etims_id, '') = ''
        """,
        pluck=True,
    )

    for name in originals + returns:
        _safely(update_sales_invoice_etims_details, name)

    for ledger in credit_notes:
        _safely(link_credit_note_ledger, ledger)


def _safely(fn, name: str) -> None:
    try:
        fn(name)
    except Exception:
        frappe.log_error(title=f"eTIMS credit note backfill failed: {name}")
