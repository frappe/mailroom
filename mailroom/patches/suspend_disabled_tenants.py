import frappe


def execute() -> None:
    """Enabled is gone and Status alone decides. An Active tenant that was disabled is Suspended."""

    if not frappe.db.has_column("Mail Tenant", "enabled"):
        return
    tenant = frappe.qb.DocType("Mail Tenant")
    (
        frappe.qb.update(tenant)
        .set(tenant.status, "Suspended")
        .where((tenant.enabled == 0) & (tenant.status == "Active"))
        .run()
    )
    frappe.clear_document_cache("Mail Tenant")
