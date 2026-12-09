import secrets
from unittest.mock import patch

import frappe
from frappe.utils import add_days, now_datetime

from mailroom.api.mail.delivery import check_delivery
from mailroom.api.tenant import ClusterUnavailableError
from mailroom.mail_service.doctype.mail_delivery_test.mail_delivery_test import prune_expired_tests
from mailroom.mail_service.tenancy import delivery_test
from mailroom.mail_service.tests.fake_stalwart import json_response
from mailroom.mail_service.tests.test_tenant_api import TenantApiTestCase
from mailroom.mail_service.tests.test_tenant_api_http import API, HttpTestCase
from mailroom.tests.fixtures import configure_settings


def refused_recipient(email: str) -> list[dict]:
    """A Delivery Test whose mail server turns the address down at RCPT TO."""

    return [
        {"type": "mxLookupStart", "domain": email.rpartition("@")[2]},
        {
            "type": "mxLookupSuccess",
            "mxs": [{"exchanges": ["mx.example.com"], "preference": 10}],
            "elapsed": 4,
        },
        {"type": "deliveryAttemptStart", "hostname": "mx.example.com"},
        {"type": "rcptToStart"},
        {"type": "rcptToError", "reason": "550 5.1.1 No such user", "elapsed": 9},
        {"type": "quitStart"},
        {"type": "quitCompleted", "elapsed": 3},
    ]


def save_settings(**fields) -> None:
    """Saves Mailroom Settings as Administrator and goes back to the tenant's user."""

    user = frappe.session.user
    frappe.set_user("Administrator")
    try:
        configure_settings(**fields)
    finally:
        frappe.set_user(user)


