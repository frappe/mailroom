"""The client API: tenants and hosted domains, and that a client reaches only its own."""

from unittest.mock import patch

import frappe
from frappe.utils.password import get_decrypted_password

from mailroom.api import client as client_api
from mailroom.api.client import domains, tenants
from mailroom.api.mail import domains as tenant_domains
from mailroom.api.tenant import InvalidInputError, authenticate
from mailroom.mail_service.tenancy.hosted_domain import HostedObjectError
from mailroom.mail_service.tenancy.permissions import CLIENT_ROLE, TRUSTED_CLIENT_ROLE, get_tenant_user
from mailroom.mail_service.tests.fixtures import (
    make_client,
    make_tenant,
    no_dns_provider,
    resolved_domain_records,
    tenant_request,
)
from mailroom.mail_service.tests.test_tenant_api import TenantApiTestCase
from mailroom.mail_service.tests.test_tenant_api_http import API, HttpTestCase
from mailroom.patches import set_tenant_client_type
from mailroom.tests.fixtures import make_zone
from mailroom.utils import clear_config_cache

ZONE = "tenants.test"


class ClientFixtures:
    """Mixed into a TenantApiTestCase: two clients, and the zone of hosted domains."""

    def setUp(self) -> None:
        super().setUp()
        frappe.set_user("Administrator")
        self.cluster.is_default = 1
        self.cluster.save()
        make_zone(ZONE, is_default=0)
        self.set_zone(ZONE)
        self.addCleanup(self.set_zone, None)
        self.client, self.rival = make_client(), make_client("rival@frappe.test")
        # The tests of a class share one transaction.
        frappe.db.delete("Mail Tenant", {"client": ["in", [self.client, self.rival]]})
        frappe.db.delete("DNS Record", {"dns_zone": ZONE})
        self.act_as_client()

    def set_zone(self, zone: str | None) -> None:
        frappe.db.set_single_value("Mailroom Settings", "tenant_mail_zone", zone)
        clear_config_cache()

    def act_as_client(self, user: str | None = None, headers: dict | None = None) -> None:
        frappe.local.mail_tenant = None
        frappe.set_user(user or self.client)
        frappe.utils.set_request(headers=headers or {})
        frappe.local.form_dict = frappe._dict()
        frappe.local.response = frappe._dict()

    def create(self, reference: str = "suite-1", **values) -> dict:
        values = {"title": "new.frappe.test", "contact_email": "ann@acme.example", **values}
        return tenants.create_tenant(reference, **values)


