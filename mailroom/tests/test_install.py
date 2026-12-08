"""Insights is optional: it comes with Mailroom, and only a deployed cluster needs it."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from mailroom import install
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
