"""Hard bounces put the address on the sender's tenant's suppression list, which the tenant reads
and edits through the API."""

from datetime import timedelta
from unittest.mock import patch

import frappe

from mailroom.api.mail import domains, suppressions
from mailroom.mail_service import mail_usage as usage_events
from mailroom.mail_service.cluster import external, plan, push, server_token, suppression
from mailroom.mail_service.doctype.mail_suppression.mail_suppression import parse_hard_bounce
from mailroom.mail_service.tests.test_send_limits import (
    SendingLimitsTestCase,
    clear_seen,
    queued,
    usage_event,
)
from mailroom.tests.fixtures import configure_settings
from mailroom.utils import local_datetime


def bounce(sender: str, recipient: str, queue_id: int, at, enhanced_code: str | None = "5.1.1") -> dict:
    """A ``delivery.dsn-perm-fail`` event as Stalwart 0.16.27 sends it, measured on 2026-12-14."""

    code = f"Enhanced code: {enhanced_code}, " if enhanced_code else ""
    details = f"Unexpected response for RCPT TO:<{recipient}>: Code: 550, {code}Message: No such user"
    data = {"to": recipient, "hostname": "mx.example.net", "details": details, "from": sender}
    return usage_event(usage_events.FAILED_EVENT, queue_id, at, **data)


class TestParseHardBounce(SendingLimitsTestCase):
    def test_only_a_code_that_says_the_address_is_dead_is_a_hard_bounce(self) -> None:
        for code in ("5.1.1", "5.1.10", "5.2.1"):
            found = parse_hard_bounce(bounce("Alice@acme.com", "Gone@Example.net", 1, self.now, code))
            self.assertEqual(
                (found.email, found.sender, found.status_code), ("gone@example.net", "alice@acme.com", code)
            )
        for code in ("5.7.1", "5.2.2", "4.1.1", None):
            with self.subTest(code=code):
                self.assertIsNone(
                    parse_hard_bounce(bounce("alice@acme.com", "gone@example.net", 1, self.now, code))
                )

    def test_other_events_are_not_bounces(self) -> None:
        self.assertIsNone(parse_hard_bounce(queued("alice@acme.com", 1, 1, self.now)))


class SuppressionTestCase(SendingLimitsTestCase):
    def setUp(self) -> None:
        super().setUp()
        frappe.set_user("Administrator")
        gateway = self.make_gateway()
        self.gateway_token = server_token.get_token(gateway)
        clear_seen(f"{gateway.name}:")  # each test's gateway has the same name
        self.addCleanup(clear_seen, f"{gateway.name}:")

    def tearDown(self) -> None:
        frappe.db.delete("Mail Suppression", {"email": ("like", "%@example.net")})
        super().tearDown()

    def suppressed(self, tenant: str | None = None) -> dict[str, str]:
        rows = frappe.get_all(
            "Mail Suppression", {"tenant": tenant or self.tenant.name}, ["email", "status_code"], as_list=True
        )
        return dict(rows)

    def keys(self) -> set[str]:
        return {
            key["key"] for key in self.namespace(suppression.SUPPRESSED_KEY, suppression.SUPPRESSED_NAMESPACE)
        }

    def domain_keys(self) -> dict[str, str]:
        found = self.namespace(suppression.DOMAIN_KEY, suppression.DOMAIN_NAMESPACE)
        return {key["key"]: key["value"] for key in found}

    def namespace(self, object_type: str, namespace: str) -> list[dict]:
        return [key for key in self.fake.all(object_type) if key["namespace"] == namespace]

    def reloads(self) -> int:
        return sum(action["@type"] == "ReloadLookupStores" for action in self.fake.all("Action"))

    def key(self, email: str, tenant: str | None = None) -> str:
        return suppression.suppressed_key(tenant or self.tenant.name, email)