class TestClientTenants(ClientFixtures, TenantApiTestCase):
    def test_a_created_tenant_can_use_its_secret(self) -> None:
        limits = {"max_accounts": 25, "default_disk_quota_gb": 1.5}
        created = self.create(limits=limits, allowed_ips=["203.0.113.9"])
        self.assertEqual(frappe.local.response["http_status_code"], 201)
        self.assertEqual(
            (created["reference"], created["title"], created["contact_email"], created["cluster"]),
            ("suite-1", "new.frappe.test", "ann@acme.example", self.cluster.name),
        )
        self.assertEqual(created["jmap_url"], self.cluster.base_url)
        self.assertLessEqual(limits.items(), created["limits"].items())
        self.assertEqual(created["limits"]["max_domains"], 0)  # one not named, and no step sets it
        self.assertEqual(created["allowed_ips"], ["203.0.113.9/32"])
        self.assertNotIn("secret", tenants.get_tenant(created["tenant"]))

        frappe.set_user("Guest")
        headers = {"Authorization": f"Tenant {created['tenant']}:{created['secret']}"}
        frappe.utils.set_request(path=f"{API}tenant.ping", headers=headers)
        authenticate()
        self.assertEqual(frappe.session.user, get_tenant_user())

    def test_a_repeated_create_returns_the_tenant_with_a_new_secret(self) -> None:
        first = self.create()
        frappe.local.response = frappe._dict()
        second = self.create(title="ignored.frappe.test")
        self.assertNotIn("http_status_code", frappe.local.response)
        self.assertEqual((second["tenant"], second["title"]), (first["tenant"], "new.frappe.test"))
        self.assertNotEqual(second["secret"], first["secret"])
        self.assertEqual(get_decrypted_password("Mail Tenant", first["tenant"], "secret"), second["secret"])
        self.assertEqual(frappe.db.count("Mail Tenant", {"client": self.client}), 1)

        # A client that lost the answer finds the tenant by the reference it sent.
        self.assertEqual(tenants.get_tenant(reference="suite-1")["tenant"], first["tenant"])
        self.assertRaises(frappe.DoesNotExistError, tenants.get_tenant, reference="suite-2")

        # A reference belongs to its client: another client's is another tenant.
        self.act_as_client(self.rival)
        self.assertRaises(frappe.DoesNotExistError, tenants.get_tenant, reference="suite-1")
        self.assertNotEqual(self.create()["tenant"], first["tenant"])

    def test_the_index_stops_a_create_that_missed_the_first(self) -> None:
        created = self.create()
        twin = frappe.copy_doc(frappe.get_doc("Mail Tenant", created["tenant"]))
        with self.assertRaises(tenants.TenantBeingCreatedError) as ctx:
            tenants.insert(twin)
        self.assertEqual(ctx.exception.http_status_code, 409)
        self.assertNotIn("client_reference", str(frappe.get_message_log()))

    def test_tenants_without_a_client_do_not_clash(self) -> None:
        frappe.set_user("Administrator")
        for title in ("one.frappe.test", "two.frappe.test"):
            tenant = make_tenant(self.cluster, title, client="", client_reference="")
            self.assertEqual((tenant.client, tenant.client_reference), (None, None))
        self.assertRaisesRegex(
            frappe.ValidationError,
            "or neither",
            make_tenant,
            self.cluster,
            "x.frappe.test",
            client=self.client,
        )

    def test_a_tenant_goes_to_its_region_s_cluster(self) -> None:
        self.assertEqual(self.create(mail_region=self.cluster.region)["cluster"], self.cluster.name)
        self.assertRaisesRegex(
            frappe.ValidationError, "does not exist", self.create, "suite-2", mail_region="nowhere"
        )
        self.assertIn(self.cluster.region, [region["code"] for region in client_api.list_mail_regions()])

    def test_a_create_waits_for_a_cluster(self) -> None:
        users = frappe.db.count("User")
        with (
            patch("mailroom.api.client.tenants.pick_cluster", return_value=None),
            self.assertRaises(tenants.NoClusterError) as ctx,
        ):
            self.create()
        self.assertEqual(ctx.exception.http_status_code, 503)
        self.assertEqual(frappe.db.count("User"), users)

    def test_a_bad_limit_never_becomes_unlimited(self) -> None:
        tenant = self.create(limits={"max_accounts": 25})["tenant"]
        for limits in (
            {"max_accounts": "lots"},
            {"max_accounts": "30"},
            {"max_accounts": None},
            {"max_accounts": True},
            {"max_accounts": 2.5},
            {"max_accounts": -1},
            {"max_accounts": 2**31},
            {"default_disk_quota_gb": float("nan")},
            {"default_disk_quota_gb": float("inf")},
            {"default_daily_send_limit": 2.5},
            {"user": "Administrator"},
            {"stalwart_cluster": "x"},
        ):
            with self.subTest(limits=limits):
                self.assertRaises(InvalidInputError, tenants.update_tenant, tenant, limits=limits)
                self.assertRaises(InvalidInputError, self.create, "suite-2", limits=limits)
        self.assertEqual(tenants.get_tenant(tenant)["limits"]["max_accounts"], 25)

    def test_an_update_changes_only_what_it_names(self) -> None:
        tenant = self.create(limits={"max_accounts": 25}, allowed_ips=["203.0.113.9"])["tenant"]
        updated = tenants.update_tenant(tenant, title="next.frappe.test", limits={"max_groups": 0})
        self.assertEqual(
            (updated["title"], updated["contact_email"]), ("next.frappe.test", "ann@acme.example")
        )
        self.assertEqual((updated["limits"]["max_accounts"], updated["limits"]["max_groups"]), (25, 0))
        self.assertEqual(updated["allowed_ips"], ["203.0.113.9/32"])
        self.assertEqual(tenants.update_tenant(tenant, allowed_ips=[])["allowed_ips"], [])
        quota = {"default_disk_quota_gb": 2.5}
        self.assertLessEqual(quota.items(), tenants.update_tenant(tenant, limits=quota)["limits"].items())
        for field in ("title", "contact_email"):
            self.assertRaises(InvalidInputError, tenants.update_tenant, tenant, **{field: " "})
        self.assertRaises(frappe.ValidationError, tenants.update_tenant, tenant, allowed_ips=["nonsense"])

    def test_only_a_trusted_client_sets_the_total_disk_quota(self) -> None:
        tenant = self.create()["tenant"]
        for limits in ({"max_disk_gb": 100}, {"max_disk_gb": 0}):
            with self.subTest(limits=limits):
                self.assertRaises(frappe.PermissionError, tenants.update_tenant, tenant, limits=limits)
                self.assertRaises(frappe.PermissionError, self.create, "suite-2", limits=limits)

        frappe.set_user("Administrator")
        frappe.get_doc("User", self.client).add_roles(TRUSTED_CLIENT_ROLE)
        self.act_as_client()
        limits = {"max_disk_gb": 0, "default_disk_quota_gb": 50}
        created = self.create("suite-2", limits=limits, raise_limits_with_age=False)
        self.assertLessEqual(limits.items(), created["limits"].items())  # the step for 0 days sets none
        updated = tenants.update_tenant(created["tenant"], limits={"max_disk_gb": 500})
        self.assertEqual(updated["limits"]["max_disk_gb"], 500)

    def test_a_client_sets_the_default_send_limit(self) -> None:
        limits = {"max_daily_send_limit": 1000, "default_daily_send_limit": 1000}
        created = self.create(limits=limits, raise_limits_with_age=False)
        self.assertLessEqual(limits.items(), created["limits"].items())
        updated = tenants.update_tenant(created["tenant"], limits={"default_daily_send_limit": 500})
        self.assertEqual(updated["limits"]["default_daily_send_limit"], 500)
        for daily in (300, 2500):  # not one of the cluster's, and above the Max Daily Send Limit
            with self.subTest(daily=daily):
                self.assertRaises(
                    frappe.ValidationError,
                    tenants.update_tenant,
                    created["tenant"],
                    limits={"default_daily_send_limit": daily},
                )

    def test_a_client_says_whether_its_tenant_s_limits_rise_with_age(self) -> None:
        self.assertTrue(self.create()["raise_limits_with_age"])
        held = self.create("suite-2", raise_limits_with_age=False)
        self.assertFalse(held["raise_limits_with_age"])
        kept = tenants.update_tenant(held["tenant"], title="next.frappe.test")
        self.assertFalse(kept["raise_limits_with_age"])
        self.assertTrue(
            tenants.update_tenant(held["tenant"], raise_limits_with_age=True)["raise_limits_with_age"]
        )

    def test_a_client_names_its_type_when_it_creates_a_tenant(self) -> None:
        self.assertEqual(self.create()["client_type"], "Other")
        named = self.create("suite-2", client_type="Suite Cloud")
        self.assertEqual(named["client_type"], "Suite Cloud")
        self.assertEqual(tenants.get_tenant(named["tenant"])["client_type"], "Suite Cloud")
        self.assertEqual(frappe.db.get_value("Mail Tenant", named["tenant"], "client_type"), "Suite Cloud")
        self.assertRaises(InvalidInputError, self.create, "suite-3", client_type="Frappe")

    def test_the_patch_gives_a_tenant_without_a_client_type_other(self) -> None:
        untyped, typed = self.create()["tenant"], self.create("suite-2", client_type="Suite Cloud")["tenant"]
        frappe.db.set_value("Mail Tenant", untyped, "client_type", None)
        set_tenant_client_type.execute()
        types = [frappe.db.get_value("Mail Tenant", name, "client_type") for name in (untyped, typed)]
        self.assertEqual(types, ["Other", "Suite Cloud"])
        tenant = frappe.get_doc("Mail Tenant", untyped)
        tenant.client_type = None
        self.assertRaises(frappe.MandatoryError, tenant.save, ignore_permissions=True)

    def test_a_tenant_is_suspended_resumed_and_archived_for_good(self) -> None:
        tenant = self.create()["tenant"]
        self.assertEqual(tenants.suspend_tenant(tenant), {"tenant": tenant, "status": "Suspended"})
        self.assertEqual(tenants.resume_tenant(tenant)["status"], "Active")
        with patch("mailroom.mailroom.doctype.mail_tenant.mail_tenant.purge_directory") as purge:
            self.assertEqual(tenants.archive_tenant(tenant)["status"], "Archived")
            purge.assert_not_called()  # the data stays unless the client asks
            tenants.archive_tenant(tenant, delete_data="false")
            purge.assert_not_called()
            tenants.archive_tenant(tenant, delete_data=True)
            purge.assert_called_once_with(tenant)
        self.assertRaisesRegex(frappe.ValidationError, "archived", tenants.resume_tenant, tenant)
        self.assertRaisesRegex(frappe.DuplicateEntryError, "archived", self.create)

    def test_a_rotated_secret_replaces_the_old_one(self) -> None:
        created = self.create()
        rotated = tenants.rotate_secret(created["tenant"])
        self.assertNotEqual(rotated["secret"], created["secret"])
        self.assertEqual(
            get_decrypted_password("Mail Tenant", created["tenant"], "secret"), rotated["secret"]
        )


