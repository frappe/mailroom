"""What the move changes. Rows are changed in the database and not through their documents: saving
or deleting a document can push to a live cluster or a DNS provider."""

from collections.abc import Iterator
from contextlib import contextmanager

import frappe
from frappe.model import table_fields
from frappe.model.rename_doc import (
    get_link_fields,
    update_customizations,
    update_link_field_values,
    update_options_for_fieldtype,
)
from frappe.model.utils.rename_field import rename_field
from frappe.query_builder import Table
from pypika.functions import Replace

from mailroom.install import ensure_role, ensure_user
from mailroom.mail_service.tenancy.permissions import CLIENT_ROLE
from mailroom.mail_telemetry import TELEMETRY_USER, TELEMETRY_USER_NAME
from mailroom.move import insights
from mailroom.move.names import (
    BUILDER_PATHS,
    CLIENT_USER,
    CORE_MODULE,
    INSTALLED,
    MODULES,
    OLD_SETTINGS,
    OLD_TELEMETRY_USER,
    OLD_TENANT,
    SERVER_DOCTYPES,
    SET_ASIDE_TENANT,
    SETTINGS,
    SHARED_MODULE,
    TENANT,
    TOKEN_FIELDS,
    get_client_user,
    get_doctypes,
    is_other_tenant_table,
)
from mailroom.move.snapshot import get_settings


def before_schema() -> None:
    # First: the user that the move adds tells the table of another app from a move that stopped.
    if is_other_tenant_table():
        set_aside(TENANT, SET_ASIDE_TENANT)
    disconnect_frappe_cloud()
    drop_unsent_mail()
    update_server_jobs()
    drop_site_records()
    # Before the tenants are renamed: Suite Cloud checks them on every save of a User.
    create_users()
    rename_tenants()
    insights.rename()
    # Last: nothing can load these DocTypes until the install adds the new modules.
    move_to_modules()


def after_schema() -> None:
    move_tokens()
    assign_client()
    copy_settings()


# --- what the copy must not do twice --------------------------------------------------------


def disconnect_frappe_cloud() -> None:
    """The live site keeps the connection. With it, the copy could create servers and sites too."""

    frappe.db.delete("__Auth", {"doctype": OLD_SETTINGS})
    frappe.db.delete("Singles", {"doctype": OLD_SETTINGS, "field": ("like", "central\\_%")})


def drop_unsent_mail() -> None:
    """The live site sends these."""

    frappe.db.set_value(
        "Email Queue",
        {"status": ("in", ("Not Sent", "Sending", "Partially Sent"))},
        {"status": "Error", "error": "Not sent from the copy that Mailroom was installed on."},
        update_modified=False,
    )


def update_server_jobs() -> None:
    """The variables builders moved. A failed job has no retries left, since its retry could replace
    a server's token before its cluster has the new config."""

    job = frappe.qb.DocType("Server Job")
    for old, new in BUILDER_PATHS.items():
        (
            frappe.qb.update(job)
            .set(job.variables_builder, Replace(job.variables_builder, old, new))
            .where(job.variables_builder.like(f"{old}%"))
            .run()
        )
    (
        frappe.qb.update(job)
        .set(job.retries, job.max_retries + 1)
        .where((job.status == "Failed") & (job.retries <= job.max_retries))
        .run()
    )


def drop_site_records() -> None:
    """The DNS Records of Suite sites stay with Suite Cloud. They stay at the provider too, where
    deleting the documents would remove them."""

    frappe.db.delete("DNS Record", {"managed_by_doctype": "Suite Site"})


# --- names ------------------------------------------------------------------------------------


def set_aside(old: str, new: str) -> None:
    """Renames the table of a DocType that the site no longer has, and what still refers to it.
    Otherwise its fields, permissions and secrets would apply to the DocType that gets the name.
    Nothing is deleted. The table is last, because MariaDB commits all changes when it renames it."""

    update_link_field_values(get_link_fields("DocType"), old, new, "DocType")
    for fieldtype in ("Link", *table_fields):
        update_options_for_fieldtype(fieldtype, old, new)
    update_customizations(old, new)
    for table in (Table("__Auth"), Table("__UserSettings")):
        frappe.qb.update(table).set(table.doctype, new).where(table.doctype == old).run()
    frappe.db.rename_table(old, new)
    frappe.clear_cache()


def create_users() -> None:
    ensure_role(CLIENT_ROLE, 0)
    ensure_user(CLIENT_USER, "Suite Cloud", (CLIENT_ROLE,))
    ensure_user(TELEMETRY_USER, TELEMETRY_USER_NAME)
    frappe.db.set_value("User", {"email": OLD_TELEMETRY_USER}, "enabled", 0, update_modified=False)


def rename_tenants() -> None:
    """Each tenant keeps its id, which the DNS records of its domains hold, and its secret."""

    with as_patch():
        frappe.rename_doc("Role", OLD_TENANT, TENANT, force=True, show_alert=False, rebuild_search=False)
        frappe.rename_doc("DocType", OLD_TENANT, TENANT, force=True, show_alert=False, rebuild_search=False)
    # Encrypted fields are keyed by DocType and the rename leaves them behind.
    auth = Table("__Auth")
    frappe.qb.update(auth).set(auth.doctype, TENANT).where(auth.doctype == OLD_TENANT).run()


@contextmanager
def as_patch() -> Iterator[None]:
    """Outside a patch, renaming a DocType also renames its files in the app."""

    before = frappe.flags.in_patch
    frappe.flags.in_patch = True
    try:
        yield
    finally:
        frappe.flags.in_patch = before


def move_to_modules() -> None:
    """Uninstalling Suite Cloud deletes everything in its modules, tables and dashboards included."""

    link_fields = get_link_fields("Module Def")
    for old, new in MODULES.items():
        update_link_field_values(link_fields, old, new, "Module Def")
    shared = [name for name, doc in get_doctypes().items() if doc["module"] == CORE_MODULE]
    frappe.db.set_value(
        "DocType",
        {"name": ("in", shared), "module": SHARED_MODULE},
        "module",
        CORE_MODULE,
        update_modified=False,
    )


# --- values -----------------------------------------------------------------------------------


def move_tokens() -> None:
    """Each server keeps its key and secret. No server has them under the new variable yet, so its
    cluster's config leaves out whatever sends them."""

    for doctype in SERVER_DOCTYPES:
        for old, new in TOKEN_FIELDS.items():
            rename_field(doctype, old, new)  # a Password field's __Auth rows move with it
        frappe.db.set_value(doctype, {"name": ("is", "set")}, INSTALLED, 0, update_modified=False)


def assign_client() -> None:
    """Suite Cloud manages the tenants it had. Their ids are still those of its Suite Tenants."""

    tenant = frappe.qb.DocType(TENANT)
    (
        frappe.qb.update(tenant)
        .set(tenant.client, get_client_user())
        .set(tenant.client_reference, tenant.name)
        .set(tenant.client_type, "Suite Cloud")
        .run()
    )


def copy_settings() -> None:
    """All but the Public URL, which is the live site's: the servers would report there."""

    for field, value in get_settings(OLD_SETTINGS).items():
        frappe.db.set_single_value(SETTINGS, field, value, update_modified=False)
