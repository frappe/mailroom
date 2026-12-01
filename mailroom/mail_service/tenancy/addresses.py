"""Address rules shared by accounts, groups and lists: syntax, ownership and uniqueness."""

import re

import frappe
from frappe import _
from frappe.utils import validate_email_address as frappe_validate_email

DOMAIN_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
ADDRESS_DOCTYPES = ("Mail Account", "Mail Group", "Mailing List")
NOUNS = {
    "Mail Domain": "domain",
    "Mail Account": "account",
    "Mail Group": "group",
    "Mailing List": "mailing list",
}  # what a message calls each object; DocType names stay inside the desk


def normalize_domain(value: str | None) -> str:
    """Lowercase and IDNA-encoded, as domains are stored, without judging validity."""

    domain = (value or "").strip().lower().rstrip(".")
    try:
        return domain.encode("idna").decode()
    except UnicodeError:
        return domain


def validate_domain_name(value: str | None) -> str:
    domain = (value or "").strip().lower().rstrip(".")
    try:
        domain = domain.encode("idna").decode()
    except UnicodeError:
        frappe.throw(_("{0} is not a valid domain name.").format(value))

    labels = domain.split(".")
    if len(labels) < 2 or not all(DOMAIN_LABEL.match(label) for label in labels) or len(domain) > 253:
        frappe.throw(_("{0} is not a valid domain name.").format(value))
    return domain


def validate_email_address(value: str | None) -> str:
    email = (value or "").strip().lower()
    if not frappe_validate_email(email) or email.count("@") != 1:
        frappe.throw(_("{0} is not a valid email address.").format(value))
    local, domain = email.split("@", 1)
    if "%" in local or "/" in local:  # '%' is Stalwart's master-user separator
        frappe.throw(_("{0} is not a valid email address.").format(value))
    return f"{local}@{validate_domain_name(domain)}"


def get_tenant_domain(tenant: str, domain_name: str):
    """The tenant's Mail Domain named ``domain_name``; other tenants' domains are invisible (404)."""

    domain_name = normalize_domain(domain_name)
    domain = (
        frappe.get_cached_doc("Mail Domain", domain_name)
        if frappe.db.exists("Mail Domain", domain_name)
        else None
    )
    if domain is None or domain.tenant != tenant:
        frappe.throw(_("Domain {0} was not found.").format(domain_name), frappe.DoesNotExistError)
    return domain


def assert_domain_live(domain) -> None:
    """Accounts, groups and lists are created only on a domain that is enabled and verified."""

    if not domain.is_live():
        frappe.throw(
            _("Domain {0} is not active: enable it and verify its DNS records first.").format(
                domain.domain_name
            )
        )


def assert_domain_available(domain_name: str, tenant: str) -> None:
    """Free for this tenant to add: unclaimed, and not a zone of the mail infrastructure itself."""

    owner = frappe.db.get_value("Mail Domain", domain_name, "tenant")
    if owner == tenant:
        frappe.throw(
            _("Domain {0} is already added to this tenant.").format(domain_name), frappe.DuplicateEntryError
        )
    if owner:
        # Neutral on purpose: another tenant holding the name is not this tenant's business.
        frappe.throw(_("Domain {0} is not available.").format(domain_name), frappe.DuplicateEntryError)
    assert_domain_not_reserved(domain_name, tenant)


def assert_hosted_domain(domain_name: str) -> None:
    """A hosted domain is one label under the tenant mail zone, and unclaimed. Only operators may
    add one: the zone is Mailroom's own, so it skips the ownership check."""

    from mailroom.mail_service.tenancy.permissions import is_operator
    from mailroom.utils import get_config

    if not is_operator(frappe.session.user):
        frappe.throw(_("Only operators may add a hosted domain."), frappe.PermissionError)

    zone = get_config("tenant_mail_zone")
    label = domain_name.removesuffix(f".{zone}") if zone else ""
    if not zone or label == domain_name or "." in label:
        frappe.throw(_("{0} is not a domain under the tenant mail zone.").format(domain_name))
    if frappe.db.get_value("Mail Domain", domain_name, "tenant"):
        frappe.throw(_("Domain {0} is not available.").format(domain_name), frappe.DuplicateEntryError)


def assert_domain_not_reserved(domain_name: str, tenant: str) -> None:
    """Zones carry the service's own records. Only the mail service tenant may add a zone apex,
    for the postmaster and abuse addresses blocklists expect at the PTR domain."""

    from mailroom.utils import get_config

    service_tenant = get_config("mail_service_tenant")
    for zone in frappe.get_all("DNS Zone", pluck="name"):
        if domain_name == zone and tenant == service_tenant:
            continue
        if domain_name == zone or domain_name.endswith(f".{zone}"):
            frappe.throw(_("{0} belongs to the mail service and cannot be added.").format(domain_name))


def assert_addresses_deliverable(tenant: str, emails: list[str]) -> None:
    """Addresses a tenant may route mail to: its own, or ones outside the platform.

    An address under a domain that another tenant holds is refused as if it did not exist: a list
    or catch-all pointing at it would inject mail into that tenant's mailboxes, unseen by it.
    """

    domains = {e.split("@", 1)[1] for e in emails if "@" in e}
    if not domains:
        return
    foreign = frappe.get_all(
        "Mail Domain", {"name": ["in", list(domains)], "tenant": ["!=", tenant]}, pluck="name"
    )
    if foreign:
        offending = sorted(e for e in emails if e.split("@", 1)[1] in set(foreign))
        frappe.throw(_("Address {0} is not available.").format(offending[0]), frappe.DoesNotExistError)


def assert_address_available(email: str, exclude: tuple[str, str] | None = None) -> None:
    """An address may be a primary address or an alias exactly once across the whole directory."""

    for doctype in ADDRESS_DOCTYPES:
        if doctype == (exclude or (None,))[0] and exclude[1] == email:
            continue
        if frappe.db.exists(doctype, email):
            frappe.throw(
                _("{0} is already the address of an existing {1}.").format(email, _(NOUNS[doctype])),
                frappe.DuplicateEntryError,
            )

    alias = frappe.db.get_value(
        "Mail Address Alias", {"alias_email": email}, ["parenttype", "parent"], as_dict=True
    )
    if alias and (alias.parenttype, alias.parent) != exclude:
        frappe.throw(
            _("{0} is already an alias of {1}.").format(email, alias.parent), frappe.DuplicateEntryError
        )
