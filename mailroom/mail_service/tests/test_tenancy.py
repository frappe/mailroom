from unittest.mock import patch
from uuid import UUID

import frappe
from frappe.api.v2 import document_list
from frappe.database import get_db
from frappe.query_builder import Table
from frappe.tests import IntegrationTestCase

from mailroom.mail_service.cluster import old_names
from mailroom.mail_service.cluster.plan import DISABLED_ROLE_DESCRIPTION
from mailroom.mail_service.stalwart import forget_sessions
from mailroom.mail_service.stalwart.credentials import AppPasswordService
from mailroom.mail_service.stalwart.errors import StalwartRejectedError, StalwartUnavailableError
from mailroom.mail_service.tenancy import sync
from mailroom.mail_service.tenancy.addresses import get_tenant_domain
from mailroom.mail_service.tenancy.permissions import get_tenant_user
from mailroom.mail_service.tenancy.placement import pick_cluster
from mailroom.mail_service.tests.fake_stalwart import FakeError, FakeStalwart
from mailroom.mail_service.tests.fixtures import (
    activate_cluster,
    clear_request_cache,
    configure_settings,
    make_cluster,
    make_tenant,
    make_zone,
    no_cluster_to_place_on,
    resolved_domain_records,
    tenant_request,
)
from mailroom.tests.fixtures import ROOT_DOMAIN
from mailroom.utils import clear_config_cache, user_context


def plant_site_login(stored: dict) -> str:
    """An app password an earlier Mailroom minted as the tenant's login, held only by the cluster."""

    stored["ap-site-login"] = {
        "id": "ap-site-login",
        "description": "Suite Cloud",
        "createdAt": "2026-01-01T00:00:00Z",
    }
    return "ap-site-login"


class TenancyTestCase(IntegrationTestCase):
    """A cluster, a fake Stalwart behind it and a site; directory docs push to the fake."""

    def setUp(self) -> None:
        frappe.flags.do_not_enqueue = True
        configure_settings()
        self.cluster = activate_cluster(make_cluster())
        self.fake = FakeStalwart(
            base_url=self.cluster.base_url, admin_password=self.cluster.get_password("admin_password")
        )
        self.fake.add_token("test-token")
        # What the cluster plan sets at bootstrap: MX records point at the ingress hostname.
        self.fake.singletons["SystemSettings"] = {
            "mailExchangers": {"0": {"hostname": self.cluster.hostname, "priority": 10}}
        }
        self.fake._add(
            "Role", {"description": DISABLED_ROLE_DESCRIPTION, "enabledPermissions": {"emailReceive": True}}
        )
        self._install = self.fake.install()
        self._install.__enter__()
        self.addCleanup(self._install.__exit__, None, None, None)
        # Credentials a test creates live in this fake; the class's final rollback would try to
        # revoke them after it is gone, and log each failure.
        self.addCleanup(frappe.db.after_rollback.reset)
        forget_sessions(self.cluster)
        clear_request_cache()
        self.tenant = make_tenant(self.cluster)

    def tearDown(self) -> None:
        # Only the fixture sites: the dev site holds real accounts, and deleting those even
        # inside the rolled-back transaction serialises each one, which asks the live cluster.
        tenants = frappe.get_all("Mail Tenant", {"title": ["like", "%.frappe.test"]}, pluck="name")
        for doctype in ("Mail Account", "Mail Group", "Mailing List", "Mail Domain"):
            for name in frappe.get_all(doctype, {"tenant": ["in", tenants]}, pluck="name"):
                frappe.delete_doc(doctype, name, force=True, ignore_permissions=True, ignore_on_trash=True)
        frappe.flags.do_not_enqueue = False

    def make_domain(self, name: str = "acme.com", **fields):
        # Verified unless a test says otherwise: only a live domain takes accounts, groups and lists.
        fields.setdefault("is_verified", 1)
        domain = frappe.get_doc(
            {"doctype": "Mail Domain", "domain_name": name, "tenant": self.tenant.name, **fields}
        )
        domain.insert()
        return domain

    def make_account(self, email: str, password: str = "secret-pw", disk_quota_gb=None, **fields):
        account = frappe.get_doc(
            {"doctype": "Mail Account", "email": email, "tenant": self.tenant.name, **fields}
        )
        if disk_quota_gb is not None:
            account.set_disk_quota_gb(disk_quota_gb)
        account.flags.password = password
        account.insert()
        return account


class TestMailTenant(TenancyTestCase):
    def test_site_gets_credentials(self) -> None:
        self.assertEqual(UUID(self.tenant.name).version, 7)
        self.assertEqual(len(self.tenant.new_secret), 40)
        self.assertEqual(self.tenant.get_password("secret"), self.tenant.new_secret)
        self.assertIsNone(self.tenant.contact_email)
        self.assertEqual(self.tenant.status, "Active")
        self.assertEqual(self.tenant.to_api()["jmap_url"], self.cluster.base_url)

    def test_the_tenant_user_has_the_tenant_role_and_keeps_it(self) -> None:
        plain = frappe.get_doc(
            {"doctype": "User", "email": "plain@frappe.test", "first_name": "Plain", "send_welcome_email": 0}
        ).insert()
        for user, reason in ((plain.name, "needs the Mail Tenant role"), ("Administrator", "is an operator")):
            settings = frappe.get_single("Mailroom Settings")
            settings.tenant_user = user
            self.assertRaisesRegex(frappe.ValidationError, reason, settings.save)
        settings = frappe.get_single("Mailroom Settings")
        settings.tenant_user = None
        self.assertRaises(frappe.MandatoryError, settings.save)

        user = frappe.get_doc("User", get_tenant_user())
        user.set("roles", [])
        self.assertRaisesRegex(frappe.ValidationError, "must keep", user.save)

    def test_a_tenant_s_requests_reach_only_its_own_documents(self) -> None:
        mine = self.make_domain()
        other = make_tenant(self.cluster, "other.frappe.test")
        theirs = frappe.get_doc(
            {"doctype": "Mail Domain", "domain_name": "other.com", "tenant": other.name, "is_verified": 1}
        ).insert()

        # Outside a tenant's request, the Tenant User reaches nothing.
        with user_context(get_tenant_user()):
            self.assertEqual(frappe.get_list("Mail Domain", pluck="name"), [])
            self.assertEqual(frappe.get_list("Mail Tenant", pluck="name"), [])
            self.assertFalse(frappe.has_permission("Mail Domain", "read", mine))
            self.assertFalse(frappe.has_permission("Mail Tenant", "read", self.tenant))

        with tenant_request(self.tenant):
            self.assertEqual(frappe.get_list("Mail Domain", pluck="name"), [mine.name])
            self.assertTrue(frappe.has_permission("Mail Domain", "write", mine))
            self.assertFalse(frappe.has_permission("Mail Domain", "read", theirs))
            self.assertEqual(frappe.get_list("Mail Tenant", pluck="name"), [self.tenant.name])
            self.assertFalse(frappe.has_permission("Mail Tenant", "read", other))
            # Level 0 holds what a tenant may change about itself; the rest is the operator's.
            tenant = frappe.get_doc("Mail Tenant", self.tenant.name)
            tenant.title, tenant.max_domains = "renamed.frappe.test", 99  # the suffix keeps tearDown's eye
            tenant.save()
            self.assertEqual((tenant.title, tenant.max_domains), ("renamed.frappe.test", 0))

    def test_only_operators_add_a_domain_in_the_tenant_mail_zone(self) -> None:
        zone = make_zone("tenants.test", is_default=0)
        frappe.db.set_single_value("Mailroom Settings", "tenant_mail_zone", zone.name)
        self.addCleanup(clear_config_cache)
        self.addCleanup(frappe.db.set_single_value, "Mailroom Settings", "tenant_mail_zone", None)
        clear_config_cache()
        domain = {
            "doctype": "Mail Domain",
            "domain_name": "acme.tenants.test",
            "tenant": self.tenant.name,
            "hosted": 1,
        }
        with tenant_request(self.tenant):
            self.assertRaisesRegex(
                frappe.PermissionError, "Only operators and clients", frappe.get_doc(domain).insert
            )
        self.assertTrue(frappe.get_doc(domain).insert().hosted)

    def test_a_tenant_goes_to_its_mail_region_s_cluster_or_the_default(self) -> None:
        self.cluster.db_set("is_default", 1)
        self.assertEqual(pick_cluster(self.cluster.region), self.cluster.name)
        self.assertEqual(pick_cluster("elsewhere"), pick_cluster())
        self.assertEqual(pick_cluster(), frappe.db.get_value("Stalwart Cluster", {"is_default": 1}))

    def test_site_needs_an_active_cluster(self) -> None:
        self.cluster.db_set("status", "Pending")
        frappe.clear_document_cache("Stalwart Cluster", self.cluster.name)
        tenant = frappe.get_doc(
            {
                "doctype": "Mail Tenant",
                "title": "other.frappe.test",
                "stalwart_cluster": self.cluster.name,
            }
        )
        self.assertRaisesRegex(frappe.ValidationError, "not active", tenant.insert)

    def test_a_tenant_always_has_a_cluster(self) -> None:
        tenant = frappe.get_doc({"doctype": "Mail Tenant", "title": "other.frappe.test"})
        with no_cluster_to_place_on():
            self.assertRaises(frappe.MandatoryError, tenant.insert)

        # One that names none goes to the default cluster.
        self.cluster.db_set("is_default", 1)
        tenant.insert()
        self.assertEqual(tenant.stalwart_cluster, self.cluster.name)
        tenant.stalwart_cluster = None
        self.assertRaises(frappe.MandatoryError, tenant.save)

        # Fixed as soon as something of the tenant exists.
        tenant.reload()
        frappe.get_doc(
            {"doctype": "Mail Domain", "domain_name": "other.com", "tenant": tenant.name, "is_verified": 1}
        ).insert()
        tenant.stalwart_cluster = activate_cluster(make_cluster("del-1", "mail.del.example.test")).name
        self.assertRaisesRegex(frappe.ValidationError, "cannot be changed", tenant.save)

    def test_rotate_suspend_archive(self) -> None:
        old = self.tenant.get_password("secret")
        new = self.tenant.rotate_secret()
        self.assertNotEqual(old, new)
        self.assertEqual(self.tenant.get_password("secret"), new)

        self.tenant.suspend()
        self.assertEqual(frappe.db.get_value("Mail Tenant", self.tenant.name, "status"), "Suspended")
        self.tenant.resume()
        self.assertEqual(frappe.db.get_value("Mail Tenant", self.tenant.name, "status"), "Active")

        self.make_domain()
        self.make_account("a@acme.com")
        self.tenant.archive(delete_data=True)
        self.assertEqual(frappe.db.get_value("Mail Tenant", self.tenant.name, "status"), "Archived")
        self.assertFalse(frappe.db.exists("Mail Domain", "acme.com"))
        self.assertEqual(self.fake.all("Domain"), [])
        self.assertEqual([a for a in self.fake.all("Account") if a["name"] != "admin"], [])


