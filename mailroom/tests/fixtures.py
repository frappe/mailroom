"""Shared builders for tests: settings, stores, clusters and nodes that never touch a network."""

from unittest.mock import patch

import frappe
from frappe.model.document import get_document_cache_key

ROOT_DOMAIN = "example.test"


def configure_settings(**overrides) -> None:
    settings = frappe.get_single("Mailroom Settings")
    settings.acme_contact_email = "ops@example.test"
    settings.sign_with_ed25519 = 0  # tests assume the default; the local site may have it on
    settings.skip_domain_verification = 0  # likewise: a development cloud may have it on
    settings.spam_filter_rules_version = "v3.0.1"  # a site set up before the field has it empty
    for key, value in overrides.items():
        settings.set(key, value)
    settings.save()
    frappe.db.delete("Mail Tenant Limit Step")  # a new tenant has no limits unless a test adds steps
    frappe.clear_document_cache("Mailroom Settings", "Mailroom Settings")
    # The live bench shares Redis and can cache the committed settings again before this test reads
    # them. This process's own cache comes first, so the test keeps the settings it saved; the live
    # bench never sees them.
    key = frappe.cache.make_key(get_document_cache_key("Mailroom Settings", "Mailroom Settings"))
    frappe.local.cache[key] = settings
    clear_request_cache()
    make_zone()


def make_zone(domain_name: str = ROOT_DOMAIN, **fields):
    """The default zone every fixture cluster lives under; provider fields default to "by hand"."""

    if frappe.db.exists("DNS Zone", domain_name):
        zone = frappe.get_doc("DNS Zone", domain_name)
    else:
        zone = frappe.new_doc("DNS Zone")
        zone.domain_name = domain_name
    zone.update({"enabled": 1, "is_default": 1, "dns_provider": "", **fields})
    zone.flags.skip_dns_provider_verification = True
    zone.save()
    frappe.clear_document_cache("DNS Zone", domain_name)
    return zone


def make_mail_region(code: str, title: str | None = None) -> str:
    """A Mail Region clusters are placed in; the title defaults to the code, capitalised."""

    if not frappe.db.exists("Mail Region", code):
        frappe.get_doc({"doctype": "Mail Region", "code": code, "title": title or code.capitalize()}).insert()
    return code


def clear_request_cache() -> None:
    cache = getattr(frappe.local, "request_cache", None)
    if cache is not None:
        cache.clear()


def no_dns_provider():
    """DNS Record pushes go nowhere: the provider is unset, so records stay unverified."""

    return patch("mailroom.mailroom.doctype.dns_record.dns_record.get_dns_provider", return_value=None)


def production_logging():
    """Requests log failures as in production, only 5xx. With developer_mode on, Frappe logs every
    failed request, so a test's deliberate 4xx answers would fill the site's Error Log."""

    from frappe.config import get_site_config  # where frappe.init reads it from, per request

    site_config = get_site_config
    return patch(
        "frappe.config.get_site_config",
        side_effect=lambda *args, **kwargs: frappe._dict(site_config(*args, **kwargs), developer_mode=0),
    )
