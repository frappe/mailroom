"""What a tenant's requests may reach.

Every request of the tenant API runs as the Tenant User of Mailroom Settings, which holds the Mail
Tenant role. The role's DocType permissions open the tenant-owned DocTypes; the hooks here narrow
every read and write to the rows of the tenant whose secret signed the request in. System Managers
are the operators and see everything.
"""

import frappe
from frappe import _

from mailroom.utils import get_config

TENANT_ROLE = "Mail Tenant"
CLIENT_ROLE = "Mailroom Client"  # an app that manages its tenants through mailroom.api.client
TENANT_USER = "tenant@mailroom.internal"  # the Tenant User a new site starts with
TENANT_USER_NAME = "Mail Tenant"


def is_operator(user: str) -> bool:
    return user == "Administrator" or "System Manager" in frappe.get_roles(user)


def get_tenant_user() -> str | None:
    return get_config("tenant_user")


def get_request_tenant(user: str) -> str | None:
    """The tenant this request acts for, when ``user`` is the one its requests run as. Outside
    the tenant API there is none."""

    tenant = getattr(frappe.local, "mail_tenant", None)
    return tenant.name if tenant and user == get_tenant_user() else None


def tenant_query_conditions(user: str | None = None) -> str:
    """Mail Tenant list: the tenant of the request."""

    user = user or frappe.session.user
    if is_operator(user):
        return ""
    tenant = get_request_tenant(user)
    return f"`tabMail Tenant`.`name` = {frappe.db.escape(tenant)}" if tenant else "1=0"


def tenant_document_query_conditions(user: str | None = None, doctype: str | None = None) -> str:
    """Lists of a tenant-owned DocType: the rows of the tenant of the request."""

    user = user or frappe.session.user
    if is_operator(user):
        return ""
    tenant = get_request_tenant(user)
    return f"`tab{doctype}`.`tenant` = {frappe.db.escape(tenant)}" if tenant else "1=0"


def has_tenant_permission(doc, ptype: str | None = None, user: str | None = None) -> bool:
    """A Mail Tenant is its own requests', besides the operators'."""

    user = user or frappe.session.user
    return is_operator(user) or doc.name == get_request_tenant(user)


def has_tenant_document_permission(doc, ptype: str | None = None, user: str | None = None) -> bool:
    """A tenant-owned document is for the requests of its tenant, besides the operators."""

    user = user or frappe.session.user
    return is_operator(user) or (bool(doc.tenant) and doc.tenant == get_request_tenant(user))


def assert_can_be_tenant_user(user: str) -> None:
    """A tenant's secret signs this user in, so it has the tenant role and nothing of an operator."""

    if is_operator(user):
        frappe.throw(_("{0} is an operator and cannot be the Tenant User.").format(user))
    if not frappe.db.exists("Has Role", {"parent": user, "role": TENANT_ROLE}):
        frappe.throw(_("{0} needs the {1} role to be the Tenant User.").format(user, TENANT_ROLE))


def keep_tenant_role(doc, method: str | None = None) -> None:
    """User hook: the Tenant User keeps the role, since every tenant request runs as it."""

    if doc.name == get_tenant_user() and TENANT_ROLE not in {row.role for row in doc.roles}:
        frappe.throw(_("{0} is the Tenant User and must keep the {1} role.").format(doc.name, TENANT_ROLE))
