from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import dns.exception
import dns.resolver
import frappe
from frappe.tests import IntegrationTestCase, UnitTestCase
from frappe.utils import add_days, now_datetime

from mailroom.dns import blocklist
from mailroom.mail_service.doctype.blocklist.blocklist import DEFAULT_BLOCKLISTS, add_default_blocklists
from mailroom.mail_service.doctype.blocklist_check.blocklist_check import (
    check_dns_zones,
    check_sending_addresses,
    prune_expired_checks,
)
from mailroom.mail_service.tests.fixtures import ROOT_DOMAIN, configure_settings, make_cluster, make_node
from mailroom.mail_telemetry.alerts import BLOCKLISTED, Alerts

IP = "203.0.113.7"
IPV6 = "2001:db8::7"
IP_LIST, IPV6_LIST, DOMAIN_LIST = "ip.blocklist.test", "ipv6.blocklist.test", "dbl.blocklist.test"
IPV6_ZONE = "v6.ipv6.blocklist.test"  # where the IPv6 list takes IPv6 addresses
LISTED = {f"7.113.0.203.{IP_LIST}": "127.0.0.2|Listed, see https://blocklist.test/7"}


@contextmanager
def fake_blocklists(answers: dict):
    """Each queried name answers from ``answers`` (addresses, TXT text after ``|``, or an exception);
    any other name does not exist. Yields the nameservers each query went to."""

    asked: list[list[str]] = []

    def resolve(self, name, rdtype):
        asked.append(list(self.nameservers))
        answer = answers.get(str(name), dns.resolver.NXDOMAIN())
        if isinstance(answer, Exception):
            raise answer
        addresses, _, text = answer.partition("|")
        if rdtype == "TXT":
            return [SimpleNamespace(strings=[text.encode()])]
        return [SimpleNamespace(to_text=lambda a=a: a) for a in addresses.split(",")]

    with patch.object(dns.resolver.Resolver, "resolve", resolve):
        yield asked


class TestBlocklistLookup(UnitTestCase):
    def test_a_target_is_asked_under_its_reversed_name(self) -> None:
        self.assertEqual(blocklist.get_query_label("192.0.2.1"), "1.2.0.192")
        self.assertEqual(blocklist.get_query_label("2001:db8::1"), "1." + "0." * 23 + "8.b.d.0.1.0.0.2")
        self.assertEqual(blocklist.get_query_label("example.test"), "example.test")

    def test_each_answer_reads_as_listed_not_listed_or_error(self) -> None:
        name = f"7.113.0.203.{IP_LIST}"
        cases = {
            "127.0.0.2,127.0.0.4|Listed, see https://blocklist.test/7": (
                blocklist.LISTED,
                ["127.0.0.2", "127.0.0.4"],
                "Listed, see https://blocklist.test/7",
            ),
            dns.resolver.NXDOMAIN(): (blocklist.NOT_LISTED, [], ""),
            "127.255.255.254": (blocklist.ERROR, ["127.255.255.254"], blocklist.REFUSALS["127.255.255.254"]),
            "127.0.0.1": (blocklist.ERROR, ["127.0.0.1"], blocklist.REFUSALS["127.0.0.1"]),
            "127.255.255.250": (
                blocklist.ERROR,
                ["127.255.255.250"],
                "The blocklist refused the query with 127.255.255.250. Check its key or terms of use.",
            ),
        }
        resolver = blocklist.get_resolver(["192.0.2.53"])
        for answer, expected in cases.items():
            with self.subTest(answer), fake_blocklists({name: answer}):
                result = blocklist.lookup(IP, IP_LIST, resolver)
                self.assertEqual((result.status, result.codes, result.reason), expected)

    def test_an_answer_outside_loopback_or_no_answer_is_an_error(self) -> None:
        name = f"7.113.0.203.{IP_LIST}"
        resolver = blocklist.get_resolver(["192.0.2.53"])
        with fake_blocklists({name: "198.51.100.1"}):
            self.assertIn("outside 127.0.0.0/8", blocklist.lookup(IP, IP_LIST, resolver).reason)
        with fake_blocklists({name: dns.exception.Timeout()}):
            self.assertEqual(blocklist.lookup(IP, IP_LIST, resolver).status, blocklist.ERROR)

    def test_the_host_resolver_is_used_without_nameservers(self) -> None:
        self.assertEqual(blocklist.get_resolver(["192.0.2.53"]).nameservers, ["192.0.2.53"])
        self.assertNotEqual(blocklist.get_resolver([]).nameservers, [])


