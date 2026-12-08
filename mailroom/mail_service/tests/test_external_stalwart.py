"""Registers a real Stalwart as an external cluster, and takes a tenant of it from a domain to an
account that signs in and gets its mail.

The fake answers as Mailroom expects a server to; this one answers as the pinned release does, to a
login, a plan and a directory that its operator did not make through Mailroom.
"""

import os
import unittest
from urllib.parse import urlsplit

import frappe
import requests

from mailroom.api.mail import accounts, domains, groups, mailing_lists
from mailroom.mail_service.cluster import egress, quota
from mailroom.mail_service.cluster.plan import DISABLED_ROLE_DESCRIPTION
from mailroom.mail_service.stalwart import forget_sessions, get_client
from mailroom.mail_service.stalwart.directory import Domain
from mailroom.mail_service.tests.fixtures import (
    clear_request_cache,
    configure_settings,
    make_external_cluster,
    make_tenant,
    verified_ownership,
)
from mailroom.mail_service.tests.real_stalwart import RealStalwart, pinned_stalwart, resolved_to_loopback
from mailroom.mail_service.tests.test_tenant_api import TenantApiTestCase

HOSTNAME = "stalwart.external.test"  # where Mailroom is told the server is; see resolved_to_loopback
OPERATOR_DOMAIN = "operator.example.org"
ADMIN = f"ops@{OPERATOR_DOMAIN}"  # an administrator signs in with its address
ADMIN_PASSWORD = "the-operator-s-own-password"
OPERATOR_THROTTLE = "the operator's own"
SENDER = "sender@outside.example.net"
JMAP_MAIL = ["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"]


