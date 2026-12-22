import frappe

from mailroom.mail_service.cluster import old_names, outbound_scan, quota
from mailroom.mail_service.cluster.plan import DISABLED_ROLE_DESCRIPTION
from mailroom.mail_service.tenancy import status_sync
from mailroom.mail_service.tests.test_send_limits import SendingLimitsTestCase
from mailroom.provisioning.ansible import playbook_task_names

LIMIT_KEY, EXEMPT_KEY = old_names.LOOKUP_NAMESPACES


class TestOldNames(SendingLimitsTestCase):
    """A push to a cluster that Suite Cloud configured."""

    def setUp(self) -> None:
        super().setUp()
        self.hooks = [
            self.fake._add("WebHook", {"httpHeaders": {"X-Suite-Cloud-Hook": "sending-usage"}}),
            self.fake._add("WebHook", {"httpHeaders": {"X-Suite-Cloud-Stream": "events"}}),
        ]
        self.mta_hook = self.fake._add("MtaHook", {"httpHeaders": {"X-Suite-Cloud-Hook": "sending-limits"}})
        self.keys = {
            type: self.fake._add(type, {"namespace": namespace, "key": "alice@acme.com"})
            for type, namespace in old_names.LOOKUP_NAMESPACES.items()
        }
        self.dns_server = self.fake._add("DnsServer", {"description": "suite-cloud-example.test"})
        # What an operator added by hand stays.
        self.kept = [
            ("WebHook", self.fake._add("WebHook", {"httpHeaders": {"X-Other": "events"}})),
            ("DnsServer", self.fake._add("DnsServer", {"description": "other"})),
            (LIMIT_KEY, self.fake._add(LIMIT_KEY, {"namespace": "other", "key": "alice@acme.com"})),
        ]

    def test_a_push_deletes_the_old_objects_and_only_those(self) -> None:
        self.cluster.push_config()
        for hook in self.hooks:
            self.assertIsNone(self.fake.get("WebHook", hook))
        self.assertIsNone(self.fake.get("MtaHook", self.mta_hook))
        self.assertIsNone(self.fake.get("DnsServer", self.dns_server))
        for type, key in self.keys.items():
            self.assertIsNone(self.fake.get(type, key))
        for type, id in self.kept:
            self.assertIsNotNone(self.fake.get(type, id), type)
        self.assertEqual(len(self.limit_keys()), 3)

        # Each hook of Mailroom's exists once, and a second push adds none.
        hooks = len(self.fake.all("WebHook"))
        self.cluster.push_config()
        self.assertEqual(len(self.fake.all("WebHook")), hooks)

    def test_hooks_go_before_the_reload_and_the_keys_in_use_after_it(self) -> None:
        for type, namespace in (
            (LIMIT_KEY, quota.LIMIT_NAMESPACE),
            (EXEMPT_KEY, outbound_scan.EXEMPT_NAMESPACE),
        ):
            for key in [k["id"] for k in self.fake.all(type) if k["namespace"] == namespace]:
                del self.fake.objects[type][key]
        self.set_trusted("alice@acme.com")
        for key in [
            k["id"] for k in self.fake.all(EXEMPT_KEY) if k["namespace"] != "suite-cloud-outbound-scan-exempt"
        ]:
            del self.fake.objects[EXEMPT_KEY][key]
        self.fake.calls.clear()

        self.cluster.push_config()
        reload = self.index_of("x:Action/set", lambda args: "ReloadSettings" in str(args))
        for hook in self.hooks:
            self.assertLess(
                self.index_of("x:WebHook/set", lambda args: hook in args.get("destroy", [])), reload
            )
        for type, old_key in self.keys.items():
            created = self.index_of(f"x:{type}/set", lambda args: args.get("create"))
            deleted = self.index_of(f"x:{type}/set", lambda args: old_key in (args.get("destroy") or []))
            self.assertLess(created, reload, type)
            self.assertLess(reload, deleted, type)

    def use_old_role(self) -> str:
        """As the cluster was before the rename: only the old role, which a disabled account has."""

        for role in self.fake.all("Role"):
            if role["description"] in (DISABLED_ROLE_DESCRIPTION, old_names.ROLE_DESCRIPTION):
                del self.fake.objects["Role"][role["id"]]
        return self.fake._add(
            "Role", {"description": old_names.ROLE_DESCRIPTION, "enabledPermissions": {"emailReceive": True}}
        )

    def assert_renamed(self, role: str) -> None:
        self.assertEqual(self.fake.get("Role", role)["description"], DISABLED_ROLE_DESCRIPTION)
        self.assertEqual(len([r for r in self.fake.all("Role") if "disabled" in r["description"]]), 1)

    def test_a_push_renames_the_disabled_role_in_place(self) -> None:
        role = self.use_old_role()
        self.cluster.push_config()
        self.assert_renamed(role)
        self.cluster.push_config()
        self.assert_renamed(role)

    def test_disabling_an_account_before_a_push_renames_the_role(self) -> None:
        role = self.use_old_role()
        account = frappe.get_doc("Mail Account", "alice@acme.com")
        account.set_enabled(False)
        self.assert_renamed(role)
        roles = self.fake.get("Account", account.stalwart_id)["roles"]
        self.assertEqual(roles, {"@type": "Custom", "roleIds": {role: True}})

    def test_a_tenant_s_status_sync_before_a_push_renames_the_role(self) -> None:
        role = self.use_old_role()
        status_sync.sync_roles(self.tenant)
        self.assert_renamed(role)

    def test_a_role_under_each_name_leaves_both(self) -> None:
        role = self.use_old_role()
        self.fake._add("Role", {"description": DISABLED_ROLE_DESCRIPTION})
        self.cluster.push_config()
        self.assertEqual(self.fake.get("Role", role)["description"], old_names.ROLE_DESCRIPTION)

    def test_rotating_the_api_key_deletes_suite_cloud_s(self) -> None:
        keys = f"ApiKey:{self.fake.admin_id}"
        old = self.fake._add(keys, {"description": old_names.API_KEY_DESCRIPTION})
        self.cluster.rotate_api_key()
        self.assertIsNone(self.fake.get(keys, old))
        self.assertEqual([key["description"] for key in self.fake.all(keys)], ["mailroom"])

    def test_the_scanner_install_removes_the_old_shipper_once_rspamd_is_reloaded(self) -> None:
        names = playbook_task_names("install-rspamd.yml")
        steps = [
            "Reload Rspamd with the new configuration",
            "Stop Suite Cloud's scan shipper",
            "Delete Suite Cloud's scan shipper",
            "Reload systemd with the scan shipper",
        ]
        self.assertEqual([name for name in names if name in steps], steps)

    def set_trusted(self, email: str) -> None:
        account = frappe.get_doc("Mail Account", email)
        account.skip_outbound_scan = 1
        account.save()

    def index_of(self, method: str, matches) -> int:
        return next(i for i, (name, args) in enumerate(self.fake.calls) if name == method and matches(args))
