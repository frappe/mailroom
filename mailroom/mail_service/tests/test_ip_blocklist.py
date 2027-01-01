"""The IP blocklist: the files Mailroom renders for a node, the playbook that writes them, and the
node script that loads the listed networks into nftables."""

import ast
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import MagicMock, patch

import frappe
import yaml
from frappe.tests import UnitTestCase

from mailroom.mail_service.cluster import bootstrap, egress, ip_blocklist
from mailroom.mail_service.tests.fixtures import make_node
from mailroom.mail_service.tests.test_tenant_api import TenantApiTestCase
from mailroom.provisioning.ansible import playbook_path, playbook_task_names
from mailroom.tests.fixtures import configure_settings

EXECUTE = "mailroom.mailroom.doctype.server_job.server_job.ServerJob.execute"
URL = "https://lists.example.test/api/method/ip_blocklist.get"
REPORT_URL = "https://mailroom.example.test/api/v2/method/mailroom.api.ip_blocklist.report"
SERVICE = f"/etc/systemd/system/{ip_blocklist.UNIT}.service"
TIMER = f"/etc/systemd/system/{ip_blocklist.UNIT}.timer"


def named_tasks(tasks: list[dict]) -> dict[str, dict]:
    """Every task of a play by its name, blocks included and looked into."""

    found = {}
    for task in tasks:
        found[task["name"]] = task
        found.update(named_tasks(task.get("block") or []))
    return found


