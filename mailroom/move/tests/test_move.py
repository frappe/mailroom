"""The parts of the move that a site without Suite Cloud can test. docs/move.md tells how to
rehearse the whole move."""

import json
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils.password import get_decrypted_password, set_encrypted_password

from mailroom import move
from mailroom.install import ensure_user
from mailroom.mail_service.tests.fixtures import configure_settings, make_cluster, make_node, make_tenant
from mailroom.mail_telemetry.warehouse import DATA_SOURCE
from mailroom.move import insights, names, preflight, snapshot, steps
from mailroom.move.names import INSTALLED, OLD_APP, SET_ASIDE_TENANT, SETTINGS, TENANT, get_doctypes


class MoveTestCase(IntegrationTestCase):
    def setUp(self) -> None:
        frappe.flags.do_not_enqueue = True
        configure_settings()
        self.cluster = make_cluster()
        self.cluster.db_set("status", "Active")
        self.node = make_node(self.cluster)
        self.tenant = make_tenant(self.cluster)

    def tearDown(self) -> None:
        frappe.db.delete("Mail Tenant", {"name": self.tenant.name})
        frappe.db.delete("Server Job", {"server": self.node.name})
        frappe.flags.do_not_enqueue = False


class TestHooks(MoveTestCase):
    def test_a_site_without_suite_cloud_has_nothing_to_move(self) -> None:
        with patch.object(steps, "before_schema") as before, patch.object(steps, "after_schema") as after:
            move.before_install()
            move.after_install()
        before.assert_not_called()
        after.assert_not_called()

    def test_a_problem_stops_the_move_before_any_change(self) -> None:
        with (
            patch.object(move, "is_move", return_value=True),
            patch.object(preflight, "get_problems", return_value=["- One.", "- Two."]),
            patch.object(move, "save_snapshot") as save,
            patch.object(steps, "before_schema") as change,
        ):
            self.assertRaisesRegex(
                move.MoveError, "nothing was changed:\n- One.\n- Two.", move.before_install
            )
        save.assert_not_called()
        change.assert_not_called()

    def test_suite_cloud_cannot_be_uninstalled_with_mailroom_s_tables(self) -> None:
        module = frappe.get_doc(
            {"doctype": "Module Def", "name": "Old Mail", "module_name": "Old Mail", "app_name": OLD_APP}
        )
        module.db_insert()
        frappe.db.set_value("DocType", "Mail Account", "module", "Old Mail", update_modified=False)
        try:
            self.assertRaisesRegex(move.MoveError, "Mail Account", move.before_app_uninstall, OLD_APP)
            move.before_app_uninstall("another_app")
        finally:
            frappe.db.set_value("DocType", "Mail Account", "module", "Mail Service", update_modified=False)
            frappe.db.delete("Module Def", {"name": "Old Mail"})
        with TemporaryDirectory() as directory:
            with patch.object(move, "get_snapshot_path", return_value=Path(directory) / "none.json"):
                move.before_app_uninstall(OLD_APP)

    def test_an_uninstall_waits_for_matching_data(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            with patch.object(move, "get_snapshot_path", return_value=path):
                move.save_snapshot(snapshot.take())
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                move.before_app_uninstall(OLD_APP)
                self.tenant.db_set("max_accounts", 7, update_modified=False)
                self.assertRaisesRegex(move.MoveError, "Mail Tenant", move.before_app_uninstall, OLD_APP)


class TestPreflight(MoveTestCase):
    def test_the_site_must_be_named_and_quiet(self) -> None:
        site = frappe.local.site
        for conf, expected in (
            ({}, "never on the live site"),
            ({preflight.SITE_KEY: "live.example"}, "never on the live site"),
            ({preflight.SITE_KEY: site, "developer_mode": 1}, "Developer mode"),
        ):
            values = {preflight.SITE_KEY: None, "developer_mode": 0, **conf}
            with self.subTest(conf=conf), patch.dict(frappe.local.conf, values):
                self.assertIn(expected, "\n".join(preflight.get_site_problems()))
        with (
            patch.dict(frappe.local.conf, {preflight.SITE_KEY: site}),
            patch.object(preflight, "is_scheduler_inactive", return_value=False),
        ):
            self.assertIn("The scheduler is on", "\n".join(preflight.get_site_problems()))
        # This site already has Mail Tenant, as after a move that stopped half-way.
        self.assertIn("Restore the copy again", "\n".join(preflight.get_site_problems()))

    def test_site_problems_come_alone(self) -> None:
        with (
            patch.object(preflight, "get_site_problems", return_value=["- Site."]),
            patch.object(preflight, "get_patch_problems") as patches,
        ):
            self.assertEqual(preflight.get_problems(), ["- Site."])
        patches.assert_not_called()

    def test_an_unfinished_job_is_a_problem(self) -> None:
        job = self.add_job("Running")
        self.assertIn(f"- The Server Job {job} did not finish.", preflight.get_job_problems())

    def test_a_secret_of_another_key_is_a_problem(self) -> None:
        frappe.db.sql(
            "update `__Auth` set password = 'not-encrypted' where doctype = %s and name = %s",
            (TENANT, self.tenant.name),
        )
        (problem,) = preflight.get_secret_problems()
        self.assertIn("encryption_key", problem)

    def add_job(self, status: str, **fields) -> str:
        return add_job(self.node, status, **fields)


class TestOtherTenants(IntegrationTestCase):
    """A Mail Tenant table that another app left behind, and one that has the real tenants."""

    def get_problems(self, doctypes=("Suite Tenant",), tables=("Suite Tenant",), **table) -> str:
        with self.site(doctypes, tables, **table):
            return "\n".join(preflight.get_tenant_problems())

    @contextmanager
    def site(self, doctypes, tables, columns=("name", "tenant_name", "cluster"), users=()):
        def exists(doctype, name=None, **kwargs):
            return name in doctypes

        def get_value(doctype, filters, *args, **kwargs):
            return filters["email"] if filters["email"] in users else None

        with (
            patch.object(frappe.db, "exists", exists),
            patch.object(frappe.db, "get_value", get_value),
            patch.object(frappe.db, "table_exists", lambda doctype, cached=True: doctype in tables),
            patch.object(frappe.db, "describe", lambda doctype: [[column] for column in columns]),
        ):
            yield

    def test_only_the_table_of_another_app_can_be_set_aside(self) -> None:
        both = ("Suite Tenant", TENANT)
        self.assertEqual(self.get_problems(), "")
        self.assertEqual(self.get_problems(tables=both), "")
        for label, state in (
            ("a secret column", {"columns": ("name", "tenant_name", "secret")}),
            ("a cluster column", {"columns": ("name", "tenant_name", "stalwart_cluster")}),
            ("the user of the move", {"users": (names.CLIENT_USER,)}),
        ):
            with self.subTest(label):
                self.assertIn("can have Suite Cloud's tenants", self.get_problems(tables=both, **state))

    def test_the_other_states_stop_the_move(self) -> None:
        both = ("Suite Tenant", TENANT)
        for state, expected in (
            ({"doctypes": (), "tables": both}, "did not finish"),
            ({"tables": (TENANT,)}, "did not finish"),
            ({"doctypes": both, "tables": both}, "already has the DocType Mail Tenant"),
            ({"tables": (*both, SET_ASIDE_TENANT)}, "Keep both"),
        ):
            with self.subTest(state=state):
                self.assertIn(expected, self.get_problems(**state))

    def test_the_snapshot_reads_the_tenants_and_not_the_table_of_another_app(self) -> None:
        tables = ("Suite Tenant", TENANT)
        with self.site(("Suite Tenant",), tables):
            self.assertEqual(names.get_current_name(TENANT), "Suite Tenant")
            self.assertEqual(names.get_other_tenant_table(), TENANT)
        with self.site((TENANT,), (TENANT, SET_ASIDE_TENANT)):
            self.assertEqual(names.get_current_name(TENANT), TENANT)
            self.assertEqual(names.get_other_tenant_table(), SET_ASIDE_TENANT)

    def test_a_lost_row_of_the_other_table_shows(self) -> None:
        state = {
            "tables": {},
            "broken_links": {},
            "history": {},
            "telemetry": {},
            "secrets": {},
            "settings": {},
        }
        before = {**state, "set_aside": {TENANT: {"rows": 2, "digest": "x"}}}
        self.assertEqual(snapshot.compare(before, before), [])
        for after in ({}, {TENANT: {"rows": 1, "digest": "y"}}):
            self.assertIn(
                "- set_aside: Mail Tenant", snapshot.compare(before, {**state, "set_aside": after})[0]
            )


class TestSetAside(IntegrationTestCase):
    OLD, NEW = "Move Test Tenant", "Move Test Set Aside"

    def setUp(self) -> None:
        self.addCleanup(self.clean)
        self.clean()
        frappe.db.sql_ddl(f"create table `tab{self.OLD}` (name varchar(140) primary key, title varchar(140))")
        for name in ("one", "two"):
            frappe.db.sql(f"insert into `tab{self.OLD}` values (%s, %s)", (name, f"Tenant {name}"))

    def clean(self) -> None:
        for name in (self.OLD, self.NEW):
            frappe.db.sql_ddl(f"drop table if exists `tab{name}`")
            for doctype, field in (
                ("Version", "ref_doctype"),
                ("File", "attached_to_doctype"),
                ("Custom Field", "dt"),
                ("Property Setter", "doc_type"),
                ("User Permission", "allow"),
                ("Custom DocPerm", "parent"),
                ("Custom Field", "options"),
            ):
                frappe.db.delete(doctype, {field: name})
            frappe.db.sql("delete from `__Auth` where doctype = %s", name)
            frappe.db.sql("delete from `__UserSettings` where doctype = %s", name)
        frappe.db.commit()
        frappe.clear_cache()

    def test_every_row_and_reference_gets_the_new_name(self) -> None:
        set_encrypted_password(self.OLD, "one", "old secret", "api_key")
        frappe.db.sql("insert into `__UserSettings` values ('Administrator', %s, '{}')", self.OLD)
        for doctype, values in (
            ("Version", {"ref_doctype": self.OLD, "docname": "one"}),
            ("File", {"attached_to_doctype": self.OLD, "attached_to_name": "one"}),
            ("Custom Field", {"dt": self.OLD, "fieldname": "x", "fieldtype": "Data"}),
            ("Custom Field", {"dt": "ToDo", "fieldname": "y", "fieldtype": "Link", "options": self.OLD}),
            ("Property Setter", {"doc_type": self.OLD, "property": "hidden", "value": "1"}),
            ("User Permission", {"allow": self.OLD, "for_value": "one", "user": "Administrator"}),
            ("Custom DocPerm", {"parent": self.OLD, "role": "System Manager"}),
            ("Version", {"ref_doctype": "ToDo", "docname": "move-test"}),
        ):
            name = frappe.generate_hash(length=10)
            frappe.get_doc({"doctype": doctype, "name": name, **values}).db_insert()
        self.addCleanup(frappe.db.delete, "Version", {"docname": "move-test"})
        before = snapshot.get_rows(f"select * from `tab{self.OLD}` order by name")

        steps.set_aside(self.OLD, self.NEW)

        self.assertFalse(names.has_table(self.OLD))
        self.assertEqual(snapshot.get_rows(f"select * from `tab{self.NEW}` order by name"), before)
        self.assertEqual(before["rows"], 2)
        for doctype, field in (
            ("Version", "ref_doctype"),
            ("File", "attached_to_doctype"),
            ("Custom Field", "dt"),
            ("Custom Field", "options"),
            ("Property Setter", "doc_type"),
            ("User Permission", "allow"),
            ("Custom DocPerm", "parent"),
        ):
            with self.subTest(f"{doctype}.{field}"):
                self.assertEqual(frappe.db.count(doctype, {field: self.OLD}), 0)
                self.assertEqual(frappe.db.count(doctype, {field: self.NEW}), 1)
        self.assertEqual(get_decrypted_password(self.NEW, "one", "api_key"), "old secret")
        self.assertEqual(
            frappe.db.sql("select doctype from `__UserSettings` where doctype like 'Move Test%%'"),
            ((self.NEW,),),
        )
        self.assertEqual(frappe.db.count("Version", {"docname": "move-test", "ref_doctype": "ToDo"}), 1)

    def test_it_comes_before_the_user_that_marks_a_started_move(self) -> None:
        calls = []
        names_of_steps = (
            "set_aside",
            "disconnect_frappe_cloud",
            "drop_unsent_mail",
            "update_server_jobs",
            "drop_site_records",
            "create_users",
            "rename_tenants",
            "move_to_modules",
        )
        patches = [
            patch.object(steps, name, lambda *args, name=name: calls.append((name, *args)))
            for name in names_of_steps
        ]
        patches += [patch.object(steps.insights, "rename"), patch.object(steps, "is_other_tenant_table")]
        with ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            steps.is_other_tenant_table.return_value = True
            steps.before_schema()
            steps.is_other_tenant_table.return_value = False
            steps.before_schema()
        self.assertEqual(calls[0], ("set_aside", TENANT, SET_ASIDE_TENANT))
        self.assertEqual([call[0] for call in calls].count("set_aside"), 1)


class TestSnapshot(MoveTestCase):
    def test_the_same_data_gives_the_same_snapshot(self) -> None:
        before = json.loads(json.dumps(snapshot.take()))  # as the file holds it
        self.assertEqual(snapshot.compare(before, snapshot.take()), [])
        self.assertEqual(len(before["tables"]), len(get_doctypes()) - 1)  # all but the settings

    def test_each_kind_of_damage_shows(self) -> None:
        before = json.loads(json.dumps(snapshot.take()))

        def problems() -> str:
            return "\n".join(snapshot.compare(before, snapshot.take()))

        secret = frappe.db.sql(
            "select password from `__Auth` where doctype = %s and name = %s", (TENANT, self.tenant.name)
        )[0][0]
        cases = (
            (
                "tables: Stalwart Node",
                lambda: self.node.db_set("ssh_port", 2222, update_modified=False),
            ),
            (
                "broken_links: Mail Tenant.stalwart_cluster",
                lambda: self.tenant.db_set("stalwart_cluster", "gone", update_modified=False),
            ),
            (
                "settings: default_dns_ttl",
                lambda: frappe.db.set_single_value(SETTINGS, "default_dns_ttl", 12345),
            ),
            ("secrets", lambda: set_encrypted_password(TENANT, self.tenant.name, "other", "secret")),
        )
        for expected, damage in cases:
            with self.subTest(expected):
                damage()
                self.assertIn(f"- {expected}", problems())
        self.assertNotIn(secret, json.dumps(before))  # digests only

    def test_what_the_move_changes_is_left_out(self) -> None:
        job = add_job(self.node, "Failed")
        before = json.loads(json.dumps(snapshot.take()))
        frappe.db.set_value(
            "Server Job", job, {"retries": 9, "variables_builder": "x"}, update_modified=False
        )
        self.node.db_set(INSTALLED, 1, update_modified=False)
        self.tenant.db_set({"client": "Administrator", "client_reference": "x"}, update_modified=False)
        frappe.db.set_single_value(
            SETTINGS, "public_url", "https://other.example.test", update_modified=False
        )
        self.assertEqual(snapshot.compare(before, snapshot.take()), [])

    def test_a_setting_may_be_added_but_not_lost(self) -> None:
        sections = ("tables", "broken_links", "history", "telemetry", "secrets", "set_aside")
        state = {section: {} for section in sections}
        one, two = {**state, "settings": {"a": "1"}}, {**state, "settings": {"a": "1", "b": "2"}}
        self.assertEqual(snapshot.compare(one, two), [])
        self.assertEqual(snapshot.compare(two, one), ["- settings: b was 2 and is None"])


class TestSteps(MoveTestCase):
    def test_server_jobs_get_the_new_paths_and_no_retries(self) -> None:
        old = "suite_cloud.mail.cluster.bootstrap.build_node_variables"
        failed = add_job(self.node, "Failed", variables_builder=old, retries=0, max_retries=2)
        spent = add_job(self.node, "Failed", variables_builder=old, retries=5, max_retries=2)
        done = add_job(self.node, "Success", variables_builder=old, retries=0, max_retries=2)
        steps.update_server_jobs()
        new = "mailroom.mail_service.cluster.bootstrap.build_node_variables"
        for name, retries in ((failed, 3), (spent, 5), (done, 0)):
            with self.subTest(name):
                self.assertEqual(
                    frappe.db.get_value("Server Job", name, ["variables_builder", "retries"]), (new, retries)
                )

    def test_unsent_mail_is_not_sent_twice(self) -> None:
        for status in ("Not Sent", "Sent"):
            frappe.get_doc({"doctype": "Email Queue", "name": f"move-{status}", "status": status}).db_insert()
        steps.drop_unsent_mail()
        self.assertEqual(frappe.db.get_value("Email Queue", "move-Not Sent", "status"), "Error")
        self.assertEqual(frappe.db.get_value("Email Queue", "move-Sent", "status"), "Sent")

    def test_site_records_go_without_their_documents(self) -> None:
        for name, owner in (("move-site", "Suite Site"), ("move-node", "Stalwart Node")):
            frappe.get_doc(
                {"doctype": "DNS Record", "name": name, "host": name, "managed_by_doctype": owner}
            ).db_insert()
        with patch("mailroom.mailroom.doctype.dns_record.dns_record.get_dns_provider") as provider:
            steps.drop_site_records()
        provider.assert_not_called()  # they stay at the provider
        self.assertFalse(frappe.db.exists("DNS Record", "move-site"))
        self.assertTrue(frappe.db.exists("DNS Record", "move-node"))

    def test_tenants_go_to_the_client_under_their_own_ids(self) -> None:
        old_telemetry = ensure_user(names.OLD_TELEMETRY_USER, "Stalwart")
        steps.create_users()
        steps.create_users()  # they can exist already
        client = names.get_client_user()
        roles = {row.role for row in frappe.get_doc("User", client).roles}
        self.assertEqual(roles, {steps.CLIENT_ROLE})
        self.assertEqual(frappe.db.get_value("User", old_telemetry, "enabled"), 0)

        # A newer Frappe gives a user an ID that is not its email.
        frappe.db.set_value("User", client, "name", "move-client-id")
        steps.assign_client()
        self.assertEqual(
            frappe.db.get_value(TENANT, self.tenant.name, ["client", "client_reference", "client_type"]),
            ("move-client-id", self.tenant.name, "Suite Cloud"),
        )

    def test_renames_leave_the_app_s_files_alone(self) -> None:
        self.addCleanup(frappe.flags.__setitem__, "in_patch", frappe.flags.in_patch)
        for before in (None, True):
            with self.subTest(before=before):
                frappe.flags.in_patch = before
                self.assertRaises(ValueError, self.fail_as_patch)
                self.assertEqual(frappe.flags.in_patch, before)

    def fail_as_patch(self) -> None:
        with steps.as_patch():
            self.assertTrue(frappe.flags.in_patch)
            raise ValueError

    def test_queries_that_people_made_follow(self) -> None:
        operations = [
            {"data_source": "suite_cloud_telemetry", "table_name": "tabSuite Tenant"},
            {"table_name": "tabMail Tenant"},
            {"table_name": "tabMail Tenant Member"},
            {"raw_sql": 'select * from `tabSuite Tenant` join "tabMail Tenant"'},
        ]
        frappe.get_doc(
            {"doctype": "Insights Query v3", "name": "move-query", "operations": json.dumps(operations)}
        ).db_insert()
        insights.rename_in_queries()
        self.assertEqual(
            json.loads(frappe.db.get_value("Insights Query v3", "move-query", "operations")),
            [
                {"data_source": DATA_SOURCE, "table_name": "tabMail Tenant"},
                {"table_name": "tabOld Mail Tenant"},
                {"table_name": "tabMail Tenant Member"},
                {"raw_sql": 'select * from `tabMail Tenant` join "tabOld Mail Tenant"'},
            ],
        )

    def test_insights_can_already_know_a_mail_tenant_table(self) -> None:
        from insights.insights.doctype.insights_table_v3.insights_table_v3 import get_table_name

        source = "move-test-source"
        for table in ("tabMail Tenant", "tabSuite Tenant"):
            values = {"data_source": source, "table": table, "label": table}
            name = get_table_name(source, table)
            frappe.get_doc({"doctype": "Insights Table v3", "name": name, **values}).db_insert()
        for old, new in insights.TABLES:
            insights.rename_table(old, new)
        self.assertEqual(
            {
                row.table: (row.name, row.label)
                for row in frappe.get_all(
                    "Insights Table v3", {"data_source": source}, ["name", "table", "label"]
                )
            },
            {
                "tabOld Mail Tenant": (get_table_name(source, "tabOld Mail Tenant"), "tabMail Tenant"),
                "tabMail Tenant": (get_table_name(source, "tabMail Tenant"), "tabSuite Tenant"),
            },
        )


def add_job(node, status: str, **fields) -> str:
    """A row, since a saved job would run."""

    job = frappe.get_doc(
        {
            "doctype": "Server Job",
            "name": frappe.generate_hash(length=12),
            "title": "Job",
            "playbook": "install-token.yml",
            "server_doctype": node.doctype,
            "server": node.name,
            "status": status,
            **fields,
        }
    )
    job.db_insert()
    return job.name
