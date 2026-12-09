"""Mails an ARF report to a real Stalwart, to see what it keeps of one.

The fake hands back whatever a test stored, so the other tests pin what Mailroom does with a
report and these what a report is: where the pinned release looks for one, and the object it makes.
"""

import os
import unittest

from frappe.tests import IntegrationTestCase

from mailroom.mail_service.cluster import plan
from mailroom.mail_service.doctype.arf_report.arf_report import ARFReport
from mailroom.mail_service.stalwart.directory import Account, Domain, EmailAlias
from mailroom.mail_service.tests.fixtures import configure_settings
from mailroom.mail_service.tests.real_stalwart import SETTLE_TIMEOUT, RealStalwart, pinned_stalwart, wait_for
from mailroom.mail_service.tests.test_arf import stalwart_report

ZONE = "zone.example.org"
REPORTER = "feedback@reporter.example.net"
BOUNDARY = "report_boundary"
# RFC 5965's own example, with the fields a feedback loop adds. The third part is the message
# that was complained about.
COMPLAINT = "\r\n".join(
    [
        f"From: <{REPORTER}>",
        "Date: Thu, 8 Mar 2026 17:40:36 +0000",
        "Subject: FW: Earn money",
        "To: <{to}>",
        "Message-ID: <{id}@reporter.example.net>",
        "MIME-Version: 1.0",
        f'Content-Type: multipart/report; report-type=feedback-report; boundary="{BOUNDARY}"',
        "",
        f"--{BOUNDARY}",
        'Content-Type: text/plain; charset="US-ASCII"',
        "",
        "This is an email abuse report for a message received on Thu, 8 Mar 2026.",
        "",
        f"--{BOUNDARY}",
        "Content-Type: message/feedback-report",
        "",
        "Feedback-Type: abuse",
        "User-Agent: SomeGenerator/1.0",
        "Version: 1",
        "Original-Mail-From: <Alice@Tenant.Example.Org>",
        "Original-Rcpt-To: <user@reporter.example.net>",
        "Arrival-Date: Thu, 8 Mar 2026 14:00:00 +0000",
        "Reporting-MTA: dns; mx.reporter.example.net",
        "Source-IP: 203.0.113.10",
        "Reported-Domain: tenant.example.org",
        "Reported-URI: http://tenant.example.org/earn_money.html",
        "",
        f"--{BOUNDARY}",
        "Content-Type: message/rfc822",
        "Content-Disposition: inline",
        "",
        "From: <alice@tenant.example.org>",
        "To: <user@reporter.example.net>",
        "Subject: Earn money",
        "Message-ID: <8787KJKJ3K4J3K4J3K4J3.mail@tenant.example.org>",
        "Date: Thu, 08 Mar 2026 14:00:00 +0000",
        "",
        "Spam Spam Spam",
        f"--{BOUNDARY}--",
        "",
    ]
)


class TestArfIntake(IntegrationTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        binary, missing = pinned_stalwart()
        if not binary:
            if os.environ.get("CI"):
                raise AssertionError(f"CI must provide the pinned Stalwart for this check: {missing}")
            raise unittest.SkipTest(missing)

        configure_settings()
        cls.server = RealStalwart(binary)
        cls.addClassCleanup(cls.server.stop)
        cls.server.start()
        management = cls.server.management
        zone = management.domains.create_id(Domain(name=ZONE, dkim_algorithms=()))
        # A report address must take mail: the operator's mailbox answers to both.
        aliases = [EmailAlias(name, zone) for name in ("abuse", "postmaster")]
        management.accounts.create_id(Account(name="ops", domain_id=zone, aliases=aliases))
        management.apply([plan.report_settings_operation()])
        management.reload_settings()
        cls.reports = management.arf_reports

    def complain(self, to: str) -> None:
        self.server.send_data(REPORTER, to, COMPLAINT.format(to=to, id=to.partition("@")[0]))
        self.server.settle()

    def test_a_complaint_mailed_to_abuse_is_kept_without_the_message_it_is_about(self) -> None:
        # The mailbox's own address is in no entry of the setting, so Stalwart looks for no report
        # in its mail; a sub-address is not the address either.
        for address in (f"ops@{ZONE}", f"abuse+yahoo@{ZONE}", f"ABUSE@{ZONE}"):
            self.complain(address)
        wait_for(lambda: self.reports.query_ids(), "the report to be analysed", SETTLE_TIMEOUT)

        [report] = self.reports.get_many(list(self.reports.iter_ids()))
        self.assertEqual(report["to"], {f"ABUSE@{ZONE}": True})
        # What the tests' fixture stands on: the same fields, spelled the same way.
        fixture = stalwart_report()
        self.assertEqual(set(report) - {"id"}, set(fixture))
        self.assertEqual(set(report["report"]), set(fixture["report"]))
        self.assertEqual(report["from"], REPORTER)
        self.assertEqual(report["report"]["originalMailFrom"], "<Alice@Tenant.Example.Org>")
        self.assertEqual(
            (report["report"]["feedbackType"], report["report"]["authFailure"]), ("abuse", "unspecified")
        )
        # Stalwart reads the report's second part alone: the message in the third is not kept.
        self.assertEqual((report["report"]["message"], report["report"]["headers"]), (None, None))

        doc = ARFReport.from_stalwart("mail.example.test", report)
        self.assertEqual(
            (doc.feedback_type, doc.sender, doc.sender_domain),
            ("abuse", "alice@tenant.example.org", "tenant.example.org"),
        )
        self.assertEqual((doc.original_recipient, doc.reporter), ("user@reporter.example.net", REPORTER))
        self.assertEqual(
            (doc.reporting_mta, doc.source_ip, doc.incidents), ("mx.reporter.example.net", "203.0.113.10", 1)
        )
        self.assertEqual(doc.reported_domains, "tenant.example.org")
        self.assertEqual((doc.tenant, doc.account), (None, None))  # no mailbox of Mailroom's sent it
        self.assertEqual(doc.arrival_date.year, 2026)
        self.assertTrue(doc.received_at and doc.expires_at > doc.received_at)
