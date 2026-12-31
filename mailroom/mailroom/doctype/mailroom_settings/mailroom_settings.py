# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import ipaddress
import re
from urllib.parse import urlsplit

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt

from mailroom.mail_service.cluster import ip_blocklist
from mailroom.mail_service.tenancy.permissions import assert_can_be_tenant_user
from mailroom.utils import clear_config_cache, validate_version

TELEMETRY_LIMITS = (
    "server_requests_per_minute",
    "telemetry_silence_minutes",
    "telemetry_errors_per_hour",
    "metrics_push_interval_seconds",
    "webhook_discard_after_minutes",
)
DQS_KEY = re.compile(r"^[a-z0-9]{1,63}$")
DELIVERY_TEST_LIMITS = ("delivery_tests_per_tenant_per_hour", "delivery_tests_per_ip_per_hour")
# What Stalwart is given for its pushes, and how many of them a server may make.
TELEMETRY_RANGES = {
    "server_requests_per_minute": (1, 100000),
    "metrics_push_interval_seconds": (5, 3600),
    "webhook_discard_after_minutes": (1, 10080),
}


class MailroomSettings(Document):
    # begin: auto-generated types
    # This code is auto-generated. Do not modify anything in this block.

    from typing import TYPE_CHECKING

    if TYPE_CHECKING:
        from frappe.types import DF

        acme_contact_email: DF.Data
        acme_directory_url: DF.Data
        default_dns_ttl: DF.Int
        delivery_test_retention_days: DF.Int
        delivery_tests_per_ip_per_hour: DF.Int
        delivery_tests_per_tenant_per_hour: DF.Int
        arf_report_retention_days: DF.Int
        blocklist_check_retention_days: DF.Int
        blocklist_nameservers: DF.SmallText | None
        bounces_before_suppression: DF.Int
        dmarc_report_retention_days: DF.Int
        enable_telemetry: DF.Check
        ip_blocklist_trusted_networks: DF.SmallText | None
        ip_blocklist_url: DF.Data | None
        mail_service_tenant: DF.Link | None
        mail_usage_retention_days: DF.Int
        outbound_scan_mode: DF.Literal["Off", "Observe", "Enforce"]
        outbound_scan_reject_score: DF.Float
        public_url: DF.Data | None
        sending_review_min_sent: DF.Int
        sending_review_window_days: DF.Int
        rspamd_version: DF.Data | None
        server_job_timeout: DF.Int
        sign_with_ed25519: DF.Check
        skip_domain_verification: DF.Check
        spamhaus_dqs_key: DF.Password | None
        spam_filter_rules_version: DF.Data | None
        stalwart_cli_download_url_template: DF.Data | None
        stalwart_cli_version: DF.Data | None
        stalwart_download_url_template: DF.Data | None
        stalwart_version: DF.Data | None
        telemetry_alert_recipients: DF.SmallText | None
        telemetry_errors_per_hour: DF.Int
        telemetry_retention_days: DF.Int
        telemetry_silence_minutes: DF.Int
        tenant_mail_zone: DF.Link | None
        tenant_max_bounce_rate: DF.Percent
        tenant_max_complaint_rate: DF.Percent
        tenant_user: DF.Link
        tls_report_retention_days: DF.Int
        verify_stalwart_tls: DF.Check
    # end: auto-generated types

    def validate(self) -> None:
        if self.public_url:
            self.public_url = self.public_url.strip().rstrip("/")
        self.stalwart_version = validate_version(self.stalwart_version, _("Stalwart Version"))
        self.stalwart_cli_version = validate_version(self.stalwart_cli_version, _("Stalwart CLI Version"))
        self.spam_filter_rules_version = validate_version(
            self.spam_filter_rules_version, _("Spam Filter Rules Version")
        )
        self.validate_report_retention()
        self.validate_outbound_scan()
        self.validate_at_least_one(
            (*DELIVERY_TEST_LIMITS, "bounces_before_suppression", "sending_review_window_days")
        )
        self.validate_blocklist_nameservers()
        self.validate_ip_blocklist()
        self.validate_spamhaus_dqs_key()
        self.validate_telemetry()
        self.validate_tenant_mail_zone()
        if self.tenant_user and self.has_value_changed("tenant_user"):
            assert_can_be_tenant_user(self.tenant_user)  # a missing one is the mandatory check's to report

    def on_update(self) -> None:
        clear_config_cache()
        before = self.get_doc_before_save()
        if before and cint(before.skip_domain_verification) and not cint(self.skip_domain_verification):
            from mailroom.mail_service.doctype.mail_domain.mail_domain import (
                enqueue_recheck_of_vouched_domains,
            )

            enqueue_recheck_of_vouched_domains()
        if before and cint(before.enable_telemetry) != cint(self.enable_telemetry):
            from mailroom.mail_telemetry.install import enqueue_roll_out_telemetry

            enqueue_roll_out_telemetry()
        if before:
            self.apply_outbound_scan_change(before)
        # An unset field reads as None and a saved blank one as an empty string.
        if before and any((before.get(f) or "") != (self.get(f) or "") for f in ip_blocklist.SETTINGS):
            ip_blocklist.enqueue_install_on_every_node()
            if self.ip_blocklist_url and not self.ip_blocklist_trusted_networks:
                frappe.msgprint(
                    _(
                        "No Trusted Networks: if the IP blocklist lists this server or a Suite server,"
                        " the nodes will refuse its connections."
                    ),
                    indicator="orange",
                    alert=True,
                )
        if before and cint(before.bounces_before_suppression) != cint(self.bounces_before_suppression):
            from mailroom.mail_service.cluster import suppression

            suppression.sync_every_cluster_after_commit()

    def validate_outbound_scan(self) -> None:
        if self.outbound_scan_mode != "Off" and flt(self.outbound_scan_reject_score) <= 0:
            frappe.throw(_("The Outbound Spam Scan Reject Score must be above 0."))

    def apply_outbound_scan_change(self, before: Document) -> None:
        """Off is in the cluster plan, so each active cluster is pushed again. Observe, Enforce and
        the reject score are in the nodes' Rspamd files, which only a scanner install writes."""

        from mailroom.mail_service.cluster import push, rspamd

        if (before.outbound_scan_mode == "Off") != (self.outbound_scan_mode == "Off"):
            deployed = {"status": "Active", "cluster_type": ("!=", "External")}  # the others have no scan
            for name in frappe.get_all("Stalwart Cluster", deployed, pluck="name"):
                push.resync_cluster_after_commit(name)
        before_score, score = (
            rspamd.get_reject_score(*(doc.get(field) for field in rspamd.SCAN_FIELDS))
            for doc in (before, self)
        )
        if before_score != score:
            frappe.msgprint(
                _("Run Install Outbound Scanners on each cluster to apply the new outbound scan settings."),
                indicator="orange",
                alert=True,
            )

    def validate_report_retention(self) -> None:
        for field in (
            "dmarc_report_retention_days",
            "tls_report_retention_days",
            "arf_report_retention_days",
            "mail_usage_retention_days",
            "delivery_test_retention_days",
            "blocklist_check_retention_days",
            "telemetry_retention_days",
        ):
            if cint(self.get(field)) < 1:
                frappe.throw(_("{0} must be at least one day.").format(_(self.meta.get_label(field))))

    def validate_at_least_one(self, fields: tuple[str, ...]) -> None:
        for field in fields:
            if cint(self.get(field)) < 1:
                frappe.throw(_("{0} must be at least 1.").format(_(self.meta.get_label(field))))

    def validate_blocklist_nameservers(self) -> None:
        nameservers = (self.blocklist_nameservers or "").split()
        for nameserver in nameservers:
            try:
                ipaddress.ip_address(nameserver)
            except ValueError:
                frappe.throw(_("Blocklist Nameserver {0} is not an IP address.").format(nameserver))
        self.blocklist_nameservers = "\n".join(nameservers)

    def validate_ip_blocklist(self) -> None:
        """A node fetches the URL as root every five minutes, so only over HTTPS."""

        self.ip_blocklist_url = (self.ip_blocklist_url or "").strip()
        if self.ip_blocklist_url and not is_https_url(self.ip_blocklist_url):
            frappe.throw(_("The IP Blocklist URL must be an https:// URL without spaces, {{, {% or {#."))
        try:
            networks = ip_blocklist.parse_networks(self.ip_blocklist_trusted_networks)
        except ValueError as error:
            frappe.throw(_("Trusted Networks: {0}.").format(error))
        self.ip_blocklist_trusted_networks = "\n".join(networks)

    def validate_spamhaus_dqs_key(self) -> None:
        """The key goes into DNS names as one label, so it may hold only letters and digits."""

        key = self.spamhaus_dqs_key
        if key and not self.is_dummy_password(key):
            self.spamhaus_dqs_key = key.strip().lower()
            if not DQS_KEY.match(self.spamhaus_dqs_key):
                frappe.throw(_("The Spamhaus DQS Key may hold only letters and digits."))

    def validate_telemetry(self) -> None:
        self.validate_at_least_one(TELEMETRY_LIMITS)
        for field, (low, high) in TELEMETRY_RANGES.items():
            if not low <= cint(self.get(field)) <= high:
                frappe.throw(
                    _("{0} must be between {1} and {2}.").format(_(self.meta.get_label(field)), low, high)
                )

    def validate_tenant_mail_zone(self) -> None:
        """Mailroom publishes the records of the domains in this zone, so it needs a DNS provider.
        It must not be a cluster's own zone."""

        zone = self.tenant_mail_zone
        if not zone:
            return
        if not frappe.db.get_value("DNS Zone", zone, "dns_provider"):
            frappe.throw(_("DNS Zone {0} needs a DNS provider to publish records.").format(zone))
        if cluster := frappe.db.get_value("Stalwart Cluster", {"dns_zone": zone}, "name"):
            frappe.throw(
                _("DNS Zone {0} is the zone of cluster {1}; tenant mail domains need another zone.").format(
                    zone, cluster
                )
            )


def is_https_url(url: str) -> bool:
    """One a node can fetch as written: its script wants a lowercase https://. Ansible would
    read {{, {% or {# as a template."""

    try:
        hostname = urlsplit(url).hostname
    except ValueError:  # such as an unclosed bracket
        return False
    is_plain = not re.search(r"\s", url) and not ip_blocklist.JINJA.search(url)
    return url.startswith("https://") and bool(hostname) and is_plain
