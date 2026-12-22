"""A tenant's status reaches the cluster: a role on its accounts and groups, no recipients on its
mailing lists, and nothing new while it is not Active."""

from unittest.mock import patch

import frappe

from mailroom.mail_service.cluster.plan import DISABLED_ROLE_DESCRIPTION, STATUS_ROLES
from mailroom.mail_service.tenancy import status_sync
from mailroom.mail_service.tests.test_tenancy import TenancyTestCase
from mailroom.patches import suspend_disabled_tenants

RECIPIENTS = {"alice@acme.com": True, "reader@example.net": True}


class TestTenantStatus(TenancyTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.make_domain()
        self.alice = self.make_account("alice@acme.com")
        self.bob = self.make_account("bob@acme.com", enabled=0)
        self.team = self.make("Mail Group", "team@acme.com")
        # The tests of a class share one transaction, and tearDown leaves a deleted list's rows.
        frappe.db.delete("Mailing List Recipient", {"mailing_list": "news@acme.com"})
        self.news = self.make("Mailing List", "news@acme.com")
        self.news.add_recipients(list(RECIPIENTS))

    def make(self, doctype: str, email: str):
        return frappe.get_doc({"doctype": doctype, "email": email, "tenant": self.tenant.name}).insert()

    def roles(self, doc) -> dict:
        return self.fake.get("Account", doc.stalwart_id)["roles"]

    def role(self, description: str) -> dict:
        return {"@type": "Custom", "roleIds": {self.fake.find("Role", description=description)["id"]: True}}

    def recipients(self) -> dict:
        return self.fake.get("MailingList", self.news.stalwart_id)["recipients"]

    def cluster_status(self) -> str | None:
        return frappe.db.get_value("Mail Tenant", self.tenant.name, "cluster_status")

    def test_a_suspended_tenant_loses_sign_in_sending_and_receiving_until_it_resumes(self) -> None:
        self.tenant.set_suspended()

        # The sync made the role, which the cluster was never pushed: it grants nothing.
        suspended = self.fake.find("Role", description=STATUS_ROLES["Suspended"])
        self.assertEqual(suspended["enabledPermissions"], {})
        for doc in (self.alice, self.bob, self.team):
            self.assertEqual(self.roles(doc), self.role(STATUS_ROLES["Suspended"]))
        self.assertEqual(self.recipients(), {})
        self.assertFalse(self.fake.find("Domain", name="acme.com")["enable"])
        self.assertEqual(self.cluster_status(), "Suspended")

        self.tenant.set_active()
        self.assertEqual(self.roles(self.alice), {"@type": "User"})
        self.assertEqual(self.roles(self.bob), self.role(DISABLED_ROLE_DESCRIPTION))  # as it was
        self.assertEqual(self.roles(self.team), {"@type": "Default"})
        self.assertEqual(self.recipients(), RECIPIENTS)
        self.assertTrue(self.fake.find("Domain", name="acme.com")["enable"])
        self.assertEqual(self.cluster_status(), "Active")

    def test_a_suspension_cancels_the_tenant_s_queued_mail_alone(self) -> None:
        queued = {"q1": "alice@acme.com", "q2": "Bob@ACME.com", "q3": "carol@acme.com.example.net"}
        self.fake.objects["QueuedMessage"].update(
            {id: {"id": id, "returnPath": sender} for id, sender in queued.items()}
        )

        self.tenant.set_suspended()
        self.assertEqual(list(self.fake.objects["QueuedMessage"]), ["q3"])

        self.fake.objects["QueuedMessage"]["q4"] = {"id": "q4", "returnPath": "alice@acme.com"}
        self.tenant.set_active()
        self.assertEqual(list(self.fake.objects["QueuedMessage"]), ["q3", "q4"])

    def test_every_account_and_group_goes_in_one_update(self) -> None:
        calls = len(self.fake.calls)
        self.tenant.set_suspended()
        updates = [call for call in self.fake.calls[calls:] if call[0] == "x:Account/set"]
        self.assertEqual(len(updates), 1)

    def test_the_status_is_set_on_the_form_and_archived_is_final(self) -> None:
        tenant = frappe.get_doc("Mail Tenant", self.tenant.name)
        tenant.status = "Suspended"
        tenant.save()
        self.assertEqual(self.roles(self.alice), self.role(STATUS_ROLES["Suspended"]))
        self.assertTrue(tenant.to_api()["enabled"])  # the secret still signs in, to be told of the suspension

        tenant.status = "Archived"
        tenant.save()
        self.assertEqual(self.roles(self.alice), self.role(STATUS_ROLES["Archived"]))
        self.assertEqual(self.roles(self.team), self.role(STATUS_ROLES["Archived"]))
        self.assertEqual((tenant.to_api()["enabled"], bool(tenant.archived_at)), (False, True))
        self.assertEqual(self.cluster_status(), "Archived")

        for status in ("Active", "Suspended"):
            tenant.reload()
            tenant.status = status
            self.assertRaisesRegex(frappe.ValidationError, "archived", tenant.save)

    def test_a_tenant_that_is_not_active_takes_nothing_new(self) -> None:
        self.tenant.set_suspended()
        for doctype, email in (
            ("Mail Account", "carol@acme.com"),
            ("Mail Group", "ops@acme.com"),
            ("Mailing List", "all@acme.com"),
        ):
            with self.subTest(doctype):
                self.assertRaisesRegex(frappe.ValidationError, "is suspended", self.make, doctype, email)
        self.assertRaisesRegex(frappe.ValidationError, "is suspended", self.make_domain, "more.com")

        self.tenant.set_active()
        self.make("Mail Group", "ops@acme.com")

    def test_a_change_under_a_suspended_tenant_waits_for_it_to_resume(self) -> None:
        self.tenant.set_suspended()
        self.bob.reload()
        self.bob.set_enabled(True)
        self.assertEqual(self.roles(self.bob), self.role(STATUS_ROLES["Suspended"]))
        self.news.add_recipients(["new@example.net"])
        self.assertEqual(self.recipients(), {})

        self.tenant.set_active()
        self.assertEqual(self.roles(self.bob), {"@type": "User"})
        self.assertEqual(self.recipients(), {**RECIPIENTS, "new@example.net": True})

    def test_a_sync_that_did_not_run_is_run_again(self) -> None:
        with patch.object(status_sync, "queue_sync"):  # the job is lost, or failed
            self.tenant.set_suspended()
        self.assertEqual(self.roles(self.alice), {"@type": "User"})
        self.assertIsNone(self.cluster_status())

        other = frappe.get_doc(
            {"doctype": "Mail Tenant", "title": "calm.frappe.test", "stalwart_cluster": self.cluster.name}
        ).insert()
        with patch.object(status_sync, "sync_tenant", wraps=status_sync.sync_tenant) as sync_tenant:
            status_sync.sync_pending_tenants()
        synced = [call.args[0] for call in sync_tenant.call_args_list]
        self.assertIn(self.tenant.name, synced)
        self.assertNotIn(other.name, synced)  # Active, and the cluster was never told otherwise
        self.assertEqual(self.roles(self.alice), self.role(STATUS_ROLES["Suspended"]))
        self.assertEqual(self.cluster_status(), "Suspended")

    def test_the_patch_suspends_an_active_tenant_that_was_disabled(self) -> None:
        if not frappe.db.has_column("Mail Tenant", "enabled"):
            self.skipTest("a site made after the field went has no column for the patch to read")
        other = frappe.get_doc(
            {"doctype": "Mail Tenant", "title": "calm.frappe.test", "stalwart_cluster": self.cluster.name}
        ).insert()
        frappe.db.sql("update `tabMail Tenant` set enabled = 0 where name = %s", self.tenant.name)
        suspend_disabled_tenants.execute()
        statuses = [
            frappe.db.get_value("Mail Tenant", name, "status") for name in (self.tenant.name, other.name)
        ]
        self.assertEqual(statuses, ["Suspended", "Active"])

        status_sync.sync_pending_tenants()
        self.assertEqual(self.roles(self.alice), self.role(STATUS_ROLES["Suspended"]))
        self.assertEqual(self.cluster_status(), "Suspended")