class TestSuppressionHook(SuppressionTestCase):
    def test_a_hard_bounce_suppresses_the_address_for_the_senders_tenant(self) -> None:
        answer = self.send_usage(
            bounce("alice@acme.com", "gone@example.net", 1, self.now),
            bounce("bob@acme.com", "full@example.net", 2, self.now, "5.2.2"),
            token=self.gateway_token,
        )

        self.assertEqual(answer, {"counted": 2})  # both still count as failed
        self.assertEqual(self.suppressed(), {"gone@example.net": "5.1.1"})
        self.assertEqual(self.suppressed(self.other.name), {})
        row = frappe.get_last_doc("Mail Suppression", {"tenant": self.tenant.name})
        self.assertEqual(row.sender, "alice@acme.com")
        self.assertIn("No such user", row.details)

    def test_an_address_keeps_its_first_bounce_and_counts_the_others(self) -> None:
        later = self.now + timedelta(hours=1)
        self.send_usage(
            bounce("alice@acme.com", "gone@example.net", 1, self.now),
            bounce("bob@acme.com", "gone@example.net", 2, later, "5.1.2"),
            token=self.gateway_token,
        )
        self.send_usage(bounce("alice@acme.com", "gone@example.net", 1, self.now), token=self.gateway_token)

        self.assertEqual(self.suppressed(), {"gone@example.net": "5.1.1"})
        row = frappe.get_last_doc("Mail Suppression", {"tenant": self.tenant.name})
        # The batch that came again counted nothing.
        self.assertEqual((row.bounce_count, row.last_bounced_at), (2, local_datetime(later.isoformat())))

    def test_a_rolled_back_batch_counts_when_it_comes_again(self) -> None:
        event = bounce("alice@acme.com", "gone@example.net", 1, self.now)
        self.send_usage(event, token=self.gateway_token)
        frappe.db.after_rollback.run()  # what a failed request runs; this test keeps its rows

        self.send_usage(event, token=self.gateway_token)

        self.assertEqual(
            frappe.db.get_value("Mail Suppression", {"email": "gone@example.net"}, "bounce_count"), 2
        )

    def test_a_bounce_of_mail_nobody_here_sent_suppresses_nothing(self) -> None:
        self.send_usage(
            bounce("<>", "gone@example.net", 1, self.now),  # a bounce notice that bounced
            bounce("stranger@example.org", "gone@example.net", 2, self.now),
            token=self.gateway_token,
        )
        self.assertEqual(frappe.db.count("Mail Suppression", {"email": "gone@example.net"}), 0)

    def test_deleting_the_tenant_deletes_its_list(self) -> None:
        self.send_usage(bounce("alice@acme.com", "gone@example.net", 1, self.now), token=self.gateway_token)
        frappe.set_user("Administrator")
        frappe.db.set_value("Mail Suppression", {"tenant": self.tenant.name}, "tenant", self.other.name)
        frappe.db.set_value("Mail Tenant", self.other.name, "status", "Archived")

        frappe.delete_doc("Mail Tenant", self.other.name, ignore_permissions=True)

        self.assertFalse(frappe.db.exists("Mail Suppression", {"tenant": self.other.name}))


