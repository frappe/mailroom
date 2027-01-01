"""A node's IP blocklist as Mailroom sees it: the report of each run, the state on the node's form
and the alert when the good runs stop."""

import json
from datetime import timedelta
from unittest.mock import patch

import frappe
from frappe.utils import get_test_client, now_datetime

from mailroom.api import ip_blocklist as report_api
from mailroom.api.telemetry import authenticate
from mailroom.api.tenant import InvalidInputError
from mailroom.mail_service.cluster import ip_blocklist, server_token
from mailroom.mail_service.tests.test_ip_blocklist import IpBlocklistTestCase
from mailroom.mail_telemetry import status
from mailroom.mail_telemetry.alerts import IP_BLOCKLIST_FAILING, Alerts
from mailroom.tests.fixtures import configure_settings, production_logging

NETLINK = "mnl.c:61: Unable to initialize Netlink socket: Protocol not supported"
GATEWAY_IP = "203.0.113.50"


class ReportTestCase(IpBlocklistTestCase):
    def setUp(self) -> None:
        super().setUp()
        configure_settings(telemetry_silence_minutes=30, telemetry_alert_recipients="ops@example.test")

    def tearDown(self) -> None:
        frappe.local.stalwart_server = None
        super().tearDown()

    def set_report(self, loaded: int | None, reported: int = 0, has_table: int = 1, error: str = "") -> None:
        """What the node holds: a good run ``loaded`` minutes ago, a report ``reported`` minutes ago."""

        now = now_datetime()
        self.node.db_set(
            {
                "ip_blocklist_loaded_at": None if loaded is None else now - timedelta(minutes=loaded),
                "ip_blocklist_reported_at": now - timedelta(minutes=reported),
                "ip_blocklist_networks": 0 if loaded is None else 6912,
                "ip_blocklist_has_table": has_table,
                "ip_blocklist_error": error,
            }
        )

    def state(self) -> tuple[str, str]:
        self.node.reload()
        return status.ip_blocklist_state(self.node)

    def make_gateway(self):
        keys = f"{GATEWAY_IP} ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeHostKeyForTests"
        gateway = {"doctype": "Egress Gateway", "cluster": self.cluster.name, "ipv4_address": GATEWAY_IP}
        return frappe.get_doc({**gateway, "ssh_host_keys": keys}).insert()