class TestClientAccess(ClientFixtures, TenantApiTestCase):
    def calls(self, tenant: str) -> list:
        return [
            lambda: tenants.get_tenant(tenant),
            lambda: tenants.update_tenant(tenant, title="taken.frappe.test"),
            lambda: tenants.rotate_secret(tenant),
            lambda: tenants.suspend_tenant(tenant),
            lambda: tenants.resume_tenant(tenant),
            lambda: tenants.archive_tenant(tenant, delete_data=True),
            lambda: domains.check_hosted_domain("acme", tenant=tenant),
            lambda: domains.create_hosted_domain(tenant, "acme"),
            lambda: domains.verify_hosted_domain(tenant, f"acme.{ZONE}"),
        ]

    def test_a_client_reaches_only_its_own_tenants(self) -> None:
        mine = self.create()
        self.act_as_client(self.rival)
        for name in (mine["tenant"], self.tenant.name, "missing"):
            for index, call in enumerate(self.calls(name)):
                with self.subTest(tenant=name, call=index):
                    self.assertRaises(frappe.DoesNotExistError, call)
        self.act_as_client()
        kept = tenants.get_tenant(mine["tenant"])
        self.assertEqual((kept["title"], kept["status"]), ("new.frappe.test", "Active"))
        self.assertEqual(get_decrypted_password("Mail Tenant", mine["tenant"], "secret"), mine["secret"])

    def test_only_the_client_role_gets_in(self) -> None:
        tenant = self.create()["tenant"]
        for user in (get_tenant_user(), "Guest"):
            self.act_as_client(user)
            for index, call in enumerate([*self.calls(tenant), self.create, client_api.ping]):
                with self.subTest(user=user, call=index):
                    self.assertRaises(frappe.PermissionError, call)

    def test_tenant_credentials_are_refused_even_for_a_user_with_the_client_role(self) -> None:
        frappe.set_user("Administrator")
        user = frappe.get_doc("User", get_tenant_user())
        user.append("roles", {"role": CLIENT_ROLE})
        user.save()
        headers = {"Authorization": f"Tenant {self.tenant.name}:secret"}
        self.act_as_client(user.name, headers)
        self.assertRaises(frappe.PermissionError, client_api.ping)
        self.assertRaises(frappe.PermissionError, self.create)

    def test_a_tenant_cannot_act_as_its_own_client(self) -> None:
        # Frappe builds a document from the request, so its client field may be anything.
        tenant = self.create()["tenant"]
        tenants.suspend_tenant(tenant)
        for user in (get_tenant_user(), self.client):
            self.act_as_client(user)
            forged = frappe.get_doc("Mail Tenant", tenant)
            forged.client = user
            for method in ("resume", "suspend", "archive", "rotate_secret", "adopt_directory"):
                with self.subTest(user=user, method=method):
                    self.assertRaises(frappe.PermissionError, getattr(forged, method))
        for method in ("set_active", "set_suspended", "set_archived", "issue_secret"):
            self.assertNotIn(getattr(type(forged), method), frappe.whitelisted)
        self.assertEqual(frappe.db.get_value("Mail Tenant", tenant, "status"), "Suspended")

    def test_a_tenant_cannot_hand_itself_to_a_client(self) -> None:
        tenant = frappe.get_doc("Mail Tenant", self.create()["tenant"])
        with tenant_request(tenant):
            tenant.client, tenant.client_reference = self.rival, "stolen"
            tenant.save()
        self.assertEqual(
            frappe.db.get_value("Mail Tenant", tenant.name, ["client", "client_reference"]),
            (self.client, "suite-1"),
        )


