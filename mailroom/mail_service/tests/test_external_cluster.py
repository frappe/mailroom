"""An external cluster: a Stalwart that Mailroom did not deploy and manages only through its API.

The fake stands for a server with settings of its operator's own, which Mailroom must leave alone.
``test_external_stalwart.py`` takes the core of this to a real Stalwart.
"""

from unittest.mock import patch

import frappe
import requests
from frappe.tests import IntegrationTestCase

from mailroom.api import client as client_api
from mailroom.api.mail import accounts, domains, groups, mailing_lists
from mailroom.mail_service.cluster import external, quota
from mailroom.mail_service.cluster.plan import DISABLED_ROLE_DESCRIPTION, cluster_plan
from mailroom.mail_service.cluster.telemetry import get_reporting_servers
from mailroom.mail_service.doctype.stalwart_cluster import stalwart_cluster
from mailroom.mail_service.stalwart import forget_sessions, get_client
from mailroom.mail_service.tenancy import hosted_domain
from mailroom.mail_service.tenancy.placement import pick_cluster
from mailroom.mail_service.tests.fake_stalwart import FakeError, FakeStalwart
from mailroom.mail_service.tests.fixtures import (
    EXTERNAL_ADMIN,
    EXTERNAL_HOSTNAME,
    clear_request_cache,
    configure_settings,
    make_client,
    make_cluster,
    make_external_cluster,
    make_mail_region,
    make_node,
    make_store,
    make_tenant,
    no_dns_provider,
    remove_cluster,
    resolved_domain_records,
    verified_ownership,
)
from mailroom.mail_service.tests.test_tenant_api import TenantApiTestCase
from mailroom.mail_telemetry import install as telemetry_install
from mailroom.mail_telemetry import status as telemetry_status
from mailroom.tests.fixtures import make_zone
from mailroom.utils import clear_config_cache, get_config

ADMIN_PASSWORD = "external-admin-secret"
# Where the server believes it is reached. Nothing answers there: Mailroom must keep to the
# management URL it was given.
PUBLIC_URL = "https://public.external.test"
HOSTED_ZONE = "tenants.test"
MAIL_DOMAIN = "mailroom.mail_service.doctype.mail_domain.mail_domain"
OPERATOR_THROTTLE = "five commands a second"
OWN_OBJECTS = {"Role", "MtaInboundThrottle", "MemoryLookupKeyValue", "Action"}  # all Mailroom writes


class ExternalClusterTestCase(TenantApiTestCase):
    """An external cluster registered and not yet connected, and the server it names."""

    def setUp(self) -> None:
        IntegrationTestCase.setUp(self)  # the tenant API's own setup is for a deployed cluster
        frappe.flags.do_not_enqueue = True
        configure_settings()
        self.cluster = make_external_cluster()
        self.fake = self.serve(self.cluster)
        self._ownership = verified_ownership()
        self._ownership.start()
        self.addCleanup(self._ownership.stop)

    def serve(self, cluster, **kwargs) -> FakeStalwart:
        """A server with settings of its operator's own, for ``cluster``."""

        kwargs = {"admin_user": EXTERNAL_ADMIN, "admin_password": ADMIN_PASSWORD, **kwargs}
        fake = FakeStalwart(base_url=cluster.base_url, public_url=PUBLIC_URL, **kwargs)
        fake.singletons["SystemSettings"] = {"defaultHostname": cluster.hostname}
        fake._add("MtaInboundThrottle", {"description": OPERATOR_THROTTLE, "rate": {"count": 5}})
        fake._add("Role", {"description": "operators"})
        fake._add(
            "WebHook", {"url": "https://hooks.external.test", "httpHeaders": {"X-Suite-Cloud-Hook": "1"}}
        )
        install = fake.install()
        install.__enter__()
        self.addCleanup(install.__exit__, None, None, None)
        self.addCleanup(frappe.db.after_rollback.reset)
        forget_sessions(cluster)
        clear_request_cache()
        return fake

    def connect(self) -> None:
        self.cluster.connect()
        self.cluster.reload()

    def written(self, since: int = 0) -> set[str]:
        """The kinds of object Mailroom has written on the server."""

        return {name.split(":")[1].split("/")[0] for name, _args in self.fake.calls[since:] if "/set" in name}


