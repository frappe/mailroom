# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import ipaddress

import frappe
from frappe.model.document import Document

from mailroom.dns.blocklist import DOMAIN, IP_ADDRESS
from mailroom.mail_service.tenancy.addresses import validate_domain_name

# Title, zone, what it lists, whether it lists IPv6 addresses, Spamhaus DQS zone.
DEFAULT_BLOCKLISTS = (
    ("Spamhaus ZEN", "zen.spamhaus.org", IP_ADDRESS, 1, "zen.dq.spamhaus.net"),
    ("SpamCop", "bl.spamcop.net", IP_ADDRESS, 0, None),
    ("Barracuda", "b.barracudacentral.org", IP_ADDRESS, 0, None),
    ("PSBL", "psbl.surriel.com", IP_ADDRESS, 0, None),
    ("Mailspike", "bl.mailspike.net", IP_ADDRESS, 0, None),
    ("UCEPROTECT Level 1", "dnsbl-1.uceprotect.net", IP_ADDRESS, 0, None),
    ("Spamhaus DBL", "dbl.spamhaus.org", DOMAIN, 0, "dbl.dq.spamhaus.net"),
    ("SURBL", "multi.surbl.org", DOMAIN, 0, None),
    ("URIBL", "multi.uribl.com", DOMAIN, 0, None),
)


class Blocklist(Document):
    """A DNS blocklist that Blocklist Checks ask about IP addresses or domains."""

    # begin: auto-generated types
    # This code is auto-generated. Do not modify anything in this block.

    from typing import TYPE_CHECKING

    if TYPE_CHECKING:
        from frappe.types import DF

        dqs_zone: DF.Data | None
        enabled: DF.Check
        supports_ipv6: DF.Check
        target_type: DF.Literal["IP Address", "Domain"]
        title: DF.Data
        zone: DF.Data
    # end: auto-generated types

    def before_insert(self) -> None:
        self.zone = validate_domain_name(self.zone)  # before the record is named by it

    def validate(self) -> None:
        if self.dqs_zone:
            self.dqs_zone = validate_domain_name(self.dqs_zone)
        if self.target_type == DOMAIN:
            self.supports_ipv6 = 0


def get_blocklists_for(target_type: str, target: str) -> list[frappe._dict]:
    """The enabled blocklists that list targets of this type, and this IP version."""

    filters = {"enabled": 1, "target_type": target_type}
    if target_type == IP_ADDRESS and ipaddress.ip_address(target).version == 6:
        filters["supports_ipv6"] = 1
    return frappe.get_all("Blocklist", filters, ["name", "title", "zone", "dqs_zone"], order_by="title asc")


def get_query_zone(blocklist: frappe._dict, dqs_key: str | None) -> str:
    """The zone to ask: the Spamhaus DQS zone under the key while there is a key, else the public one."""

    return f"{dqs_key}.{blocklist.dqs_zone}" if dqs_key and blocklist.dqs_zone else blocklist.zone


def add_default_blocklists() -> None:
    """Adds the well-known blocklists where there are none."""

    if frappe.db.count("Blocklist"):
        return
    for title, zone, target_type, supports_ipv6, dqs_zone in DEFAULT_BLOCKLISTS:
        frappe.get_doc(
            {
                "doctype": "Blocklist",
                "title": title,
                "zone": zone,
                "target_type": target_type,
                "supports_ipv6": supports_ipv6,
                "dqs_zone": dqs_zone,
            }
        ).insert(ignore_permissions=True)
