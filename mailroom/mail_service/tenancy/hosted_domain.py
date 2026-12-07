"""A tenant's domain in Mailroom's own zone, ``<label>.<tenant mail zone>``.

Mailroom owns the zone, so it publishes the domain's records itself and the tenant can neither
change nor delete the domain.
"""

import frappe
from frappe import _

from mailroom.mail_service.tenancy.addresses import DOMAIN_LABEL
from mailroom.mailroom.doctype.dns_record.dns_record import (
    confirm_managed_records,
    reconcile_managed_records,
)
from mailroom.mailroom.doctype.dns_zone.dns_zone import relative_host
from mailroom.utils import get_config

PUBLISHED_TYPES = ("MX", "TXT", "CNAME")  # DNS Record has no SRV


class HostedObjectError(frappe.PermissionError):
    """The domain is in Mailroom's own zone, so only Mailroom changes it."""


def get_domain_name(label: str) -> str:
    label = (label or "").strip().lower()
    if not DOMAIN_LABEL.match(label):
        frappe.throw(_("{0} is not a valid label: use lowercase letters, digits and dashes.").format(label))
    zone = get_config("tenant_mail_zone")
    if not zone:
        frappe.throw(_("Hosted domains are not available: Mailroom has no Tenant Mail Zone."))
    return f"{label}.{zone}"


def is_available(domain_name: str) -> bool:
    """No Mail Domain has the name, and no DNS Record is at it or under it."""

    host, zone = domain_name.split(".", 1)
    records = [["dns_zone", "=", zone]]
    return not (
        frappe.db.exists("Mail Domain", domain_name)
        or frappe.db.exists("DNS Record", [*records, ["host", "=", host]])
        or frappe.db.exists("DNS Record", [*records, ["host", "like", f"%.{host}"]])
    )


def is_hosted_for(tenant, domain_name: str) -> bool:
    return bool(frappe.db.exists("Mail Domain", {"name": domain_name, "tenant": tenant.name, "hosted": 1}))


def ensure_domain(tenant, label: str) -> tuple:
    """The tenant's hosted domain for the label, and whether this call created it."""

    name = get_domain_name(label)
    if is_hosted_for(tenant, name):
        return frappe.get_doc("Mail Domain", name), False
    if not is_available(name):
        frappe.throw(_("Domain {0} is not available.").format(name), frappe.DuplicateEntryError)
    domain = frappe.get_doc(
        {"doctype": "Mail Domain", "domain_name": name, "tenant": tenant.name, "hosted": 1}
    )
    domain.flags.added_by_client = True
    return domain.insert(ignore_permissions=True), True


def verify(domain) -> dict:
    """One step towards the domain being live; call it until it is. Public resolvers are asked only
    once the DNS provider has every record: they cache a missing one for up to 30 minutes."""

    publish_records(domain)
    has_records = confirm_managed_records("Mail Domain", domain.name)
    if has_records and not domain.is_live():
        domain.verify_dns_records()
    return {"domain": domain.name, "records_published": has_records, "is_live": domain.is_live()}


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
            _("The domain {0} is set up for you and cannot be changed or deleted.").format(doc.name),
            HostedObjectError,
        )
