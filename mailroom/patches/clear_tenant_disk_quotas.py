import frappe


def execute() -> None:
    """Total Disk Quota limited nothing until now, and held a figure for a whole plan. Now it is
    shared out among a tenant's accounts and groups, so every tenant starts without one."""

    frappe.db.set_value("Mail Tenant", {"max_disk_gb": [">", 0]}, "max_disk_gb", 0, update_modified=False)