def add_test_blocklists() -> None:
    """Replaces the site's blocklists with an IPv4 list, a list with an IPv6 zone of its own and a
    domain list."""

    frappe.db.delete("Blocklist")
    for title, zone, target_type, ipv6_zone in (
        ("IP List", IP_LIST, "IP Address", None),
        ("IPv6 List", IPV6_LIST, "IP Address", IPV6_ZONE),
        ("Domain List", DOMAIN_LIST, "Domain", None),
    ):
        blocklist = {"title": title, "zone": zone, "target_type": target_type, "ipv6_zone": ipv6_zone}
        frappe.get_doc({"doctype": "Blocklist", **blocklist}).insert()


class TestBlocklistCheck(IntegrationTestCase):
    def setUp(self) -> None:
        configure_settings(blocklist_nameservers="", spamhaus_dqs_key="")
        add_test_blocklists()

    def check(self, target: str, **fields):
        return frappe.get_doc({"doctype": "Blocklist Check", "target": target, **fields}).insert()

    def test_a_check_asks_each_blocklist_of_its_type(self) -> None:
        answers = {f"7.113.0.203.{IPV6_LIST}": "127.0.0.2|Spam source", f"7.113.0.203.{IP_LIST}": "127.0.0.1"}
        with fake_blocklists(answers):
            check = self.check(f" {IP} ")

        self.assertEqual((check.target, check.target_type), (IP, "IP Address"))
        results = {row.blocklist: (row.status, row.codes, row.reason) for row in check.results}
        self.assertEqual(
            results,
            {
                IP_LIST: ("Error", "127.0.0.1", blocklist.REFUSALS["127.0.0.1"]),
                IPV6_LIST: ("Listed", "127.0.0.2", "Spam source"),
            },
        )
        self.assertEqual((check.is_listed, check.listed_on, check.has_errors), (1, "IPv6 List", 1))

    def test_an_ipv6_address_is_asked_only_of_lists_that_take_ipv6_under_their_ipv6_zone(self) -> None:
        label = blocklist.get_query_label(IPV6)
        answers = {f"{label}.{IPV6_ZONE}": "127.0.0.2", f"{label}.{IPV6_LIST}": "127.0.0.3"}
        with fake_blocklists(answers):
            check = self.check(IPV6.upper().replace("::", ":0:0::"))
        self.assertEqual(check.target, IPV6)
        self.assertEqual([(row.blocklist, row.codes) for row in check.results], [(IPV6_LIST, "127.0.0.2")])

    def test_a_domain_is_asked_of_domain_lists(self) -> None:
        with fake_blocklists({f"acme.test.{DOMAIN_LIST}": "127.0.1.2"}):
            check = self.check("ACME.test.")
        self.assertEqual(
            (check.target, check.target_type, check.listed_on), ("acme.test", "Domain", "Domain List")
        )

    def test_an_operator_can_fill_in_the_target_of_a_new_check(self) -> None:
        # The desk shows every field read-only, and hides the empty ones, without write permission.
        self.assertTrue(frappe.has_permission("Blocklist Check", "create", user="Administrator"))
        self.assertTrue(frappe.has_permission("Blocklist Check", "write", user="Administrator"))
        meta = frappe.get_meta("Blocklist Check")
        self.assertFalse(meta.get_field("target").read_only)
        self.assertTrue(meta.get_field("target").set_only_once)

    def test_a_new_check_shows_only_its_target_and_leaves_the_type_to_the_save(self) -> None:
        self.assertFalse(frappe.new_doc("Blocklist Check").target_type)
        meta = frappe.get_meta("Blocklist Check")
        for fieldname in ("target_type", "is_listed", "has_errors", "results_section"):
            self.assertEqual(meta.get_field(fieldname).depends_on, "eval:!doc.__islocal", fieldname)
        with fake_blocklists({}):
            self.assertEqual(self.check("acme.test").target_type, "Domain")

    def test_a_target_nothing_lists_is_refused(self) -> None:
        with self.assertRaises(frappe.ValidationError):
            self.check("not a domain")
        frappe.db.set_value("Blocklist", DOMAIN_LIST, "enabled", 0)
        with self.assertRaises(frappe.ValidationError):
            self.check("acme.test")

    def test_the_configured_nameservers_are_asked(self) -> None:
        configure_settings(blocklist_nameservers="192.0.2.53\n 198.51.100.53 ")
        with fake_blocklists({}) as asked:
            self.check("acme.test")
        self.assertEqual(asked, [["192.0.2.53", "198.51.100.53"]])
        with self.assertRaises(frappe.ValidationError):
            configure_settings(blocklist_nameservers="resolver.example.test")

    def test_the_hourly_check_covers_the_sending_addresses_and_the_daily_one_the_zones(self) -> None:
        node = make_node(make_cluster(), IP, ipv6_address=IPV6)
        with fake_blocklists({f"7.113.0.203.{IP_LIST}": "127.0.0.2"}):
            check_sending_addresses()
        self.assertEqual(
            self.scheduled_checks(),
            {IP: ("Stalwart Node", node.name, 1), IPV6: ("Stalwart Node", node.name, 0)},
        )

        with fake_blocklists({}):
            check_dns_zones()
        self.assertEqual(self.scheduled_checks()[ROOT_DOMAIN], ("DNS Zone", ROOT_DOMAIN, 0))

    def scheduled_checks(self) -> dict[str, tuple]:
        checks = frappe.get_all(
            "Blocklist Check",
            {"target": ["in", [IP, IPV6, ROOT_DOMAIN]], "reference_doctype": ["is", "set"]},
            ["target", "reference_doctype", "reference_name", "is_listed"],
        )
        return {c.target: (c.reference_doctype, c.reference_name, c.is_listed) for c in checks}

    def test_with_a_dqs_key_a_list_with_a_dqs_zone_is_asked_under_it(self) -> None:
        frappe.db.set_value("Blocklist", IP_LIST, "dqs_zone", "ip.dq.blocklist.test")
        public, dqs = f"7.113.0.203.{IP_LIST}", "7.113.0.203.abc123.ip.dq.blocklist.test"
        answers = {public: "127.0.0.2|Public zone", dqs: "127.0.0.3|DQS zone"}

        with fake_blocklists(answers):
            self.assertEqual(self.check(IP).results[0].reason, "Public zone")
        configure_settings(spamhaus_dqs_key=" ABC123 ")
        with fake_blocklists(answers):
            check = self.check(IP)
        self.assertEqual((check.results[0].codes, check.results[0].reason), ("127.0.0.3", "DQS zone"))
        self.assertEqual([row.blocklist for row in check.results], [IP_LIST, IPV6_LIST])  # by its own name

    def test_the_dqs_key_never_reaches_a_stored_result(self) -> None:
        frappe.db.set_value("Blocklist", IP_LIST, "dqs_zone", "ip.dq.blocklist.test")
        configure_settings(spamhaus_dqs_key="abc123")
        name = "7.113.0.203.abc123.ip.dq.blocklist.test"
        with fake_blocklists({name: dns.exception.DNSException(f"All nameservers failed to answer {name}")}):
            check = self.check(IP)
        reason = check.results[0].reason
        self.assertNotIn("abc123", reason)
        self.assertIn("7.113.0.203.***.ip.dq.blocklist.test", reason)

    def test_a_dqs_key_is_one_dns_label(self) -> None:
        for key in ("not a key", "abc.123", "x" * 64):
            with self.subTest(key), self.assertRaises(frappe.ValidationError):
                configure_settings(spamhaus_dqs_key=key)
        configure_settings(spamhaus_dqs_key="abc123")
        configure_settings(blocklist_nameservers="")  # saving again keeps the stored key
        settings = frappe.get_doc("Mailroom Settings")
        self.assertEqual(settings.get_password("spamhaus_dqs_key"), "abc123")

    def test_checks_older_than_the_retention_are_dropped(self) -> None:
        configure_settings(blocklist_check_retention_days=30)
        with fake_blocklists({}):
            old, new = self.check("old.test"), self.check("new.test")
        frappe.db.set_value("Blocklist Check", old.name, "creation", add_days(now_datetime(), -31))
        prune_expired_checks()
        self.assertFalse(frappe.db.exists("Blocklist Check", old.name))
        self.assertFalse(frappe.db.exists("Blocklist Check Result", {"parent": old.name}))
        self.assertTrue(frappe.db.exists("Blocklist Check", new.name))

    def test_the_default_blocklists_are_added_once(self) -> None:
        frappe.db.delete("Blocklist")
        add_default_blocklists()
        add_default_blocklists()
        self.assertEqual(frappe.db.count("Blocklist"), len(DEFAULT_BLOCKLISTS))
        frappe.db.set_value("Blocklist", "bl.spamcop.net", "title", "SpamCop, renamed")
        frappe.delete_doc("Blocklist", "bl.blocklist.de")
        add_default_blocklists()  # adds what is missing, changes nothing else
        self.assertEqual(frappe.db.count("Blocklist"), len(DEFAULT_BLOCKLISTS))
        self.assertEqual(frappe.db.get_value("Blocklist", "bl.spamcop.net", "title"), "SpamCop, renamed")
        ipv6_zones = dict(
            frappe.get_all("Blocklist", {"ipv6_zone": ["is", "set"]}, ["name", "ipv6_zone"], as_list=True)
        )
        self.assertEqual(
            ipv6_zones,
            {
                "zen.spamhaus.org": "zen.spamhaus.org",
                "bl.spameatingmonkey.net": "bl.ipv6.spameatingmonkey.net",
            },
        )
        dqs_zones = dict(
            frappe.get_all("Blocklist", {"dqs_zone": ["is", "set"]}, ["name", "dqs_zone"], as_list=True)
        )
        self.assertEqual(
            dqs_zones, {"zen.spamhaus.org": "zen.dq.spamhaus.net", "dbl.spamhaus.org": "dbl.dq.spamhaus.net"}
        )