class TestMailDomain(TenancyTestCase):
    def test_domain_is_created_on_stalwart_with_dns_records(self) -> None:
        sent = {"record_type": "TXT", "host": "@", "value": "v=spf1 -all", "category": "SPF"}
        domain = self.make_domain(is_verified=0, authentication_records=[sent])

        live = self.fake.find("Domain", name="acme.com")
        self.assertEqual(domain.stalwart_id, live["id"])
        # RSA only unless the setting opts into Ed25519: many receivers ignore Ed25519 signatures.
        # Stalwart generates and holds the key, under a fixed selector, and never rotates it.
        self.assertEqual(live["dkimManagement"]["algorithms"], {"Dkim1RsaSha256": True})
        self.assertEqual(live["dkimManagement"]["selectorTemplate"], "frappemail-{algorithm}")
        self.assertGreater(live["dkimManagement"]["rotateAfter"], 50 * 365 * 24 * 60 * 60 * 1000)
        self.assertEqual(live["dnsManagement"], {"@type": "Manual"})
        self.assertEqual(live["reportAddressUri"], "mailto:postmaster@acme.com")

        # Rows land in the table of their group; authentication rows are the mandatory ones.
        auth = [(r.category, r.host, r.is_mandatory) for r in domain.authentication_records]
        self.assertEqual(
            auth, [("SPF", "@", 1), ("DKIM", "frappemail-rsa._domainkey", 1), ("DMARC", "_dmarc", 1)]
        )
        spf = domain.authentication_records[0]
        self.assertEqual(spf.value, f"v=spf1 include:spf.{self.cluster.default_domain} -all")
        mx = domain.routing_records[0]
        self.assertEqual(
            (mx.category, mx.value, mx.priority, mx.fqdn), ("MX", self.cluster.hostname, 10, "acme.com")
        )
        self.assertEqual(mx.is_mandatory, 0)
        self.assertEqual([r.category for r in domain.transport_security_records], ["TLS-RPT"])
        srv = next(r for r in domain.discovery_records if r.host == "_imaps._tcp")
        self.assertEqual((srv.priority, srv.weight, srv.port, srv.value), (0, 1, 993, self.cluster.hostname))
        # Resolvers answer SRV with all four fields, so that is what verification compares against.
        self.assertEqual(domain.expected_value(srv), f"0 1 993 {self.cluster.hostname}")
        self.assertEqual(domain.autoconfig_records, [])  # certificate-bound: opt-in
        api = domain.to_api()
        self.assertEqual(
            [g["key"] for g in api["dns_record_groups"]][:2], ["authentication_records", "routing_records"]
        )
        self.assertEqual(api["dns_records"][0]["group"], "authentication_records")
        self.assertFalse(domain.is_verified)
        # Stored as built from the zone; a row sent with the domain does not survive.
        stored = frappe.get_doc("Mail Domain", "acme.com")
        self.assertEqual(
            [(r.category, r.host, r.value) for r in stored.dns_rows()],
            [(r.category, r.host, r.value) for r in domain.dns_rows()],
        )
        self.assertEqual(stored.dns_zone_file, domain.dns_zone_file)
        self.assertIsNotNone(stored.last_refreshed_at)

    def test_adoption_knows_a_disabled_account_by_the_old_role(self) -> None:
        from mailroom.mail_service.tenancy.adopt import adopt_directory

        role = self.fake.find("Role", description=DISABLED_ROLE_DESCRIPTION)["id"]
        self.fake.objects["Role"][role]["description"] = old_names.ROLE_DESCRIPTION
        domain = self.fake._add("Domain", {"name": "legacy.com", "enable": True})
        roles = {"@type": "Custom", "roleIds": {role: True}}
        self.fake._add("Account", {"@type": "User", "name": "bob", "domainId": domain, "roles": roles})
        adopt_directory(self.tenant.name)
        self.assertEqual(frappe.db.get_value("Mail Account", "bob@legacy.com", "enabled"), 0)

    def test_adoption_records_what_the_cluster_holds_without_pushing(self) -> None:
        from mailroom.mail_service.tenancy.adopt import adopt_directory

        gb = 1024**3
        domain_id = self.fake._add(
            "Domain",
            {
                "name": "legacy.com",
                "isEnabled": True,
                "description": "Legacy",
                "subAddressing": {"@type": "Disabled"},
                "allowRelaying": True,
                "catchAllAddress": "inbox@legacy.com",
            },
        )
        self.fake._add(
            "DkimSignature", {"domainId": domain_id, "selector": "v1-rsa-20260101", "stage": "active"}
        )
        group_id = self.fake._add(
            "Account",
            {
                "@type": "Group",
                "name": "team",
                "domainId": domain_id,
                "description": "Team",
                "quotas": {"maxDiskQuota": 2 * gb},
                "aliases": {"0": {"name": "crew", "domainId": domain_id, "enabled": True}},
                # Set by hand on the old server, as on bob below.
                "permissions": {
                    "@type": "Merge",
                    "enabledPermissions": {},
                    "disabledPermissions": {"emailReceive": True},
                },
            },
        )
        disabled_role = self.fake.find("Role", description=DISABLED_ROLE_DESCRIPTION)["id"]
        self.fake._add(
            "Account",
            {
                "@type": "User",
                "name": "alice",
                "domainId": domain_id,
                "description": "Alice",
                "locale": "de-DE",
                "timeZone": "Europe/Berlin",
                "quotas": {"maxDiskQuota": gb, "maxEmails": 500},
                "aliases": {
                    "0": {"name": "ally", "domainId": domain_id, "enabled": False, "description": "old"}
                },
                "memberGroupIds": {group_id: True},
                "roles": {"@type": "User"},
            },
        )
        self.fake._add(
            "Account",
            {
                "@type": "User",
                "name": "bob",
                "domainId": domain_id,
                "roles": {"@type": "Custom", "roleIds": {disabled_role: True}},
                # Set by hand on the old server: "Email: Receive emails" under disabled permissions.
                "permissions": {
                    "@type": "Merge",
                    "enabledPermissions": {},
                    "disabledPermissions": {"emailReceive": True},
                },
            },
        )
        self.fake._add("Account", {"@type": "User", "name": "admin", "roles": {"@type": "Admin"}})
        self.fake._add(
            "MailingList",
            {
                "name": "all",
                "domainId": domain_id,
                "recipients": {"alice@legacy.com": True, "ext@example.org": True},
            },
        )

        calls = len(self.fake.calls)
        report = adopt_directory(self.tenant.name)

        self.assertEqual(
            report["adopted"],
            {
                "Mail Domain": ["legacy.com"],
                "Mail Group": ["team@legacy.com"],
                "Mail Account": ["alice@legacy.com", "bob@legacy.com"],
                "Mailing List": ["all@legacy.com"],
            },
        )
        self.assertEqual(report["skipped"], {})
        # Reads only: the cluster already has everything.
        self.assertEqual([c[0] for c in self.fake.calls[calls:] if c[0].endswith("/set")], [])

        domain = frappe.get_doc("Mail Domain", "legacy.com")
        self.assertEqual(
            (
                domain.stalwart_id,
                domain.enabled,
                domain.is_verified,
                domain.sub_addressing,
                domain.allow_relaying,
            ),
            (domain_id, 1, 1, 0, 1),
        )
        self.assertEqual(domain.catch_all_address, "inbox@legacy.com")
        self.assertTrue(domain.authentication_records)  # the published zone was read in
        group = frappe.get_doc("Mail Group", "team@legacy.com")
        self.assertEqual(
            (group.stalwart_id, group.disk_quota_bytes(), group.disable_receiving), (group_id, 2 * gb, 1)
        )
        self.assertEqual([a.alias_email for a in group.aliases], ["crew@legacy.com"])
        alice = frappe.get_doc("Mail Account", "alice@legacy.com")
        self.assertEqual(
            (alice.display_name, alice.locale, alice.time_zone, alice.enabled, alice.disable_receiving),
            ("Alice", "de-DE", "Europe/Berlin", 1, 0),
        )
        self.assertEqual(alice.quota_map(), {"maxDiskQuota": gb, "maxEmails": 500})
        self.assertEqual(
            [(a.alias_email, a.enabled, a.description) for a in alice.aliases],
            [("ally@legacy.com", 0, "old")],
        )
        self.assertEqual([g.group for g in alice.groups], ["team@legacy.com"])
        bob = frappe.get_doc("Mail Account", "bob@legacy.com")
        # Bob had no quota on the old server, and nothing hands him one.
        self.assertEqual((bob.enabled, bob.disable_receiving, bob.quota_map()), (0, 1, {}))
        self.assertEqual(
            frappe.get_doc("Mailing List", "all@legacy.com").recipient_emails(),
            ["alice@legacy.com", "ext@example.org"],
        )
        self.assertFalse(frappe.db.exists("Mail Account", "admin@legacy.com"))

        # A second run finds everything already recorded.
        again = adopt_directory(self.tenant.name)
        self.assertEqual(again["adopted"], {})
        self.assertEqual(
            {dt: [r[0] for r in rows] for dt, rows in again["skipped"].items()},
            {
                "Mail Domain": ["legacy.com"],
                "Mail Group": ["team@legacy.com"],
                "Mail Account": ["alice@legacy.com", "bob@legacy.com"],
                "Mailing List": ["all@legacy.com"],
            },
        )
        self.assertTrue(
            all(reason == "already exists" for rows in again["skipped"].values() for _, reason in rows)
        )

        # A cluster shared with another site cannot be adopted: nothing says whose objects they are.
        make_tenant(self.cluster, "other.frappe.test")
        self.assertRaisesRegex(frappe.ValidationError, "also serves", adopt_directory, self.tenant.name)

    def test_mail_never_routes_into_another_sites_domain(self) -> None:
        domain = self.make_domain()
        other = make_tenant(self.cluster, "other.frappe.test")
        theirs = frappe.get_doc(
            {"doctype": "Mail Domain", "domain_name": "other.com", "tenant": other.name, "is_verified": 1}
        )
        theirs.insert()

        mailing_list = frappe.get_doc(
            {"doctype": "Mailing List", "email": "all@acme.com", "tenant": self.tenant.name}
        )
        mailing_list.insert()
        # External addresses and the site's own are fine; an address under another site's domain is not.
        self.assertEqual(mailing_list.add_recipients(["ext@example.org"]), ["ext@example.org"])
        self.assertRaisesRegex(
            frappe.DoesNotExistError,
            "not available",
            mailing_list.add_recipients,
            ["ceo@other.com", "x@example.org"],
        )
        self.assertEqual(mailing_list.recipient_emails(), ["ext@example.org"])
        row = frappe.get_doc(
            {"doctype": "Mailing List Recipient", "mailing_list": mailing_list.name, "email": "hr@other.com"}
        )
        self.assertRaisesRegex(frappe.DoesNotExistError, "not available", row.insert)

        domain.catch_all_address = "inbox@other.com"
        self.assertRaisesRegex(frappe.DoesNotExistError, "not available", domain.save)
        domain.reload()
        domain.catch_all_address = "not an address"
        self.assertRaisesRegex(frappe.ValidationError, "not a valid email", domain.save)
        domain.reload()
        domain.catch_all_address = "Inbox@Acme.com"
        domain.save()
        self.assertEqual(domain.catch_all_address, "inbox@acme.com")

    def test_hourly_refresh_only_touches_domains_that_need_it(self) -> None:
        from mailroom.mail_service.doctype.mail_domain.mail_domain import refresh_rotating_domains

        domain = self.make_domain()
        selectors = sorted(
            r.host.split("._domainkey")[0] for r in domain.authentication_records if r.category == "DKIM"
        )
        self.assertTrue(selectors)

        calls = len(self.fake.calls)
        refresh_rotating_domains()  # every key stored and active: one signatures query, no zone read
        self.assertEqual(
            [c[0] for c in self.fake.calls[calls:]], ["x:DkimSignature/query", "x:DkimSignature/get"]
        )

        # A key that was still generating at creation is missing from the stored rows.
        frappe.db.delete("Mail Domain DNS Record", {"parent": domain.name, "category": "DKIM"})
        refresh_rotating_domains()
        domain.reload()
        restored = sorted(
            r.host.split("._domainkey")[0] for r in domain.authentication_records if r.category == "DKIM"
        )
        self.assertEqual(restored, selectors)

        # A rotation in progress refreshes too.
        signature = self.fake.find("DkimSignature", domainId=domain.stalwart_id)
        signature["stage"] = "retiring"
        calls = len(self.fake.calls)
        refresh_rotating_domains()
        self.assertIn("x:Domain/get", [c[0] for c in self.fake.calls[calls:]])

    def test_domain_updates_push_and_refresh_keeps_verification(self) -> None:
        domain = self.make_domain()
        domain.routing_records[0].is_verified = 1
        domain.save_records()

        domain.description = "Main"
        domain.catch_all_address = "Catch@Acme.com"
        domain.allow_relaying = 1
        domain.publish_client_discovery_records = 1
        domain.save()
        live = self.fake.find("Domain", name="acme.com")
        self.assertEqual(live["description"], "Main")
        self.assertEqual(live["catchAllAddress"], "catch@acme.com")
        self.assertTrue(live["allowRelaying"])  # split delivery for addresses that live elsewhere

        # Turning the discovery flag on lists the certificate-bound records from the stored zone.
        self.assertIn("MTA-STS", [r.category for r in domain.transport_security_records])
        self.assertEqual([r.category for r in domain.autoconfig_records], ["Autoconfig", "Autodiscover"])
        self.assertEqual([r.is_verified for r in domain.routing_records], [1])

        domain.publish_client_discovery_records = 0
        domain.save()
        self.assertEqual([r.category for r in domain.transport_security_records], ["TLS-RPT"])
        self.assertEqual(domain.autoconfig_records, [])
        self.assertEqual([r.is_verified for r in domain.routing_records], [1])

    def test_domain_limits_reserved_names_and_ownership(self) -> None:
        self.tenant.db_set("max_domains", 1)
        frappe.clear_document_cache("Mail Tenant", self.tenant.name)
        self.make_domain()
        self.assertRaisesRegex(frappe.ValidationError, "limit", self.make_domain, "second.com")

        self.tenant.db_set("max_domains", 5)
        frappe.clear_document_cache("Mail Tenant", self.tenant.name)
        self.assertRaisesRegex(
            frappe.ValidationError,
            "belongs to the mail service",
            self.make_domain,
            self.cluster.default_domain,
        )
        self.assertRaisesRegex(frappe.ValidationError, "not a valid domain", self.make_domain, "bad_domain")

        other = make_tenant(self.cluster, "other.frappe.test")
        self.assertRaises(frappe.DoesNotExistError, get_tenant_domain, other.name, "acme.com")

    def test_verified_set_by_hand_goes_live(self) -> None:
        domain = self.make_domain(is_verified=0)
        self.assertFalse(self.fake.find("Domain", name="acme.com")["isEnabled"])

        domain.is_verified = 1
        domain.save()
        self.assertTrue(self.fake.find("Domain", name="acme.com")["isEnabled"])

        domain.is_verified = 0
        domain.save()
        self.assertFalse(self.fake.find("Domain", name="acme.com")["isEnabled"])

    def test_disabling_clears_verification(self) -> None:
        domain = self.make_domain(is_verified=0)
        domain.is_verified = 1
        domain.save()
        self.assertTrue(self.fake.find("Domain", name="acme.com")["isEnabled"])

        domain.enabled = 0
        domain.save()
        self.assertFalse(domain.is_verified)
        self.assertFalse(self.fake.find("Domain", name="acme.com")["isEnabled"])

        # Enabling brings nothing back on its own: the records have to be verified again.
        domain.enabled = 1
        domain.save()
        self.assertFalse(domain.is_verified)
        self.assertFalse(self.fake.find("Domain", name="acme.com")["isEnabled"])

    def test_a_suspended_tenant_has_its_domains_off_until_it_resumes(self) -> None:
        domain = self.make_domain()
        self.make_domain("unproved.com", is_verified=0)
        self.assertTrue(self.fake.find("Domain", name="acme.com")["isEnabled"])

        self.tenant.set_suspended()
        self.assertFalse(self.fake.find("Domain", name="acme.com")["isEnabled"])

        # What the domain has proved stays, and a change saved meanwhile does not switch it on.
        domain.reload()
        domain.description = "Acme"
        domain.save()
        self.assertTrue(domain.is_live())
        self.assertFalse(self.fake.find("Domain", name="acme.com")["isEnabled"])

        self.tenant.set_active()
        self.assertTrue(self.fake.find("Domain", name="acme.com")["isEnabled"])
        self.assertFalse(self.fake.find("Domain", name="unproved.com")["isEnabled"])

        self.tenant.set_archived()
        self.assertFalse(self.fake.find("Domain", name="acme.com")["isEnabled"])

    def test_only_a_live_domain_takes_accounts_groups_and_lists(self) -> None:
        domain = self.make_domain(is_verified=0)
        self.assertRaisesRegex(frappe.ValidationError, "not active", self.make_account, "a@acme.com")
        group = frappe.get_doc({"doctype": "Mail Group", "email": "g@acme.com", "tenant": self.tenant.name})
        self.assertRaisesRegex(frappe.ValidationError, "not active", group.insert)
        mailing_list = frappe.get_doc(
            {"doctype": "Mailing List", "email": "l@acme.com", "tenant": self.tenant.name}
        )
        self.assertRaisesRegex(frappe.ValidationError, "not active", mailing_list.insert)

        domain.is_verified = 1
        domain.save()
        account = self.make_account("a@acme.com")
        # An existing account keeps working on a domain that later goes dark.
        domain.enabled = 0
        domain.save()
        account.display_name = "Still here"
        account.save()
        self.assertRaisesRegex(frappe.ValidationError, "not active", self.make_account, "b@acme.com")

    def test_record_actions_refuse_unsaved_pushed_edits(self) -> None:
        domain = self.make_domain()
        domain.enabled = 0  # edited on the form, not saved
        self.assertRaisesRegex(frappe.ValidationError, "Save the domain", domain.verify_dns_records)
        self.assertRaisesRegex(frappe.ValidationError, "Save the domain", domain.refresh_dns_records)
        self.assertTrue(self.fake.find("Domain", name="acme.com")["isEnabled"])

    def test_domain_goes_live_only_once_verified(self) -> None:
        domain = self.make_domain(is_verified=0)
        self.assertFalse(self.fake.find("Domain", name="acme.com")["isEnabled"])

        for row in domain.dns_rows():
            row.is_verified = 1
        domain.save_records()
        # Simulate a verification pass where every record already resolves.
        with resolved_domain_records(True):
            result = domain.verify_dns_records()

        self.assertTrue(result["is_verified"])
        self.assertTrue(self.fake.find("Domain", name="acme.com")["isEnabled"])

        domain.enabled = 0
        domain.save()
        self.assertFalse(self.fake.find("Domain", name="acme.com")["isEnabled"])

    def test_verification_rule_and_inconclusive_lookups(self) -> None:
        domain = self.make_domain()
        for row in domain.dns_rows():
            row.is_verified = 1
        domain.save_records()

        def resolve(fqdn, type, value):
            return None if "_domainkey" in fqdn else True  # DKIM lookups time out

        module = "mailroom.mail_service.doctype.mail_domain.mail_domain"
        with (
            patch(f"{module}.verify_dns_record", side_effect=resolve),
            patch(f"{module}.verify_spf_record", return_value=True) as spf,
        ):
            result = domain.verify_dns_records()
        # SPF passes on any record that includes the cluster's, not only on the suggested one.
        spf.assert_called_once_with("acme.com", f"spf.{domain.get_cluster().default_domain}")
        self.assertTrue(result["is_verified"])  # DKIM rows kept their verified state
        self.assertEqual(result["inconclusive"], 1)  # the one DKIM row

        # One verified DKIM selector is enough after a rotation adds an unpublished one.
        domain.append(
            "authentication_records",
            {
                "category": "DKIM",
                "record_type": "TXT",
                "host": "v2._domainkey",
                "value": "v=DKIM1",
                "is_mandatory": 1,
            },
        )
        self.assertTrue(domain.compute_is_verified())
        for row in domain.authentication_records:
            if row.category == "DKIM":
                row.is_verified = 0
        self.assertFalse(domain.compute_is_verified())

        # MX is the owner's choice: a sending-only domain verifies without it.
        for row in domain.authentication_records:
            row.is_verified = 1
        domain.routing_records[0].is_verified = 0
        self.assertTrue(domain.compute_is_verified())

    def test_hourly_verification_leaves_a_skipped_domain_alone(self) -> None:
        from mailroom.mail_service.doctype.mail_domain.mail_domain import domains_due_for_verification

        # Verified by hand with no record resolved: the hourly check would take it offline again.
        by_hand = self.make_domain()
        unverified = self.make_domain("other.com", is_verified=0)
        self.assertLessEqual({by_hand.name, unverified.name}, set(domains_due_for_verification()))

        for domain in (by_hand, unverified):
            domain.skip_scheduled_verification = 1
            domain.save()
        self.assertFalse({by_hand.name, unverified.name} & set(domains_due_for_verification()))

        # The action is not the schedule: it still resolves the records of a skipped domain.
        with resolved_domain_records(False):
            self.assertFalse(by_hand.verify_dns_records()["is_verified"])

    def test_reserved_names_cover_every_cluster_zone(self) -> None:
        self.assertRaisesRegex(
            frappe.ValidationError, "belongs to the mail service", self.make_domain, "mail.other.example.test"
        )

    def test_mail_service_tenant_adds_a_zone_apex_only(self) -> None:
        from mailroom.mail_service.tenancy.addresses import assert_domain_not_reserved

        other = make_tenant(self.cluster, "other.frappe.test")
        configure_settings(mail_service_tenant=self.tenant.name)
        self.addCleanup(configure_settings, mail_service_tenant=None)

        self.assertEqual(self.make_domain(ROOT_DOMAIN).name, ROOT_DOMAIN)
        self.assertRaisesRegex(
            frappe.ValidationError,
            "belongs to the mail service",
            self.make_domain,
            self.cluster.default_domain,
        )
        self.assertRaisesRegex(
            frappe.ValidationError,
            "belongs to the mail service",
            assert_domain_not_reserved,
            ROOT_DOMAIN,
            other.name,
        )

    def test_domain_name_collision_is_neutral(self) -> None:
        self.make_domain()
        other = make_tenant(self.cluster, "other.frappe.test")
        doc = frappe.get_doc({"doctype": "Mail Domain", "domain_name": "acme.com", "tenant": other.name})
        self.assertRaisesRegex(frappe.DuplicateEntryError, "not available", doc.insert)

    def test_replace_dkim_keys_keeps_the_selector_and_drops_verification(self) -> None:
        domain = self.make_domain()
        for row in domain.dns_rows():
            row.is_verified = 1
        domain.save_records()
        before = self.fake.find("DkimSignature", domainId=domain.stalwart_id)
        old_value = next(r.value for r in domain.authentication_records if r.category == "DKIM")

        calls = len(self.fake.calls)
        domain.replace_dkim_keys()

        # The old key is gone and a new one signs under the same selector, via manual management
        # and back: Stalwart generates nothing for a domain whose keys merely vanished.
        after = self.fake.find("DkimSignature", domainId=domain.stalwart_id)
        self.assertNotEqual(before["id"], after["id"])
        self.assertEqual((after["selector"], after["stage"]), ("frappemail-rsa", "active"))
        management = [
            a["update"][domain.stalwart_id]["dkimManagement"]["@type"]
            for name, a in self.fake.calls[calls:]
            if name == "x:Domain/set" and a.get("update")
        ]
        self.assertEqual(management, ["Manual", "Automatic"])
        domain.reload()
        dkim_row = next(r for r in domain.authentication_records if r.category == "DKIM")
        self.assertEqual(dkim_row.host, "frappemail-rsa._domainkey")
        self.assertNotEqual(dkim_row.value, old_value)
        self.assertFalse(dkim_row.is_verified)  # the owner has to publish the new value
        self.assertTrue(domain.authentication_records[0].is_verified)  # SPF keeps its state
        self.assertTrue(domain.is_verified)  # liveness only changes on a verification run

    def test_replacement_cut_short_reports_a_keyless_domain_and_reruns(self) -> None:
        from mailroom.mail_service.stalwart.errors import StalwartKeylessDomainError

        domain = self.make_domain()
        real_set = FakeStalwart._set
        refusals = []

        def refuse_automatic(fake, type, args, account_id, refs):
            wanted = [p.get("dkimManagement", {}).get("@type") for p in (args.get("update") or {}).values()]
            if type == "Domain" and "Automatic" in wanted and len(refusals) < 3:
                refusals.append(1)
                raise FakeError("serverFail", "busy")
            return real_set(fake, type, args, account_id, refs)

        # Both attempts refused: the old keys are gone, the operator is told, the domain is manual.
        with patch.object(FakeStalwart, "_set", refuse_automatic):
            self.assertRaisesRegex(
                StalwartKeylessDomainError, "run Replace DKIM Keys again", domain.replace_dkim_keys
            )
        live = self.fake.find("Domain", name="acme.com")
        self.assertEqual(live["dkimManagement"], {"@type": "Manual"})
        self.assertEqual([s for s in self.fake.all("DkimSignature") if s["domainId"] == live["id"]], [])
        self.assertEqual(len(refusals), 2)

        # A second run skips the manual switch, survives one more refusal and regenerates the key.
        with patch.object(FakeStalwart, "_set", refuse_automatic):
            domain.replace_dkim_keys()
        self.assertEqual(len(refusals), 3)
        live = self.fake.find("Domain", name="acme.com")
        self.assertEqual(live["dkimManagement"]["@type"], "Automatic")
        signatures = [s["selector"] for s in self.fake.all("DkimSignature") if s["domainId"] == live["id"]]
        self.assertEqual(signatures, ["frappemail-rsa"])

    def test_domain_creation_waits_for_dkim_keys_still_being_generated(self) -> None:
        # Stalwart generates the RSA key after the domain exists; the first zone read misses it.
        real_zone_file = FakeStalwart._zone_file
        reads = []

        def lagging_zone_file(fake, domain):
            zone = real_zone_file(fake, domain)
            if reads or domain["id"] not in fake.objects["Domain"]:  # creation renders it too
                return zone
            reads.append(domain["id"])
            return "\n".join(line for line in zone.splitlines() if "_domainkey" not in line) + "\n"

        with (
            patch.object(FakeStalwart, "_zone_file", lagging_zone_file),
            patch("mailroom.mail_service.stalwart.directory.time.sleep") as sleep,
        ):
            domain = self.make_domain()

        sleep.assert_called_once()
        self.assertEqual(
            [r.host for r in domain.authentication_records if r.category == "DKIM"],
            ["frappemail-rsa._domainkey"],
        )
        self.assertIn("_domainkey", domain.dns_zone_file)

    def test_ed25519_signing_is_opt_in_and_applies_to_domains_added_afterwards(self) -> None:
        before = self.make_domain()
        configure_settings(sign_with_ed25519=1)
        self.addCleanup(configure_settings, sign_with_ed25519=0)
        after = self.make_domain("acme.net")

        live = self.fake.find("Domain", name="acme.net")
        self.assertEqual(
            live["dkimManagement"]["algorithms"], {"Dkim1Ed25519Sha256": True, "Dkim1RsaSha256": True}
        )
        selectors = sorted(r.host for r in after.authentication_records if r.category == "DKIM")
        self.assertEqual(selectors, ["frappemail-ed25519._domainkey", "frappemail-rsa._domainkey"])

        # The earlier domain keeps the keys it was created with; a save does not push algorithms.
        before.description = "renamed"
        before.save()
        live = self.fake.find("Domain", name="acme.com")
        self.assertEqual(live["dkimManagement"]["algorithms"], {"Dkim1RsaSha256": True})

    def test_domain_delete_blocked_by_aliases_on_it(self) -> None:
        self.make_domain()
        second = self.make_domain("acme.net")
        self.make_account("a@acme.com", aliases=[{"alias_email": "a@acme.net"}])
        self.assertRaisesRegex(frappe.ValidationError, "aliases on acme.net", second.delete)

    def test_domain_delete_requires_empty_directory_and_removes_dkim(self) -> None:
        domain = self.make_domain()
        self.make_account("a@acme.com")
        self.assertRaisesRegex(frappe.ValidationError, "Remove the accounts on", domain.delete)

        frappe.delete_doc("Mail Account", "a@acme.com")
        domain.delete()
        self.assertIsNone(self.fake.find("Domain", name="acme.com"))
        self.assertEqual(self.fake.all("DkimSignature"), [])


