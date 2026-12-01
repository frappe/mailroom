"""Which Stalwart cluster a new tenant's mail lives on."""

import frappe


def pick_cluster(mail_region: str | None = None) -> str | None:
    """The oldest active cluster of the Mail Region, else the default cluster."""

    active = {"status": "Active", "enabled": 1}
    if mail_region:
        serving = frappe.get_all(
            "Stalwart Cluster",
            {**active, "region": mail_region},
            pluck="name",
            order_by="creation asc",
            limit=1,
        )
        if serving:
            return serving[0]
    return frappe.db.get_value("Stalwart Cluster", {**active, "is_default": 1})
