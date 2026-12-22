"""An external cluster: a Stalwart that Mailroom did not deploy and does not operate.

Mailroom only reaches it through its management API, at a URL and with credentials an operator
enters. It has no nodes, stores, DNS records, certificates, gateways, scanners or telemetry of
Mailroom's, and of its settings Mailroom writes only ``plan.external_plan``. Tenants are placed on
it like on any other cluster once ``connect`` has signed in to the server and pushed that plan.
"""

from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import frappe
from frappe import _

from mailroom.mail_service.stalwart import forget_sessions, get_admin_client, get_client
from mailroom.mail_service.stalwart.errors import (
    StalwartError,
    StalwartRejectedError,
    StalwartUnauthorizedError,
    StalwartUnavailableError,
)
from mailroom.mail_service.stalwart.service import MANAGEMENT_CAPABILITY
from mailroom.utils import get_config, validate_version

if TYPE_CHECKING:
    from frappe.model.document import Document

    from mailroom.mail_service.stalwart.client import StalwartClient

EXTERNAL = "External"
# What an operator enters to reach the server; a change to any of them is checked against it.
CONNECTION_FIELDS = ("base_url", "admin_username", "admin_password", "api_key")
# What only a cluster Mailroom deployed has. Set on an external one, each is refused.
DEPLOYED_FIELDS = (
    "dns_zone",
    "data_store",
    "blob_store",
    "search_store",
    "in_memory_store",
    "outbound_scan_store",
    "additional_hostnames",
    "remove_existing_certificates",
    "default_egress_pool",
)
# Deployed-only fields that a new document fills with a default: cleared instead of refused.
DEPLOYED_DEFAULTS = (
    "label",
    "default_domain",
    "acme_directory_url",
    "acme_contact_email",
    "ssh_user",
    "ssh_port",
    "ssh_public_key",
    "ssh_private_key",
    "relay_username",
    "relay_password",
    "bootstrap_node",
)


def is_external(cluster: str | None) -> bool:
    """Whether the named cluster is one Mailroom did not deploy."""

    return bool(cluster) and frappe.get_cached_value("Stalwart Cluster", cluster, "cluster_type") == EXTERNAL


def assert_deployed(cluster: Document, action: str) -> None:
    """Refuses what Mailroom can only do on servers it operates; ``action`` completes "cannot"."""

    if cluster.is_external:
        frappe.throw(
            _("{0} is an external cluster. Mailroom does not operate its servers, so it cannot {1}.").format(
                cluster.name, action
            )
        )


def assert_can_have(cluster: str, doctype: str) -> None:
    """Nodes, gateways and pools are servers and addresses Mailroom runs; an external cluster has none."""

    if is_external(cluster):
        frappe.throw(
            _("{0} is an external cluster. Mailroom does not operate its servers, so it has no {1}.").format(
                cluster, _(doctype)
            )
        )


def assert_mints_key(cluster: Document) -> None:
    """The API key of an external cluster is one its operator made on the server, where the old
    one is revoked too."""

    if cluster.is_external:
        frappe.throw(_("{0} is an external cluster: enter its new API Key instead.").format(cluster.name))


# --- the record ---------------------------------------------------------------------------------


def normalize_base_url(value: str | None) -> str:
    """``scheme://host[:port]``, without a path: the client adds the paths of the management API."""

    value = (value or "").strip().rstrip("/")
    if not value:
        frappe.throw(_("Enter the Base URL: where Mailroom reaches the server's management API."))
    try:
        url = urlsplit(value)
        url.port  # a malformed port raises here
    except ValueError:
        url = None
    if not url or url.scheme not in ("http", "https") or not url.hostname or url.path or url.query:
        frappe.throw(
            _("Base URL must be an http or https address without a path, such as {0}.").format(
                "https://mail.example.com"
            )
        )
    return value


def validate(cluster: Document) -> None:
    """An external cluster holds a URL and credentials, and nothing of a deployment."""

    for field in DEPLOYED_FIELDS:
        if cluster.get(field):
            frappe.throw(
                _("{0} does not apply to an external cluster.").format(_(cluster.meta.get_label(field)))
            )
    for field in DEPLOYED_DEFAULTS:
        cluster.set(field, None)
    cluster.coordinator = "Disabled"
    cluster.single_node = 0
    cluster.stalwart_version = validate_version(  # the release the server runs, for its dialect
        cluster.stalwart_version or get_config("stalwart_version"), _("Stalwart Version")
    )

    if not (cluster.get("admin_password") or cluster.get("api_key")):
        frappe.throw(_("Enter the Admin Password or an API Key of the server."))
    if cluster.get("admin_password") and not (cluster.admin_username or "").strip():
        frappe.throw(_("Enter the Admin Username that the Admin Password belongs to."))
    cluster.admin_username = (cluster.admin_username or "").strip() or None


def has_connection_changed(cluster: Document) -> bool:
    return any(cluster.has_value_changed(field) for field in CONNECTION_FIELDS)


# --- the server ---------------------------------------------------------------------------------


def connect(cluster: Document) -> dict:
    """Signs in to the server and pushes the plan. Only when both worked does the cluster become
    Active, which is what lets tenants be placed on it."""

    if not cluster.enabled:
        frappe.throw(_("Enable the cluster first."))
    check_connection(cluster)
    try:
        result = cluster.push_config()
    except StalwartError as error:
        frappe.throw(
            _("The server at {0} took the login but refused Mailroom's settings: {1}").format(
                cluster.base_url, error
            )
        )
    if cluster.status != "Active":
        cluster.db_set("status", "Active")
    return result


def check_connection(cluster: Document) -> None:
    """Every credential the cluster holds must sign in and manage the server; the API key is the one
    Mailroom works with, the admin login the one app passwords are made with."""

    forget_sessions(cluster)  # one cached for another URL or credential would answer for this one
    has_key = bool(cluster.get_password("api_key", raise_exception=False))
    has_password = bool(cluster.get_password("admin_password", raise_exception=False))
    try:
        assert_manages(get_client(cluster))
        if has_key and has_password:
            assert_manages(get_admin_client(cluster))
    except StalwartUnauthorizedError:
        frappe.throw(_("The server at {0} refused the credentials.").format(cluster.base_url))
    except StalwartUnavailableError as error:
        frappe.throw(_("The server at {0} could not be reached: {1}").format(cluster.base_url, error.detail))
    except (StalwartError, ValueError, KeyError) as error:
        frappe.throw(
            _("{0} did not answer as a Stalwart management API: {1}").format(cluster.base_url, error)
        )


def assert_manages(client: StalwartClient) -> None:
    """Any account of the server gets a session; only an administrator may read its roles."""

    if not client.connection.primary_accounts.get(MANAGEMENT_CAPABILITY):
        raise StalwartError(f"the session does not advertise {MANAGEMENT_CAPABILITY}")
    try:
        client.roles.get_all(properties=["id"])
    except StalwartRejectedError as error:
        if error.error_type != "forbidden":
            raise
        frappe.throw(
            _("The login at {0} is not an administrator of the server.").format(client.connection.info.url)
        )
