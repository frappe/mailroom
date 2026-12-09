# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import ipaddress
from uuid import uuid7

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, now_datetime

from mailroom.dns.blocklist import DOMAIN, ERROR, IP_ADDRESS, LISTED, lookup_all
from mailroom.mail_service.doctype.blocklist.blocklist import get_blocklists_for
from mailroom.mail_service.tenancy.addresses import validate_domain_name
from mailroom.utils import get_config


class BlocklistCheck(Document):
    """What each enabled blocklist said about one IP address or domain when it was saved."""

    # begin: auto-generated types
    # This code is auto-generated. Do not modify anything in this block.

    from typing import TYPE_CHECKING

    if TYPE_CHECKING:
        from frappe.types import DF

        from mailroom.mail_service.doctype.blocklist_check_result.blocklist_check_result import (
            BlocklistCheckResult,
        )

        has_errors: DF.Check
        is_listed: DF.Check
        listed_on: DF.SmallText | None
        reference_doctype: DF.Link | None
        reference_name: DF.DynamicLink | None
        results: DF.Table[BlocklistCheckResult]
        target: DF.Data
        target_type: DF.Literal["IP Address", "Domain"]
    # end: auto-generated types

    def autoname(self) -> None:
        self.name = str(uuid7())

    def before_insert(self) -> None:
        self.target, self.target_type = get_target_and_type(self.target)
        blocklists = get_blocklists_for(self.target_type, self.target)
        if not blocklists:
            frappe.throw(_("No enabled blocklist lists {0}.").format(self.target))

        answers = lookup_all(self.target, [blocklist.zone for blocklist in blocklists], get_nameservers())
        for blocklist, answer in zip(blocklists, answers, strict=True):
            self.append(
                "results",
                {
                    "blocklist": blocklist.name,
                    "status": answer.status,
                    "codes": ", ".join(answer.codes),
                    "reason": answer.reason,
                },
            )
        listed_on = [b.title for b, a in zip(blocklists, answers, strict=True) if a.status == LISTED]
        self.is_listed = int(bool(listed_on))
        self.listed_on = ", ".join(listed_on)
        self.has_errors = int(any(answer.status == ERROR for answer in answers))


def get_target_and_type(value: str | None) -> tuple[str, str]:
    """``value`` as stored, and whether it is an IP address or a domain."""

    value = (value or "").strip()
    try:
        return str(ipaddress.ip_address(value)), IP_ADDRESS
    except ValueError:
        return validate_domain_name(value), DOMAIN


def get_nameservers() -> list[str]:
    return (get_config("blocklist_nameservers") or "").split()


def get_scheduled_targets() -> dict[str, tuple[str, str]]:
    """``{target: (doctype, name)}``: the addresses the servers send from and the DNS zones
    their hostnames live under. A target shared by two records is checked once."""

    targets: dict[str, tuple[str, str]] = {}
    for node in frappe.get_all("Stalwart Node", {"enabled": 1}, ["name", "ipv4_address", "ipv6_address"]):
        for address in (node.ipv4_address, node.ipv6_address):
            targets.setdefault(address, ("Stalwart Node", node.name))
    for gateway in frappe.get_all("Egress Gateway", {"enabled": 1}, ["name", "ipv4_address"]):
        targets.setdefault(gateway.ipv4_address, ("Egress Gateway", gateway.name))
    for row in frappe.get_all(
        "Egress IP Pool Address", {"parenttype": "Egress IP Pool"}, ["parent", "ip_address"]
    ):
        targets.setdefault(row.ip_address, ("Egress IP Pool", row.parent))
    for zone in frappe.get_all("DNS Zone", {"enabled": 1}, pluck="name"):
        targets.setdefault(zone, ("DNS Zone", zone))
    targets.pop(None, None)
    targets.pop("", None)
    return targets


def check_all_targets() -> None:
    """Scheduled daily: a Blocklist Check of each scheduled target that an enabled blocklist lists."""

    for target, (doctype, name) in get_scheduled_targets().items():
        target, target_type = get_target_and_type(target)
        if not get_blocklists_for(target_type, target):
            continue
        frappe.get_doc(
            {
                "doctype": "Blocklist Check",
                "target": target,
                "reference_doctype": doctype,
                "reference_name": name,
            }
        ).insert(ignore_permissions=True)


def prune_expired_checks() -> None:
    """Scheduled daily: drops the checks older than the Blocklist Check Retention."""

    days = cint(get_config("blocklist_check_retention_days"))
    if days < 1:
        frappe.throw(_("Blocklist Check Retention must be at least one day."))
    expired = frappe.get_all(
        "Blocklist Check", {"creation": ["<", add_days(now_datetime(), -days)]}, pluck="name"
    )
    if expired:
        frappe.db.delete(
            "Blocklist Check Result", {"parenttype": "Blocklist Check", "parent": ["in", expired]}
        )
        frappe.db.delete("Blocklist Check", {"name": ["in", expired]})
