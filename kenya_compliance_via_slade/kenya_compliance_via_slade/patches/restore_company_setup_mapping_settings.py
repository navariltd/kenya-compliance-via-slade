import frappe

MAPPING_DOCTYPE = "eTims Company Setup Mapping"
SETTINGS_DOCTYPE = "Navari KRA eTims Settings"


def execute():
    restore_company_setup_mappings()


def restore_company_setup_mappings():
    """Restore the eTims Setup link on Company setup mapping rows.

    The fieldname was renamed from `etims_setup` to `setup_docname` without a
    rename patch, so migrate created an empty `setup_docname` column and left
    the old values orphaned in `etims_setup`. Copy them across.

    Also called from the CSF KE Migration (migrate_csf_ke_data). Safe to re-run:
    only rows with an empty `setup_docname` are touched.
    """
    if not frappe.db.table_exists(MAPPING_DOCTYPE):
        return

    if not frappe.db.has_column(MAPPING_DOCTYPE, "etims_setup"):
        return

    frappe.db.sql(
        f"""
        update `tab{MAPPING_DOCTYPE}` m
        set m.setup_docname = m.etims_setup
        where ifnull(m.setup_docname, '') = ''
          and ifnull(m.etims_setup, '') != ''
          and exists (
              select 1 from `tab{SETTINGS_DOCTYPE}` s where s.name = m.etims_setup
          )
        """
    )

