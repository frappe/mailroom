import frappe

FIELDS = (
    "delivery_tests_per_tenant_per_hour",
    "delivery_tests_per_ip_per_hour",
    "delivery_test_retention_days",
)


def execute() -> None:
    """The delivery test limits and retention are mandatory. A site that predates them gets their
    defaults."""

    meta = frappe.get_meta("Mailroom Settings")
    for field in FIELDS:
        if not frappe.db.get_single_value("Mailroom Settings", field):
            frappe.db.set_single_value("Mailroom Settings", field, meta.get_field(field).default)
