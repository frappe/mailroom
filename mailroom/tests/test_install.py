"""Insights is optional: it comes with Mailroom, and only a deployed cluster needs it."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from mailroom import install
from mailroom.mail_service.doctype.mail_send_limit.mail_send_limit import DEFAULT_DAILY_LIMITS
from mailroom.mail_service.tenancy import limit_steps
from mailroom.mail_service.tenancy.permissions import TENANT_ROLE, TENANT_USER, get_tenant_user
from mailroom.mail_service.tests.fixtures import configure_settings, make_cluster, make_external_cluster
from mailroom.mail_telemetry import alerts, warehouse
from mailroom.mail_telemetry.install import DEPLOYED

BENCH_APPS = ["frappe", "insights", "mailroom"]


class TestOptionalInsights(IntegrationTestCase):
    def setUp(self) -> None:
        configure_settings()
        self.addCleanup(frappe.flags.pop, "in_install", None)

    def insights(self, module, installed: bool):
        return patch.object(module, "is_insights_installed", return_value=installed)

    def test_mailroom_installs_insights_where_the_bench_has_it(self) -> None:
        frappe.flags.in_install = "mailroom"
        with (
            patch.object(frappe, "get_all_apps", return_value=BENCH_APPS),
            patch.object(
                install, "install_app", side_effect=lambda app: frappe.flags.pop("in_install")
            ) as installer,
            self.insights(install, False),
        ):
            install.before_install()
        installer.assert_called_once_with("insights")
        self.assertEqual(frappe.flags.in_install, "mailroom")

    def test_insights_is_left_alone_when_installed_or_not_on_the_bench(self) -> None:
        for apps, installed in ((BENCH_APPS, True), (["frappe", "mailroom"], False)):
            with (
                self.subTest(apps=apps, installed=installed),
                patch.object(frappe, "get_all_apps", return_value=apps),
                patch.object(install, "install_app") as installer,
                self.insights(install, installed),
            ):
                install.before_install()
                installer.assert_not_called()

    def test_a_migrate_without_insights_sets_up_no_data_source(self) -> None:
        with (
            patch.object(warehouse.Warehouse, "ensure_data_source") as ensure,
            self.insights(install, False),
        ):
            install.setup()
        ensure.assert_not_called()

    def test_insights_installed_later_gets_the_data_source(self) -> None:
        with patch.object(warehouse.Warehouse, "ensure_data_source") as ensure:
            install.after_app_install("mailroom")
            ensure.assert_not_called()
            install.after_app_install("insights")
        ensure.assert_called_once_with()

    def test_the_scheduled_jobs_do_nothing_without_insights(self) -> None:
        with (
            patch.object(warehouse.Warehouse, "load_pending") as load,
            patch.object(warehouse.Warehouse, "prune_expired") as prune,
            patch.object(alerts.Alerts, "check") as check,
            self.insights(warehouse, False),
            self.insights(alerts, False),
        ):
            warehouse.load_staged_batches()
            warehouse.prune_expired_rows()
            alerts.check_server_alerts()
        for job in (load, prune, check):
            job.assert_not_called()

    def test_insights_stays_while_a_deployed_cluster_exists(self) -> None:
        make_cluster(multi_node=False)
        self.assertRaisesRegex(
            frappe.ValidationError, "telemetry of deployed clusters", install.before_app_uninstall, "insights"
        )
        install.before_app_uninstall("another_app")

    def test_insights_can_go_with_only_external_clusters(self) -> None:
        make_external_cluster()
        frappe.db.delete("Stalwart Cluster", DEPLOYED)
        install.before_app_uninstall("insights")


class TestDefaultTenantLimitSteps(IntegrationTestCase):
    def setUp(self) -> None:
        configure_settings()  # leaves the site without steps

    def send_limits(self) -> list[int]:
        return [step["max_daily_send_limit"] for step in limit_steps.get_steps()]

    def test_an_install_adds_the_steps_up_to_the_highest_send_limit(self) -> None:
        with patch.object(install, "setup"):
            install.after_install()
        self.assertEqual(self.send_limits(), list(DEFAULT_DAILY_LIMITS))
        self.assertEqual(self.send_limits()[-1], 100000)
        self.assertEqual(limit_steps.get_step_limits(0)["max_accounts"], 10)
        self.assertEqual(limit_steps.get_step_limits(9999)["max_accounts"], 20000)
        # 1 GB for each account and group.
        for age_days in (0, 9999):
            limits = limit_steps.get_step_limits(age_days)
            self.assertEqual(limits["max_disk_gb"], limits["max_accounts"] + limits["max_groups"])

    def test_the_steps_an_operator_changed_are_kept(self) -> None:
        frappe.get_doc(
            {"doctype": limit_steps.STEP, "tenant_age_days": 0, "max_daily_send_limit": 20}
        ).insert()
        with patch.object(install, "setup"):
            install.after_install()
        self.assertEqual(self.send_limits(), [20])


class TestTenantUser(IntegrationTestCase):
    def test_a_user_is_found_by_its_email(self) -> None:
        name = install.ensure_user(TENANT_USER, "Mail Tenant", roles=(TENANT_ROLE,))
        self.assertEqual(name, frappe.db.get_value("User", {"email": TENANT_USER}))
        self.assertEqual(install.ensure_user(TENANT_USER, "Mail Tenant"), name)  # no second user

    def test_the_setting_takes_the_user_s_id(self) -> None:
        # A newer Frappe gives a user a random ID, so its email does not name it.
        other = install.ensure_user("other.tenant@mailroom.test", "Other", roles=(TENANT_ROLE,))
        frappe.db.set_single_value("Mailroom Settings", "tenant_user", None)
        with patch.object(install, "ensure_user", return_value=other):
            install.ensure_tenant_user()
        self.assertEqual(get_tenant_user(), other)
