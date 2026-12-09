from typing import Any

import frappe
from frappe import _
from frappe.utils import sbool

from mailroom.api.client import client_api, owned_tenant
from mailroom.api.tenant import InvalidInputError, as_list
from mailroom.mail_service.tenancy.placement import pick_cluster

COUNT_LIMITS = ("max_domains", "max_accounts", "max_groups", "max_mailing_lists")
WHOLE_LIMITS = (*COUNT_LIMITS, "max_daily_send_limit")
# Not the Total Disk Quota: only the steps and an operator set it.
LIMITS = (*COUNT_LIMITS, "default_disk_quota_gb", "max_daily_send_limit")
LIMIT_CAP = 2**31 - 1  # what an Int column holds
ALLOWED_IPS_CAP = 100


class TenantBeingCreatedError(frappe.ValidationError):
    """Another request with the same reference got there first; this one can be sent again."""

    http_status_code = 409


class NoClusterError(frappe.ValidationError):
    """No cluster takes new tenants now; the same request can be tried again."""

    http_status_code = 503


@frappe.whitelist(methods=["POST"])
@client_api
def create_tenant(
    reference: str,
    title: str,
    contact_email: str,
    mail_region: str | None = None,
    limits: dict | None = None,
    allowed_ips: list[str] | None = None,
    raise_limits_with_age: bool | None = None,
    client_type: str | None = None,
) -> dict:
    """Creates a tenant and returns its profile with its secret, which is shown only here.

    A limit that is not named takes that of a new tenant, and one named as 0 is unlimited.
    ``raise_limits_with_age`` says whether Mailroom raises the limits as the tenant ages; it does
    unless told otherwise. ``client_type`` is the kind of app the client is, Others unless it says.

    ``reference`` is the client's own id for the tenant. The same reference again returns the same
    tenant with a new secret, so a client that lost the answer can repeat the call. The other
    parameters are then ignored, and the old secret stops.
    """

    reference, title, contact_email = (
        get_required(name, value)
        for name, value in (("reference", reference), ("title", title), ("contact_email", contact_email))
    )
    own = {"client": frappe.session.user, "client_reference": reference}
    if name := frappe.db.get_value("Mail Tenant", own):
        return reissue(frappe.get_doc("Mail Tenant", name))

    tenant = frappe.get_doc({"doctype": "Mail Tenant", **own, "stalwart_cluster": get_cluster(mail_region)})
    set_client_type(tenant, client_type)
    set_profile(tenant, title, contact_email, limits, allowed_ips, raise_limits_with_age)
    tenant.flags.named_limits = set(limits or ())
    insert(tenant)
    frappe.local.response["http_status_code"] = 201
    return {**to_api(tenant), "secret": tenant.new_secret}


@frappe.whitelist(methods=["GET"])
@client_api
def get_tenant(tenant: str | None = None, reference: str | None = None) -> dict:
    """One of the client's tenants, by its id or by the client's own ``reference``. A client that
    lost the answer to a create learns from the reference whether the tenant exists."""

    if not tenant:
        own = {"client": frappe.session.user, "client_reference": get_required("reference", reference or "")}
        tenant = frappe.db.get_value("Mail Tenant", own)
        if not tenant:
            frappe.throw(
                _("The tenant with the reference {0} was not found.").format(reference),
                frappe.DoesNotExistError,
            )
    return to_api(owned_tenant(tenant))


@frappe.whitelist(methods=["PATCH"])
@client_api
def update_tenant(
    tenant: str,
    title: str | None = None,
    contact_email: str | None = None,
    limits: dict | None = None,
    allowed_ips: list[str] | None = None,
    raise_limits_with_age: bool | None = None,
) -> dict:
    """Changes only the fields passed, and only the limits named. An empty ``allowed_ips`` allows
    any address."""

    doc = owned_tenant(tenant)
    set_profile(doc, title, contact_email, limits, allowed_ips, raise_limits_with_age)
    doc.save(ignore_permissions=True)
    return to_api(doc)


@frappe.whitelist(methods=["POST"])
@client_api
def rotate_secret(tenant: str) -> dict:
    """Issues a new secret, shown only here. The old one stops at once."""

    doc = owned_tenant(tenant)
    return {"tenant": doc.name, "secret": doc.issue_secret()}


