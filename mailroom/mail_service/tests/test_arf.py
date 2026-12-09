from datetime import datetime
from unittest.mock import patch

import frappe
from frappe.utils import add_days

from mailroom.api.mail import accounts, domains, groups
from mailroom.mail_service.cluster import plan
from mailroom.mail_service.doctype.arf_report import arf_report
from mailroom.mail_service.doctype.arf_report.arf_report import ARF_REPORTS
from mailroom.mail_service.tests.fixtures import error_log_count, latest_error_log_method
from mailroom.mail_service.tests.test_tenant_api import TenantApiTestCase

RECIPIENT = "user@reporter.example"


def stalwart_report(
    sender: str | None = "<alice@acme.com>", to: str = "abuse@zone.example", **fields
) -> dict:
    """An ``ArfExternalReport`` as Stalwart 0.16.27 answered one for a report sent to it: sets as
    ``{item: true}``, addresses as the reporter wrote them, ``unspecified`` for a field the report
    left out, and the reported message never there. By default a recipient's spam complaint."""

    return {
        "report": {
            "feedbackType": "abuse",
            "version": 1,
            "userAgent": "SomeGenerator/1.0",
            "reportingMta": "mx.reporter.example",
            "originalMailFrom": sender,
            "originalRcptTo": f"<{RECIPIENT}>",
            "originalEnvelopeId": None,
            "arrivalDate": "2026-09-16T14:00:00Z",
            "incidents": 1,
            "sourceIp": "203.0.113.10",
            "sourcePort": 4242,
            "reportedDomains": {},
            "reportedUris": {"http://acme.com/earn_money.html": True, "mailto:user@acme.com": True},
            "authenticationResults": {"mx.reporter.example; spf=pass smtp.mailfrom=acme.com": True},
            "authFailure": "unspecified",
            "deliveryResult": "unspecified",
            "identityAlignment": "unspecified",
            "dkimDomain": None,
            "dkimSelector": None,
            "dkimIdentity": None,
            "dkimAdspDns": None,
            "dkimSelectorDns": None,
            "dkimCanonicalizedHeader": None,
            "dkimCanonicalizedBody": None,
            "spfDns": None,
            "message": None,
            "headers": None,
            **fields,
        },
        "from": "feedback@reporter.example",
        "subject": "FW: Earn money",
        "to": {to: True},
        "receivedAt": "2026-09-17T06:00:00Z",
        "expiresAt": "2026-10-17T06:00:00Z",
        "memberTenantId": None,
    }


def auth_failure_report(sender: str | None, **fields) -> dict:
    """A message that claimed acme.com and failed DKIM, as a receiver reports it to the domain."""

    fields = {
        "feedbackType": "authFailure",
        "authFailure": "bodyHash",
        "deliveryResult": "policy",
        "identityAlignment": "dkimSpf",
        "dkimDomain": "Acme.com",
        "dkimSelector": "frappemail-rsa",
        "dkimIdentity": "@acme.com",
        "dkimCanonicalizedHeader": "RnJvbTogYWxpY2VAYWNtZS5jb20NCg==",
        "dkimCanonicalizedBody": "VGhlIGJvZHkgb2Ygc29tZWJvZHkgZWxzZSdzIG1haWwuDQo=",
        "originalRcptTo": None,
        **fields,
    }
    return stalwart_report(sender, to="postmaster@acme.com", **fields)


# The fixtures were received on 17 September 2026; the clock is frozen the day after, so the
# retention cutoffs mean the same thing whenever the tests run.
NOW = datetime(2026, 9, 18, 12, 0, 0)


