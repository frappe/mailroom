import frappe

OLD_DEFAULT = "v0.16.27"


def execute() -> None:
    """A cluster or gateway that names no release ran the default before it became 1.x, so it keeps
    that release's dialect. An external cluster never stored one."""

    version = frappe.db.get_single_value("Mailroom Settings", "stalwart_version") or OLD_DEFAULT
    for doctype in ("Stalwart Cluster", "Egress Gateway"):
        frappe.db.set_value(
            doctype,
            {"stalwart_version": ("is", "not set")},
            "stalwart_version",
            version,
            update_modified=False,
        )
