from datetime import datetime, time, timedelta
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from mailroom.mail_service.cluster import egress, warmup
from mailroom.mail_service.doctype.egress_ip_warmup.egress_ip_warmup import update_warmups
from mailroom.mail_service.doctype.mail_usage.mail_usage import Mailbox, add_usage, utc_today
from mailroom.mail_service.stalwart import forget_sessions
from mailroom.mail_service.tests.fake_stalwart import FakeStalwart
from mailroom.mail_service.tests.fixtures import (
    activate_cluster,
    clear_request_cache,
    configure_settings,
    make_cluster,
    make_tenant,
)
from mailroom.utils import local_datetime

WARM, COLD = "203.0.113.51", "203.0.113.52"
WARMUP = "Egress IP Warmup"
# Busiest day of the week before: the first day's limit of 50 takes big.com and small.com.
VOLUMES = {"big.com": 40, "mid.com": 30, "small.com": 8, "quiet.com": 0}


class TestIPWarmup(IntegrationTestCase):
    def setUp(self) -> None:
        frappe.flags.do_not_enqueue = True
        configure_settings()
        frappe.db.set_single_value(
            "Mailroom Settings", {"warmup_max_bounce_rate": 5, "warmup_max_complaint_rate": 0.3}
        )
        warmup.add_default_steps()
        self.cluster = activate_cluster(make_cluster())
        self.fake = FakeStalwart(
            base_url=self.cluster.base_url, admin_password=self.cluster.get_password("admin_password")
        )
        self.fake.add_token("test-token")
        install = self.fake.install()
        install.__enter__()
        self.addCleanup(install.__exit__, None, None, None)
        forget_sessions(self.cluster)
        clear_request_cache()
        self.tenant = make_tenant(self.cluster)
        self.gateway = frappe.get_doc(
            {
                "doctype": "Egress Gateway",
                "cluster": self.cluster.name,
                "ipv4_address": "203.0.113.50",
                "ssh_host_keys": "203.0.113.50 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeHostKeyForTests",
            }
        ).insert()
        self.pool = self.make_pool((WARM, COLD))
        # The domains' history is two days old; the days a test closes are yesterday.
        self.yesterday = utc_today() - timedelta(days=1)
        history = utc_today() - timedelta(days=2)
        for domain, busiest in VOLUMES.items():
            self.make_domain(domain)
            self.add_sent(domain, history, busiest)
        self.make_domain("bouncy.com")
        self.add_sent("bouncy.com", history, 6, failed=3)
        self.pushes = []
        push = patch.object(egress, "queue_gateway_push", side_effect=self.pushes.append)
        push.start()
        self.addCleanup(push.stop)

    def tearDown(self) -> None:
        frappe.db.delete(WARMUP)
        for table in ("Egress IP Warmup Domain", "Egress IP Warmup Day"):
            frappe.db.delete(table, {"parenttype": WARMUP})
        frappe.db.delete("Mail Usage", {"cluster": self.cluster.name})
        frappe.db.delete("Mail Account", {"cluster": self.cluster.name})
        frappe.db.delete("Blocklist Check", {"target": ["in", [WARM, COLD]]})
        frappe.db.delete("ARF Report", {"source_ip": ["in", [WARM, COLD]]})
        for name in frappe.get_all("Mail Domain", {"cluster": self.cluster.name}, pluck="name"):
            frappe.delete_doc("Mail Domain", name, force=True, ignore_permissions=True, ignore_on_trash=True)
        frappe.delete_doc("Egress IP Pool", self.pool.name, force=True, ignore_on_trash=True)
        frappe.db.delete("DNS Record", {"managed_by_doctype": ["in", ["Egress IP Pool", "Egress Gateway"]]})
        frappe.delete_doc("Egress Gateway", self.gateway.name, force=True, ignore_on_trash=True)
        frappe.flags.do_not_enqueue = False

    # --- fixtures -------------------------------------------------------------------

    def make_pool(self, ips: tuple[str, ...]):
        addresses = [
            {"gateway": self.gateway.name, "ip_address": ip, "bind_to_private_ip": 0, "ptr_verified": 1}
            for ip in ips
        ]
        pool = {"doctype": "Egress IP Pool", "cluster": self.cluster.name, "addresses": addresses}
        return frappe.get_doc(pool).insert()

    def make_domain(self, domain: str) -> None:
        domain_doc = {
            "doctype": "Mail Domain",
            "domain_name": domain,
            "tenant": self.tenant.name,
            "egress_pool": self.pool.name,
        }
        frappe.get_doc(domain_doc).insert()
        account = {
            "doctype": "Mail Account",
            "name": f"news@{domain}",
            "email": f"news@{domain}",
            "domain": domain,
            "tenant": self.tenant.name,
            "cluster": self.cluster.name,
        }
        frappe.get_doc(account).db_insert()

    def add_sent(self, domain: str, day, sent: int, failed: int = 0) -> None:
        add_usage({(Mailbox("Mail Account", f"news@{domain}"), day): {"sent": sent, "failed": failed}})

    def start(self, ip: str = COLD):
        return frappe.get_doc({"doctype": WARMUP, "ip_address": ip}).insert()

    def next_day(self, warmup_doc, sent: int, failed: int = 0):
        """Moves the open day to yesterday with these results for its first domain, then runs."""

        frappe.db.delete("Mail Usage", {"cluster": self.cluster.name, "date": self.yesterday})
        row = warmup_doc.days[-1]
        row.db_set("date", self.yesterday)
        warmup_doc.db_set("last_evaluated_date", self.yesterday - timedelta(days=1))
        self.add_sent(row.domains.split()[0], self.yesterday, sent, failed)
        update_warmups()
        return frappe.get_doc(WARMUP, warmup_doc.name)

    def connection_plan(self) -> tuple[dict, list]:
        operations = {op["object"]: op for op in egress.gateway_plan(self.gateway)}
        strategies = operations["MtaConnectionStrategy"]["value"]
        rules = egress.expression_rules(operations["MtaOutboundStrategy"]["value"]["connection"])
        return strategies, rules

    # --- steps ------------------------------------------------------------------------

    def test_steps_rise_from_day_zero(self) -> None:
        steps = warmup.get_steps()
        self.assertEqual(steps[0], (0, 50))
        self.assertEqual(warmup.get_daily_limit(4, steps), 400)
        self.assertEqual(warmup.get_back_off_day(8, steps), 5)  # from the step of day 7
        self.assertEqual(warmup.get_back_off_day(0, steps), 0)
        step = {"doctype": "Egress IP Warmup Step", "warmup_day": 4, "daily_limit": 300}
        with self.assertRaisesRegex(frappe.ValidationError, "above that of the step before"):
            frappe.get_doc(step).insert()

    # --- starting ---------------------------------------------------------------------

    def test_start_picks_the_busiest_domains_that_fit(self) -> None:
        doc = self.start()

        self.assertEqual((doc.name, doc.egress_pool, doc.gateway), (COLD, self.pool.name, self.gateway.name))
        self.assertEqual((doc.status, doc.warmup_day, doc.daily_limit), ("Warming", 0, 50))
        # mid.com does not fit beside big.com; bouncy.com failed half its mail; quiet.com sent nothing.
        self.assertEqual(
            {row.mail_domain: row.daily_volume for row in doc.domains}, {"big.com": 40, "small.com": 8}
        )
        self.assertEqual(len(doc.days), 1)
        self.assertEqual((doc.days[0].domains, doc.days[0].outcome), ("big.com\nsmall.com", None))
        self.assertEqual(self.pushes, [self.gateway.name])

    def test_start_needs_a_pool_address_and_another_to_carry_the_rest(self) -> None:
        with self.assertRaisesRegex(frappe.ValidationError, "not an address of an Egress IP Pool"):
            self.start("198.51.100.9")
        self.start(COLD)
        with self.assertRaisesRegex(frappe.ValidationError, "needs another address"):
            self.start(WARM)

    # --- the gateway --------------------------------------------------------------------

    def test_gateway_sends_only_the_warmup_domains_from_the_warming_address(self) -> None:
        doc = self.start()
        strategies, rules = self.connection_plan()

        pool = self.pool.pool_name
        self.assertEqual([ip["sourceIp"] for ip in strategies[pool]["sourceIps"].values()], [WARM])
        self.assertEqual(
            [ip["sourceIp"] for ip in strategies[f"{pool}-warmup1"]["sourceIps"].values()], [COLD]
        )
        port = f"received_via_port == {self.pool.relay_port}"
        self.assertEqual(
            rules,
            [
                {
                    "if": f"{port} && (sender_domain == 'big.com' || sender_domain == 'small.com')",
                    "then": f"'{pool}-warmup1'",
                },
                {"if": port, "then": f"'{pool}'"},
            ],
        )

        doc.pause()
        strategies, rules = self.connection_plan()
        self.assertEqual(set(strategies), {pool})  # a paused address sends nothing
        self.assertEqual([ip["sourceIp"] for ip in strategies[pool]["sourceIps"].values()], [WARM])

        doc.db_set("status", "Completed")
        strategies, _rules = self.connection_plan()
        self.assertEqual([ip["sourceIp"] for ip in strategies[pool]["sourceIps"].values()], [WARM, COLD])

    def test_only_a_routing_change_pushes_the_gateway(self) -> None:
        doc = self.start()
        self.pushes.clear()
        update_warmups()  # same day, under the limit: only today's count moves
        self.assertEqual(self.pushes, [])
        doc.reload()
        doc.pause()
        self.assertEqual(self.pushes, [self.gateway.name])

    # --- each run ------------------------------------------------------------------------

    def test_reaching_the_daily_limit_clears_the_domains_until_tomorrow(self) -> None:
        doc = self.start()
        self.add_sent("big.com", utc_today(), 30)
        update_warmups()
        doc.reload()
        self.assertEqual((doc.sent_today, len(doc.domains)), (30, 2))

        self.add_sent("small.com", utc_today(), 20)
        update_warmups()
        doc.reload()
        self.assertEqual((doc.sent_today, doc.domains, doc.status), (50, [], "Warming"))
        self.assertIn("Reached today's limit", doc.status_reason)

    def test_a_healthy_day_moves_to_the_next_step(self) -> None:
        doc = self.start()
        doc.db_set("status_reason", "Reached today's limit. It sends again tomorrow.")
        doc = self.next_day(doc, sent=48, failed=1)

        self.assertEqual((doc.status, doc.warmup_day, doc.daily_limit), ("Warming", 1, 100))
        self.assertEqual([(d.sent, d.failed, d.outcome) for d in doc.days], [(48, 1, "Advanced"), (0, 0, "")])
        self.assertEqual(doc.last_evaluated_date, self.yesterday)
        self.assertTrue(doc.domains)
        self.assertIsNone(doc.status_reason)

    def test_bounces_or_complaints_back_off_a_step(self) -> None:
        doc = self.start()
        doc.db_set("warmup_day", 8)
        doc = self.next_day(doc, sent=40, failed=4)
        self.assertEqual((doc.warmup_day, doc.daily_limit, doc.days[0].outcome), (5, 750, "Backed Off"))

        received_at = local_datetime(datetime.combine(self.yesterday, time(12)))
        report = {"doctype": "ARF Report", "name": "warmup-arf", "source_ip": COLD, "feedback_type": "abuse"}
        frappe.get_doc({**report, "received_at": received_at}).db_insert()
        doc = self.next_day(doc, sent=40)
        self.assertEqual((doc.warmup_day, doc.days[1].complaints, doc.days[1].outcome), (3, 1, "Backed Off"))

    def test_a_day_without_mail_holds_and_the_last_step_completes(self) -> None:
        doc = self.next_day(self.start(), sent=0)
        self.assertEqual((doc.warmup_day, doc.days[0].outcome), (0, "Held"))

        doc.db_set("warmup_day", 42)
        doc = self.next_day(doc, sent=40)
        self.assertEqual((doc.status, doc.warmup_day, doc.domains), ("Completed", 43, []))
        self.assertEqual(doc.days[-1].outcome, "Completed")

    def test_a_blocklisted_address_pauses_until_resumed(self) -> None:
        doc = self.start()
        check = {
            "doctype": "Blocklist Check",
            "name": "warmup-check",
            "target": COLD,
            "target_type": "IP Address",
        }
        frappe.get_doc({**check, "is_listed": 1, "listed_on": "Spamhaus ZEN"}).db_insert()
        update_warmups()
        doc.reload()
        self.assertEqual(
            (doc.status, doc.status_reason, doc.domains), ("Paused", "Listed on Spamhaus ZEN.", [])
        )
        self.assertEqual(doc.days[0].outcome, "Paused")

        frappe.db.delete("Blocklist Check", {"target": COLD})
        doc.resume()
        doc.reload()
        self.assertEqual((doc.status, len(doc.days), doc.days[0].outcome), ("Warming", 1, None))
        self.assertEqual({row.mail_domain for row in doc.domains}, {"big.com", "small.com"})
