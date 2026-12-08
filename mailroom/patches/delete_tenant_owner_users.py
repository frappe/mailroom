import frappe

OWNER_DOMAIN = "tenants.mailroom.internal"


def execute() -> None:
    """Each tenant that a client created had a user of its own, which only its secret signed in.
    Tenant requests run as the Tenant User of Mailroom Settings now, so those users go."""

    for name in frappe.get_all("User", {"email": ("like", f"%@{OWNER_DOMAIN}")}, pluck="name"):
        frappe.delete_doc("User", name, force=True, ignore_permissions=True)
