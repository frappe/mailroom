import frappe


def execute() -> None:
    """Client Type is mandatory. A tenant that predates it, or has none, is one of Other."""

    frappe.db.set_value(
        "Mail Tenant", {"client_type": ("is", "not set")}, "client_type", "Other", update_modified=False
    )
