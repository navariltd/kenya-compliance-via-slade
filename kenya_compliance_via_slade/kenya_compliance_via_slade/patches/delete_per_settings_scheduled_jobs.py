import frappe

TASKS_MODULE = "kenya_compliance_via_slade.kenya_compliance_via_slade.background_tasks.tasks"
LEGACY_TASKS = (
    "send_sales_invoices_information",
    "send_stock_information",
    "send_purchase_information",
    "refresh_notices",
    "refresh_code_lists",
    "get_item_classification_codes",
)


def execute():
    """Delete the per-settings Scheduled Job Types left from before March 2026.

    Each settings doc used to get its own jobs, named by the custom `job_name`
    field and run with `job_args` through a Scheduled Job Type override. The
    hooks scheduler now loops over the settings itself and the override is
    gone, so a row left behind would run its method without `settings_name`.

    Jobs synced from hooks never have `job_name` set, so they are not touched.
    """
    if not frappe.db.has_column("Scheduled Job Type", "job_name"):
        return

    jobs = frappe.get_all(
        "Scheduled Job Type",
        filters={
            "job_name": ["is", "set"],
            "method": ["in", [f"{TASKS_MODULE}.{task}" for task in LEGACY_TASKS]],
        },
        fields=["name", "job_name"],
    )
    for job in jobs:
        if job.name != job.job_name:
            continue
        frappe.delete_doc(
            "Scheduled Job Type", job.name, ignore_permissions=True, force=True
        )