class TestRegistration(ExternalClusterTestCase):
    def test_a_url_and_a_login_are_all_it_takes(self) -> None:
        cluster = self.cluster
        self.assertEqual(
            (cluster.name, cluster.hostname, cluster.title, cluster.base_url, cluster.status),
            (
                EXTERNAL_HOSTNAME,
                EXTERNAL_HOSTNAME,
                EXTERNAL_HOSTNAME,
                f"https://{EXTERNAL_HOSTNAME}",
                "Pending",
            ),
        )
        for field in (
            "region",
            "dns_zone",
            "label",
            "default_domain",
            "data_store",
            "ssh_user",
            "ssh_public_key",
            "relay_username",
        ):
            self.assertFalse(cluster.get(field), field)
        self.assertEqual(cluster.stalwart_version, get_config("stalwart_version"))
        self.assertFalse(cluster.get_password("ssh_private_key", raise_exception=False))
        self.assertEqual(cluster.get_password("admin_password"), ADMIN_PASSWORD)  # the operator's, kept
        self.assertFalse(frappe.db.exists("DNS Record", {"managed_by": cluster.name}))
        self.assertFalse(frappe.db.exists("Stalwart Node", {"cluster": cluster.name}))
        # The sending limits of any cluster: an account needs one.
        self.assertTrue(frappe.db.exists("Mail Send Limit", {"cluster": cluster.name, "is_default": 1}))
        self.assertEqual(self.fake.calls, [])  # registering asks nothing of the server

    def test_it_is_spoken_to_in_the_release_it_names(self) -> None:
        self.cluster.stalwart_version = "v0.16.27"
        self.cluster.save()  # the operator moved the server; Mailroom holds no store of it
        self.assertTrue(get_client(self.cluster.reload()).connection.dialect.is_v0)

    def test_one_registered_before_1_x_became_the_default_keeps_0_16(self) -> None:
        from mailroom.patches import keep_stalwart_version_of_existing_servers

        self.cluster.db_set("stalwart_version", None)
        keep_stalwart_version_of_existing_servers.execute()
        self.assertEqual(self.cluster.reload().stalwart_version, "v0.16.27")

    def test_the_hostname_defaults_to_the_url_s(self) -> None:
        remove_cluster("jmap.external.test")
        cluster = make_external_cluster(hostname=None, base_url="https://jmap.external.test:8443/")
        self.assertEqual(
            (cluster.name, cluster.base_url), ("jmap.external.test", "https://jmap.external.test:8443")
        )

    def test_a_bad_url_is_refused(self) -> None:
        for url in (
            "",
            EXTERNAL_HOSTNAME,
            f"ftp://{EXTERNAL_HOSTNAME}",
            f"https://{EXTERNAL_HOSTNAME}/jmap",
            f"https://{EXTERNAL_HOSTNAME}:port",
            f"https://{EXTERNAL_HOSTNAME}?x=1",
        ):
            with self.subTest(url=url):
                self.assertRaisesRegex(
                    frappe.ValidationError, "Base URL", make_external_cluster, base_url=url
                )

    def test_it_needs_a_credential(self) -> None:
        self.assertRaisesRegex(
            frappe.ValidationError,
            "Admin Password or an API Key",
            make_external_cluster,
            admin_username=None,
            admin_password=None,
        )
        self.assertRaisesRegex(
            frappe.ValidationError, "Admin Username", make_external_cluster, admin_username=" "
        )

    def test_what_belongs_to_a_deployment_is_refused(self) -> None:
        store = make_store("Data", "RocksDb", path="/var/lib/stalwart")
        for field, value in (
            ("dns_zone", make_zone("external-zone.test", is_default=0).name),
            ("data_store", store.name),
            ("additional_hostnames", "mx.external.test"),
            ("remove_existing_certificates", 1),
        ):
            with self.subTest(field=field):
                self.assertRaisesRegex(
                    frappe.ValidationError,
                    "does not apply to an external cluster",
                    make_external_cluster,
                    **{field: value},
                )

    def test_the_type_is_fixed_once_registered(self) -> None:
        self.cluster.cluster_type = "Deployed"
        self.assertRaises(frappe.CannotChangeConstantError, self.cluster.save)

        deployed = make_cluster(multi_node=False)
        self.assertEqual(deployed.cluster_type, "Deployed")
        deployed.cluster_type = "External"
        self.assertRaises(frappe.CannotChangeConstantError, deployed.save)

    def test_a_deployed_cluster_still_needs_its_store(self) -> None:
        remove_cluster("mail.blr.frappe.test")
        cluster = frappe.get_doc({"doctype": "Stalwart Cluster", "region": make_mail_region("blr")})
        self.assertRaises(frappe.MandatoryError, cluster.insert)

    def test_only_a_deployed_cluster_needs_insights(self) -> None:
        with patch.object(stalwart_cluster, "is_insights_installed", return_value=False):
            self.assertRaisesRegex(
                frappe.ValidationError, "Install the Insights app", make_cluster, multi_node=False
            )
            make_external_cluster()

    def test_an_existing_deployed_cluster_is_saved_without_insights(self) -> None:
        deployed = make_cluster(multi_node=False)
        self.addCleanup(remove_cluster, deployed.name)
        with patch.object(stalwart_cluster, "is_insights_installed", return_value=False):
            deployed.save()

    def test_it_is_deleted_without_a_zone_to_clean(self) -> None:
        self.cluster.is_default = 0
        self.cluster.delete()
        self.assertFalse(frappe.db.exists("Mail Send Limit", {"cluster": EXTERNAL_HOSTNAME}))