@frappe.whitelist(methods=["POST"])
@client_api
def suspend_tenant(tenant: str) -> dict:
    """Stops the tenant API for the tenant and turns its domains off at the cluster. A failure
    there fails the call, and the tenant stays as it was."""

    doc = owned_tenant(tenant, for_update=True)
    doc.set_suspended()
    return {"tenant": doc.name, "status": doc.status}


@frappe.whitelist(methods=["POST"])
@client_api
def resume_tenant(tenant: str) -> dict:
    doc = owned_tenant(tenant, for_update=True)
    doc.set_active()
    return {"tenant": doc.name, "status": doc.status}


@frappe.whitelist(methods=["POST"])
@client_api
def archive_tenant(tenant: str, delete_data: bool = False) -> dict:
    """Locks the tenant out for good. ``delete_data`` also deletes its domains, mailboxes, groups
    and lists in the background."""

    doc = owned_tenant(tenant, for_update=True)
    doc.set_archived(sbool(delete_data))
    return {"tenant": doc.name, "status": doc.status}


def reissue(tenant) -> dict:
    if tenant.status == "Archived":
        frappe.throw(
            _("The tenant with the reference {0} is archived.").format(tenant.client_reference),
            frappe.DuplicateEntryError,
        )
    secret = tenant.issue_secret()
    return {**to_api(tenant), "secret": secret}


def insert(tenant) -> None:
    """The unique index on the client and its reference stops a second create at the same time."""

    reference = tenant.client_reference
    try:
        tenant.insert(ignore_permissions=True)
    except frappe.UniqueValidationError:
        frappe.clear_last_message()  # names the index
        frappe.throw(
            _("The tenant with the reference {0} is being created. Try again.").format(reference),
            TenantBeingCreatedError,
        )


def get_cluster(mail_region: str | None) -> str:
    if mail_region and not frappe.db.exists("Mail Region", mail_region):
        frappe.throw(_("Mail Region {0} does not exist.").format(mail_region))
    cluster = pick_cluster(mail_region)
    if not cluster:
        frappe.throw(_("No mail cluster takes new tenants right now."), NoClusterError)
    return cluster


def set_profile(
    tenant,
    title: str | None,
    contact_email: str | None,
    limits: Any,
    allowed_ips: Any,
    raise_limits_with_age: bool | None,
) -> None:
    if title is not None:
        tenant.title = get_required("title", title)
    if contact_email is not None:
        tenant.contact_email = get_required("contact_email", contact_email)
    if allowed_ips is not None:
        tenant.allowed_ips = "\n".join(as_list(allowed_ips, ALLOWED_IPS_CAP))
    if raise_limits_with_age is not None:
        tenant.raise_limits_with_age = int(sbool(raise_limits_with_age))
    tenant.update(get_limits(limits))


def set_client_type(tenant, client_type: str | None) -> None:
    if client_type is None:
        return
    allowed = tenant.meta.get_field("client_type").options.split("\n")
    if client_type not in allowed:
        frappe.throw(_("client_type must be one of: {0}.").format(", ".join(allowed)), InvalidInputError)
    tenant.client_type = client_type


def get_required(name: str, value: str) -> str:
    if not (value := value.strip()):
        frappe.throw(_("The {0} field is required.").format(name), InvalidInputError)
    return value


def get_limits(limits: Any) -> dict:
    """The limits as given. Frappe reads a value that is not a number as 0, which means unlimited,
    so anything else is a 400."""

    limits = limits or {}
    if not isinstance(limits, dict) or set(limits) - set(LIMITS):
        frappe.throw(
            _("Send limits as an object with any of: {0}.").format(", ".join(LIMITS)), InvalidInputError
        )
    for name, value in limits.items():
        allowed = (int,) if name in WHOLE_LIMITS else (int, float)
        if type(value) not in allowed or not 0 <= value <= LIMIT_CAP:
            frappe.throw(
                _("The {0} limit must be a number from 0 to {1}.").format(name, LIMIT_CAP), InvalidInputError
            )
    return limits


def to_api(tenant) -> dict:
    return {
        "reference": tenant.client_reference,
        "client_type": tenant.client_type,
        "raise_limits_with_age": bool(tenant.raise_limits_with_age),
        **tenant.to_api(),
    }
