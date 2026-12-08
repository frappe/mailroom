import frappe
from frappe import _
from frappe.installer import install_app

from mailroom.mail_service.tenancy.permissions import CLIENT_ROLE, TENANT_ROLE
from mailroom.mail_telemetry import TELEMETRY_USER, TELEMETRY_USER_NAME
from mailroom.mail_telemetry.install import DEPLOYED
from mailroom.mail_telemetry.warehouse import INSIGHTS, Warehouse, is_insights_installed

# None has the desk. A tenant owner reaches only what its tenants own (see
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
    setup()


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
    """Creates the roles, the telemetry user and, where Insights is installed, its data source, and
    fills new settings defaults; safe to run on every migrate."""

    for role_name, desk_access in ROLES:
        ensure_role(role_name, desk_access)

    ensure_user(TELEMETRY_USER, TELEMETRY_USER_NAME)
    ensure_setting_defaults()
    if is_insights_installed():
        Warehouse().ensure_data_source()


def ensure_role(role_name: str, desk_access: int) -> None:
    if not frappe.db.exists("Role", role_name):
        frappe.get_doc(
            {"doctype": "Role", "role_name": role_name, "desk_access": desk_access, "is_custom": 0}
        ).insert(ignore_permissions=True)
    elif frappe.db.get_value("Role", role_name, "desk_access") != desk_access:
        frappe.db.set_value("Role", role_name, "desk_access", desk_access)


def ensure_user(email: str, first_name: str, roles: tuple[str, ...] = ()) -> None:
    """A Website User without DocType permissions: it can reach nothing but the API its credential
    is for."""

    if frappe.db.exists("User", email):
        ensure_first_name(email, first_name)
        return
    frappe.get_doc(
        {
            "doctype": "User",
            "email": email,
            "first_name": first_name,
            "user_type": "Website User",
            "send_welcome_email": 0,
            "roles": [{"role": role} for role in roles],
        }
    ).insert(ignore_permissions=True)


def ensure_first_name(email: str, first_name: str) -> None:
    if frappe.db.get_value("User", email, "first_name") != first_name:
        user = frappe.get_doc("User", email)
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
