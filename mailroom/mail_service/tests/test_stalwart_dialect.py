from frappe.tests import UnitTestCase

from mailroom.mail_service.stalwart.client import StalwartClient
from mailroom.mail_service.stalwart.connection import ConnectionInfo, JMAPConnection
from mailroom.mail_service.stalwart.dialect import Dialect
from mailroom.mail_service.stalwart.directory import Account, Domain, EmailAlias
from mailroom.mail_service.tests.fake_stalwart import FakeStalwart

V0 = Dialect("v0.16.27")
V1 = Dialect("v1.0.0")
V1_3 = Dialect("v1.3.2")
SECRET = {"@type": "Value", "secret": "pw"}
RELAY = {
    "@type": "Relay",
    "name": "egress-p1",
    "host": "relay.example.com",
    "auth": {"@type": "Basic", "username": "relay", "secret": SECRET},
}


class TestStalwartDialect(UnitTestCase):
    def test_a_release_before_1_0_is_v0(self) -> None:
        self.assertTrue(V0.is_v0)
        self.assertFalse(V1.is_v0)
        self.assertFalse(Dialect("v1.2.3").is_v0)

    def test_v0_gets_its_names_at_every_depth(self) -> None:
        bootstrap = {
            "defaultHostname": "mail.example.test",
            "dataStore": {"@type": "PostgreSql", "connectTimeout": 15000, "host": "db"},
            "blobStore": {
                "@type": "S3",
                "accessKeyId": {"@type": "Value", "value": "AK"},
                "region": {"@type": "Custom", "url": "https://s3.example.test", "region": "eu"},
            },
            "inMemoryStore": {"@type": "Redis", "connectTimeout": 10000},
        }

        self.assertEqual(
            V0.to_server("Bootstrap", bootstrap),
            {
                "serverHostname": "mail.example.test",
                "dataStore": {"@type": "PostgreSql", "timeout": 15000, "host": "db"},
                "blobStore": {
                    "@type": "S3",
                    "accessKey": {"@type": "Value", "value": "AK"},
                    "region": {
                        "@type": "Custom",
                        "customEndpoint": "https://s3.example.test",
                        "customRegion": "eu",
                    },
                },
                "inMemoryStore": {"@type": "Redis", "timeout": 10000},
            },
        )
        self.assertEqual(V1.to_server("Bootstrap", bootstrap), bootstrap)

    def test_v0_answers_come_back_in_1_0_names(self) -> None:
        for object_type, payload in (
            ("Account", {"@type": "User", "aliases": {"0": {"name": "a", "enable": False}}}),
            ("MailingList", {"aliases": {"0": {"name": "b", "enable": True}}}),
            ("Domain", {"name": "example.com", "enable": True}),
            ("MtaConnectionStrategy", {"localIps": {"0": {"localIp": "192.0.2.1", "ehloHostname": "e"}}}),
            ("MtaMilter", {"host": "127.0.0.1", "connectTimeout": 1, "commandTimeout": 2, "dataTimeout": 3}),
            ("NetworkListener", {"implicitTls": True}),
            ("MtaRoute", {"@type": "Relay", "host": "relay.example.test"}),
            ("DnsServer", {"@type": "Route53", "secretKey": "S"}),
            ("DnsServer", {"@type": "Godaddy", "apiKeyId": "K"}),
            ("Metrics", {"openTelemetry": {"@type": "Http", "url": "https://otlp.example.test"}}),
            ("SearchStore", {"@type": "Meilisearch", "maxPolls": 120}),
        ):
            with self.subTest(object_type=object_type):
                sent = V0.to_server(object_type, payload)
                self.assertNotEqual(sent, payload)
                self.assertEqual(V0.from_server(object_type, sent), payload)

    def test_a_patch_without_its_type_is_renamed_by_the_variant_named(self) -> None:
        self.assertEqual(V0.to_server("MtaRoute", {"host": "relay"}, variant="Relay"), {"address": "relay"})
        self.assertEqual(V0.to_server("MtaRoute", {"host": "relay"}), {"host": "relay"})

    def test_v1_drops_what_it_lacks(self) -> None:
        self.assertEqual(
            V1.to_server("DataStore", {"@type": "MySql", "connectTimeout": 15000, "host": "db"}),
            {"@type": "MySql", "host": "db"},
        )
        self.assertEqual(
            V0.to_server("DataStore", {"@type": "MySql", "connectTimeout": 15000}),
            {"@type": "MySql", "timeout": 15000},
        )

    def test_each_release_gets_only_the_events_it_has(self) -> None:
        hook = {
            "enable": True,
            "events": {"dns.build-error": True, "cache.swap-error": True, "auth.error": True},
        }

        self.assertEqual(
            V0.to_server("WebHook", hook)["events"], {"dns.build-error": True, "auth.error": True}
        )
        self.assertEqual(
            V1.to_server("WebHook", hook)["events"], {"cache.swap-error": True, "auth.error": True}
        )

    def test_a_cli_plan_is_renamed_with_its_match_properties(self) -> None:
        plan = [
            {
                "@type": "upsert",
                "object": "MtaMilter",
                "matchOn": ["host", "port"],
                "value": {"scan": {"host": "127.0.0.1", "port": 11332}},
            },
            {"@type": "update", "object": "Bootstrap", "value": {"defaultHostname": "h"}},
            {"@type": "destroy", "object": "Certificate"},
        ]

        self.assertEqual(
            V0.plan_to_server(plan),
            [
                {
                    "@type": "upsert",
                    "object": "MtaMilter",
                    "matchOn": ["hostname", "port"],
                    "value": {"scan": {"hostname": "127.0.0.1", "port": 11332}},
                },
                {"@type": "update", "object": "Bootstrap", "value": {"serverHostname": "h"}},
                {"@type": "destroy", "object": "Certificate"},
            ],
        )
        self.assertEqual(V1.plan_to_server(plan), plan)
        self.assertEqual(plan[0]["matchOn"], ["host", "port"])  # the plan itself is left as it was

    def test_a_relay_s_auth_is_two_properties_before_1_2_2(self) -> None:
        flat = {"name": "egress-p1", "authUsername": "relay", "authSecret": SECRET}
        self.assertEqual(
            V0.to_server("MtaRoute", RELAY), {"@type": "Relay", "address": "relay.example.com", **flat}
        )
        self.assertEqual(
            V1.to_server("MtaRoute", RELAY), {"@type": "Relay", "host": "relay.example.com", **flat}
        )
        self.assertEqual(V1_3.to_server("MtaRoute", RELAY), RELAY)
        patch = {"auth": RELAY["auth"]}
        self.assertEqual(
            V1.to_server("MtaRoute", patch, variant="Relay"), {"authUsername": "relay", "authSecret": SECRET}
        )

    def test_a_relay_s_auth_is_read_back_as_one_object(self) -> None:
        for dialect in (V0, V1):
            with self.subTest(version=dialect.version):
                self.assertEqual(dialect.as_held("MtaRoute", RELAY), RELAY)
                held = dialect.from_server(
                    "MtaRoute", {"@type": "Relay", "authUsername": None, "authSecret": None}
                )
                self.assertEqual(held, {"@type": "Relay", "auth": {"@type": "None"}})

    def test_v0_sets_an_acme_provider_s_description_itself(self) -> None:
        provider = {"directory": "https://acme.example.test/directory", "description": "Mailroom"}
        self.assertNotIn("description", V0.to_server("AcmeProvider", provider))
        self.assertEqual(V1_3.to_server("AcmeProvider", provider), provider)
        self.assertNotIn("description", V0.as_held("AcmeProvider", provider))  # no drift on 0.16

    def test_only_v0_lets_a_node_lease_be_destroyed(self) -> None:
        self.assertTrue(V0.is_cluster_node_destroyable)
        self.assertFalse(V1.is_cluster_node_destroyable)