class TestSuppressionApi(SuppressionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.send_usage(
            bounce("alice@acme.com", "old@example.net", 1, self.now - timedelta(days=1)),
            bounce("alice@acme.com", "new@example.net", 2, self.now),
            token=self.gateway_token,
        )
        frappe.set_user("Administrator")
        other = {"doctype": "Mail Suppression", "tenant": self.other.name, "email": "theirs@example.net"}
        frappe.get_doc(other).insert()
        self.act_as(self.tenant)

    def test_the_list_holds_the_tenants_own_addresses_newest_first(self) -> None:
        page = suppressions.list_suppressions()
        self.assertEqual(page["total"], 2)
        self.assertEqual([item["email"] for item in page["items"]], ["new@example.net", "old@example.net"])
        self.assertEqual(page["items"][0]["status_code"], "5.1.1")
        self.assertTrue(page["items"][0]["bounced_at"].endswith("Z"))

        found = suppressions.list_suppressions(search="old", limit=1)
        self.assertEqual((found["total"], found["items"][0]["email"]), (1, "old@example.net"))

    def test_removing_an_address_lets_mail_go_to_it_again(self) -> None:
        suppressions.remove_suppression("New@Example.net")

        self.assertEqual(frappe.local.response["http_status_code"], 204)
        self.assertEqual(
            [item["email"] for item in suppressions.list_suppressions()["items"]], ["old@example.net"]
        )

    def test_an_address_the_tenant_does_not_suppress_is_not_found(self) -> None:
        for email in ("nobody@example.net", "theirs@example.net"):
            with self.subTest(email=email):
                self.assertRaises(frappe.DoesNotExistError, suppressions.remove_suppression, email)
        self.assertTrue(frappe.db.exists("Mail Suppression", {"email": "theirs@example.net"}))


class TestSuppressionKeys(SuppressionTestCase):
    """Fake-Stalwart checks of the keys; ``test_delivery`` proves what they do on a real one."""

    def test_a_hard_bounce_puts_its_key_and_the_tenants_domains_on_the_cluster(self) -> None:
        reloads = self.reloads()
        self.send_usage(bounce("alice@acme.com", "gone@example.net", 1, self.now), token=self.gateway_token)

        self.assertEqual(self.keys(), {self.key("gone@example.net")})
        self.assertEqual(self.domain_keys(), {"acme.com": self.tenant.name})  # the other has none
        self.assertEqual(self.reloads(), reloads + 1)

    def test_removing_the_last_suppression_takes_its_keys_away(self) -> None:
        self.send_usage(bounce("alice@acme.com", "gone@example.net", 1, self.now), token=self.gateway_token)
        self.act_as(self.tenant)

        suppressions.remove_suppression("gone@example.net")

        self.assertEqual((self.keys(), self.domain_keys()), (set(), {}))

    def test_a_domain_of_a_tenant_with_suppressions_follows_the_tenant(self) -> None:
        self.send_usage(bounce("alice@acme.com", "gone@example.net", 1, self.now), token=self.gateway_token)
        self.act_as(self.tenant)
        domains.create_domain("beta.com")
        self.assertEqual(self.domain_keys(), {"acme.com": self.tenant.name, "beta.com": self.tenant.name})

        frappe.set_user("Administrator")
        frappe.delete_doc("Mail Domain", "beta.com")
        self.assertEqual(self.domain_keys(), {"acme.com": self.tenant.name})

    def test_deleting_the_tenant_takes_its_keys_away(self) -> None:
        other = {"doctype": "Mail Suppression", "tenant": self.other.name, "email": "theirs@example.net"}
        frappe.get_doc(other).insert()
        self.assertEqual(self.keys(), {self.key("theirs@example.net", self.other.name)})
        frappe.db.set_value("Mail Tenant", self.other.name, "status", "Archived")

        frappe.delete_doc("Mail Tenant", self.other.name, ignore_permissions=True)

        self.assertEqual(self.keys(), set())

    def test_a_sync_repairs_the_keys(self) -> None:
        self.send_usage(bounce("alice@acme.com", "gone@example.net", 1, self.now), token=self.gateway_token)
        client = self.cluster.get_client()
        keys, domain_keys = client.objects(suppression.SUPPRESSED_KEY), client.objects(suppression.DOMAIN_KEY)
        keys.delete([self.fake.find(suppression.SUPPRESSED_KEY, key=self.key("gone@example.net"))["id"]])
        keys.create({"namespace": suppression.SUPPRESSED_NAMESPACE, "key": "stray|x@example.net"})
        domain_keys.update(self.fake.find(suppression.DOMAIN_KEY, key="acme.com")["id"], {"value": "wrong"})
        kept = keys.create({"namespace": "another", "key": "kept"})

        self.assertTrue(suppression.sync_keys(self.cluster))
        self.assertEqual(self.keys(), {self.key("gone@example.net")})
        self.assertEqual(self.domain_keys(), {"acme.com": self.tenant.name})
        self.assertIsNotNone(self.fake.get(suppression.SUPPRESSED_KEY, kept["id"]))
        reloads = self.reloads()
        self.assertFalse(suppression.sync_keys(self.cluster))
        self.assertEqual(self.reloads(), reloads)

    def test_a_config_push_syncs_the_keys_and_holds_the_rcpt_rule(self) -> None:
        frappe.get_doc(
            {
                "doctype": "Mail Suppression",
                "tenant": self.tenant.name,
                "email": "x@example.net",
                "name": "x-test",
                "bounce_count": 1,
            }
        ).db_insert()  # no hook: only the push puts its key there
        with patch.object(push, "resync_cluster_after_commit"):
            self.cluster.push_config()

        self.assertEqual(self.keys(), {self.key("x@example.net")})
        script = self.fake.find("SieveSystemScript", name=suppression.SCRIPT_NAME)
        self.assertIn(f'reject "{suppression.REPLY}"', script["contents"])
        self.assertEqual(script["contents"], script["contents"].strip())  # as Stalwart stores it
        rule = self.fake.singletons["MtaStageRcpt"]["script"]["match"]["0"]
        self.assertEqual(rule["then"], f"'{suppression.SCRIPT_NAME}'")
        self.assertIn("!is_empty(authenticated_as)", rule["if"])

    def test_an_external_cluster_does_not_enforce_the_list(self) -> None:
        self.addCleanup(self.cluster.db_set, "cluster_type", self.cluster.cluster_type)
        self.cluster.db_set("cluster_type", external.EXTERNAL)
        self.send_usage(bounce("alice@acme.com", "gone@example.net", 1, self.now), token=self.gateway_token)

        self.assertEqual(self.keys(), set())
        objects = {
            op["object"] for op in plan.cluster_plan(frappe.get_doc("Stalwart Cluster", self.cluster.name))
        }
        self.assertFalse(objects & {"SieveSystemScript", "MtaStageRcpt"})

    def test_a_change_queues_one_sync_per_cluster_after_commit(self) -> None:
        frappe.flags.do_not_enqueue = False
        frappe.cache.delete(suppression.pending_key(self.cluster.name))
        callbacks = self.enterContext(patch.object(frappe.db, "after_commit")).add
        enqueue = self.enterContext(patch.object(frappe, "enqueue"))

        for email in ("a@example.net", "b@example.net"):
            frappe.get_doc(
                {"doctype": "Mail Suppression", "tenant": self.tenant.name, "email": email}
            ).insert()
        self.assertEqual(self.keys(), set())  # nothing reaches the cluster before commit
        for (callback,), _kwargs in callbacks.call_args_list:
            callback()

        enqueue.assert_called_once_with(suppression.sync_job, cluster=self.cluster.name, queue="long")
        frappe.cache.delete(suppression.pending_key(self.cluster.name))


class TestBounceLimit(SuppressionTestCase):
    """Mailroom Settings' Hard Bounces Before Suppression: below it an address is only watched."""

    def setUp(self) -> None:
        super().setUp()
        configure_settings(bounces_before_suppression=2)
        self.addCleanup(configure_settings, bounces_before_suppression=1)

    def bounce(self, queue_id: int) -> None:
        self.send_usage(
            bounce("alice@acme.com", "gone@example.net", queue_id, self.now), token=self.gateway_token
        )
        frappe.set_user("Administrator")

    def listed(self) -> list[tuple]:
        self.act_as(self.tenant)
        items = suppressions.list_suppressions()["items"]
        frappe.set_user("Administrator")
        return [(item["email"], item["bounce_count"], item["is_suppressed"]) for item in items]

    def test_an_address_is_refused_once_its_bounces_reach_the_limit(self) -> None:
        self.bounce(1)
        self.assertEqual(self.listed(), [("gone@example.net", 1, False)])
        self.assertEqual((self.keys(), self.domain_keys()), (set(), {}))

        self.bounce(2)
        self.assertEqual(self.listed(), [("gone@example.net", 2, True)])
        self.assertEqual(self.keys(), {self.key("gone@example.net")})
        self.assertEqual(self.domain_keys(), {"acme.com": self.tenant.name})

    def test_a_new_limit_changes_what_the_cluster_refuses(self) -> None:
        self.bounce(1)
        configure_settings(bounces_before_suppression=1)
        self.assertEqual(self.keys(), {self.key("gone@example.net")})

        configure_settings(bounces_before_suppression=3)
        self.assertEqual((self.keys(), self.domain_keys()), (set(), {}))

    def test_the_limit_is_at_least_one(self) -> None:
        self.assertRaisesRegex(
            frappe.ValidationError, "at least 1", configure_settings, bounces_before_suppression=0
        )
