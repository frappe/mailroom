import frappe
from frappe import _
from frappe.installer import install_app

from mailroom.mail_service.cluster import warmup
from mailroom.mail_service.doctype.blocklist.blocklist import add_default_blocklists
from mailroom.mail_service.tenancy import limit_steps
from mailroom.mail_service.tenancy.permissions import (
    CLIENT_ROLE,
    TENANT_ROLE,
    TENANT_USER,
    TENANT_USER_NAME,
)
from mailroom.mail_telemetry import TELEMETRY_USER, TELEMETRY_USER_NAME
from mailroom.mail_telemetry.install import DEPLOYED
from mailroom.mail_telemetry.warehouse import INSIGHTS, Warehouse, is_insights_installed

# None has the desk. The Tenant User reaches only what the tenant of its request owns (see
# mailroom.mail_service.tenancy.permissions). A client has no DocType permissions: it reaches only
# the client API. Operators are System Managers.
ROLES = ((TENANT_ROLE, 0), (CLIENT_ROLE, 0))


def before_install() -> None:
    """Insights comes with Mailroom where the bench has it. It is not in ``required_apps``, which
    would refuse its uninstall: a site with only external clusters can do without it."""

    if INSIGHTS not in frappe.get_all_apps() or is_insights_installed():
        return
    installing = frappe.flags.in_install
    install_app(INSIGHTS)
    frappe.flags.in_install = installing  # an install clears it when it ends


def after_install() -> None:
    """A patch does not run on a new site, so the install adds the default Mail Tenant Limit
    Steps, Blocklists and Egress IP Warmup Steps itself; patches add them to a site that predates them."""

    setup()
    limit_steps.add_default_steps()
    add_default_blocklists()
    warmup.add_default_steps()


def after_app_install(app: str) -> None:
    """Insights installed after Mailroom gets the telemetry data source without a migrate."""

    if app == INSIGHTS:
        Warehouse().ensure_data_source()


def before_app_uninstall(app: str) -> None:
    """The servers of a deployed cluster push telemetry, and only Insights holds it."""

    if app == INSIGHTS and frappe.db.exists("Stalwart Cluster", DEPLOYED):
        frappe.throw(
            _("Insights holds the telemetry of deployed clusters. Delete them before uninstalling it.")
        )


def after_migrate() -> None:
    setup()


def setup() -> None:
    """Creates the roles, the telemetry and tenant users and, where Insights is installed, its data
    source, and fills new settings defaults; safe to run on every migrate."""

    for role_name, desk_access in ROLES:
        ensure_role(role_name, desk_access)

    ensure_user(TELEMETRY_USER, TELEMETRY_USER_NAME)
    ensure_setting_defaults()
    ensure_tenant_user()
    if is_insights_installed():
        Warehouse().ensure_data_source()


def ensure_role(role_name: str, desk_access: int) -> None:
    if not frappe.db.exists("Role", role_name):
        frappe.get_doc(
            {"doctype": "Role", "role_name": role_name, "desk_access": desk_access, "is_custom": 0}
        ).insert(ignore_permissions=True)
    elif frappe.db.get_value("Role", role_name, "desk_access") != desk_access:
        frappe.db.set_value("Role", role_name, "desk_access", desk_access)


def ensure_user(email: str, first_name: str, roles: tuple[str, ...] = ()) -> str:
    """A Website User without DocType permissions: it can reach nothing but the API its credential
    is for. Returns its ID, which a newer Frappe no longer makes its email."""

    if name := frappe.db.get_value("User", {"email": email}):
        ensure_first_name(name, first_name)
        return name
    user = frappe.get_doc(
        {
            "doctype": "User",
            "email": email,
            "first_name": first_name,
            "user_type": "Website User",
            "send_welcome_email": 0,
            "roles": [{"role": role} for role in roles],
        }
    ).insert(ignore_permissions=True)
    return user.name


def ensure_tenant_user() -> None:
    """Mailroom Settings gets a Tenant User, which every tenant request runs as, where it has none."""

    settings = frappe.get_single("Mailroom Settings")
    if settings.tenant_user:
        return
    settings.tenant_user = ensure_user(TENANT_USER, TENANT_USER_NAME, roles=(TENANT_ROLE,))
    settings.flags.ignore_mandatory = True
    settings.save(ignore_permissions=True)


def ensure_first_name(name: str, first_name: str) -> None:
    if frappe.db.get_value("User", name, "first_name") != first_name:
        user = frappe.get_doc("User", name)
        user.first_name = first_name
        user.save(ignore_permissions=True)


def ensure_setting_defaults() -> None:
    """Fills settings fields added after the singleton was first saved with their defaults.

    Field defaults only apply to new documents, so an existing site would otherwise fail the
    mandatory check the next time anyone saves Mailroom Settings.
    """

    settings = frappe.get_single("Mailroom Settings")
    changed = False
    for field in settings.meta.fields:
        if field.default and settings.get(field.fieldname) in (None, ""):
            settings.set(field.fieldname, field.default)
            changed = True

    if changed:
        settings.flags.ignore_mandatory = True
        settings.save(ignore_permissions=True)
        frappe.clear_document_cache("Mailroom Settings", "Mailroom Settings")
