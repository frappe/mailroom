import frappe
from frappe.model.utils.rename_field import rename_field

OLD_DOCTYPE = "Mail Send Usage"
OLD_UNIQUE_KEY = "account_date"


def execute() -> None:
    """Mail Send Usage becomes Mail Usage, which also counts received mail, for accounts and for
    groups. Every row it has is an account's, which is the default of the new Account Type. The
    old unique key goes, since the new one has the type too. The retention setting takes the new
    name with its value."""

    if frappe.db.exists("DocType", OLD_DOCTYPE):
        frappe.rename_doc("DocType", OLD_DOCTYPE, "Mail Usage", force=True)
    frappe.reload_doc("mail_service", "doctype", "mail_usage")
    if frappe.db.has_index("tabMail Usage", OLD_UNIQUE_KEY):
        frappe.db.sql_ddl(f"ALTER TABLE `tabMail Usage` DROP INDEX `{OLD_UNIQUE_KEY}`")

    frappe.reload_doc("mailroom", "doctype", "mailroom_settings")
    rename_field("Mailroom Settings", "send_usage_retention_days", "mail_usage_retention_days")