class TestReport(ReportTestCase):
    def sign_in(self, server, path: str = ip_blocklist.REPORT_METHOD) -> None:
        """A request as the auth hook sees it."""

        token = server_token.get_token(server)
        frappe.local.stalwart_server = None
        frappe.set_user("Guest")
        frappe.utils.set_request(method="POST", path=path, headers={"Authorization": f"Bearer {token}"})
        frappe.local.form_dict = frappe._dict()
        authenticate()

    def report(self, **body) -> dict:
        self.sign_in(self.node)
        return report_api.report(**body)

    def test_a_good_run_and_a_failed_run_are_kept_on_the_node(self) -> None:
        self.assertEqual(self.report(networks=6912, error="", has_table=True), {"recorded": True})
        self.node.reload()
        loaded = self.node.ip_blocklist_loaded_at
        self.assertEqual(self.node.ip_blocklist_reported_at, loaded)
        self.assertEqual((self.node.ip_blocklist_networks, self.node.ip_blocklist_has_table), (6912, 1))
        self.assertFalse(self.node.ip_blocklist_error)

        # A failed run keeps the last good one, and says whether its table is still there.
        self.node.db_set("ip_blocklist_loaded_at", loaded - timedelta(minutes=5))
        self.report(networks=0, error=NETLINK, has_table=False)
        self.node.reload()
        self.assertEqual(self.node.ip_blocklist_loaded_at, loaded - timedelta(minutes=5))
        self.assertGreater(self.node.ip_blocklist_reported_at, self.node.ip_blocklist_loaded_at)
        self.assertEqual((self.node.ip_blocklist_networks, self.node.ip_blocklist_has_table), (6912, 0))
        self.assertEqual(self.node.ip_blocklist_error, NETLINK)

        self.report(error="x" * 5000, has_table=True)
        self.node.reload()
        self.assertEqual(len(self.node.ip_blocklist_error), ip_blocklist.ERROR_LIMIT)
        self.assertRaises(InvalidInputError, self.report, networks=0)  # a good run blocks something

    def test_the_script_s_body_is_taken_over_http(self) -> None:
        db = frappe.local.db
        headers = {
            "Authorization": f"Bearer {server_token.get_token(self.node)}",
            "X-Frappe-Site-Name": frappe.local.site,
            "Content-Type": "application/json",
        }
        bodies = (
            {"networks": 6912, "error": "", "has_table": True},
            {"networks": 0, "error": NETLINK, "has_table": False},
        )
        with (
            patch("frappe.database.get_db", return_value=db),
            patch.object(db, "commit"),
            patch.object(db, "rollback"),
            patch("frappe.destroy"),
            production_logging(),
        ):
            client = get_test_client()
            responses = [
                client.open(
                    ip_blocklist.REPORT_METHOD,
                    method="POST",
                    headers=headers,
                    base_url="http://localhost/",
                    data=json.dumps(body),
                )
                for body in bodies
            ]
        for response in responses:
            self.assertEqual((response.status_code, response.get_json()), (200, {"data": {"recorded": True}}))
        self.node.reload()
        self.assertEqual((self.node.ip_blocklist_networks, self.node.ip_blocklist_has_table), (6912, 0))
        self.assertEqual(self.node.ip_blocklist_error, NETLINK)

    def test_the_report_is_taken_while_telemetry_is_off(self) -> None:
        frappe.set_user("Administrator")
        configure_settings(enable_telemetry=0)
        self.report(networks=12, has_table=True)
        self.assertEqual(self.node.reload().ip_blocklist_networks, 12)
        self.assertRaises(
            frappe.AuthenticationError,
            self.sign_in,
            self.node,
            "/api/v2/method/mailroom.api.telemetry.outbound_scans",
        )

    def test_only_a_node_may_report(self) -> None:
        frappe.set_user("Administrator")
        self.sign_in(self.make_gateway())  # a gateway has no blocklist
        self.assertRaises(frappe.PermissionError, report_api.report, networks=12, has_table=True)
        frappe.local.stalwart_server = None
        frappe.set_user("Administrator")
        self.assertRaises(frappe.PermissionError, report_api.report, networks=12, has_table=True)


class TestState(ReportTestCase):
    def test_a_node_blocks_the_list_an_old_list_or_nothing(self) -> None:
        self.set_report(loaded=3)
        self.assertEqual(self.state(), ("ok", "6912 networks, 3 minutes ago"))
        self.set_report(loaded=3, reported=3)  # the node may be silent for the window too
        self.assertEqual(self.state()[0], "ok")

        self.set_report(loaded=120, error="<urlopen error timed out>")
        self.assertEqual(self.state(), ("outdated", "old list, loaded 2 hours ago"))
        self.set_report(loaded=120, reported=100)  # silent since, which proves nothing new
        self.assertEqual(self.state()[0], "outdated")

        cases = {
            "the blocks end a day after the last good run": {"loaded": 25 * 60},
            "a boot took the table and the next run failed": {"loaded": 3, "has_table": 0},
            "no run ever loaded the list": {"loaded": None, "has_table": 0, "error": NETLINK},
        }
        for case, report in cases.items():
            with self.subTest(case):
                self.set_report(**report)
                self.assertEqual(self.state(), ("failed", "not blocking"))

    def test_a_node_that_never_reported_has_until_the_silence_after_its_last_job(self) -> None:
        self.assertEqual(self.state(), ("failed", "never reported"))
        with patch("mailroom.mailroom.doctype.server_job.server_job.ServerJob.enqueue"):
            job = ip_blocklist.install(self.node)
        self.assertEqual(self.state(), ("unknown", "not reported yet"))
        job.db_set({"status": "Success", "ended_at": now_datetime() - timedelta(minutes=10)})
        self.assertEqual(self.state(), ("unknown", "not reported yet"))
        job.db_set("ended_at", now_datetime() - timedelta(minutes=45))
        self.assertEqual(self.state(), ("failed", "never reported"))

    def test_only_a_running_node_is_expected_to_block_and_only_with_a_url(self) -> None:
        self.set_report(loaded=120)
        self.node.db_set("status", "Failed")
        self.assertEqual(self.state(), ("off", "node not running"))

        # A blank URL removes the blocklist only from the running nodes; one left behind still reports.
        configure_settings(ip_blocklist_url="")
        self.set_report(loaded=120, reported=120)
        self.assertEqual(self.state(), ("off", "off"))
        self.set_report(loaded=3)
        self.assertEqual(self.state(), ("outdated", "still on the node"))

    def test_the_node_form_shows_it_whatever_telemetry_is_set_to(self) -> None:
        self.set_report(loaded=3)
        self.node.reload()
        for enabled in (1, 0):
            configure_settings(enable_telemetry=enabled)
            indicators = {item["stream"]: item for item in status.server_status(self.node)["indicators"]}
            shown = indicators[status.IP_BLOCKLIST]
            self.assertEqual(
                (shown["text"], shown["color"]), ("IP blocklist: 6912 networks, 3 minutes ago", "green")
            )
        streams = [item["stream"] for item in status.server_status(self.make_gateway())["indicators"]]
        self.assertNotIn(status.IP_BLOCKLIST, streams)