class TestBlocklistAlerts(IntegrationTestCase):
    def setUp(self) -> None:
        configure_settings(
            blocklist_nameservers="", spamhaus_dqs_key="", telemetry_alert_recipients="ops@example.test"
        )
        add_test_blocklists()
        frappe.db.delete("Server Alert")
        self.node = make_node(make_cluster(), IP)
        self.mails = self.enterContext(patch("mailroom.mail_telemetry.alerts.frappe.sendmail"))

    def run_hourly_check(self, answers: dict) -> None:
        with fake_blocklists(answers):
            check_sending_addresses()

    def alerts(self) -> list:
        return frappe.get_all(
            "Server Alert",
            {"alert_type": BLOCKLISTED},
            ["status", "host_ip", "hostname", "details", "dismissed"],
            order_by="creation asc",
        )

    def test_a_listed_address_opens_an_alert_and_mails_the_listings(self) -> None:
        self.run_hourly_check(LISTED)

        [alert] = self.alerts()
        self.assertEqual(
            (alert.status, alert.host_ip, alert.hostname, alert.details),
            ("Open", IP, self.node.name, "Listed on IP List."),
        )
        mail = self.mails.call_args.kwargs
        self.assertEqual(mail["recipients"], ["ops@example.test"])
        self.assertEqual(mail["subject"], f"[Mailroom] Blocklisted: {self.node.name} opened")
        for text in (f"{IP} is on a blocklist", "IP List", "127.0.0.2", "https://blocklist.test/7"):
            self.assertIn(text, mail["message"])

    def test_an_alert_stays_open_while_listed_and_resolves_once_clear(self) -> None:
        self.run_hourly_check(LISTED)
        self.run_hourly_check(LISTED)
        self.assertEqual([a.status for a in self.alerts()], ["Open"])
        self.assertEqual(self.mails.call_count, 1)

        self.run_hourly_check({})
        [alert] = self.alerts()
        self.assertEqual((alert.status, alert.dismissed), ("Resolved", 0))
        self.assertEqual(self.mails.call_count, 2)
        self.assertIn(f"{IP} is off the blocklists", self.mails.call_args.kwargs["message"])

    def test_no_answer_from_a_list_that_listed_the_address_keeps_the_alert_open(self) -> None:
        self.run_hourly_check(LISTED)
        no_answer = {f"7.113.0.203.{IP_LIST}": dns.exception.Timeout()}
        self.run_hourly_check(no_answer)
        self.run_hourly_check(no_answer)

        [alert] = self.alerts()
        self.assertEqual(alert.status, "Open")
        self.assertIn(f"No answer from {IP_LIST}", alert.details)
        self.assertEqual(self.mails.call_count, 1)

        self.run_hourly_check({})
        self.assertEqual([a.status for a in self.alerts()], ["Resolved"])

    def test_no_answer_alone_opens_nothing(self) -> None:
        self.run_hourly_check({f"7.113.0.203.{IP_LIST}": dns.exception.Timeout()})
        self.assertEqual(self.alerts(), [])
        self.mails.assert_not_called()

    def test_the_telemetry_check_leaves_blocklisted_alerts_alone(self) -> None:
        self.run_hourly_check(LISTED)
        alerts = Alerts()
        with (
            patch.object(alerts, "find_silent_metrics", return_value=[]),
            patch.object(alerts, "find_silent_scanners", return_value=[]),
            patch.object(alerts, "find_error_rates", return_value=[]),
        ):
            self.assertEqual(alerts.check(), {"opened": 0, "resolved": 0})
        self.assertEqual([a.status for a in self.alerts()], ["Open"])
