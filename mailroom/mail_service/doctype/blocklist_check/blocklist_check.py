# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import ipaddress
from uuid import uuid7

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, now_datetime

from mailroom.dns.blocklist import DOMAIN, ERROR, IP_ADDRESS, LISTED, lookup_all
from mailroom.mail_service.doctype.blocklist.blocklist import get_blocklists_for, get_query_zone
from mailroom.mail_service.tenancy.addresses import validate_domain_name
from mailroom.utils import get_config, mask_secrets, password_or_none, secret_spellings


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

        dqs_key = get_spamhaus_dqs_key()
        zones = [get_query_zone(b, self.target_type, self.target, dqs_key) for b in blocklists]
        answers = lookup_all(self.target, zones, get_nameservers())
        key_spellings = secret_spellings([dqs_key])  # a DNS error may quote the name it asked
        for blocklist, answer in zip(blocklists, answers, strict=True):
            self.append(
                "results",
                {
                    "blocklist": blocklist.name,
                    "status": answer.status,
                    "codes": ", ".join(answer.codes),
                    "reason": mask_secrets(answer.reason, key_spellings),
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


def get_spamhaus_dqs_key() -> str | None:
    return password_or_none(frappe.get_cached_doc("Mailroom Settings"), "spamhaus_dqs_key")


def get_sending_addresses() -> dict[str, frappe._dict]:
    """``{address: source}``: each address the servers send from, with the record it comes from and
    that record's hostname. An address shared by two records is checked once."""

    addresses: dict[str, frappe._dict] = {}

    def add(address: str | None, doctype: str, name: str, hostname: str | None) -> None:
        if address:
            addresses.setdefault(address, frappe._dict(doctype=doctype, name=name, hostname=hostname))

    for node in frappe.get_all("Stalwart Node", {"enabled": 1}, ["name", "ipv4_address", "ipv6_address"]):
        add(node.ipv4_address, "Stalwart Node", node.name, node.name)
        add(node.ipv6_address, "Stalwart Node", node.name, node.name)
    for gateway in frappe.get_all("Egress Gateway", {"enabled": 1}, ["name", "ipv4_address"]):
        add(gateway.ipv4_address, "Egress Gateway", gateway.name, gateway.name)
    pool_addresses = frappe.get_all(
        "Egress IP Pool Address", {"parenttype": "Egress IP Pool"}, ["parent", "ip_address", "ehlo_hostname"]
    )
    for row in pool_addresses:
        add(row.ip_address, "Egress IP Pool", row.parent, row.ehlo_hostname)
    return addresses


def check_sending_addresses() -> None:
    """Scheduled hourly: checks each sending address, and opens, updates or resolves its Blocklisted
    Server Alert."""

    from mailroom.mail_telemetry.alerts import BLOCKLISTED, Alerts, Finding

    alerts = Alerts()
    open_alerts = alerts.get_open_alerts((BLOCKLISTED,))
    findings = []
    for address, source in get_sending_addresses().items():
        check = make_check(address, source.doctype, source.name)
        is_alerted = check is not None and (BLOCKLISTED, check.target) in open_alerts
        if check and (details := get_blocklisted_details(check, is_alerted)):
            findings.append(Finding(BLOCKLISTED, check.target, source.hostname, details))
    alerts.sync(findings, open_alerts)


def check_dns_zones() -> None:
    """Scheduled daily: checks each enabled DNS Zone, the domain the servers' hostnames live under."""

    for zone in frappe.get_all("DNS Zone", {"enabled": 1}, pluck="name"):
        make_check(zone, "DNS Zone", zone)


def make_check(target: str, doctype: str, name: str) -> BlocklistCheck | None:
    """A Blocklist Check of ``target`` that points at its record; None when no enabled blocklist
    lists targets of its kind."""

    target, target_type = get_target_and_type(target)
    if not get_blocklists_for(target_type, target):
        return None
    check = {
        "doctype": "Blocklist Check",
        "target": target,
        "reference_doctype": doctype,
        "reference_name": name,
    }
    return frappe.get_doc(check).insert(ignore_permissions=True)


def get_blocklisted_details(check: BlocklistCheck, is_alerted: bool) -> str | None:
    """What the Blocklisted alert of the check's address says, or None when it is not listed.

    While its alert is open, a blocklist that listed the address and now gives no answer still lists
    it: a timeout or a refused query says nothing about the listing, and must not resolve the alert.
    """

    if check.is_listed:
        return _("Listed on {0}.").format(check.listed_on)
    if is_alerted and (unanswered := get_unanswered_listings(check)):
        return _("No answer from {0}, which listed the address before. It still counts as listed.").format(
            ", ".join(unanswered)
        )
    return None


def get_unanswered_listings(check: BlocklistCheck) -> list[str]:
    """The blocklists that gave no answer in ``check`` and listed its address in the last check that
    found it listed."""

    previous = frappe.db.get_value(
        "Blocklist Check",
        {"target": check.target, "is_listed": 1, "name": ("!=", check.name)},
        "name",
        order_by="creation desc",
    )
    if not previous:
        return []
    listed = frappe.get_all(
        "Blocklist Check Result",
        {"parenttype": "Blocklist Check", "parent": previous, "status": LISTED},
        pluck="blocklist",
    )
    return [row.blocklist for row in check.results if row.status == ERROR and row.blocklist in listed]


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