class TestAlerts(ReportTestCase):
    def setUp(self) -> None:
        super().setUp()
        frappe.db.delete("Server Alert")
        self.alerts = Alerts()
        self.mails = self.enterContext(patch("mailroom.mail_telemetry.alerts.frappe.sendmail"))

    def open_alert(self) -> frappe._dict | None:
        filters = {"alert_type": IP_BLOCKLIST_FAILING, "status": "Open", "host_ip": self.node.ipv4_address}
        return frappe.db.get_value("Server Alert", filters, ["name", "details"], as_dict=True)

    def test_a_node_whose_good_runs_stopped_opens_an_alert_until_it_loads_again(self) -> None:
        self.set_report(loaded=3)
        self.assertEqual(self.alerts.check_ip_blocklists(), {"opened": 0, "resolved": 0})

        self.set_report(loaded=45, error=NETLINK)
        self.assertEqual(self.alerts.check_ip_blocklists(), {"opened": 1, "resolved": 0})
        details = self.open_alert().details
        self.assertIn("No good run since", details)
        self.assertIn("The node blocks that list until", details)
        self.assertTrue(details.endswith(f"Last error: {NETLINK}"))
        self.assertEqual(
            self.mails.call_args.kwargs["subject"],
            f"[Mailroom] IP Blocklist Failing: {self.node.hostname} opened",
        )
        self.assertIn(
            f"The IP blocklist on {self.node.hostname} stopped loading",
            self.mails.call_args.kwargs["message"],
        )

        # The open alert follows the node: a day on, the blocks have ended and the node went silent.
        self.set_report(loaded=25 * 60, reported=60)
        self.assertEqual(self.alerts.check_ip_blocklists(), {"opened": 0, "resolved": 0})
        details = self.open_alert().details
        self.assertIn("The node blocks nothing.", details)
        self.assertIn("No report since", details)

        self.set_report(loaded=0)
        self.assertEqual(self.alerts.check_ip_blocklists(), {"opened": 0, "resolved": 1})
        self.assertIn("is loading again", self.mails.call_args.kwargs["message"])

    def test_a_node_that_never_reported_opens_an_alert(self) -> None:
        """A provisioning job succeeds even when its blocklist tasks failed."""

        self.assertEqual(self.alerts.check_ip_blocklists(), {"opened": 1, "resolved": 0})
        self.assertIn("never reported a run", self.open_alert().details)

    def test_only_a_running_node_is_watched_and_only_with_a_url(self) -> None:
        self.set_report(loaded=45)
        self.node.db_set("status", "Failed")
        self.assertEqual(self.alerts.check_ip_blocklists(), {"opened": 0, "resolved": 0})
        self.node.db_set("status", "Draining")
        self.assertEqual(self.alerts.check_ip_blocklists(), {"opened": 1, "resolved": 0})

        configure_settings(ip_blocklist_url="")  # nothing is expected to block, so nothing fails
        self.assertEqual(self.alerts.check_ip_blocklists(), {"opened": 0, "resolved": 1})
        self.set_report(loaded=3)  # a blocklist left on a node shows on its form only
        self.assertEqual(self.alerts.check_ip_blocklists(), {"opened": 0, "resolved": 0})