class TestConnection(ExternalClusterTestCase):
    def test_a_connected_cluster_is_active_and_holds_only_mailroom_s_own(self) -> None:
        singletons = frappe.parse_json(frappe.as_json(self.fake.singletons))
        self.assertNotEqual(pick_cluster(), self.cluster.name)  # nothing is placed on it yet

        result = self.cluster.connect()

        self.cluster.reload()
        self.assertEqual(self.cluster.status, "Active")
        self.assertEqual(self.cluster.config_version, 1)
        self.assertEqual((result["updated"], result["unchanged"]), ([], []))  # all of it is new
        self.assertLessEqual(self.written(), OWN_OBJECTS)
        self.assertEqual(self.fake.singletons, singletons)
        self.assertIsNotNone(self.fake.find("Role", description=DISABLED_ROLE_DESCRIPTION))
        throttles = {throttle["description"] for throttle in self.fake.all("MtaInboundThrottle")}
        limits = frappe.get_all("Mail Send Limit", {"cluster": self.cluster.name}, ["daily_limit"])
        self.assertEqual(
            throttles,
            {OPERATOR_THROTTLE, quota.SUBMISSION_DESCRIPTION, *(quota.limit_description(l) for l in limits)},
        )
        # What a sync of a deployed cluster removes as left from an older release is the operator's here.
        self.assertEqual(len(self.fake.all("WebHook")), 1)
        self.assertIsNotNone(self.fake.find("Role", description="operators"))

    def test_the_plan_is_the_role_and_the_throttles(self) -> None:
        self.assertEqual([op["object"] for op in cluster_plan(self.cluster)], ["Role", "MtaInboundThrottle"])
        self.assertIn(DISABLED_ROLE_DESCRIPTION, self.cluster.preview_plan())

    def test_the_server_is_reached_only_at_its_management_url(self) -> None:
        # The session names the server's public URL, where nothing answers in this test.
        self.connect()
        self.assertEqual(get_client(self.cluster).connection.api_url, f"{self.cluster.base_url}/jmap")

    def test_a_connected_cluster_takes_tenants(self) -> None:
        self.connect()
        self.cluster.is_default = 1
        self.cluster.save()
        self.assertEqual(pick_cluster(), self.cluster.name)
        # A region is not needed, and one makes it the cluster of that region.
        # A region is not needed: without one it is in no region a client can ask for.
        self.assertNotIn(None, self.regions_offered())
        # One registered with a region is a cluster of that region.
        regional = make_external_cluster("mail.regional.test", region=make_mail_region("ext"))
        self.serve(regional)
        regional.connect()
        self.assertEqual(pick_cluster("ext"), regional.name)
        self.assertIn("ext", self.regions_offered())

    def regions_offered(self) -> list[str]:
        frappe.set_user(make_client())
        frappe.utils.set_request(headers={})
        try:
            return [region["code"] for region in client_api.list_mail_regions()]
        finally:
            frappe.set_user("Administrator")

    def test_a_refused_login_leaves_it_pending(self) -> None:
        self.fake.admin_password = "changed-on-the-server"
        self.assertRaisesRegex(frappe.ValidationError, "refused the credentials", self.cluster.connect)
        self.assertEqual(frappe.db.get_value("Stalwart Cluster", self.cluster.name, "status"), "Pending")
        self.assertEqual(self.written(), set())

    def test_a_server_that_does_not_answer_leaves_it_pending(self) -> None:
        with patch.object(self.fake, "handle", side_effect=requests.ConnectionError("refused")):
            self.assertRaisesRegex(frappe.ValidationError, "could not be reached", self.cluster.connect)
        self.assertEqual(frappe.db.get_value("Stalwart Cluster", self.cluster.name, "status"), "Pending")

    def test_something_else_at_the_url_is_not_taken_for_a_stalwart(self) -> None:
        with patch.object(self.fake, "_session", return_value={"capabilities": {}, "primaryAccounts": {}}):
            self.assertRaisesRegex(
                frappe.ValidationError, "did not answer as a Stalwart management API", self.cluster.connect
            )
        self.assertEqual(frappe.db.get_value("Stalwart Cluster", self.cluster.name, "status"), "Pending")

    def test_a_login_that_is_not_an_administrator_is_refused(self) -> None:
        member = self.fake._add("Account", {"@type": "User", "name": "bob", "roles": {"@type": "User"}})
        self.fake.add_token("member-key", member)
        cluster = make_external_cluster(admin_username=None, admin_password=None, api_key="member-key")
        forget_sessions(cluster)
        self.assertRaisesRegex(frappe.ValidationError, "not an administrator", cluster.connect)
        self.assertEqual(frappe.db.get_value("Stalwart Cluster", cluster.name, "status"), "Pending")
        self.assertEqual(self.written(), set())

    def test_both_credentials_must_work(self) -> None:
        # The key is what Mailroom works with; the login is what app passwords are made with.
        self.fake.add_token("admin-key")
        cluster = make_external_cluster(api_key="admin-key", admin_password="not-the-password")
        forget_sessions(cluster)
        self.assertRaisesRegex(frappe.ValidationError, "refused the credentials", cluster.connect)
        cluster.admin_password = ADMIN_PASSWORD
        cluster.save()
        cluster.connect()
        self.assertEqual(frappe.db.get_value("Stalwart Cluster", cluster.name, "status"), "Active")

    def test_settings_the_server_refuses_leave_it_pending(self) -> None:
        apply = FakeStalwart._set

        def refuse_throttles(fake, type, *args):
            if type == "MtaInboundThrottle":
                raise FakeError("forbidden", "read-only settings")
            return apply(fake, type, *args)

        with patch.object(FakeStalwart, "_set", refuse_throttles):
            self.assertRaisesRegex(
                frappe.ValidationError, "refused Mailroom's settings", self.cluster.connect
            )
        self.assertEqual(frappe.db.get_value("Stalwart Cluster", self.cluster.name, "status"), "Pending")

    def test_a_disabled_cluster_is_not_connected(self) -> None:
        self.cluster.db_set("enabled", 0)  # a save would refuse: the only cluster is the default one
        self.assertRaisesRegex(frappe.ValidationError, "Enable the cluster", self.cluster.connect)
        self.assertEqual(self.fake.calls, [])

    def test_only_an_external_cluster_is_connected_and_only_an_active_one_synced(self) -> None:
        self.assertRaisesRegex(frappe.ValidationError, "verify the connection", self.cluster.sync_config)
        deployed = make_cluster(multi_node=False)
        self.assertRaisesRegex(frappe.ValidationError, "Only an external cluster", deployed.connect)

    def test_new_credentials_of_an_active_cluster_are_checked_on_save(self) -> None:
        self.connect()
        calls = len(self.fake.calls)
        self.cluster.title = "Acme's own server"
        self.cluster.save()
        self.assertEqual(len(self.fake.calls), calls)  # nothing about the connection changed

        self.cluster.admin_password = "mistyped"
        self.assertRaisesRegex(frappe.ValidationError, "refused the credentials", self.cluster.save)

        self.fake.admin_password = "rotated-on-the-server"
        self.cluster.admin_password = "rotated-on-the-server"
        self.cluster.save()
        self.assertEqual(self.cluster.get_password("admin_password"), "rotated-on-the-server")
        self.assertEqual(self.cluster.status, "Active")

    def test_a_sync_removes_only_mailroom_s_own_stale_throttles(self) -> None:
        self.connect()
        stale = self.fake._add("MtaInboundThrottle", {"description": f"{quota.LIMIT_PREFIX}7"})
        since = len(self.fake.calls)

        self.cluster.sync_config()

        self.assertIsNone(self.fake.get("MtaInboundThrottle", stale))
        self.assertIsNotNone(self.fake.find("MtaInboundThrottle", description=OPERATOR_THROTTLE))
        self.assertEqual(len(self.fake.all("WebHook")), 1)
        self.assertLessEqual(self.written(since), OWN_OBJECTS)
        self.assertEqual(self.cluster.check_drift()["differences"], [])


