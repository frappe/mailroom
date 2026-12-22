"""Stalwart management client (JMAP dialect ``urn:stalwart:jmap``), for 0.16 and 1.0 servers.

``get_client`` speaks to a cluster or egress gateway with its stored API key, or with the admin
password until a key is minted; the admin and account clients exist only for the two things a
Bearer token cannot do: minting API keys and creating app passwords inside a member's account
(master-user login ``account%admin``).

An external cluster is reached only at its management URL: the API URL its session names is the
server's own public URL, so only the path is taken from it.
"""

import hashlib
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import frappe
from frappe.utils import cint

from mailroom.mail_service.stalwart.client import StalwartClient
from mailroom.mail_service.stalwart.connection import ConnectionInfo, JMAPConnection, SessionStore
from mailroom.mail_service.stalwart.dialect import get_dialect
from mailroom.utils import assert_test_host, get_config

if TYPE_CHECKING:
    from frappe.model.document import Document

SESSION_CACHE_KEY = "mailroom:stalwart:sessions"
DEFAULT_TIMEOUT = (15.0, 60.0)


def get_client(target: Document, timeout: tuple[float, float] = DEFAULT_TIMEOUT) -> StalwartClient:
    """Returns the management client for a Stalwart Cluster or Egress Gateway document.

    Prefers the stored API key; without one it falls back to the admin password so a target
    whose key was lost or never minted stays manageable.
    """

    token = target.get_password("api_key", raise_exception=False)
    password = target.get_password("admin_password", raise_exception=False)
    if token:
        info = connection_info(target, timeout, token=token)
    elif password:
        info = connection_info(target, timeout, username=target.admin_username, password=password)
    else:
        frappe.throw(
            frappe._("{0} {1} has neither a Stalwart API key nor an admin password.").format(
                target.doctype, target.name
            )
        )

    # Cached sessions are keyed on the credential so a rotated key or password never reuses one.
    secret = hashlib.sha1((token or password).encode()).hexdigest()
    store = session_store(f"{target.doctype}:{target.name}:{secret}")
    return StalwartClient(JMAPConnection(info, session_store=store))


def connection_info(target: Document, timeout: tuple[float, float], **credentials) -> ConnectionInfo:
    return ConnectionInfo(
        get_base_url(target),
        timeout=timeout,
        verify_ssl=verify_tls(),
        pin_origin=target.get("cluster_type") == "External",
        dialect=get_dialect(target),
        **credentials,
    )


def get_base_url(target: Document) -> str:
    """The target's management URL; while tests run, only a ``.test`` host's."""

    assert_test_host(urlparse(target.base_url).hostname)
    return target.base_url


def get_admin_password(target: Document) -> str:
    """The admin password, which only an external cluster registered with an API key alone lacks."""

    password = target.get_password("admin_password", raise_exception=False)
    if not password:
        frappe.throw(
            frappe._(
                "{0} {1} has no admin password. Enter one: app passwords and API keys are made with the admin login."
            ).format(target.doctype, target.name)
        )
    return password


def has_credentials(target: Document) -> bool:
    """Whether ``get_client`` can authenticate against the target at all."""

    return bool(
        target.get_password("api_key", raise_exception=False)
        or target.get_password("admin_password", raise_exception=False)
    )


def get_admin_client(target: Document, timeout: tuple[float, float] = DEFAULT_TIMEOUT) -> StalwartClient:
    """Authenticates with the admin account's password; sessions are never cached."""

    info = connection_info(
        target, timeout, username=target.admin_username, password=get_admin_password(target)
    )
    return StalwartClient(JMAPConnection(info))


def get_account_client(
    target: Document, email: str, timeout: tuple[float, float] = DEFAULT_TIMEOUT
) -> StalwartClient:
    """Acts inside ``email``'s account via master-user login.

    Not cached on purpose: the session carries the account id, and Stalwart reuses ids when an
    address is deleted and recreated, so a stale session would scope calls to a gone account.
    """

    info = connection_info(
        target, timeout, username=f"{email}%{target.admin_username}", password=get_admin_password(target)
    )
    return StalwartClient(JMAPConnection(info))


def forget_sessions(target: Document) -> None:
    """Drops cached sessions for a target, e.g. after its API key was rotated."""

    prefix = f"{target.doctype}:{target.name}:"
    for key in frappe.cache.hkeys(SESSION_CACHE_KEY) or []:
        key = key.decode() if isinstance(key, bytes) else key
        if key.startswith(prefix):
            frappe.cache.hdel(SESSION_CACHE_KEY, key)


def session_store(key: str) -> SessionStore:
    return SessionStore(
        get=lambda: frappe.cache.hget(SESSION_CACHE_KEY, key),
        set=lambda session: frappe.cache.hset(SESSION_CACHE_KEY, key, session),
        clear=lambda: frappe.cache.hdel(SESSION_CACHE_KEY, key),
    )


def verify_tls() -> bool:
    """TLS verification stays on unless a development site opts out in Mailroom Settings."""

    return bool(cint(get_config("verify_stalwart_tls")))
