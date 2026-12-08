# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import re

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from mailroom.dns.resolver import verify_ptr_record
from mailroom.mail_service.cluster import dns, egress, external, naming, push
from mailroom.mail_service.doctype.stalwart_node.stalwart_node import validate_ip

POOL_NAME = re.compile(r"^[a-z0-9]{1,8}$")
# Only hostname characters: the suffix is quoted into a Stalwart expression.
MX_HOST_SUFFIX = re.compile(r"^(\.[a-z0-9-]+)+$")
FIRST_RELAY_PORT = 2525


class EgressIPPool(Document):
    # begin: auto-generated types
    # This code is auto-generated. Do not modify anything in this block.

    from typing import TYPE_CHECKING

    if TYPE_CHECKING:
        from frappe.types import DF

        from mailroom.mail_service.doctype.egress_ip_pool_address.egress_ip_pool_address import (
            EgressIPPoolAddress,
        )

        addresses: DF.Table[EgressIPPoolAddress]
        cluster: DF.Link
        hostname: DF.Data | None
        pool_name: DF.Data
        relay_port: DF.Int
        title: DF.Data | None
    # end: auto-generated types

    def before_insert(self) -> None:
        external.assert_can_have(self.cluster, self.doctype)

    def autoname(self) -> None:
        self.pool_name = naming.next_pool_name(self.cluster)
        default_domain = frappe.get_cached_value("Stalwart Cluster", self.cluster, "default_domain")
        self.hostname = f"{self.pool_name}.out.{default_domain}"
        self.name = self.hostname

    def validate(self) -> None:
        if not POOL_NAME.match(self.pool_name or ""):
            frappe.throw(_("Pool Name must be 1-8 lowercase letters or digits."))

        cluster = self.get_cluster()
        self.hostname = f"{self.pool_name}.out.{cluster.default_domain}"
        self.title = (self.title or "").strip() or self.hostname
        if not self.relay_port:
            self.relay_port = self.next_relay_port()
        self.validate_addresses(cluster)
        self.validate_catch_all_addresses()

    def validate_addresses(self, cluster: Document) -> None:
        naming.assign_ehlo_hostnames(self, cluster.default_domain)
        seen: set[str] = set()
        for row in self.addresses:
            row.ip_address = validate_ip(row.ip_address, 6 if ":" in (row.ip_address or "") else 4)
            self.validate_private_ip(row)
            self.validate_mx_host_suffixes(row)
            row.ehlo_hostname = (row.ehlo_hostname or "").strip().lower().rstrip(".")
            if row.ip_address in seen:
                frappe.throw(_("Address {0} is listed twice.").format(row.ip_address))
            seen.add(row.ip_address)
            if frappe.db.get_value("Egress Gateway", row.gateway, "cluster") != self.cluster:
                frappe.throw(_("Gateway {0} belongs to another cluster.").format(row.gateway))
            suffix = f".{cluster.default_domain}"
            if not row.ehlo_hostname.endswith(suffix) or "." in row.ehlo_hostname[: -len(suffix)]:
                frappe.throw(
                    _("EHLO hostname {0} must be a single label under {1}.").format(
                        row.ehlo_hostname, cluster.default_domain
                    )
                )
            other = frappe.db.get_value(
                "Egress IP Pool Address",
                {"ip_address": row.ip_address, "parent": ["!=", self.name]},
                "parent",
            )
            if other:
                frappe.throw(_("Address {0} already belongs to pool {1}.").format(row.ip_address, other))

    def validate_private_ip(self, row: Document) -> None:
        """A private IP is the public one's twin on the gateway, so it shares its version and gateway."""

        if not row.bind_to_private_ip:
            row.private_ip_address = None
            return
        if not row.private_ip_address:
            frappe.throw(
                _("Set the Private IP Address of {0}, or turn off Bind to Private IP.").format(row.ip_address)
            )
        row.private_ip_address = validate_ip(row.private_ip_address, 6 if ":" in row.ip_address else 4)
        twins = [
            other.ip_address
            for other in self.addresses
            if other.gateway == row.gateway and other.source_ip == row.private_ip_address
        ]
        if len(twins) > 1:
            frappe.throw(_("Addresses {0} share a private IP.").format(", ".join(twins)))

    def validate_mx_host_suffixes(self, row: Document) -> None:
        suffixes: set[str] = set()
        for line in (row.mx_host_suffixes or "").split():
            suffix = "." + line.lower().strip(".")
            if not MX_HOST_SUFFIX.match(suffix):
                frappe.throw(_("{0} is not an MX host suffix such as .google.com.").format(line))
            suffixes.add(suffix)
        row.mx_host_suffixes = "\n".join(sorted(suffixes)) or None

    def validate_catch_all_addresses(self) -> None:
        """Mail to the MX hosts no address is kept for needs an address on every gateway."""

        for gateway in self.gateway_names():
            if all(row.mx_suffixes for row in self.addresses_on(gateway)):
                frappe.throw(
                    _("Gateway {0} needs an address without MX hosts, for all other mail.").format(gateway)
                )

    def next_relay_port(self) -> int:
        ports = frappe.get_all("Egress IP Pool", {"cluster": self.cluster}, pluck="relay_port")
        return max([FIRST_RELAY_PORT - 1, *[p for p in ports if p]]) + 1

    def on_update(self) -> None:
        before = self.get_doc_before_save()
        if before and self.snapshot(before) == self.snapshot(self):
            return
        dns.sync_pool_records(self)
        dns.sync_spf_record(self.get_cluster())
        egress.apply_pool_changes(self)

    @staticmethod
    def snapshot(doc: Document) -> tuple:
        addresses = sorted(
            (r.gateway, r.ip_address, r.source_ip or "", r.ehlo_hostname, r.mx_suffixes, r.allow_without_ptr)
            for r in doc.addresses
        )
        return (doc.relay_port, doc.hostname, tuple(addresses))

    def on_trash(self) -> None:
        for doctype, field in (
            ("Stalwart Cluster", "default_egress_pool"),
            ("Mail Tenant", "egress_pool"),
            ("Mail Domain", "egress_pool"),
        ):
            if user := frappe.db.exists(doctype, {field: self.name}):
                frappe.throw(_("Pool is still used by {0} {1}.").format(_(doctype), user))
        dns.delete_pool_records(self)

    def after_delete(self) -> None:
        cluster = self.get_cluster()
        dns.sync_spf_record(cluster)
        push.resync_cluster_after_commit(cluster.name)

    # --- actions ----------------------------------------------------------------

    @frappe.whitelist()
    def verify_ptr(self, address: str | None = None) -> dict[str, bool]:
        """Check the reverse DNS of one address row (by row name) or of every address."""

        frappe.only_for("System Manager")
        rows = [row for row in self.addresses if not address or row.name == address]
        if address and not rows:
            frappe.throw(_("Address row {0} not found.").format(address))
        return {row.ip_address: verify_address_ptr(row) for row in rows}

    # --- helpers --------------------------------------------------------------

    def get_cluster(self) -> Document:
        return frappe.get_cached_doc("Stalwart Cluster", self.cluster)

    def gateway_names(self) -> list[str]:
        return sorted({row.gateway for row in self.addresses})

    def addresses_on(self, gateway: str) -> list[Document]:
        return [row for row in self.addresses if row.gateway == gateway]


def verify_address_ptr(row) -> bool:
    """``row`` is an address row, as a child document or a query row with the same fields."""

    ok = verify_ptr_record(row.ip_address, row.ehlo_hostname)
    if ok is None:
        return bool(row.ptr_verified)  # the lookup failed; the last known state stands
    if cint(ok) == cint(row.ptr_verified):
        return ok
    frappe.db.set_value("Egress IP Pool Address", row.name, "ptr_verified", cint(ok), update_modified=False)
    if isinstance(row, Document):
        row.ptr_verified = cint(ok)
    # The gateways send only from addresses with a verified PTR, so their plan changed.
    egress.queue_pool_push(row.parent, [])
    return ok


def verify_all_ptr_records() -> None:
    rows = frappe.get_all(
        "Egress IP Pool Address",
        filters={"parenttype": "Egress IP Pool"},
        fields=["name", "parent", "ip_address", "ehlo_hostname", "ptr_verified"],
    )
    for row in rows:
        verify_address_ptr(row)
