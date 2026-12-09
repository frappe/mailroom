# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import ipaddress

import frappe
from frappe.model.document import Document

from mailroom.dns.blocklist import DOMAIN, IP_ADDRESS
from mailroom.mail_service.tenancy.addresses import validate_domain_name

SPAMEATINGMONKEY = "SpamEatingMonkey"
# The DNS blocklists of Stalwart's spam filter that list IP addresses or domains, and a few more.
DEFAULT_BLOCKLISTS = (
    {
        "title": "Spamhaus ZEN",
        "zone": "zen.spamhaus.org",
        "ipv6_zone": "zen.spamhaus.org",
        "dqs_zone": "zen.dq.spamhaus.net",
    },
    {"title": "SpamCop", "zone": "bl.spamcop.net"},
    {"title": "Barracuda", "zone": "b.barracudacentral.org"},
    {"title": "PSBL", "zone": "psbl.surriel.com"},
    {"title": "Mailspike", "zone": "bl.mailspike.net"},
    {"title": "UCEPROTECT Level 1", "zone": "dnsbl-1.uceprotect.net"},
    {
        "title": SPAMEATINGMONKEY,
        "zone": "bl.spameatingmonkey.net",
        "ipv6_zone": "bl.ipv6.spameatingmonkey.net",
    },
    {"title": "VirusFree", "zone": "bip.virusfree.cz"},
    {"title": "blocklist.de", "zone": "bl.blocklist.de"},
    {"title": "SenderScore", "zone": "bl.score.senderscore.com"},
    {
        "title": "Spamhaus DBL",
        "zone": "dbl.spamhaus.org",
        "target_type": DOMAIN,
        "dqs_zone": "dbl.dq.spamhaus.net",
    },
    {"title": "SURBL", "zone": "multi.surbl.org", "target_type": DOMAIN},
    {"title": "URIBL", "zone": "multi.uribl.com", "target_type": DOMAIN},
    {"title": f"{SPAMEATINGMONKEY} URIBL", "zone": "uribl.spameatingmonkey.net", "target_type": DOMAIN},
    {"title": f"{SPAMEATINGMONKEY} Fresh15", "zone": "fresh15.spameatingmonkey.net", "target_type": DOMAIN},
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
        ipv6_zone: DF.Data | None
        target_type: DF.Literal["IP Address", "Domain"]
        title: DF.Data
        zone: DF.Data
    # end: auto-generated types

    def before_insert(self) -> None:
        self.zone = validate_domain_name(self.zone)  # before the record is named by it

    def validate(self) -> None:
        if self.target_type == DOMAIN:
            self.ipv6_zone = None
        for field in ("ipv6_zone", "dqs_zone"):
            if self.get(field):
                self.set(field, validate_domain_name(self.get(field)))


def get_blocklists_for(target_type: str, target: str) -> list[frappe._dict]:
    """The enabled blocklists that list targets of this type, and this IP version."""

    filters = {"enabled": 1, "target_type": target_type}
    if is_ipv6(target_type, target):
        filters["ipv6_zone"] = ("is", "set")
    fields = ["name", "title", "zone", "ipv6_zone", "dqs_zone"]
    return frappe.get_all("Blocklist", filters, fields, order_by="title asc")


def get_query_zone(blocklist: frappe._dict, target_type: str, target: str, dqs_key: str | None) -> str:
    """The zone to ask: the Spamhaus DQS zone under the key while there is a key, which takes both IP
    versions; else the IPv6 Zone for an IPv6 address, and the Zone for the rest."""

    if dqs_key and blocklist.dqs_zone:
        return f"{dqs_key}.{blocklist.dqs_zone}"
    return blocklist.ipv6_zone if is_ipv6(target_type, target) else blocklist.zone


def is_ipv6(target_type: str, target: str) -> bool:
    return target_type == IP_ADDRESS and ipaddress.ip_address(target).version == 6


def add_default_blocklists() -> None:
    """Adds each default blocklist whose zone the site lacks. Runs on install and in a patch only, so
    a blocklist an operator deleted later stays deleted."""

    for blocklist in DEFAULT_BLOCKLISTS:
        if not frappe.db.exists("Blocklist", blocklist["zone"]):
            frappe.get_doc({"doctype": "Blocklist", "target_type": IP_ADDRESS, **blocklist}).insert(
                ignore_permissions=True
            )
