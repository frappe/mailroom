import frappe

from mailroom.mail_service.cluster import warmup

FIELDS = ("warmup_max_bounce_rate", "warmup_max_complaint_rate")


def execute() -> None:
    """The site gets the default Egress IP Warmup Steps, and the warm-up's rates their defaults."""

    warmup.add_default_steps()
    meta = frappe.get_meta("Mailroom Settings")
    for field in FIELDS:
        if not frappe.db.get_single_value("Mailroom Settings", field):
            frappe.db.set_single_value("Mailroom Settings", field, meta.get_field(field).default)