class DeliveryTestCase(TenantApiTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.set_limits()  # a lower limit saved by an earlier test of the class would carry over
        self.use_address()

    def use_address(self) -> None:
        """A client address of this test alone: the hourly counts outlive the test's rollback."""

        frappe.local.request_ip = f"2001:db8::{secrets.token_hex(2)}"

    def set_limits(self, per_tenant: int = 20, per_ip: int = 100) -> None:
        save_settings(delivery_tests_per_tenant_per_hour=per_tenant, delivery_tests_per_ip_per_hour=per_ip)

    def delivery_calls(self) -> list[dict]:
        return [args for name, args in self.fake.calls if name == "delivery"]


class TestDeliveryTest(DeliveryTestCase):
    def test_an_address_the_mail_server_accepts_is_deliverable(self) -> None:
        result = check_delivery(" Jane@Example.COM ")
        self.assertEqual(result["target"], "jane@example.com")
        self.assertTrue(result["deliverable"])
        self.assertTrue(result["completed"])
        types = [stage["type"] for stage in result["stages"]]
        self.assertEqual(types[0], "mxLookupStart")
        self.assertIn("rcptToSuccess", types)
        self.assertNotIn("completed", types)
        self.assertEqual(self.delivery_calls(), [{"target": "jane@example.com", "timeout": "10"}])

    def test_a_domain_is_tested_without_a_recipient(self) -> None:
        result = check_delivery("example.com")
        types = [stage["type"] for stage in result["stages"]]
        self.assertTrue(result["deliverable"])
        self.assertNotIn("rcptToStart", types)
        self.assertEqual(types[-1], "quitCompleted")

    def test_an_address_the_mail_server_refuses_is_not_deliverable(self) -> None:
        self.fake.delivery_stages["nobody@example.com"] = refused_recipient("nobody@example.com")
        result = check_delivery("nobody@example.com")
        self.assertFalse(result["deliverable"])
        self.assertTrue(result["completed"])
        self.assertEqual(result["stages"][4]["reason"], "550 5.1.1 No such user")

    def test_a_domain_without_mail_servers_is_not_deliverable(self) -> None:
        self.fake.delivery_stages["nowhere.example"] = [
            {"type": "mxLookupStart", "domain": "nowhere.example"},
            {"type": "mxLookupError", "reason": "Record not found", "elapsed": 7},
        ]
        result = check_delivery("nowhere.example")
        self.assertFalse(result["deliverable"])
        self.assertEqual(result["stages"][-1]["type"], "mxLookupError")

    def test_a_test_past_the_time_limit_stops_short(self) -> None:
        with patch.object(delivery_test, "TOTAL_TIMEOUT", -1):
            result = check_delivery("jane@example.com")
        self.assertFalse(result["completed"])
        self.assertFalse(result["deliverable"])
        self.assertEqual([stage["type"] for stage in result["stages"]], ["mxLookupStart"])

    def test_an_address_that_does_not_parse_never_reaches_the_cluster(self) -> None:
        for address in ("jane@", "jane@localhost", "a b@example.com", "%admin@example.com"):
            with self.subTest(address), self.assertRaises(frappe.ValidationError):
                check_delivery(address)
        self.assertEqual(self.delivery_calls(), [])

    def test_an_unreachable_cluster_is_a_503(self) -> None:
        down = json_response(503, {"status": 503, "title": "Service Unavailable"})
        with (
            patch.object(type(self.fake), "_delivery_test", return_value=down),
            self.assertRaises(ClusterUnavailableError),
        ):
            check_delivery("jane@example.com")


class TestDeliveryTestRecord(DeliveryTestCase):
    def records(self) -> list[dict]:
        fields = ["name", "target", "deliverable", "completed", "tenant", "cluster", "request_ip", "stages"]
        return frappe.get_all("Mail Delivery Test", {"tenant": self.tenant.name}, fields)

    def test_each_test_that_runs_is_kept(self) -> None:
        self.fake.delivery_stages["nobody@example.com"] = refused_recipient("nobody@example.com")
        result = check_delivery("nobody@example.com")
        [record] = self.records()
        self.assertEqual(record.target, "nobody@example.com")
        self.assertEqual((record.deliverable, record.completed), (0, 1))
        self.assertEqual((record.tenant, record.cluster), (self.tenant.name, self.cluster.name))
        self.assertEqual(record.request_ip, frappe.local.request_ip)
        self.assertEqual(frappe.parse_json(record.stages), result["stages"])

    def test_a_refused_or_invalid_test_is_not_kept(self) -> None:
        self.set_limits(per_tenant=1)
        check_delivery("jane@example.com")
        with self.assertRaises(frappe.TooManyRequestsError):
            check_delivery("jane@example.com")
        with self.assertRaises(frappe.ValidationError):
            check_delivery("jane@")
        self.assertEqual(len(self.records()), 1)

    def test_tests_older_than_the_retention_are_dropped(self) -> None:
        save_settings(delivery_test_retention_days=30)
        check_delivery("old@example.com")
        check_delivery("new@example.com")
        old = next(r.name for r in self.records() if r.target == "old@example.com")
        frappe.db.set_value("Mail Delivery Test", old, "creation", add_days(now_datetime(), -31))
        prune_expired_tests()
        self.assertEqual([r.target for r in self.records()], ["new@example.com"])


class TestDeliveryTestLimits(DeliveryTestCase):
    def test_a_tenant_over_its_hourly_limit_is_refused_before_the_cluster(self) -> None:
        self.set_limits(per_tenant=2)
        check_delivery("jane@example.com")
        self.use_address()  # the limit follows the tenant to any address
        check_delivery("jane@example.com")
        with self.assertRaises(frappe.TooManyRequestsError) as refusal:
            check_delivery("jane@example.com")
        self.assertIn(
            f"Tenant {self.tenant.name} has run its 2 delivery tests for this hour", str(refusal.exception)
        )
        self.assertEqual(len(self.delivery_calls()), 2)

        self.act_as(self.other)
        self.assertTrue(check_delivery("jane@example.com")["deliverable"])  # each tenant counts its own

    def test_an_address_over_its_hourly_limit_is_refused_for_every_tenant(self) -> None:
        self.set_limits(per_ip=2)
        check_delivery("jane@example.com")
        self.act_as(self.other)
        check_delivery("jane@example.com")
        with self.assertRaises(frappe.TooManyRequestsError) as refusal:
            check_delivery("jane@example.com")
        self.assertIn(
            f"Requests from {frappe.local.request_ip} have run their 2 delivery tests", str(refusal.exception)
        )

        self.use_address()
        self.assertTrue(check_delivery("jane@example.com")["deliverable"])

    def test_a_refused_test_counts_against_no_other_limit(self) -> None:
        self.set_limits(per_tenant=1, per_ip=2)
        check_delivery("jane@example.com")
        for _ in range(3):
            with self.assertRaises(frappe.TooManyRequestsError):
                check_delivery("jane@example.com")
        self.act_as(self.other)  # the address has run one test, not four
        check_delivery("jane@example.com")

    def test_the_limits_must_be_at_least_one(self) -> None:
        for field in (
            "delivery_tests_per_tenant_per_hour",
            "delivery_tests_per_ip_per_hour",
            "delivery_test_retention_days",
        ):
            with self.subTest(field), self.assertRaises(frappe.ValidationError):
                save_settings(**{field: 0})


class TestDeliveryTestHttp(HttpTestCase):
    def test_a_test_over_the_limit_answers_429(self) -> None:
        save_settings(delivery_tests_per_tenant_per_hour=1)
        authorization = f"Tenant {self.tenant.name}:{self.tenant.new_secret}"
        path = f"{API}mail.delivery.check_delivery"
        status, body = self.send("GET", path, authorization, address="jane@example.com")
        self.assertEqual(status, 200)
        self.assertTrue(body["data"]["deliverable"])

        status, body = self.send("GET", path, authorization, address="jane@example.com")
        self.assertEqual((status, body["errors"][0]["type"]), (429, "TooManyRequestsError"))
        self.assertIn("delivery tests for this hour", body["errors"][0]["message"])
