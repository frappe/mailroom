from contextlib import contextmanager
from unittest.mock import patch

import frappe
import requests

from mailroom.mail_service.cluster.plan import DISABLED_ROLE_DESCRIPTION
from mailroom.mail_service.stalwart import forget_sessions
from mailroom.mail_service.tenancy.account_credentials import SITE_LOGIN
from mailroom.mail_service.tenancy.cluster_move import move_tenant
from mailroom.mail_service.tests.fake_stalwart import FakeAdapter, FakeStalwart
from mailroom.mail_service.tests.fixtures import activate_cluster, make_cluster
from mailroom.mail_service.tests.test_tenancy import TenancyTestCase
from mailroom.tests.fixtures import ROOT_DOMAIN

HASH = "$argon2id$v=19$m=19456,t=2,p=1$c2FsdHNhbHQ$aGFzaGhhc2hoYXNoaGFzaA"


class TestClusterMove(TenancyTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.target = activate_cluster(make_cluster("bom-1", hostname=f"mail.bom.{ROOT_DOMAIN}"))
        self.target_fake = FakeStalwart(
            base_url=self.target.base_url, admin_password=self.target.get_password("admin_password")
        )
        self.target_fake.add_token("test-token")
        self.target_fake._add(
            "Role", {"description": DISABLED_ROLE_DESCRIPTION, "enabledPermissions": {"emailReceive": True}}
        )
        forget_sessions(self.target)
        self.domain = self.make_domain()

    @contextmanager
    def both_clusters(self):
        adapters = [(f.base_url, FakeAdapter(f)) for f in (self.fake, self.target_fake)]

        def factory() -> requests.Session:
            session = requests.Session()
            for base_url, adapter in adapters:
                session.mount(base_url, adapter)
            return session

        with patch("mailroom.mail_service.stalwart.connection.http_session_factory", factory):
            yield

    def set_source_secret(self, account, secret: str) -> None:
        self.fake.objects["Account"][account.stalwart_id]["credentials"] = {
            "0": {"@type": "Password", "secret": secret}
        }

    def move(self) -> dict:
        with self.both_clusters():
            return move_tenant(self.tenant.name, self.target.name)

    def test_moves_domains_and_accounts_keeping_the_password_hash(self) -> None:
        account = self.make_account("ann@acme.com")
        disabled = self.make_account("bob@acme.com", enabled=0)
        for each in (account, disabled):
            self.set_source_secret(each, HASH)
        old_domain_id, old_account_id = self.domain.stalwart_id, account.stalwart_id

        report = self.move()

        self.assertEqual(
            frappe.db.get_value("Mail Tenant", self.tenant.name, "stalwart_cluster"), self.target.name
        )
        domain = frappe.get_doc("Mail Domain", self.domain.name)
        self.assertEqual(domain.cluster, self.target.name)
        self.assertIn(domain.stalwart_id, self.target_fake.objects["Domain"])
        spf = [row.value for row in domain.dns_rows() if row.category == "SPF"]
        self.assertIn(f"include:spf.{self.target.default_domain}", spf[0])

        account.reload()
        self.assertEqual(account.cluster, self.target.name)
        moved = self.target_fake.objects["Account"][account.stalwart_id]
        self.assertEqual(moved["credentials"]["0"]["secret"], HASH)
        self.assertEqual(
            frappe.db.get_value("Mail Send Limit", account.send_limit, "cluster"), self.target.name
        )
        self.assertFalse(account.app_passwords)
        self.assertEqual(report["needs_new_login"], ["ann@acme.com", "bob@acme.com"])

        disabled.reload()
        role_ids = self.target_fake.objects["Account"][disabled.stalwart_id]["roles"].get("roleIds") or {}
        self.assertEqual(len(role_ids), 1)

        self.assertIn(old_account_id, self.fake.objects["Account"])  # the source goes only on commit
        with self.both_clusters():
            frappe.db.after_commit.run()
        self.assertNotIn(old_account_id, self.fake.objects["Account"])
        self.assertNotIn(old_domain_id, self.fake.objects["Domain"])

        with self.both_clusters():
            self.assertTrue(account.mint_app_password())  # the site's new login comes from the target
        self.assertEqual([row.description for row in account.app_passwords], [SITE_LOGIN])
        stored = self.target_fake.objects[f"AppPassword:{account.stalwart_id}"]
        self.assertEqual([c["description"] for c in stored.values()], [SITE_LOGIN])

    def test_a_masked_password_stops_the_move_before_anything_changes(self) -> None:
        account = self.make_account("ann@acme.com")
        self.set_source_secret(account, "****")

        with self.assertRaisesRegex(frappe.ValidationError, "STALWART_INCLUDE_SECRETS"):
            self.move()

        self.assertFalse(self.target_fake.objects["Domain"])
        self.assertEqual(
            frappe.db.get_value("Mail Tenant", self.tenant.name, "stalwart_cluster"), self.cluster.name
        )

    def test_a_failure_on_the_target_removes_what_it_got(self) -> None:
        account = self.make_account("ann@acme.com")
        self.set_source_secret(account, HASH)

        with patch(
            "mailroom.mail_service.doctype.mail_account.mail_account.MailAccount.push_send_limit"
        ) as push:
            push.side_effect = RuntimeError("throttle refused")
            with self.assertRaisesRegex(RuntimeError, "throttle refused"):
                self.move()

        self.assertFalse(self.target_fake.objects["Domain"])
        self.assertFalse([a for a in self.target_fake.all("Account") if a.get("name") == "ann"])
        self.assertIn(account.stalwart_id, self.fake.objects["Account"])

    def test_groups_and_lists_keep_a_tenant_where_it_is(self) -> None:
        frappe.get_doc(
            {"doctype": "Mail Group", "email": "team@acme.com", "tenant": self.tenant.name}
        ).insert()

        with self.assertRaisesRegex(frappe.ValidationError, "only accounts can move"):
            self.move()