def load_script():
    spec = importlib.util.spec_from_file_location("update_ip_blocklist", ip_blocklist.SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class IpBlocklistTestCase(TenantApiTestCase):
    def setUp(self) -> None:
        super().setUp()
        frappe.set_user("Administrator")
        # A change reaches every running node of the site, which may hold real ones.
        self.roll_out = self.enterContext(patch.object(ip_blocklist, "enqueue_install_on_every_node"))
        configure_settings(
            ip_blocklist_url=URL, ip_blocklist_trusted_networks="198.51.100.7\n2001:db8:5::/48"
        )
        self.node = make_node(self.cluster)
        self.node.db_set("status", "Active")  # a node inserts as Pending


class TestNodeFiles(IpBlocklistTestCase):
    def test_the_files_hold_the_script_and_its_config(self) -> None:
        files = ip_blocklist.get_files(self.cluster)
        self.assertEqual(files[ip_blocklist.SCRIPT_PATH], ip_blocklist.SOURCE.read_text())
        config = json.loads(files[ip_blocklist.CONFIG_PATH])
        self.assertEqual(config["url"], URL)
        self.assertEqual(config["ports"], [465, 587, 143, 993, 110, 995, 443, 4190])  # port 25 stays open
        # The cluster's own node, then what the settings name.
        self.assertEqual(config["trusted"], ["198.51.100.7/32", "2001:db8:5::/48", "203.0.113.10/32"])
        self.assertIn(
            f"ExecStart=/usr/bin/python3 {ip_blocklist.SCRIPT_PATH} {ip_blocklist.CONFIG_PATH}",
            files[SERVICE],
        )
        self.assertIn("OnUnitActiveSec=5min", files[TIMER])
        # Each run is reported to Mailroom with the node's token, which Stalwart's environment holds.
        self.assertTrue(config["report_url"].endswith("/api/v2/method/mailroom.api.ip_blocklist.report"))
        self.assertIn("EnvironmentFile=-/etc/stalwart/stalwart.env\n", files[SERVICE])
        # Ansible templates the variables it is given, so no file may hold Jinja.
        for path, content in files.items():
            with self.subTest(path):
                self.assertIsNone(re.search(r"\{\{|\{%|\{#", content))

    def test_a_disabled_node_is_not_trusted(self) -> None:
        other = make_node(self.cluster, ipv4="203.0.113.11", ipv6_address="2001:db8::11")
        self.assertIn("2001:db8::11/128", ip_blocklist.get_trusted_networks(self.cluster))
        other.db_set("status", "Disabled")
        trusted = ip_blocklist.get_trusted_networks(self.cluster)
        self.assertNotIn("203.0.113.11/32", trusted)
        self.assertNotIn("2001:db8::11/128", trusted)

    def test_only_a_node_blocks_the_listed_networks(self) -> None:
        variables = bootstrap.build_node_variables({"node": self.node.name})
        self.assertIs(variables["install_ip_blocklist"], True)
        self.assertEqual(variables["ip_blocklist_files"], ip_blocklist.get_files(self.cluster))
        self.assertEqual(variables["ip_blocklist_unit"], "mailroom-ip-blocklist")

        gateway = frappe.get_doc(
            {
                "doctype": "Egress Gateway",
                "cluster": self.cluster.name,
                "ipv4_address": "203.0.113.50",
                "ssh_host_keys": "203.0.113.50 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeHostKeyForTests",
            }
        ).insert()
        self.assertNotIn("install_ip_blocklist", egress.build_gateway_variables({"gateway": gateway.name}))

        names = playbook_task_names(ip_blocklist.PLAYBOOK)
        # The timer before the load, so a node whose first load fails tries again by itself.
        order = [
            "Install nftables",
            "Write the IP blocklist files",
            "Reload systemd with the IP blocklist",
            "Start the IP blocklist timer",
            "Load the IP blocklist",
        ]
        self.assertEqual(sorted(order, key=names.index), order)

    def test_only_the_install_job_needs_the_blocklist(self) -> None:
        """install-stalwart.yml imports the play before Stalwart is configured: nothing in it may
        stop a provisioning or an upgrade, while the job an operator starts for the blocklist
        fails when the blocklist does."""

        with open(playbook_path("install-stalwart.yml")) as file:
            imports = [play for play in yaml.safe_load(file) if "import_playbook" in play]
        (imported,) = [play for play in imports if play["import_playbook"] == ip_blocklist.PLAYBOOK]
        self.assertEqual(imported["vars"], {"ip_blocklist_required": False})
        for playbook in ("bootstrap-cluster.yml", "configure-node.yml", "upgrade-stalwart.yml"):
            with self.subTest(playbook):  # what the play must not stop comes after it
                names = playbook_task_names(playbook)
                self.assertNotIn("IP blocklist", names[-1])

        with open(playbook_path(ip_blocklist.PLAYBOOK)) as file:
            (play,) = yaml.safe_load(file)
        (whole,) = play["tasks"]  # one block, so the switch covers the install and the removal
        self.assertEqual(whole["when"], "install_ip_blocklist is defined")  # a gateway skips it all
        self.assertEqual(whole["ignore_errors"], "{{ not (ip_blocklist_required | default(true) | bool) }}")
        tasks = named_tasks(play["tasks"])
        self.assertEqual(
            sorted(tasks),
            sorted(
                [
                    whole["name"],
                    *[b["name"] for b in whole["block"]],
                    *playbook_task_names(ip_blocklist.PLAYBOOK),
                ]
            ),
        )
        self.assertTrue(all("ignore_errors" not in task for name, task in tasks.items() if task is not whole))
        # A fresh run of the files just written, not the end of one under way.
        self.assertEqual(tasks["Load the IP blocklist"]["systemd"]["state"], "restarted")
        self.assertNotIn("ip_blocklist_required", bootstrap.build_node_variables({"node": self.node.name}))

    def test_no_file_may_hold_a_template(self) -> None:
        """Ansible renders a template on the Mailroom server, so one in a file would run there."""

        with patch.object(ip_blocklist, "get_trusted_networks", return_value=["{{ lookup('pipe', 'id') }}"]):
            self.assertRaises(frappe.ValidationError, ip_blocklist.get_files, self.cluster)
            self.assertRaises(
                frappe.ValidationError, bootstrap.build_node_variables, {"node": self.node.name}
            )

    def test_a_blank_url_removes_the_blocklist(self) -> None:
        configure_settings(ip_blocklist_url="")
        variables = bootstrap.build_node_variables({"node": self.node.name})
        self.assertIs(variables["install_ip_blocklist"], False)
        # The paths stay, so the playbook knows what to delete.
        self.assertEqual(
            sorted(variables["ip_blocklist_files"]),
            sorted([ip_blocklist.SCRIPT_PATH, ip_blocklist.CONFIG_PATH, SERVICE, TIMER]),
        )
        names = playbook_task_names(ip_blocklist.PLAYBOOK)
        self.assertLess(
            names.index("Stop the IP blocklist timer"), names.index("Delete the IP blocklist table")
        )


class TestSettings(IpBlocklistTestCase):
    def test_the_url_is_fetched_over_https_only(self) -> None:
        urls = (
            "http://lists.example.test/list",
            "file:///etc/passwd",
            "lists.example.test",
            "https://",
            "https://[lists.example.test/list",  # urlsplit raises
            "https://lists.example.test/a list",
            "https://lists.example.test/{{ lookup }}",  # Ansible would read it as a template
            "HTTPS://lists.example.test/list",  # the node script wants it as written
        )
        for url in urls:
            with self.subTest(url):
                self.assertRaises(frappe.ValidationError, configure_settings, ip_blocklist_url=url)

    def test_trusted_networks_are_addresses_or_networks(self) -> None:
        values = (
            "mailroom.example.test",
            "198.51.100.7/24",
            "300.1.1.1",
            "fe80::%eth0/64",  # a scope means nothing to a node's firewall
            "fe80::%{{lookup('pipe','id')}}/64",  # and Ansible would read this one as a template
        )
        for value in values:
            with self.subTest(value):
                self.assertRaises(
                    frappe.ValidationError, configure_settings, ip_blocklist_trusted_networks=value
                )
        configure_settings(ip_blocklist_trusted_networks=" 198.51.100.0/24  \n\n2001:db8::1 ")
        settings = frappe.get_single("Mailroom Settings")
        self.assertEqual(settings.ip_blocklist_trusted_networks, "198.51.100.0/24\n2001:db8::1/128")

    def test_a_change_reaches_every_running_node(self) -> None:
        self.roll_out.reset_mock()
        configure_settings(acme_contact_email="other@example.test")
        self.roll_out.assert_not_called()  # another setting
        configure_settings(ip_blocklist_trusted_networks="198.51.100.8")
        self.roll_out.assert_called_once_with()
        configure_settings(ip_blocklist_url="")
        self.assertEqual(self.roll_out.call_count, 2)  # a blank URL removes the blocklist

    def test_a_blocklist_without_trusted_networks_warns(self) -> None:
        with patch.object(frappe, "msgprint") as msgprint:
            configure_settings(ip_blocklist_trusted_networks="198.51.100.8")
            msgprint.assert_not_called()
            configure_settings(ip_blocklist_trusted_networks="")
            self.assertIn("No Trusted Networks", msgprint.call_args.args[0])

    def test_a_site_without_a_blocklist_queues_nothing(self) -> None:
        """A field never saved reads as None, and the first save stores it blank."""

        frappe.db.delete("Singles", {"doctype": "Mailroom Settings", "field": ("in", ip_blocklist.SETTINGS)})
        self.roll_out.reset_mock()
        for email in ("first@example.test", "second@example.test"):
            configure_settings(acme_contact_email=email)
        self.roll_out.assert_not_called()

    def test_install_jobs(self) -> None:
        pending = make_node(self.cluster, ipv4="203.0.113.11")
        with patch(EXECUTE):
            name = self.node.install_ip_blocklist()
            jobs = frappe.get_all(
                "Server Job", {"name": ("in", ip_blocklist.install_on_every_node())}, pluck="server"
            )
        job = frappe.get_doc("Server Job", name)
        self.assertEqual((job.playbook, job.server), ("install-ip-blocklist.yml", self.node.name))
        self.assertIn(self.node.name, jobs)
        self.assertNotIn(pending.name, jobs)  # not provisioned yet: its provisioning installs it
        frappe.set_user("Guest")
        self.addCleanup(frappe.set_user, "Administrator")
        self.assertRaises(frappe.PermissionError, self.node.install_ip_blocklist)


class TestNodeScript(UnitTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.script = load_script()
        self.loaded: list[str] = []
        self.errors: list[str] = []  # what nft answers, in order; nothing means it loaded
        self.enterContext(patch.object(self.script, "load", side_effect=self.load))
        self.list_tables = self.script.has_table  # the real one
        self.has_table = self.enterContext(patch.object(self.script, "has_table", return_value=True))

    def load(self, ruleset: str) -> str:
        self.loaded.append(ruleset)
        return self.errors.pop(0) if self.errors else ""

    def run_script(self, listed: list[str], trusted: tuple[str, ...] = (), **config) -> None:
        config = {"url": URL, "ports": [993, 443], "trusted": list(trusted), **config}
        with tempfile.NamedTemporaryFile("w", suffix=".json") as file:
            json.dump(config, file)
            file.flush()
            with patch.object(self.script, "fetch", return_value=listed):
                self.script.main(file.name)

    def test_the_script_runs_on_python_3_8(self) -> None:
        ast.parse(ip_blocklist.SOURCE.read_text(), feature_version=(3, 8))

    def test_only_new_inbound_connections_to_the_ports_are_dropped(self) -> None:
        self.run_script(["192.0.2.0/24", "198.51.100.9/32", "2001:db8:1::/48"], trusted=("203.0.113.10",))
        (ruleset,) = self.loaded
        rules = [line for line in ruleset.splitlines() if line.startswith("add rule")]
        self.assertEqual(
            [rule.split(" incoming ")[1] for rule in rules],
            [
                'iifname "lo" accept',
                "ip saddr @trusted4 accept",
                "ip6 saddr @trusted6 accept",
                "ct state new tcp dport { 993, 443 } ip saddr @blocked4 counter drop",
                "ct state new tcp dport { 993, 443 } ip6 saddr @blocked6 counter drop",
            ],
        )
        self.assertIn("hook input", ruleset)
        self.assertNotIn("hook output", ruleset)  # the node still reaches every address
        self.assertIn("flags interval, timeout; timeout 1d;", ruleset)  # the blocks end by themselves
        table = "inet mailroom_ip_blocklist"
        self.assertIn(f"add element {table} blocked4 {{ 192.0.2.0/24, 198.51.100.9/32 }}\n", ruleset)
        self.assertIn(f"add element {table} blocked6 {{ 2001:db8:1::/48 }}\n", ruleset)
        self.assertIn(f"add element {table} trusted4 {{ 203.0.113.10/32 }}\n", ruleset)
        self.assertNotIn("add element inet mailroom_ip_blocklist trusted6", ruleset)  # nft refuses { }
        # The old table goes in the same load, so there is no moment without blocks.
        self.assertTrue(ruleset.startswith("delete table inet mailroom_ip_blocklist\ntable inet"))

    def test_a_missing_table_is_made_by_itself(self) -> None:
        """The first run and each boot: nft 0.9.3 refuses to delete a table in the load that
        makes it."""

        self.has_table.return_value = False
        self.run_script(["192.0.2.0/24"])
        (ruleset,) = self.loaded
        self.assertNotIn("delete table", ruleset)
        self.assertTrue(ruleset.startswith("table inet mailroom_ip_blocklist {"))
        self.assertIn("add element inet mailroom_ip_blocklist blocked4 { 192.0.2.0/24 }\n", ruleset)

    def test_the_table_is_found_by_its_whole_name(self) -> None:
        listing = "table ip filter\ntable inet mailroom_ip_blocklist_old\n"
        with patch.object(self.script.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = listing
            self.assertFalse(self.list_tables())
            run.return_value.stdout = listing + "table inet mailroom_ip_blocklist\n"
            self.assertTrue(self.list_tables())

    def test_an_nft_that_cannot_reach_the_kernel_says_so(self) -> None:
        """Without nf_tables in the kernel nft exits with 3, and its one line is the run's error."""

        error = "mnl.c:61: Unable to initialize Netlink socket: Protocol not supported\n"
        with patch.object(self.script.subprocess, "run") as run:
            run.return_value.returncode = 3
            run.return_value.stderr = error
            with self.assertRaises(SystemExit) as raised:
                self.list_tables()
            self.assertEqual(raised.exception.code, error.strip())
            run.return_value.stderr = ""
            with self.assertRaises(SystemExit) as raised:
                self.list_tables()
            self.assertEqual(raised.exception.code, "nft list tables failed with status 3")

    def test_overlapping_networks_are_merged(self) -> None:
        """nft refuses overlapping networks in one set."""

        self.run_script(
            ["192.0.2.0/24", "192.0.2.7/32", "192.0.3.0/24"], trusted=("203.0.113.0/25", "203.0.113.9")
        )
        (ruleset,) = self.loaded
        self.assertIn("blocked4 { 192.0.2.0/23 }\n", ruleset)
        self.assertIn("trusted4 { 203.0.113.0/25 }\n", ruleset)

    def test_only_networks_reach_nft(self) -> None:
        """ip_network takes a number as an address and, from Python 3.9 on, any text after a %
        as an IPv6 scope."""

        entries = (
            3232235777,
            True,
            None,
            ["192.0.2.0/24"],
            "fe80::%eth0/64",
            "fe80::1%x }\nflush ruleset\n#",
            "192.0.2.0/24 ",
            "",
        )
        for entry in entries:
            with self.subTest(entry=entry):
                self.assertRaises(ValueError, self.run_script, ["192.0.2.0/24", entry])
                self.assertRaises(ValueError, self.run_script, ["192.0.2.0/24"], (entry,))
        self.assertEqual(self.loaded, [])

    def test_a_bad_list_keeps_the_old_blocks(self) -> None:
        lists = {
            "empty": [],
            "too wide": ["192.0.2.0/24", "0.0.0.0/0"],
            "too wide for IPv6": ["::/0"],
        }
        for label, listed in lists.items():
            with self.subTest(label):
                self.assertRaises(SystemExit, self.run_script, listed)
        self.assertEqual(self.loaded, [])
        # Many narrow entries that merge into a wide network are as wrong as one wide entry.
        self.assertRaises(SystemExit, self.run_script, ["10.0.0.0/8", "11.0.0.0/8"])
        self.assertRaises(SystemExit, self.run_script, [f"{first}.0.0.0/8" for first in range(256)])
        self.assertEqual(self.loaded, [])
        self.run_script(["10.0.0.0/9", "10.128.0.0/9"])  # a /8 is the widest that loads
        self.assertIn("blocked4 { 10.0.0.0/8 }\n", self.loaded.pop())
        for listed in (["192.0.2.0/24", "not a network"], ["192.0.2.7/24"]):
            with self.subTest(listed=listed):
                self.assertRaises(ValueError, self.run_script, listed)
        self.assertEqual(self.loaded, [])  # nft never ran

    def test_a_refused_ruleset_fails_the_run(self) -> None:
        self.errors = ["Error: syntax error"]
        with self.assertRaises(SystemExit) as raised:
            self.run_script(["192.0.2.0/24"])
        self.assertEqual(raised.exception.code, "Error: syntax error")

    def test_a_refusal_is_short_in_the_journal(self) -> None:
        """nft repeats the line it refuses, and a line of networks is about 100 kB."""

        self.errors = [
            "\n".join(["/dev/stdin:9:1-2: Error: syntax error", "add element " + "1.2.3.4, " * 9000] * 9)
        ]
        with self.assertRaises(SystemExit) as raised:
            self.run_script(["192.0.2.0/24"])
        message = raised.exception.code
        self.assertTrue(message.startswith("/dev/stdin:9:1-2: Error: syntax error\nadd element 1.2.3.4"))
        self.assertLess(len(message), 2000)

    def test_an_old_nft_deletes_the_table_first(self) -> None:
        self.errors = ["Error: interval overlaps with an existing one"]
        self.run_script(["192.0.2.0/24"])
        self.assertEqual(len(self.loaded), 3)
        self.assertEqual(self.loaded[1], "delete table inet mailroom_ip_blocklist\n")
        self.assertEqual("delete table inet mailroom_ip_blocklist\n" + self.loaded[2], self.loaded[0])

    def token(self, token: str = "key.secret"):
        return patch.dict(self.script.os.environ, {"MAILROOM_TOKEN": token})

    def posted(self, opener: MagicMock) -> list[dict]:
        return [json.loads(call.args[0].data) for call in opener.open.call_args_list]

    def test_every_run_is_reported_to_mailroom(self) -> None:
        with self.token(), patch.object(self.script.urllib.request, "build_opener") as build_opener:
            opener = build_opener.return_value
            self.run_script(["192.0.2.0/24", "198.51.100.0/24"], report_url=REPORT_URL)
            request = opener.open.call_args.args[0]
            self.assertEqual((request.get_method(), request.full_url), ("POST", REPORT_URL))
            self.assertEqual(request.get_header("Authorization"), "Bearer key.secret")
            self.assertEqual(self.posted(opener), [{"networks": 2, "error": "", "has_table": True}])

            opener.open.reset_mock()
            self.assertRaises(SystemExit, self.run_script, [], report_url=REPORT_URL)
            self.assertRaises(ValueError, self.run_script, ["not a network"], report_url=REPORT_URL)
            self.assertEqual(
                self.posted(opener),
                [
                    {"networks": 0, "error": "The list is empty. The old blocks stay", "has_table": True},
                    {
                        "networks": 0,
                        "error": "ValueError: 'not a network' is not a network",
                        "has_table": True,
                    },
                ],
            )

    def test_a_failed_run_says_whether_the_node_still_blocks(self) -> None:
        """After a boot the table is gone, without nf_tables nft cannot even list the tables, and
        a node whose install failed may have no nft."""

        error = "mnl.c:61: Unable to initialize Netlink socket: Protocol not supported"
        with self.token(), patch.object(self.script.urllib.request, "build_opener") as build_opener:
            self.has_table.return_value = False
            self.assertRaises(SystemExit, self.run_script, [], report_url=REPORT_URL)
            self.has_table.side_effect = SystemExit(error)
            self.assertRaises(SystemExit, self.run_script, ["192.0.2.0/24"], report_url=REPORT_URL)
            self.has_table.side_effect = FileNotFoundError(2, "No such file or directory: 'nft'")
            self.assertRaises(FileNotFoundError, self.run_script, ["192.0.2.0/24"], report_url=REPORT_URL)
        reports = self.posted(build_opener.return_value)
        self.assertEqual([report["has_table"] for report in reports], [False, False, False])
        self.assertEqual(reports[1]["error"], error)
        self.assertTrue(reports[2]["error"].startswith("FileNotFoundError: "))

    def test_a_report_that_cannot_be_sent_never_fails_the_run(self) -> None:
        with self.token(), patch.object(self.script.urllib.request, "build_opener") as build_opener:
            build_opener.return_value.open.side_effect = OSError("Connection refused")
            self.run_script(["192.0.2.0/24"], report_url=REPORT_URL)
        self.assertEqual(len(self.loaded), 1)
        # A node without its token, or with a config from before the report, sends nothing.
        with patch.object(self.script.urllib.request, "build_opener") as build_opener:
            with self.token(""):
                self.run_script(["192.0.2.0/24"], report_url=REPORT_URL)
            with self.token():
                self.run_script(["192.0.2.0/24"])
        build_opener.assert_not_called()

    def fetch(self, body: bytes) -> list:
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.side_effect = lambda size: body[:size]
        with patch.object(self.script.urllib.request, "build_opener") as build_opener:
            build_opener.return_value.open.return_value = response
            listed = self.script.fetch(URL)
        build_opener.assert_called_once_with(self.script.HttpsRedirects)
        return listed

    def test_the_list_is_fetched_over_https_only(self) -> None:
        with patch.object(self.script.urllib.request, "build_opener") as build_opener:
            for url in ("file:///etc/passwd", "http://lists.example.test/list", "HTTPS://lists.example.test"):
                self.assertRaises(SystemExit, self.script.fetch, url)
        build_opener.assert_not_called()
        self.assertEqual(self.fetch(b'{"message": ["192.0.2.0/24"]}'), ["192.0.2.0/24"])

        # A redirect is followed only to https://; urllib raises the others as an HTTPError.
        redirects = self.script.HttpsRedirects()
        request = self.script.urllib.request.Request(URL)
        for target in (
            "http://lists.example.test/list",
            "ftp://lists.example.test/list",
            "file:///etc/passwd",
        ):
            self.assertIsNone(redirects.redirect_request(request, None, 302, "Found", {}, target))
        followed = redirects.redirect_request(
            request, None, 302, "Found", {}, "https://other.example.test/list"
        )
        self.assertEqual(followed.full_url, "https://other.example.test/list")

    def test_a_reply_that_is_not_a_list_of_networks_is_refused(self) -> None:
        self.assertRaises(SystemExit, self.fetch, b'{"message": {"192.0.2.0/24": 1}}')
        self.assertRaises(SystemExit, self.fetch, b'{"message": "192.0.2.0/24"}')
        self.assertRaises(KeyError, self.fetch, b'{"exc": "Server Error"}')
        self.assertRaises(ValueError, self.fetch, b"<html>Bad Gateway</html>")
        with patch.object(self.script, "MAX_RESPONSE_BYTES", 16):
            self.assertRaises(SystemExit, self.fetch, b'{"message": ["192.0.2.0/24"]}')


NAMESPACE = ("unshare", "--user", "--map-root-user", "--net")
# Runs the script once for each list, in one namespace, then prints the table.
DRIVER = """
import importlib.util, json, subprocess, sys
spec = importlib.util.spec_from_file_location("update_ip_blocklist", sys.argv[1])
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)
for listed in json.loads(sys.argv[3]):
    script.fetch = lambda url, listed=listed: listed
    script.main(sys.argv[2])
sys.stdout.flush()
subprocess.run(["nft", "list", "table", "inet", "mailroom_ip_blocklist"], check=True)
"""


class TestRealNft(UnitTestCase):
    """The ruleset through the machine's own nft, in a network namespace of its own. Mocks cannot
    tell what an nft refuses: 0.9.3 refused to make and replace the table in one load."""

    def setUp(self) -> None:
        super().setUp()
        usable = shutil.which("nft") and shutil.which("unshare")
        if (
            not usable
            or subprocess.run([*NAMESPACE, "nft", "list", "tables"], capture_output=True).returncode
        ):
            self.skipTest("needs nft and an unprivileged network namespace")

    def test_nft_makes_the_table_and_then_replaces_it(self) -> None:
        lists = [["192.0.2.0/24", "198.51.100.0/24", "2001:db8:1::/48"], ["192.0.2.0/24", "192.0.2.128/25"]]
        with tempfile.NamedTemporaryFile("w", suffix=".json") as config:
            json.dump({"url": URL, "ports": [993, 443], "trusted": ["203.0.113.10/32"]}, config)
            config.flush()
            command = [sys.executable, "-c", DRIVER, str(ip_blocklist.SOURCE), config.name, json.dumps(lists)]
            result = subprocess.run([*NAMESPACE, *command], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("Blocking "), 2)
        table = result.stdout.split("Blocking ")[-1]
        self.assertIn("192.0.2.0/24", table)
        self.assertIn("203.0.113.10", table)
        self.assertNotIn("198.51.100.0/24", table)  # off the list, so off the node
        self.assertNotIn("2001:db8:1::/48", table)
        self.assertEqual(table.count("counter packets 0 bytes 0 drop"), 2)  # the rules are there once
