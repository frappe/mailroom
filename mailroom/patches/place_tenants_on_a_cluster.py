import frappe

from mailroom.mail_service.tenancy.placement import pick_cluster


def execute() -> None:
    """A tenant needs a Stalwart Cluster now. One without goes to the default cluster, as a new
    tenant does; where there is none, an operator gives it one."""

    cluster = pick_cluster()
    if not cluster:
        return
    for name in frappe.get_all("Mail Tenant", {"stalwart_cluster": ("is", "not set")}, pluck="name"):
        tenant = frappe.get_doc("Mail Tenant", name)
        tenant.stalwart_cluster = cluster
        tenant.save(ignore_permissions=True)