class TestArfReports(TenantApiTestCase):
    def setUp(self) -> None:
        super().setUp()
        frozen = patch("mailroom.mail_service.reports.now_datetime", return_value=NOW)
        frozen.start()
        self.addCleanup(frozen.stop)
        domains.create_domain("acme.com")
        self.verify("acme.com")
        accounts.create_account("alice@acme.com", "secret-pw", aliases=["sales@acme.com"])
        groups.create_group("team@acme.com")
        self.act_as(self.other)
        domains.create_domain("other.com")
        self.act_as(self.tenant)

    def tearDown(self) -> None:
        ARF_REPORTS.delete(self.report_names())
        super().tearDown()

    def add(self, report: dict) -> str:
        return self.fake._add("ArfExternalReport", report)

    def fetch(self) -> int:
        return ARF_REPORTS.fetch(self.cluster)

    def report_names(self) -> list[str]:
        return frappe.get_all("ARF Report", {"cluster": self.cluster.name}, pluck="name")

    def stored(self, stalwart_id: str):
        name = frappe.db.get_value("ARF Report", {"cluster": self.cluster.name, "stalwart_id": stalwart_id})
        return frappe.get_doc("ARF Report", name)

    def about(self, report: dict) -> tuple:
        """Whom a report is attributed to once fetched: its tenant, account and domain."""

        stalwart_id = self.add(report)
        self.fetch()
        doc = self.stored(stalwart_id)
        return doc.tenant, doc.account, doc.sender_domain

    def test_fetch_stores_a_complaint_once_under_the_account_that_sent_the_message(self) -> None:
        complaint = self.add(
            stalwart_report(incidents=3, reportedDomains={"acme.com": True, "cdn.example": True})
        )
        self.add(stalwart_report("<nobody@elsewhere.example>"))
        fraud = self.add(stalwart_report(None, feedbackType="fraud", userAgent="x" * 300))
        # The hourly job, kept to this test's cluster: the site may hold others.
        own = patch(
            "mailroom.mail_service.reports.has_credentials", side_effect=lambda c: c.name == self.cluster.name
        )
        with own:
            arf_report.fetch_all_clusters()
        self.assertEqual(len(self.report_names()), 3)
        self.assertEqual(self.fetch(), 0)  # already stored: nothing is asked for again

        doc = self.stored(complaint)
        self.assertEqual(
            (doc.feedback_type, doc.sender, doc.sender_domain), ("abuse", "alice@acme.com", "acme.com")
        )
        self.assertEqual(
            (doc.tenant, doc.account_type, doc.account), (self.tenant.name, "Mail Account", "alice@acme.com")
        )
        self.assertEqual(
            (doc.original_recipient, doc.incidents, doc.source_ip), (RECIPIENT, 3, "203.0.113.10")
        )
        self.assertEqual(
            (doc.reporter, doc.reporting_mta, doc.user_agent, doc.sent_to, doc.subject),
            (
                "feedback@reporter.example",
                "mx.reporter.example",
                "SomeGenerator/1.0",
                "abuse@zone.example",
                "FW: Earn money",
            ),
        )
        self.assertEqual(doc.reported_domains.split("\n"), ["acme.com", "cdn.example"])
        self.assertEqual(
            doc.reported_uris.split("\n"), ["http://acme.com/earn_money.html", "mailto:user@acme.com"]
        )
        self.assertIn("spf=pass", doc.authentication_results)
        # What the report left out is empty, not Stalwart's word for it.
        self.assertEqual((doc.auth_failure, doc.delivery_result, doc.identity_alignment), (None, None, None))
        self.assertEqual(frappe.parse_json(doc.report)["id"], complaint)  # the object, envelope included

        # A report that names no mailbox or domain of the cluster is kept for operators, about nobody.
        stranger = frappe.get_doc("ARF Report", {"sender": "nobody@elsewhere.example"})
        self.assertEqual(
            (stranger.tenant, stranger.account, stranger.sender_domain), (None, None, "elsewhere.example")
        )
        # A value longer than its column is cut, so the report is stored all the same.
        doc = self.stored(fraud)
        self.assertEqual((doc.feedback_type, doc.sender, doc.sender_domain), ("fraud", None, None))
        self.assertEqual(doc.user_agent, "x" * 140)

    def test_an_alias_and_a_group_address_name_their_mailbox(self) -> None:
        alias = self.add(stalwart_report("Sales@Acme.com"))  # as this reporter spelled it
        group = self.add(stalwart_report("<team@acme.com>"))
        self.assertEqual(self.fetch(), 2)

        doc = self.stored(alias)
        self.assertEqual(
            (doc.tenant, doc.account_type, doc.account), (self.tenant.name, "Mail Account", "alice@acme.com")
        )
        self.assertEqual((doc.sender, doc.sender_domain), ("sales@acme.com", "acme.com"))
        # What a member sends from the group's address is the group's, as it is in Mail Usage.
        doc = self.stored(group)
        self.assertEqual(
            (doc.tenant, doc.account_type, doc.account), (self.tenant.name, "Mail Group", "team@acme.com")
        )

    def test_a_report_that_names_no_mailbox_goes_to_the_tenant_of_its_domain(self) -> None:
        # An address of the domain that no account or group answers to.
        self.assertEqual(self.about(stalwart_report("<list@acme.com>")), (self.tenant.name, None, "acme.com"))
        # A forwarder made the envelope sender its own; the signature still names the domain.
        forwarded = stalwart_report("<srs0=ab=cd=acme.com=alice@forwarder.example>", dkimDomain="acme.com")
        self.assertEqual(self.about(forwarded), (self.tenant.name, None, "acme.com"))
        # No sender at all, as some feedback loops send: the reported domain is all there is.
        named = stalwart_report(None, reportedDomains={"cdn.example": True, "Other.com.": True})
        self.assertEqual(self.about(named), (self.other.name, None, "other.com"))
        # Reported domains of two tenants say nothing about which one sent it.
        both = stalwart_report(None, reportedDomains={"acme.com": True, "other.com": True})
        self.assertEqual(self.about(both), (None, None, "acme.com"))
        # A bounce's empty sender is nobody, and the domain of another cluster's tenant is not held here.
        frappe.db.set_value("Mail Domain", "other.com", "cluster", None)
        self.assertEqual(self.about(stalwart_report("<>", dkimDomain="other.com")), (None, None, "other.com"))

    def test_an_auth_failure_report_is_about_the_domain_and_never_an_account(self) -> None:
        # Somebody's message claimed alice's address and failed DKIM: that is not alice's sending.
        failure = self.add(auth_failure_report("<alice@acme.com>"))
        forged = self.add(auth_failure_report("<bounce@spammer.example>", reportedDomains={"acme.com": True}))
        self.assertEqual(self.fetch(), 2)

        doc = self.stored(failure)
        self.assertEqual((doc.tenant, doc.account), (self.tenant.name, None))
        self.assertEqual(
            (doc.feedback_type, doc.sender, doc.sender_domain), ("auth-failure", "alice@acme.com", "acme.com")
        )
        # Stored the way RFC 6591 spells them.
        self.assertEqual(
            (doc.auth_failure, doc.delivery_result, doc.identity_alignment),
            ("bodyhash", "policy", "dkim, spf"),
        )
        self.assertEqual(
            (doc.dkim_domain, doc.dkim_selector, doc.dkim_identity),
            ("acme.com", "frappemail-rsa", "@acme.com"),
        )
        doc = self.stored(forged)
        self.assertEqual((doc.tenant, doc.account, doc.sender_domain), (self.tenant.name, None, "acme.com"))

    def test_the_reported_message_is_never_stored(self) -> None:
        # Stalwart 0.16.27 answers null for the first two; a release that fills them changes nothing here.
        whole = auth_failure_report(
            "<alice@acme.com>", message="From: alice@acme.com\r\n\r\nBuy now.", headers="From: alice@acme.com"
        )
        stalwart_id = self.add(whole)
        self.fetch()

        doc = self.stored(stalwart_id)
        kept = frappe.parse_json(doc.report)["report"]
        for field in arf_report.MESSAGE_FIELDS:
            self.assertNotIn(field, kept)
        self.assertEqual(kept["dkimSelector"], "frappemail-rsa")  # the rest is as the cluster answered it
        self.assertNotIn("Buy now", frappe.as_json(doc.as_dict()))

    def test_a_malformed_report_is_skipped_without_losing_the_rest(self) -> None:
        self.add(stalwart_report())
        broken = self.add({"report": {"reportedDomains": 1}})
        untyped = self.add({"report": {}})  # no feedback type: not a report Stalwart would keep
        self.add(stalwart_report("<team@acme.com>"))
        errors_before = error_log_count()
        self.assertEqual(self.fetch(), 2)
        self.assertEqual(len(self.report_names()), 2)
        self.assertEqual(error_log_count(), errors_before + 2)
        self.assertIn(untyped, latest_error_log_method())
        self.assertNotEqual(broken, untyped)

    def test_a_complaint_outlives_the_account_and_the_domain_it_is_about(self) -> None:
        complaint = self.add(stalwart_report())
        self.fetch()
        accounts.delete_account("alice@acme.com")  # the complaint does not hold the account back
        groups.delete_group("team@acme.com")
        domains.delete_domain("acme.com")
        doc = self.stored(complaint)
        self.assertEqual(
            (doc.tenant, doc.account, doc.sender_domain), (self.tenant.name, "alice@acme.com", "acme.com")
        )
        # Whoever registers the address next did not send that message: the stored report stays as
        # it was, and only a new report is theirs.
        self.act_as(self.other)
        domains.create_domain("acme.com")
        self.verify("acme.com")
        accounts.create_account("alice@acme.com", "secret-pw")
        self.assertEqual(self.fetch(), 0)
        self.assertEqual(self.stored(complaint).tenant, self.tenant.name)
        self.assertEqual(self.about(stalwart_report())[0], self.other.name)

    def test_only_operators_read_a_report(self) -> None:
        complaint = self.add(stalwart_report())
        self.fetch()
        name = self.stored(complaint).name
        # The tenant the complaint is about signs in as the tenant user, which the DocType gives nothing.
        self.assertFalse(frappe.has_permission("ARF Report", "read"))
        self.assertFalse(frappe.has_permission("ARF Report", "read", doc=name))
        self.assertRaises(frappe.PermissionError, frappe.get_list, "ARF Report")
        frappe.set_user("Administrator")
        self.assertEqual(frappe.get_list("ARF Report", {"tenant": self.tenant.name}, pluck="name"), [name])

    def test_prune_follows_its_own_retention_and_waits_for_the_cluster(self) -> None:
        kept = self.add(stalwart_report())
        gone = self.add(stalwart_report("<team@acme.com>"))
        self.fetch()
        for stalwart_id in (kept, gone):
            frappe.db.set_value(
                "ARF Report", self.stored(stalwart_id).name, "received_at", add_days(NOW, -100)
            )
        frappe.db.set_value("ARF Report", self.stored(gone).name, "expires_at", add_days(NOW, -1))

        def retention(days: int):
            config = {"arf_report_retention_days": days}
            return patch("mailroom.mail_service.reports.get_config", side_effect=config.get)

        with retention(365):
            arf_report.prune_expired_reports()  # the daily job
        self.assertEqual(len(self.report_names()), 2)
        with retention(90):
            arf_report.prune_expired_reports()
        self.assertEqual(
            frappe.get_all("ARF Report", {"cluster": self.cluster.name}, pluck="stalwart_id"), [kept]
        )
        del self.fake.objects["ArfExternalReport"][gone]  # as Stalwart did on expiry
        self.assertEqual(self.fetch(), 0)

    def test_the_retention_setting_refuses_less_than_a_day(self) -> None:
        settings = frappe.get_doc("Mailroom Settings")
        settings.arf_report_retention_days = 0
        self.assertRaises(frappe.ValidationError, settings.save, ignore_permissions=True)

    def test_the_cluster_is_told_to_read_reports_mailed_to_abuse_as_well(self) -> None:
        frappe.set_user("Administrator")
        operation = plan.report_settings_operation()
        self.assertIn(operation, plan.cluster_plan(self.cluster))
        self.assertEqual(
            operation["value"], {"inboundReportAddresses": {"postmaster@*": True, "abuse@*": True}}
        )
        # Stalwart's own default is postmaster@ alone, so a cluster set up before shows as drifted
        # until the next push writes the setting.
        self.fake.singletons["ReportSettings"] = {"inboundReportAddresses": {"postmaster@*": True}}
        drifted = [d for d in self.cluster.check_drift()["differences"] if d["object"] == "ReportSettings"]
        self.assertEqual(drifted, [{"object": "ReportSettings", "property": "inboundReportAddresses"}])
        self.fake.singletons["ReportSettings"] = operation["value"]
        self.assertNotIn("ReportSettings", [d["object"] for d in self.cluster.check_drift()["differences"]])