class TestStalwartClientDialect(UnitTestCase):
    """The client writes and reads 1.0 names whatever the server's release."""

    def setUp(self) -> None:
        self.fake = FakeStalwart()
        install = self.fake.install()
        install.__enter__()
        self.addCleanup(install.__exit__, None, None, None)

    def client(self, dialect: Dialect) -> StalwartClient:
        info = ConnectionInfo(self.fake.base_url, username="admin", password="secret", dialect=dialect)
        return StalwartClient(JMAPConnection(info))

    def test_each_release_stores_its_own_names(self) -> None:
        for dialect, stored in ((V0, "isEnabled"), (V1, "enable")):
            with self.subTest(version=dialect.version):
                client = self.client(dialect)
                domain_id = client.domains.create_id(Domain(name=f"{stored.lower()}.example.com"))
                self.assertIn(stored, self.fake.get("Domain", domain_id))

                client.domains.update(domain_id, {"enable": False})
                self.assertIs(self.fake.get("Domain", domain_id)[stored], False)
                self.assertIs(client.domains.get(domain_id)["enable"], False)

    def test_aliases_are_read_back_in_1_0_names_from_v0(self) -> None:
        client = self.client(V0)
        domain_id = client.domains.create_id(Domain(name="example.com"))
        alias = EmailAlias(name="sales", domain_id=domain_id, enabled=False)
        account_id = client.accounts.create_id(Account(name="ann", domain_id=domain_id, aliases=[alias]))

        self.assertIs(self.fake.get("Account", account_id)["aliases"]["0"]["enabled"], False)
        self.assertIs(client.accounts.get(account_id)["aliases"]["0"]["enable"], False)