class TestConcurrentDomainCreates(TenancyTestCase):
    def setUp(self) -> None:
        # Turning Skip Domain Verification off rechecks the site's vouched domains inside this
        # transaction; their record locks are not the create's.
        with patch("mailroom.mail_service.doctype.mail_domain.mail_domain.recheck_vouched_domains"):
            super().setUp()

    def test_a_create_does_not_block_another_domain_s_records(self) -> None:
        # Two tenants adding domains at once deadlocked: each create locked the gap in the record
        # table's parent index that the other's rows go into, then waited to insert its own.
        self.make_domain("concurrent-a.com", is_verified=0)
        self.assertTrue(frappe.db.exists("Mail Domain DNS Record", {"parent": "concurrent-a.com"}))

        other = get_db(
            socket=frappe.db.socket,
            host=frappe.db.host,
            user=frappe.db.user,
            password=frappe.db.password,
            port=frappe.db.port,
            cur_db_name=frappe.db.cur_db_name,
        )
        other.sql("set session innodb_lock_wait_timeout = 1")
        other.begin()
        try:  # the other tenant's create, from its own connection, while this one is still open
            other.sql(
                """insert into `tabMail Domain DNS Record` (name, parent, parenttype, parentfield, creation, modified)
                values (%s, 'concurrent-b.com', 'Mail Domain', 'authentication_records', now(), now())""",
                frappe.generate_hash(length=10),
            )
        except frappe.QueryTimeoutError:
            self.fail("The open create of concurrent-a.com blocks another domain's records.")
        finally:  # before tearDown, whose delete of concurrent-a.com's rows would wait on this row
            other.rollback()
            other.close()


