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
    check_all_targets,
    prune_expired_checks,
)
from mailroom.mail_service.tests.fixtures import ROOT_DOMAIN, configure_settings, make_cluster, make_node

IP = "203.0.113.7"
IPV6 = "2001:db8::7"
IP_LIST, IPV6_LIST, DOMAIN_LIST = "ip.blocklist.test", "ipv6.blocklist.test", "dbl.blocklist.test"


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


class TestBlocklistCheck(IntegrationTestCase):
    def setUp(self) -> None:
        configure_settings(blocklist_nameservers="")
        frappe.db.delete("Blocklist")
        for title, zone, target_type, supports_ipv6 in (
            ("IP List", IP_LIST, "IP Address", 0),
            ("IPv6 List", IPV6_LIST, "IP Address", 1),
            ("Domain List", DOMAIN_LIST, "Domain", 0),
        ):
            frappe.get_doc(
                {
                    "doctype": "Blocklist",
                    "title": title,
                    "zone": zone,
                    "target_type": target_type,
                    "supports_ipv6": supports_ipv6,
                }
            ).insert()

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

    def test_an_ipv6_address_is_asked_only_of_lists_that_take_ipv6(self) -> None:
        with fake_blocklists({}):
            check = self.check(IPV6.upper().replace("::", ":0:0::"))
        self.assertEqual(check.target, IPV6)
        self.assertEqual([row.blocklist for row in check.results], [IPV6_LIST])
        self.assertEqual((check.is_listed, check.has_errors), (0, 0))

    def test_a_domain_is_asked_of_domain_lists(self) -> None:
        with fake_blocklists({f"acme.test.{DOMAIN_LIST}": "127.0.1.2"}):
            check = self.check("ACME.test.")
        self.assertEqual(
            (check.target, check.target_type, check.listed_on), ("acme.test", "Domain", "Domain List")
        )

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

    def test_the_daily_check_covers_the_servers_and_zones(self) -> None:
        node = make_node(make_cluster(), IP, ipv6_address=IPV6)
        with fake_blocklists({f"7.113.0.203.{IP_LIST}": "127.0.0.2"}):
            check_all_targets()

        checks = frappe.get_all(
            "Blocklist Check",
            {"target": ["in", [IP, IPV6, ROOT_DOMAIN]], "reference_doctype": ["is", "set"]},
            ["target", "reference_doctype", "reference_name", "is_listed"],
        )
        found = {c.target: (c.reference_doctype, c.reference_name, c.is_listed) for c in checks}
        self.assertEqual(
            found,
            {
                IP: ("Stalwart Node", node.name, 1),
                IPV6: ("Stalwart Node", node.name, 0),
                ROOT_DOMAIN: ("DNS Zone", ROOT_DOMAIN, 0),
            },
        )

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
