import frappe
from frappe.tests import IntegrationTestCase

from mailroom.utils import DEFAULT_CONFIG, get_config


class TestMailroomSettings(IntegrationTestCase):
    def setUp(self) -> None:
        self.settings = frappe.get_single("Mailroom Settings")
        clear_config_cache()

    def test_public_url_is_normalised(self) -> None:
        self.settings.public_url = "https://cloud.example.test/ "
        self.settings.save()

        self.assertEqual(self.settings.public_url, "https://cloud.example.test")

    def test_config_ignores_site_config(self) -> None:
        self.settings.public_url = ""
        self.settings.save()

        with self.patch_site_config(public_url="https://conf.test"):
            public_url, ttl = get_config(("public_url", "default_dns_ttl"))
            self.assertFalse(public_url)
            self.assertEqual(ttl, self.settings.default_dns_ttl)

    def test_tls_verification_comes_from_settings(self) -> None:
        from mailroom.mail_service.stalwart import verify_tls

        self.settings.verify_stalwart_tls = 1
        self.settings.save()
        with self.patch_site_config(verify_stalwart_tls=False):
            self.assertTrue(verify_tls())

        self.settings.verify_stalwart_tls = 0
        self.settings.save()
        with self.patch_site_config(verify_stalwart_tls=True):
            self.assertFalse(verify_tls())

    def test_unknown_config_key_throws(self) -> None:
        self.assertRaises(frappe.ValidationError, get_config, "root_domain_name")

    def test_a_retention_under_a_day_is_refused(self) -> None:
        for field in ("telemetry_retention_days", "mail_usage_retention_days"):
            with self.subTest(field=field):
                settings = frappe.get_doc("Mailroom Settings")
                settings.set(field, 0)
                self.assertRaises(frappe.ValidationError, settings.save)

    def test_telemetry_limits_must_be_positive(self) -> None:
        from mailroom.mailroom.doctype.mailroom_settings.mailroom_settings import TELEMETRY_LIMITS

        for field in TELEMETRY_LIMITS:
            with self.subTest(field):
                settings = frappe.get_single("Mailroom Settings")
                settings.set(field, 0)
                self.assertRaisesRegex(frappe.ValidationError, "at least 1", settings.save)

    def test_telemetry_settings_stay_within_their_ranges(self) -> None:
        from mailroom.mailroom.doctype.mailroom_settings.mailroom_settings import TELEMETRY_RANGES

        for field, (low, high) in TELEMETRY_RANGES.items():
            for value in (low - 1, high + 1):
                with self.subTest(field=field, value=value):
                    settings = frappe.get_single("Mailroom Settings")
                    settings.set(field, value)
                    self.assertRaisesRegex(frappe.ValidationError, "between|at least 1", settings.save)

        self.settings.metrics_push_interval_seconds = 5
        self.settings.webhook_discard_after_minutes = 1
        self.settings.save()
        self.assertEqual(get_config("webhook_discard_after_minutes"), 1)

    def test_the_telemetry_user_is_created_without_roles(self) -> None:
        from mailroom.install import TELEMETRY_USER, TELEMETRY_USER_NAME, ensure_user

        ensure_user(TELEMETRY_USER, TELEMETRY_USER_NAME)
        name = ensure_user(TELEMETRY_USER, TELEMETRY_USER_NAME)  # a second migrate changes nothing
        user = frappe.get_doc("User", name)
        self.assertEqual((user.user_type, user.roles, user.full_name), ("Website User", [], "Stalwart"))

    def test_a_migrate_renames_the_telemetry_user(self) -> None:
        from mailroom.install import TELEMETRY_USER, TELEMETRY_USER_NAME, ensure_user

        name = ensure_user(TELEMETRY_USER, TELEMETRY_USER_NAME)
        frappe.db.set_value("User", name, {"first_name": "Telemetry", "last_name": ""})
        ensure_user(TELEMETRY_USER, TELEMETRY_USER_NAME)
        self.assertEqual(frappe.db.get_value("User", name, "full_name"), "Stalwart")

    def test_blank_stalwart_settings_use_the_app_defaults(self) -> None:
        for field in DEFAULT_CONFIG:
            self.settings.set(field, "")
        self.settings.save()
        clear_config_cache()
        self.assertEqual(get_config(tuple(DEFAULT_CONFIG)), tuple(DEFAULT_CONFIG.values()))

        self.settings.stalwart_version = "v0.16.30"
        self.settings.save()
        clear_config_cache()
        self.assertEqual(get_config("stalwart_version"), "v0.16.30")

    def patch_site_config(self, **values):
        from unittest.mock import patch

        clear_config_cache()
        return patch.dict(frappe.local.conf, {"mailroom": values})


def clear_config_cache() -> None:
    """get_config is request-cached; tests change settings mid-"request"."""

    cache = getattr(frappe.local, "request_cache", None)
    if cache is not None:
        cache.clear()
