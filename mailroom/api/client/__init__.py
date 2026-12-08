"""Client API: what an app such as Suite Cloud may do with the tenants it creates.

A client is a User with the Mailroom Client role, signed in with its API key. The role has no
DocType permissions, so the key reaches only these endpoints. Each endpoint finds the tenant among
the client's own in the database. The tenants of other clients are reported as missing.
"""

import functools
from collections.abc import Callable

import frappe
from frappe import _

from mailroom.api.tenant import api_errors, assert_arguments, has_tenant_credentials, throttle
from mailroom.mail_service.tenancy.permissions import CLIENT_ROLE
from mailroom.utils import get_config


def client_api(fn: Callable) -> Callable:
    """Refuses everyone but a client, throttles, and turns refusals into REST-shaped errors.

    Tenant credentials sign in the tenant's owner. They are refused even when that user also has
    the client role."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if has_tenant_credentials() or CLIENT_ROLE not in frappe.get_roles():
            frappe.throw(_("Only a Mailroom client may call this."), frappe.PermissionError)
        throttle(f"client:{frappe.session.user}")
        assert_arguments(fn, args, kwargs)
        with api_errors():
            return fn(*args, **kwargs)

    wrapper.is_client_api = True  # the contract test checks every endpoint carries this
    return wrapper


def owned_tenant(tenant: str, for_update: bool = False):
    """One of the client's tenants; anything else is a 404. ``for_update`` locks it until the
    request ends, so a resume cannot undo an archive."""

    if not frappe.db.exists("Mail Tenant", {"name": tenant, "client": frappe.session.user}):
        frappe.throw(_("Tenant {0} was not found.").format(tenant), frappe.DoesNotExistError)
    return frappe.get_doc("Mail Tenant", tenant, for_update=for_update)


def owned_active_tenant(tenant: str):
    doc = owned_tenant(tenant)
    if doc.status != "Active":
        frappe.throw(_("Tenant {0} is {1}.").format(doc.name, doc.status.lower()))
    return doc


@frappe.whitelist(methods=["GET"])
@client_api
def ping() -> dict:
    """Confirms the key, and returns the zone of hosted domains (``null`` when there is none)."""

    return {"client": frappe.session.user, "tenant_mail_zone": get_config("tenant_mail_zone") or None}


@frappe.whitelist(methods=["GET"])
@client_api
def list_mail_regions() -> list[dict]:
    """The regions a new tenant can be placed in: those with a cluster that takes tenants."""

    # An external cluster may have no region: it then takes tenants only as the default cluster.
    active = {"status": "Active", "enabled": 1, "region": ("is", "set")}
    serving = frappe.get_all("Stalwart Cluster", active, pluck="region")
    return frappe.get_all(
        "Mail Region", {"name": ["in", serving or [""]]}, ["code", "title"], order_by="code asc"
    )