class TestMailAccount(TenancyTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.domain = self.make_domain()
        self.group = frappe.get_doc(
            {"doctype": "Mail Group", "email": "sales@acme.com", "tenant": self.tenant.name}
        ).insert()

    def test_account_wire_payload(self) -> None:
        account = self.make_account(
            "Alice@Acme.com",
            display_name="Alice",
            aliases=[{"alias_email": "ally@acme.com"}],
            groups=[{"group": "sales@acme.com"}],
        )

        self.assertEqual(account.name, "alice@acme.com")
        live = self.fake.get("Account", account.stalwart_id)
        self.assertEqual(live["@type"], "User")
        self.assertEqual(live["credentials"]["0"]["secret"], "secret-pw")
        self.assertEqual(live["memberGroupIds"], {self.group.stalwart_id: True})
        self.assertEqual(live["aliases"]["0"]["name"], "ally")
        self.assertEqual(live["aliases"]["0"]["domainId"], self.domain.stalwart_id)
        # No disk quota was asked for, so the cluster gets none: the mailbox is unlimited.
        self.assertEqual(live["quotas"], {"maxAppPasswords": 10, "maxApiKeys": 10})
        self.assertEqual(live["description"], "Alice")
        self.assertEqual(live["roles"], {"@type": "User"})
        self.assertEqual(self.group.to_api()["members"], ["alice@acme.com"])

    def test_account_updates_are_patched(self) -> None:
        account = self.make_account("bob@acme.com")
        account.display_name = "Bob"
        account.description = "internal note"
        account.set_disk_quota_gb(2)
        account.append("quotas", {"quota": "maxEmails", "value": 5000})
        account.aliases = []
        account.append("aliases", {"alias_email": "robert@acme.com", "enabled": 0})
        account.append("groups", {"group": "sales@acme.com"})
        account.save()

        live = self.fake.get("Account", account.stalwart_id)
        self.assertEqual(live["description"], "Bob")
        self.assertEqual(
            live["quotas"],
            {"maxDiskQuota": 2 * 1024**3, "maxEmails": 5000, "maxAppPasswords": 10, "maxApiKeys": 10},
        )
        # The whole map travels, so dropping a row lifts that limit on the cluster.
        account.quotas = [row for row in account.quotas if row.quota == "maxDiskQuota"]
        account.save()
        self.assertEqual(
            self.fake.get("Account", account.stalwart_id)["quotas"], {"maxDiskQuota": 2 * 1024**3}
        )
        self.assertEqual(live["aliases"]["0"]["enabled"], False)
        self.assertEqual(live["memberGroupIds"], {self.group.stalwart_id: True})

        account.set_password("another-pw")
        self.assertEqual(
            self.fake.get("Account", account.stalwart_id)["credentials"]["0"]["secret"], "another-pw"
        )

        account.set_enabled(False)
        live = self.fake.get("Account", account.stalwart_id)
        role = self.fake.find("Role", description=DISABLED_ROLE_DESCRIPTION)
        self.assertEqual(live["roles"], {"@type": "Custom", "roleIds": {role["id"]: True}})
        account.set_enabled(True)
        self.assertEqual(self.fake.get("Account", account.stalwart_id)["roles"], {"@type": "User"})

        # A blank reset generates a password; a typed one is pushed as given; none is stored.
        generated = account.reset_password()
        self.assertGreaterEqual(len(generated), 20)
        self.assertEqual(
            self.fake.get("Account", account.stalwart_id)["credentials"]["0"]["secret"], generated
        )
        account.reload()
        account.new_password = "typed-pw-123"
        account.save()
        self.assertEqual(
            self.fake.get("Account", account.stalwart_id)["credentials"]["0"]["secret"], "typed-pw-123"
        )
        self.assertIsNone(account.get_password("new_password", raise_exception=False))

        account.delete()
        self.assertIsNone(self.fake.get("Account", account.stalwart_id))

    def test_app_passwords_mirror_the_cluster(self) -> None:
        account = self.make_account("carol@acme.com")
        # An account starts without an app password; a login an earlier Mailroom made is mirrored.
        stored = self.fake.objects[f"AppPassword:{account.stalwart_id}"]
        self.assertEqual((account.app_passwords, stored), ([], {}))
        plant_site_login(stored)
        account.run_method("onload")
        account = frappe.get_doc("Mail Account", account.name)
        login = account.app_passwords[0]
        self.assertEqual([c["description"] for c in stored.values()], ["Suite Cloud"])
        self.assertEqual(stored_credential_fields(account.name), [])

        # A new row is created on save with its IPs; the operator sees the secret once.
        frappe.clear_messages()
        account.append(
            "app_passwords", {"description": "Phone", "allowed_ips": "203.0.113.0/24, 198.51.100.7"}
        )
        account.save()
        phone = account.app_passwords[1]
        self.assertEqual(
            stored[phone.credential_id]["allowedIps"], {"203.0.113.0/24": True, "198.51.100.7": True}
        )
        self.assertIn(account.flags.credential_secrets[phone.name], str(frappe.get_message_log()))

        # Edits travel as updates; a removed row is revoked once the save commits.
        phone.description = "Old phone"
        phone.allowed_ips = ""
        account.save()
        live = stored[phone.credential_id]
        self.assertEqual((live["description"], live["allowedIps"]), ("Old phone", {}))
        account.remove(phone)
        account.save()
        self.assertIn(phone.credential_id, stored)
        frappe.db.after_commit.run()
        self.assertNotIn(phone.credential_id, stored)

        # Bad IPs stop before the cluster; the site's login is never renamed, but it can be revoked.
        for allowed_ips, refusal in (("not-an-ip", "not an IP"), ("10.0.0.0/7", "too wide")):
            account.append("app_passwords", {"description": "Bad", "allowed_ips": allowed_ips})
            self.assertRaisesRegex(frappe.ValidationError, refusal, account.save)
            account.reload()
        account.app_passwords[0].description = "Renamed"
        self.assertRaisesRegex(frappe.ValidationError, "cannot be renamed", account.save)
        account.reload()
        account.remove(account.app_passwords[0])
        account.save()
        frappe.db.after_commit.run()
        self.assertEqual(stored, {})
        self.assertEqual(login.description, "Suite Cloud")

    def test_app_password_limit_counts_the_login(self) -> None:
        account = self.make_account("dave@acme.com")
        self.assertEqual(account.quota_map()["maxAppPasswords"], 10)
        account.quotas = [row for row in account.quotas if row.quota != "maxAppPasswords"]
        account.append("quotas", {"quota": "maxAppPasswords", "value": 2})
        account.append("app_passwords", {"description": "Phone"})
        account.append("app_passwords", {"description": "Tablet"})
        account.save()
        account.append("app_passwords", {"description": "Watch"})
        self.assertRaisesRegex(frappe.ValidationError, "at most 2", account.save)
        account.reload()
        stored = self.fake.objects[f"AppPassword:{account.stalwart_id}"]
        self.assertEqual(len(stored), 2)

        # Passwords made elsewhere show up when the form opens, and stay in the database.
        del stored[account.app_passwords[1].credential_id]
        stored["ap-laptop"] = {
            "id": "ap-laptop",
            "description": "Laptop",
            "createdAt": "2026-02-01T00:00:00Z",
        }
        account.run_method("onload")
        self.assertEqual([r.description for r in account.app_passwords], ["Phone", "Laptop"])
        self.assertEqual(
            [r.description for r in frappe.get_doc("Mail Account", account.name).app_passwords],
            ["Phone", "Laptop"],
        )

        # A save mints no login.
        account.save()
        self.assertEqual([r.description for r in account.app_passwords], ["Phone", "Laptop"])
        self.assertEqual(sorted(c["description"] for c in stored.values()), ["Laptop", "Phone"])

    def test_first_mirror_knows_what_the_cluster_holds(self) -> None:
        # An account from before the tables: the database has no rows, the cluster has the login.
        account = self.make_account("grace@acme.com")
        stored = self.fake.objects[f"AppPassword:{account.stalwart_id}"]
        stored["ap-phone"] = {"id": "ap-phone", "description": "Phone", "createdAt": "2026-02-01T00:00:00Z"}
        login_id = plant_site_login(stored)
        frappe.db.delete("Mail Credential", {"parent": account.name})

        # The form adopts both, the login first; a save keeps them on the cluster.
        account = frappe.get_doc("Mail Account", account.name)
        account.run_method("onload")
        self.assertEqual([r.description for r in account.app_passwords], ["Suite Cloud", "Phone"])
        account.save()
        frappe.db.after_commit.run()
        self.assertEqual(sorted(stored), ["ap-phone", login_id])

    def test_a_disabled_account_keeps_its_mirrored_credentials(self) -> None:
        # The disabled role leaves the account no session, so its credentials cannot be reached.
        account = self.make_account("ivan@acme.com")
        plant_site_login(self.fake.objects[f"AppPassword:{account.stalwart_id}"])
        account.run_method("onload")
        account.set_enabled(False)
        account = frappe.get_doc("Mail Account", account.name)
        with patch("frappe.log_error") as log_error:
            account.run_method("onload")
        log_error.assert_not_called()
        self.assertEqual([r.description for r in account.app_passwords], ["Suite Cloud"])

        account.append("app_passwords", {"description": "Phone"})
        self.assertRaisesRegex(frappe.ValidationError, "Enable the account", account.save)
        account.reload()

        account.display_name = "Ivan"
        account.save()
        account.set_enabled(True)
        self.assertEqual(self.fake.get("Account", account.stalwart_id)["roles"], {"@type": "User"})
        account.append("app_passwords", {"description": "Phone"})
        account.save()
        self.assertEqual(len(self.fake.objects[f"AppPassword:{account.stalwart_id}"]), 2)

    def test_credentials_created_before_a_failed_save_are_revoked_with_it(self) -> None:
        account = self.make_account("heidi@acme.com")
        frappe.db.after_rollback.reset()  # the insert's own callback goes with its commit outside tests
        stored = self.fake.objects[f"AppPassword:{account.stalwart_id}"]
        account.append("app_passwords", {"description": "Phone"})
        account.append("app_passwords", {"description": "Tablet"})
        original = AppPasswordService.create_secret
        calls = []

        def second_create_fails(service, credential):
            calls.append(credential.description)
            if len(calls) == 2:
                raise StalwartRejectedError({"type": "overQuota"}, "AppPassword")
            return original(service, credential)

        with patch.object(AppPasswordService, "create_secret", second_create_fails):
            self.assertRaises(StalwartRejectedError, account.save)
        self.assertEqual([c["description"] for c in stored.values()], ["Phone"])
        frappe.db.after_rollback.run()  # what the request handler does with the failed save
        self.assertEqual(stored, {})

    def test_api_keys_are_a_table_with_a_reserved_description(self) -> None:
        account = self.make_account("frank@acme.com")
        self.assertEqual(account.quota_map()["maxApiKeys"], 10)
        account.append("api_keys", {"description": "Suite Cloud"})
        self.assertRaisesRegex(frappe.ValidationError, "reserved", account.save)
        account.reload()

        # Rows travel like app passwords.
        account.append("api_keys", {"description": "Reporting", "expires_at": "2027-01-01 00:00:00"})
        account.save()
        reporting = account.api_keys[0]
        keys = self.fake.objects[f"ApiKey:{account.stalwart_id}"]
        self.assertTrue(keys[reporting.credential_id]["expiresAt"].startswith("20"))
        self.assertIn(account.flags.credential_secrets[reporting.name], self.fake.tokens)

        account.quotas = [row for row in account.quotas if row.quota != "maxApiKeys"]
        account.append("quotas", {"quota": "maxApiKeys", "value": 1})
        account.append("api_keys", {"description": "One too many"})
        self.assertRaisesRegex(frappe.ValidationError, "at most 1 API key", account.save)

    def test_address_uniqueness_and_ownership(self) -> None:
        self.make_account("carol@acme.com", aliases=[{"alias_email": "cc@acme.com"}])
        self.assertRaises(frappe.DuplicateEntryError, self.make_account, "cc@acme.com")
        self.assertRaises(
            frappe.DuplicateEntryError,
            self.make_account,
            "d@acme.com",
            aliases=[{"alias_email": "carol@acme.com"}],
        )
        self.assertRaisesRegex(
            frappe.ValidationError,
            "already the primary",
            self.make_account,
            "e@acme.com",
            aliases=[{"alias_email": "e@acme.com"}],
        )

        other = make_tenant(self.cluster, "other.frappe.test")
        self.assertRaises(frappe.DoesNotExistError, self.make_account, "x@acme.com", tenant=other.name)
        self.assertRaisesRegex(
            frappe.ValidationError,
            "does not belong",
            self.make_account,
            "f@acme.com",
            aliases=[{"alias_email": "f@nowhere.com"}],
        )

        self.tenant.db_set("max_accounts", 1)
        frappe.clear_document_cache("Mail Tenant", self.tenant.name)
        self.assertRaisesRegex(frappe.ValidationError, "limit", self.make_account, "g@acme.com")

    def test_other_quotas_are_known_positive_and_listed_once(self) -> None:
        self.make_account("quota@acme.com")

        def save_with(rows: list[dict]):
            account = frappe.get_doc("Mail Account", "quota@acme.com")  # a refused save leaves it stale
            account.set("quotas", rows)
            account.save()

        self.assertRaisesRegex(
            frappe.ValidationError,
            "listed twice",
            save_with,
            [{"quota": "maxSieveScripts", "value": 3}, {"quota": "maxSieveScripts", "value": 4}],
        )
        self.assertRaisesRegex(
            frappe.ValidationError,
            "above 0",
            save_with,
            [{"quota": "maxDiskQuota", "value": 1024**3}, {"quota": "maxEmails", "value": 0}],
        )
        # The disk row may go like any other: the mailbox is then unlimited.
        save_with([{"quota": "maxEmails", "value": 5}])
        self.assertEqual(self.fake.find("Account", name="quota")["quotas"], {"maxEmails": 5})
        self.assertRaisesRegex(
            frappe.ValidationError, "not a known quota", save_with, [{"quota": "maxNope", "value": 5}]
        )

        group = frappe.get_doc("Mail Group", "sales@acme.com")
        group.append("quotas", {"quota": "maxEmails", "value": 100})
        group.save()
        self.assertEqual(self.fake.get("Account", group.stalwart_id)["quotas"]["maxEmails"], 100)

    def test_disk_quotas_are_what_the_site_asks_for(self) -> None:
        tenant = frappe.get_doc("Mail Tenant", self.tenant.name)
        tenant.max_disk_gb = -1
        self.assertRaisesRegex(frappe.ValidationError, "negative", tenant.save)

        # A tenant without a Total Disk Quota grants a quota as asked.
        account = self.make_account("q1@acme.com", disk_quota_gb=5)
        self.assertEqual(self.fake.find("Account", name="q1")["quotas"]["maxDiskQuota"], 5 * 1024**3)
        self.assertEqual(account.to_api()["disk_quota_gb"], 5)
        # 0 lifts the limit: the row goes, and with it the key on the cluster.
        account.set_disk_quota_gb(0)
        account.save()
        self.assertNotIn("maxDiskQuota", self.fake.find("Account", name="q1")["quotas"])
        self.assertEqual(account.to_api()["disk_quota_gb"], 0)
        self.assertEqual(self.make_account("q2@acme.com", disk_quota_gb=0).quota_map()["maxAppPasswords"], 10)

        key = f"mailroom:disk-usage:{self.tenant.name}"
        frappe.cache.delete_value(key)
        self.addCleanup(frappe.cache.delete_value, key)
        self.fake.find("Account", name="q1")["usedDiskQuota"] = 4096
        usage = frappe.get_doc("Mail Tenant", self.tenant.name).to_api()["usage"]
        self.assertEqual((usage["used_disk_bytes"], usage["allocated_disk_gb"]), (4096, 0))

    def test_a_total_disk_quota_is_shared_out_among_accounts_and_groups(self) -> None:
        tenant = frappe.get_doc("Mail Tenant", self.tenant.name)
        account = self.make_account("q1@acme.com", disk_quota_gb=4)
        # The fixture's group has no disk quota, so the tenant cannot get one yet.
        tenant.max_disk_gb = 10
        self.assertRaisesRegex(frappe.ValidationError, "1 accounts or groups .* no disk quota", tenant.save)
        self.group.set_disk_quota_gb(3)
        self.group.save()
        refusals = (
            ({"max_disk_gb": 5}, "have 7 GB of disk together"),
            ({"max_disk_gb": 10, "default_disk_quota_gb": 11}, "cannot be above the Total Disk Quota"),
        )
        for values, reason in refusals:
            tenant.reload()  # a refused save leaves the document dirty
            tenant.update(values)
            self.assertRaisesRegex(frappe.ValidationError, reason, tenant.save)
        tenant.reload()
        tenant.update({"max_disk_gb": 10, "default_disk_quota_gb": 2})
        tenant.save()

        # A new account or group that names no quota takes the default, while it fits.
        self.assertEqual(self.make_account("q2@acme.com").to_api()["disk_quota_gb"], 2)
        ops = frappe.get_doc({"doctype": "Mail Group", "email": "ops@acme.com", "tenant": self.tenant.name})
        self.assertRaisesRegex(
            frappe.ValidationError, "cannot have 2 GB of disk: 1 GB of the tenant's 10 GB", ops.insert
        )
        # A quota is raised into what is free, and never lifted.
        account.set_disk_quota_gb(5)
        account.save()
        for quota, reason in ((5.5, "cannot have 5.5 GB of disk: 5 GB"), (0, "needs a disk quota")):
            account.reload()
            account.set_disk_quota_gb(quota)
            self.assertRaisesRegex(frappe.ValidationError, reason, account.save)
        self.assertEqual(tenant.to_api()["usage"]["allocated_disk_gb"], 10)

        # A smaller plan fits only once the accounts and groups hold less.
        tenant.max_disk_gb = 8
        self.assertRaisesRegex(frappe.ValidationError, "have 10 GB of disk together", tenant.save)
        frappe.delete_doc("Mail Account", "q2@acme.com", force=True)
        tenant.reload()
        tenant.max_disk_gb = 8
        tenant.save()

    def test_group_and_mailing_list_limits(self) -> None:
        self.tenant.db_set({"max_groups": 1, "max_mailing_lists": 0})  # one group exists; lists unlimited
        frappe.clear_document_cache("Mail Tenant", self.tenant.name)
        group = frappe.get_doc({"doctype": "Mail Group", "email": "ops@acme.com", "tenant": self.tenant.name})
        self.assertRaisesRegex(frappe.ValidationError, "limit of 1 groups", group.insert)
        frappe.get_doc(
            {"doctype": "Mailing List", "email": "news@acme.com", "tenant": self.tenant.name}
        ).insert()
        self.tenant.db_set("max_mailing_lists", 1)
        frappe.clear_document_cache("Mail Tenant", self.tenant.name)
        more = frappe.get_doc(
            {"doctype": "Mailing List", "email": "more@acme.com", "tenant": self.tenant.name}
        )
        self.assertRaisesRegex(frappe.ValidationError, "mailing lists", more.insert)
        usage = frappe.get_doc("Mail Tenant", self.tenant.name).to_api()["usage"]
        self.assertEqual((usage["groups"], usage["mailing_lists"]), (1, 1))

    def test_group_delete_clears_membership(self) -> None:
        account = self.make_account("dave@acme.com", groups=[{"group": "sales@acme.com"}])
        self.group.delete()
        self.assertFalse(frappe.db.exists("Mail Group Member", {"group": "sales@acme.com"}))
        self.assertIsNone(self.fake.get("Account", self.group.stalwart_id))
        self.assertEqual(self.fake.get("Account", account.stalwart_id)["memberGroupIds"], {})


class TestMailingList(TenancyTestCase):
    def test_mailing_list_recipients_and_aliases(self) -> None:
        self.make_domain()
        mailing_list = frappe.get_doc(
            {
                "doctype": "Mailing List",
                "email": "all@acme.com",
                "tenant": self.tenant.name,
                "aliases": [{"alias_email": "everyone@acme.com"}],
            }
        ).insert()
        live = self.fake.get("MailingList", mailing_list.stalwart_id)
        self.assertEqual(live["recipients"], {})
        self.assertEqual(live["aliases"]["0"]["name"], "everyone")

        # Recipients are standalone documents; changes reach the cluster as key patches.
        added = mailing_list.add_recipients(["A@acme.com", "ext@example.org", "a@acme.com"])
        self.assertEqual(added, ["a@acme.com", "ext@example.org"])
        self.assertEqual(
            self.fake.get("MailingList", mailing_list.stalwart_id)["recipients"],
            {"a@acme.com": True, "ext@example.org": True},
        )
        self.assertEqual(mailing_list.add_recipients(["ext@example.org"]), [])  # already there
        self.assertEqual(mailing_list.recipient_count(), 2)

        row = frappe.get_doc(
            "Mailing List Recipient", {"mailing_list": mailing_list.name, "email": "a@acme.com"}
        )
        self.assertEqual(row.tenant, self.tenant.name)
        self.assertEqual(UUID(row.name).version, 7)
        # The Desk list view, as opened from the tenant's connections.
        frappe.local.form_dict = frappe._dict(
            filters=frappe.as_json({"tenant": self.tenant.name}), fields='["email"]', limit=0
        )
        listed = document_list("Mailing List Recipient")
        self.assertEqual(sorted(row["email"] for row in listed), ["a@acme.com", "ext@example.org"])
        row.enabled = 0
        row.save()
        self.assertEqual(
            self.fake.get("MailingList", mailing_list.stalwart_id)["recipients"], {"ext@example.org": True}
        )
        self.assertRaises(
            frappe.DuplicateEntryError,
            frappe.get_doc(
                {
                    "doctype": "Mailing List Recipient",
                    "mailing_list": mailing_list.name,
                    "email": "a@acme.com",
                }
            ).insert,
        )
        self.assertRaisesRegex(
            frappe.ValidationError,
            "own recipient",
            frappe.get_doc(
                {
                    "doctype": "Mailing List Recipient",
                    "mailing_list": mailing_list.name,
                    "email": "all@acme.com",
                }
            ).insert,
        )

        mailing_list.set_recipients(["b@acme.com", "ext@example.org"])
        self.assertEqual(mailing_list.recipient_emails(), ["b@acme.com", "ext@example.org"])
        self.assertEqual(
            self.fake.get("MailingList", mailing_list.stalwart_id)["recipients"],
            {"b@acme.com": True, "ext@example.org": True},
        )

        self.assertRaises(frappe.DuplicateEntryError, self.make_account, "everyone@acme.com")
        mailing_list.delete()
        self.assertIsNone(self.fake.get("MailingList", mailing_list.stalwart_id))
        self.assertFalse(frappe.db.exists("Mailing List Recipient", {"mailing_list": "all@acme.com"}))


def stored_credential_fields(account_name: str) -> list[str]:
    auth = Table("__Auth")
    query = (
        frappe.qb.from_(auth)
        .select(auth.fieldname)
        .where(auth.doctype == "Mail Account")
        .where(auth.name == account_name)
    )
    return sorted(query.run(pluck=True))