class TestDeploymentOnly(ExternalClusterTestCase):
    def test_what_mailroom_does_on_its_own_servers_is_refused(self) -> None:
        self.connect()
        calls = len(self.fake.calls)
        for action in (
            "finish_bootstrap",
            "replace_dkim_keys",
            "upgrade_nodes",
            "upgrade_to_default_version",
            "sync_stores",
            "restart_nodes",
            "install_mailroom_tokens",
            "install_outbound_scanners",
            "rotate_api_key",
        ):
            with self.subTest(action=action):
                self.assertRaisesRegex(
                    frappe.ValidationError, "is an external cluster", getattr(self.cluster, action)
                )
        self.assertEqual(len(self.fake.calls), calls)
        self.assertFalse(frappe.db.exists("Server Job", {"server": self.cluster.name}))

    def test_it_takes_no_node_gateway_or_pool(self) -> None:
        self.assertRaisesRegex(frappe.ValidationError, "has no Stalwart Node", make_node, self.cluster)
        for doctype in ("Egress Gateway", "Egress IP Pool"):
            doc = frappe.get_doc(
                {
                    "doctype": doctype,
                    "cluster": self.cluster.name,
                    "title": "Out",
                    "ipv4_address": "203.0.113.9",
                }
            )
            with self.subTest(doctype=doctype):
                self.assertRaisesRegex(frappe.ValidationError, f"has no {doctype}", doc.insert)

    def test_telemetry_and_the_scan_are_not_rolled_out_to_it(self) -> None:
        self.connect()
        deployed = make_cluster(multi_node=False)
        deployed.db_set("status", "Active")
        with patch.object(telemetry_install.push, "resync_cluster_after_commit") as resync:
            telemetry_install.switch_off_push()
        self.assertEqual([call.args[0] for call in resync.call_args_list], [deployed.name])
        with (
            patch.object(telemetry_install, "is_telemetry_enabled", return_value=True),
            patch.object(telemetry_install, "roll_out", return_value=[]) as roll_out,
        ):
            telemetry_install.start_telemetry_jobs()
        self.assertEqual([call.args[0].name for call in roll_out.call_args_list], [deployed.name])

        self.cluster.run_method("onload")
        self.assertFalse(self.cluster.get("__onload"))  # no nodes whose scanner could be outdated

    def test_it_shows_no_server_status_and_gives_the_alerts_nothing_to_watch(self) -> None:
        # The form's indicators and the Server Alerts both come from what a server reports with its
        # Mailroom token. No server of an external cluster has one, so there is nothing to show or
        # to find silent.
        configure_settings(enable_telemetry=1, outbound_scan_mode="Enforce")
        self.connect()
        self.assertEqual(telemetry_status.cluster_summary(self.cluster), {"indicators": [], "statuses": []})
        self.assertEqual(telemetry_status.get_cluster_summary(self.cluster.name)["indicators"], [])
        self.assertEqual(get_reporting_servers(self.cluster), [])


