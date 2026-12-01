import frappe
from frappe import _

from mailroom.api.client import client_api, owned_active_tenant, owned_tenant
from mailroom.api.tenant import normalize_name
from mailroom.mail_service.tenancy import hosted_domain


@frappe.whitelist(methods=["GET"])
@client_api
def check_hosted_domain(label: str, tenant: str | None = None) -> dict:
    """The domain a label gives in the tenant mail zone, and whether it can be used. With
    ``tenant``, a hosted domain that the tenant already has can be."""

    name = hosted_domain.get_domain_name(label)
    is_own = bool(tenant) and hosted_domain.is_hosted_for(owned_tenant(tenant), name)
    return {"domain": name, "is_available": is_own or hosted_domain.is_available(name)}


@frappe.whitelist(methods=["POST"])
@client_api
def create_hosted_domain(tenant: str, label: str) -> dict:
    """Adds the domain and queues its DNS records. The same call again returns the same domain.
    ``verify_hosted_domain`` makes it live."""

    domain, is_new = hosted_domain.ensure_domain(owned_active_tenant(tenant), label)
    if is_new:
        frappe.local.response["http_status_code"] = 201
    return {"domain": domain.name, "is_live": domain.is_live()}


@frappe.whitelist(methods=["POST"])
@client_api
def verify_hosted_domain(tenant: str, domain: str) -> dict:
    """One step towards the domain being live. Call it every few minutes until ``is_live``."""

    name = normalize_name(domain)
    if not hosted_domain.is_hosted_for(owned_active_tenant(tenant), name):
        frappe.throw(_("Domain {0} was not found.").format(name), frappe.DoesNotExistError)
    return hosted_domain.verify(frappe.get_doc("Mail Domain", name))