class TestExternalStalwart(TenantApiTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        binary, missing = pinned_stalwart()
        if not binary:
            if os.environ.get("CI"):
                raise AssertionError(f"CI must provide the pinned Stalwart for this check: {missing}")
            raise unittest.SkipTest(missing)

        configure_settings()
        cls.server = RealStalwart(binary)
        cls.addClassCleanup(cls.server.stop)
        cls.server.start()
        cls.enterClassContext(resolved_to_loopback(HOSTNAME))
        cls.enterClassContext(verified_ownership())
        cls.make_operator_s_server()

        # What an operator enters: where the server is, and a login of its own that administers it.
        cls.cluster = make_external_cluster(
            HOSTNAME,
            base_url=f"http://{HOSTNAME}:{cls.server.http_port}",
            admin_username=ADMIN,
            admin_password=ADMIN_PASSWORD,
        )
        cls.addClassCleanup(frappe.db.after_rollback.reset)
        forget_sessions(cls.cluster)
        cls.settings_before = cls.server.management.singleton("SystemSettings").read()
        cls.cluster.connect()
        cls.cluster.reload()

    @classmethod
    def make_operator_s_server(cls) -> None:
        """An administrator, a throttle and a route that are the operator's: nothing of Mailroom's
        made them. The route keeps the server's own domains and hands the rest to the sink."""

        management = cls.server.management
        cls.server.route(egress.local_rules([]))
        domain = management.domains.create_id(Domain(name=OPERATOR_DOMAIN, dkim_algorithms=()))
        management.objects("Account").create(
            {
                "@type": "User",
                "name": ADMIN.partition("@")[0],
                "domainId": domain,
                "roles": {"@type": "Admin"},
                "credentials": {"0": {"@type": "Password", "secret": ADMIN_PASSWORD}},
            }
        )
        # Shaped like Mailroom's own, so only its description keeps it out of a sync's way.
        management.objects("MtaInboundThrottle").create(
            quota.throttle(OPERATOR_THROTTLE, "authenticated_as == 'nobody'", 1000, quota.MINUTE_MS)
        )

    def setUp(self) -> None:
        frappe.flags.do_not_enqueue = True
        self.addCleanup(frappe.db.after_rollback.reset)
        clear_request_cache()
        self.server.sink.clear()
        self.tenant = make_tenant(self.cluster, allow_custom_send_limits=1)
        self.act_as(self.tenant)

    def test_connecting_wrote_only_the_role_and_the_throttles(self) -> None:
        management = self.server.management
        self.assertEqual(self.cluster.status, "Active")
        self.assertIsNotNone(management.roles.find_local(description=DISABLED_ROLE_DESCRIPTION))
        throttles = {t["description"] for t in management.objects("MtaInboundThrottle").get_all()}
        limits = frappe.get_all("Mail Send Limit", {"cluster": self.cluster.name}, ["daily_limit"])
        self.assertEqual(
            throttles,
            {OPERATOR_THROTTLE, quota.SUBMISSION_DESCRIPTION, *(quota.limit_description(l) for l in limits)},
        )
        self.assertEqual(management.singleton("SystemSettings").read(), self.settings_before)
        self.assertEqual(management.objects("WebHook").get_all(), [])
        # The server names its own public URL as its API's; Mailroom keeps to the one it was given.
        self.assertTrue(get_client(self.cluster).connection.api_url.startswith(self.cluster.base_url))
        frappe.set_user("Administrator")
        self.assertEqual(self.cluster.check_drift()["differences"], [])
        again = self.cluster.sync_config()  # the server gives the plan back as it was written
        self.assertEqual((again["updated"], len(again["unchanged"])), ([], len(throttles)))

    def test_a_tenant_s_account_signs_in(self) -> None:
        domains.create_domain("acme.example.org")
        self.verify("acme.example.org")
        account = accounts.create_account(
            "alice@acme.example.org", "alice-s-own-password", disk_quota_gb=2, daily_send_limit=250
        )
        secret = accounts.create_app_password("alice@acme.example.org", "Phone")["secret"]

        live = self.server.management.accounts.find(
            {"name": "alice"}, properties=["emailAddress", "quotas", "roles"]
        )
        self.assertEqual(live["emailAddress"], "alice@acme.example.org")
        self.assertEqual(live["quotas"]["maxDiskQuota"], 2 * 1024**3)
        self.assertEqual(account["daily_send_limit"], 250)
        keys = self.server.management.objects("MemoryLookupKeyValue").get_all(
            filter={"namespace": quota.LIMIT_NAMESPACE}
        )
        self.assertEqual([(key["key"], key["value"]) for key in keys], [("alice@acme.example.org", "250")])

        self.assertEqual(self.sign_in("alice@acme.example.org", secret).status_code, 200)
        self.assertEqual(self.sign_in("alice@acme.example.org", "alice-s-own-password").status_code, 200)
        self.assertEqual(self.sign_in("alice@acme.example.org", "not-the-password").status_code, 401)
        self.assertEqual(self.mail_of("alice@acme.example.org", secret), [])

        # Disabled, it keeps its mailbox and loses its sign-in, by the role the plan put there.
        accounts.set_account_enabled("alice@acme.example.org", False)
        self.assertNotEqual(self.sign_in("alice@acme.example.org", secret).status_code, 200)
        accounts.set_account_enabled("alice@acme.example.org", True)
        self.assertEqual(self.sign_in("alice@acme.example.org", secret).status_code, 200)

    def test_mail_reaches_an_account_by_its_address_alias_group_and_list(self) -> None:
        domains.create_domain("mail.example.org")
        self.verify("mail.example.org")
        accounts.create_account(
            "bob@mail.example.org", "bob-s-own-password", aliases=["robert@mail.example.org"]
        )
        groups.create_group("team@mail.example.org", members=["bob@mail.example.org"])
        mailing_lists.create_mailing_list(
            "news@mail.example.org", recipients=["bob@mail.example.org", "reader@outside.example.net"]
        )
        secret = accounts.create_app_password("bob@mail.example.org", "Phone")["secret"]

        for recipient in ("bob", "robert", "team", "news"):
            self.server.send(SENDER, f"{recipient}@mail.example.org")
        self.server.settle()

        self.assertEqual(self.server.sink.bounced(), set())
        self.assertEqual(
            self.server.sink.relayed(), {"reader@outside.example.net"}
        )  # the list's other reader
        self.assertEqual(
            self.mail_of("bob@mail.example.org", secret),
            [f"{name}@mail.example.org" for name in ("bob", "news", "robert")],
        )
        # A group's mail is kept in the group's mailbox, which its members open.
        self.assertEqual(
            self.mail_of("bob@mail.example.org", secret, shared="team@mail.example.org"),
            ["team@mail.example.org"],
        )

    # --- an account's own view ------------------------------------------------------------

    def sign_in(self, email: str, secret: str) -> requests.Response:
        """Asks for the account's session where its tenant is told its mail is."""

        url = self.tenant.to_api()["jmap_url"]
        return requests.get(f"{url}/.well-known/jmap", auth=(email, secret), timeout=30)

    def mail_of(self, email: str, secret: str, shared: str | None = None) -> list[str]:
        """The addresses of the messages the account finds when it signs in: in its own mailbox,
        or in that of ``shared``, a group it is a member of."""

        session = self.sign_in(email, secret).json()
        api = self.tenant.to_api()["jmap_url"] + urlsplit(session["apiUrl"]).path
        account = session["primaryAccounts"][JMAP_MAIL[1]]
        if shared:
            account = next(id for id, other in session["accounts"].items() if other["name"] == shared)
        found = {"resultOf": "0", "name": "Email/query", "path": "/ids"}
        calls = [
            ["Email/query", {"accountId": account}, "0"],
            ["Email/get", {"accountId": account, "#ids": found, "properties": ["to"]}, "1"],
        ]
        response = requests.post(
            api, json={"using": JMAP_MAIL, "methodCalls": calls}, auth=(email, secret), timeout=30
        )
        response.raise_for_status()
        messages = response.json()["methodResponses"][1][1]["list"]
        return sorted(to["email"] for message in messages for to in message["to"])