class TestTenantsOfAnExternalCluster(ExternalClusterTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.connect()
        self.tenant = make_tenant(self.cluster)
        self.act_as(self.tenant)

    def test_a_tenant_is_told_where_its_mail_is(self) -> None:
        payload = self.tenant.to_api()
        self.assertEqual(
            (payload["cluster"], payload["jmap_url"], payload["mail_hostname"]),
            (self.cluster.name, self.cluster.base_url, EXTERNAL_HOSTNAME),
        )

    def test_a_domain_shows_the_records_the_server_wants(self) -> None:
        domain = domains.create_domain("acme.com")

        self.assertIsNotNone(self.fake.find("Domain", name="acme.com"))
        records = {record["category"]: record for record in domain["dns_records"]}
        # The SPF a deployed cluster rewrites to its own include stays as the server gave it.
        self.assertEqual(records["SPF"]["value"], "v=spf1 mx ra=postmaster -all")
        self.assertEqual(records["MX"]["value"], EXTERNAL_HOSTNAME)
        self.assertFalse(frappe.db.exists("DNS Record", {"managed_by": self.cluster.name}))

        # With no include to look for, the SPF row is checked like every other: as it is written.
        with (
            patch(f"{MAIL_DOMAIN}.verify_dns_record", return_value=True) as verify,
            patch(f"{MAIL_DOMAIN}.verify_spf_record") as verify_spf,
        ):
            self.assertTrue(domains.verify_dns_records("acme.com")["is_verified"])
        verify_spf.assert_not_called()
        self.assertIn(
            ("acme.com", "TXT", "v=spf1 mx ra=postmaster -all"), [c.args for c in verify.call_args_list]
        )

    def test_a_hosted_domain_is_published_in_mailroom_s_own_zone(self) -> None:
        # The zone is Mailroom's whatever the cluster: the records point at the external server.
        frappe.set_user("Administrator")
        make_zone(HOSTED_ZONE, is_default=0)
        self.set_hosted_zone(HOSTED_ZONE)
        self.addCleanup(self.set_hosted_zone, None)
        name = f"acme.{HOSTED_ZONE}"
        frappe.db.delete("DNS Record", {"dns_zone": HOSTED_ZONE})

        with no_dns_provider(), resolved_domain_records(True):
            domain, created = hosted_domain.ensure_domain(self.tenant, "acme")
            state = hosted_domain.verify(domain)

        self.assertTrue(created)
        self.assertEqual(state["domain"], name)
        published = frappe.get_all(
            "DNS Record", {"managed_by_doctype": "Mail Domain", "managed_by": name}, ["host", "type", "value"]
        )
        self.assertIn(("acme", "MX", EXTERNAL_HOSTNAME), [(r.host, r.type, r.value) for r in published])
        self.assertIn(
            ("acme", "TXT", "v=spf1 mx ra=postmaster -all"), [(r.host, r.type, r.value) for r in published]
        )

    @staticmethod
    def set_hosted_zone(zone: str | None) -> None:
        frappe.db.set_single_value("Mailroom Settings", "tenant_mail_zone", zone)
        clear_config_cache()

    def test_a_tenant_s_directory_is_made_on_the_server(self) -> None:
        domains.create_domain("acme.com")
        self.verify("acme.com")
        since = len(self.fake.calls)

        account = accounts.create_account(
            "alice@acme.com", "secret-pw", aliases=["a.smith@acme.com"], disk_quota_gb=2, daily_send_limit=250
        )
        groups.create_group("sales@acme.com", members=["alice@acme.com"])
        mailing_lists.create_mailing_list("news@acme.com", recipients=["reader@example.net"])

        alice = self.fake.find("Account", name="alice")
        self.assertEqual(alice["quotas"]["maxDiskQuota"], 2 * 1024**3)
        self.assertEqual([alias["name"] for alias in alice["aliases"].values()], ["a.smith"])
        self.assertEqual(account["daily_send_limit"], 250)
        key = self.fake.find("MemoryLookupKeyValue", namespace=quota.LIMIT_NAMESPACE, key="alice@acme.com")
        self.assertEqual(key["value"], "250")
        sales = self.fake.find("Account", name="sales")
        self.assertEqual(sales["@type"], "Group")
        self.assertIn(sales["id"], alice["memberGroupIds"])
        self.assertEqual(
            list(self.fake.find("MailingList", name="news")["recipients"]), ["reader@example.net"]
        )
        self.assertLessEqual(
            self.written(since), {"Account", "MailingList", "MemoryLookupKeyValue", "Action"}
        )

    def test_an_app_password_is_made_with_the_admin_login(self) -> None:
        domains.create_domain("acme.com")
        self.verify("acme.com")
        accounts.create_account("alice@acme.com", "secret-pw")

        created = accounts.create_app_password("alice@acme.com", "Phone")

        self.assertTrue(created["secret"].startswith("apppassword-"))
        self.assertEqual(len(accounts.list_app_passwords("alice@acme.com")["items"]), 1)

    def test_a_cluster_with_only_a_key_says_what_an_app_password_needs(self) -> None:
        self.fake.add_token("admin-key")
        frappe.set_user("Administrator")
        self.cluster.update({"api_key": "admin-key", "admin_password": None, "admin_username": None})
        self.cluster.save()
        self.act_as(self.tenant)
        domains.create_domain("acme.com")
        self.verify("acme.com")
        accounts.create_account("alice@acme.com", "secret-pw")
        self.assertIsNotNone(self.fake.find("Account", name="alice"))  # the key manages the directory

        with self.assertRaisesRegex(frappe.ValidationError, "has no admin password"):
            accounts.create_app_password("alice@acme.com", "Phone")

    def test_a_disabled_account_gets_the_role(self) -> None:
        domains.create_domain("acme.com")
        self.verify("acme.com")
        accounts.create_account("alice@acme.com", "secret-pw")

        accounts.set_account_enabled("alice@acme.com", False)

        role = self.fake.find("Role", description=DISABLED_ROLE_DESCRIPTION)
        roles = self.fake.find("Account", name="alice")["roles"]
        self.assertEqual((roles["@type"], list(roles["roleIds"])), ("Custom", [role["id"]]))

    def test_relaying_and_the_scan_exemption_are_refused(self) -> None:
        with self.assertRaisesRegex(frappe.ValidationError, "cannot relay"):
            domains.create_domain("relay.com", allow_relaying=True)
        self.assertIsNone(self.fake.find("Domain", name="relay.com"))

        domains.create_domain("acme.com")
        self.verify("acme.com")
        self.assertRaisesRegex(
            frappe.ValidationError, "cannot relay", domains.update_domain, "acme.com", allow_relaying=True
        )
        accounts.create_account("alice@acme.com", "secret-pw")
        frappe.set_user("Administrator")
        account = frappe.get_doc("Mail Account", "alice@acme.com")
        account.skip_outbound_scan = 1
        self.assertRaisesRegex(frappe.ValidationError, "no outbound spam scan", account.save)

    def test_the_helper_knows_an_external_cluster_by_name(self) -> None:
        frappe.set_user("Administrator")
        self.assertTrue(external.is_external(self.cluster.name))
        self.assertFalse(external.is_external(make_cluster(multi_node=False).name))
        self.assertFalse(external.is_external(None))
