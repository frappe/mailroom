"""A tenant's domain in Mailroom's own zone, ``<label>.<tenant mail zone>``.

Mailroom owns the zone, so it publishes the domain's records itself and the tenant can neither
change nor delete the domain.
"""

import frappe
from frappe import _

from mailroom.mailroom.doctype.dns_record.dns_record import reconcile_managed_records
from mailroom.mailroom.doctype.dns_zone.dns_zone import relative_host

PUBLISHED_TYPES = ("MX", "TXT", "CNAME")  # DNS Record has no SRV


class HostedObjectError(frappe.PermissionError):
    """The domain is in Mailroom's own zone, so only Mailroom changes it."""


def publish_records(domain) -> None:
    """In the zone the domain was created under, one label up: the tenant mail zone may have moved since."""

    zone = domain.domain_name.split(".", 1)[1]
    reconcile_managed_records("Mail Domain", domain.name, record_rows(domain, zone))


def record_rows(domain, zone: str) -> list[dict]:
    """The domain's record rows as DNS Records of ``zone``; SRV rows are left out."""

    return [
        {
            "dns_zone": zone,
            "host": relative_host(row.fqdn, zone),
            "type": row.record_type,
            "value": row.value,
            "priority": row.priority,
            "ttl": row.ttl,
            "category": "SPF" if row.category == "SPF" else "Other",
        }
        for row in domain.dns_rows()
        if row.record_type in PUBLISHED_TYPES
    ]


def assert_not_hosted(doc) -> None:
    """The tenant API's guard for the hosted domain, which is Mailroom's."""

    if doc.hosted:
        frappe.throw(
            _("{0} is managed by Mailroom and cannot be changed.").format(doc.name), HostedObjectError
        )