class TestHostedDomains(ClientFixtures, TenantApiTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.new_tenant = self.create()["tenant"]
        provider = no_dns_provider()
        provider.start()
        self.addCleanup(provider.stop)
        self.name = f"acme.{ZONE}"

    def records(self) -> list[dict]:
        filters = {"managed_by_doctype": "Mail Domain", "managed_by": self.name}
        return frappe.get_all("DNS Record", filters, ["name", "dns_zone", "type"])

    def test_a_domain_is_created_once(self) -> None:
        self.assertEqual(domains.check_hosted_domain(" ACME "), {"domain": self.name, "is_available": True})
        created = domains.create_hosted_domain(self.new_tenant, "acme")
        self.assertEqual(created, {"domain": self.name, "is_live": False})
        self.assertEqual(frappe.local.response["http_status_code"], 201)
        records = self.records()
        self.assertTrue(records)
        self.assertEqual({record.dns_zone for record in records}, {ZONE})

        frappe.local.response = frappe._dict()
        self.assertEqual(domains.create_hosted_domain(self.new_tenant, "acme"), created)
        self.assertNotIn("http_status_code", frappe.local.response)
        self.assertEqual(len(self.records()), len(records))
        self.assertEqual(len([d for d in self.fake.all("Domain") if d["name"] == self.name]), 1)

    def test_a_taken_name_is_free_only_for_its_own_tenant(self) -> None:
        domains.create_hosted_domain(self.new_tenant, "acme")
        self.assertFalse(domains.check_hosted_domain("acme")["is_available"])
        self.assertTrue(domains.check_hosted_domain("acme", tenant=self.new_tenant)["is_available"])
        other = self.create("suite-2", title="second.frappe.test")["tenant"]
        self.assertFalse(domains.check_hosted_domain("acme", tenant=other)["is_available"])
        self.assertRaises(frappe.DuplicateEntryError, domains.create_hosted_domain, other, "acme")
        self.assertRaises(frappe.DoesNotExistError, domains.verify_hosted_domain, other, self.name)

    def test_a_name_with_dns_records_is_taken(self) -> None:
        for host, label in (("site", "site"), ("_verify.deep", "deep")):
            frappe.get_doc(
                {
                    "doctype": "DNS Record",
                    "dns_zone": ZONE,
                    "host": host,
                    "type": "TXT",
                    "value": "kept",
                    "category": "Other",
                }
            ).insert(ignore_permissions=True)
            with self.subTest(host):
                self.assertFalse(domains.check_hosted_domain(label)["is_available"])
                self.assertRaises(
                    frappe.DuplicateEntryError, domains.create_hosted_domain, self.new_tenant, label
                )
        self.assertTrue(domains.check_hosted_domain("eep")["is_available"])

    def test_a_label_is_one_name_in_the_zone(self) -> None:
        for label in ("", "a.b", "-acme", "ac_me", "%", "a" * 64):
            with self.subTest(label):
                self.assertRaisesRegex(
                    frappe.ValidationError, "not a valid label", domains.check_hosted_domain, label
                )
        self.set_zone(None)
        self.assertRaisesRegex(
            frappe.ValidationError, "Tenant Mail Zone", domains.create_hosted_domain, self.new_tenant, "acme"
        )
        self.assertIsNone(client_api.ping()["tenant_mail_zone"])

    def test_public_resolvers_are_asked_only_once_the_provider_has_every_record(self) -> None:
        domains.create_hosted_domain(self.new_tenant, "acme")
        resolver = "mailroom.mail_service.doctype.mail_domain.mail_domain.verify_dns_record"
        with patch(resolver) as resolve:
            state = domains.verify_hosted_domain(self.new_tenant, self.name.upper())
        resolve.assert_not_called()
        self.assertEqual(state, {"domain": self.name, "records_published": False, "is_live": False})

        for record in self.records():
            frappe.db.set_value("DNS Record", record.name, "is_verified", 1)
        with resolved_domain_records(False):
            state = domains.verify_hosted_domain(self.new_tenant, self.name)
        self.assertEqual((state["records_published"], state["is_live"]), (True, False))
        with resolved_domain_records(True):
            self.assertTrue(domains.verify_hosted_domain(self.new_tenant, self.name)["is_live"])
        self.assertTrue(self.fake.find("Domain", name=self.name)["enable"])
        self.assertTrue(domains.create_hosted_domain(self.new_tenant, "acme")["is_live"])

    def test_only_an_active_tenant_gets_a_domain(self) -> None:
        tenants.suspend_tenant(self.new_tenant)
        self.assertRaisesRegex(
            frappe.ValidationError, "suspended", domains.create_hosted_domain, self.new_tenant, "acme"
        )

    def test_the_tenant_s_own_domains_are_not_hosted_ones(self) -> None:
        frappe.set_user("Administrator")
        frappe.get_doc(
            {"doctype": "Mail Domain", "domain_name": "own.example", "tenant": self.new_tenant}
        ).insert()
        self.act_as_client()
        self.assertRaises(
            frappe.DoesNotExistError, domains.verify_hosted_domain, self.new_tenant, "own.example"
        )

    def test_the_tenant_is_told_which_domain_is_hosted_and_cannot_change_or_delete_it(self) -> None:
        domains.create_hosted_domain(self.new_tenant, "acme")
        frappe.set_user("Administrator")
        frappe.get_doc(
            {"doctype": "Mail Domain", "domain_name": "own.example", "tenant": self.new_tenant}
        ).insert()
        self.act_as(frappe.get_doc("Mail Tenant", self.new_tenant))

        listed = {row["domain"]: row["is_hosted"] for row in tenant_domains.list_domains()}
        self.assertEqual(listed, {self.name: True, "own.example": False})
        self.assertTrue(tenant_domains.get_domain(self.name)["is_hosted"])

        for change in (
            lambda: tenant_domains.update_domain(self.name, description="Ours"),
            lambda: tenant_domains.delete_domain(self.name),
        ):
            with self.assertRaises(HostedObjectError) as refused:
                change()
            self.assertNotIn("Mailroom", str(refused.exception))
        self.assertTrue(frappe.db.exists("Mail Domain", self.name))


class TestClientHttp(ClientFixtures, HttpTestCase):
    def setUp(self) -> None:
        super().setUp()
        frappe.set_user("Administrator")
        user = frappe.get_doc("User", self.client)
        user.api_key, user.api_secret = frappe.generate_hash(length=15), frappe.generate_hash(length=15)
        secret = user.api_secret
        user.save()
        self.authorization = f"token {user.api_key}:{secret}"

    def call(self, verb: str, method: str, **params):
        return self.send(verb, f"{API}client.{method}", self.authorization, **params)

    def test_an_api_key_creates_and_reads_a_tenant(self) -> None:
        status, body = self.call("GET", "ping")
        self.assertEqual((status, body["data"]), (200, {"client": self.client, "tenant_mail_zone": ZONE}))
        values = {"reference": "suite-9", "title": "http.frappe.test", "contact_email": "ann@acme.example"}
        status, body = self.call("POST", "tenants.create_tenant", **values, limits={"max_accounts": 5})
        self.assertEqual((status, body["data"]["limits"]["max_accounts"]), (201, 5))
        created = body["data"]
        status, body = self.call("POST", "tenants.create_tenant", **values)
        self.assertEqual((status, body["data"]["tenant"]), (200, created["tenant"]))

        # The new tenant's secret works on the tenant API, and only there.
        authorization = f"Tenant {created['tenant']}:{body['data']['secret']}"
        status, profile = self.send("GET", f"{API}tenant.ping", authorization)
        self.assertEqual((status, profile["data"]["tenant"]), (200, created["tenant"]))
        status, _ = self.send("GET", f"{API}client.ping", authorization)
        self.assertEqual(status, 403)
        status, _ = self.send("GET", f"{API}tenant.ping", f"Tenant {created['tenant']}:{created['secret']}")
        self.assertEqual(status, 401)  # the repeated create replaced it

    def test_bad_input_is_a_client_error(self) -> None:
        values = {"reference": "suite-9", "title": "http.frappe.test", "contact_email": "ann@acme.example"}
        cases = (
            ({"reference": "suite-9"}, 400),
            ({**values, "reference": " "}, 400),
            ({**values, "limits": {"max_accounts": "many"}}, 400),
            ({**values, "contact_email": "nobody"}, 422),
        )
        for params, expected in cases:
            with self.subTest(params=params):
                status, body = self.call("POST", "tenants.create_tenant", **params)
                self.assertEqual(status, expected, body)
        for params in ({"limits": "many"}, {"limits": [1]}, {"allowed_ips": 5}):
            with self.subTest(params=params):
                status, body = self.call("POST", "tenants.create_tenant", **values, **params)
                self.assertTrue(400 <= status < 500, (status, body))
        self.assertFalse(frappe.db.exists("Mail Tenant", {"client_reference": "suite-9"}))
        status, body = self.call("GET", "tenants.get_tenant", tenant=self.tenant.name)
        self.assertEqual((status, body["errors"][0]["type"]), (404, "DoesNotExistError"))

    def test_the_key_reaches_nothing_else(self) -> None:
        for path in (
            "/api/v2/document/Mail Tenant",
            f"/api/v2/document/Mail Tenant/{self.tenant.name}",
            "/api/v2/document/Stalwart Cluster",
            "/api/v2/document/Mail Account",
        ):
            with self.subTest(path):
                status, body = self.send("GET", path, self.authorization)
                self.assertIn(status, (401, 403), body)
        status, body = self.send("GET", f"{API}tenant.ping", self.authorization, tenant=self.tenant.name)
        self.assertEqual(status, 401, body)
