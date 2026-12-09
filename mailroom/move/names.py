"""What the move renames. The keys are Suite Cloud's names, and the values are Mailroom's."""

import json
from pathlib import Path

import frappe

OLD_APP = "suite_cloud"
OLD_TENANT, TENANT = "Suite Tenant", "Mail Tenant"  # the DocType and the role
SET_ASIDE_TENANT = "Old Mail Tenant"  # where the move puts the Mail Tenant table of another app
TENANT_COLUMNS = {"secret", "stalwart_cluster"}  # Suite Cloud's tenants have both, Frappe Mail's neither
CLIENT_USER = "suite-cloud@mailroom.internal"  # manages every moved tenant through the client API
OLD_SETTINGS, SETTINGS = "Suite Cloud Settings", "Mailroom Settings"
MODULES = {"Mail": "Mail Service", "Telemetry": "Mail Telemetry"}
SHARED_MODULE, CORE_MODULE = "Suite Cloud", "Mailroom"  # Suite Cloud keeps part of this one
OLD_DATA_SOURCE = "suite_cloud_telemetry"
OLD_TELEMETRY_USER = "stalwart@suite-cloud.internal"
BUILDER_PATHS = {"suite_cloud.mail.": "mailroom.mail_service."}

SERVER_DOCTYPES = ("Stalwart Node", "Egress Gateway")
TOKEN_FIELDS = {"suite_cloud_key": "mailroom_key", "suite_cloud_secret": "mailroom_secret"}
OLD_INSTALLED, INSTALLED = "suite_cloud_token_installed", "mailroom_token_installed"

NO_VALUE = ("Section Break", "Column Break", "Tab Break", "HTML", "Button", "Table", "Table MultiSelect")


def get_doctypes() -> dict[str, dict]:
    """Mailroom's DocTypes from their files, since the site gets them only during the install."""

    paths = Path(frappe.get_app_path("mailroom")).glob("*/doctype/*/*.json")
    docs = [json.loads(path.read_text()) for path in paths]
    return {doc["name"]: doc for doc in docs if doc.get("doctype") == "DocType"}


def get_fields(doc: dict) -> list[dict]:
    """The fields of a DocType file that have a column, or a Singles row."""

    return [f for f in doc["fields"] if f["fieldtype"] not in NO_VALUE and not f.get("is_virtual")]


def get_current_name(doctype: str) -> str:
    """The name the site has the DocType under: Suite Cloud's until the move renames it. The table
    does not tell, because another app can have left one with Mailroom's name."""

    return OLD_TENANT if doctype == TENANT and frappe.db.exists("DocType", OLD_TENANT) else doctype


def has_table(doctype: str) -> bool:
    return frappe.db.table_exists(doctype, cached=False)


def get_client_user() -> str | None:
    """The ID of the move's client user, found by its email: a newer Frappe does not make that its ID."""

    return frappe.db.get_value("User", {"email": CLIENT_USER})


def is_other_tenant_table() -> bool:
    """Whether the Mail Tenant table is one that another app left behind. Frappe keeps the table of a
    DocType that it removes, and Frappe Mail had this one.

    After a move that stopped, a migrate can leave the same two tables. Then this one has the real
    tenants: it has their columns, and the move added its user first.
    """

    if not has_table(TENANT) or frappe.db.exists("DocType", TENANT) or get_client_user():
        return False
    return TENANT_COLUMNS.isdisjoint(row[0] for row in frappe.db.describe(TENANT))


def get_other_tenant_table() -> str | None:
    """The DocType name that the table of another app has now, before or after the move."""

    if has_table(SET_ASIDE_TENANT):
        return SET_ASIDE_TENANT
    return TENANT if is_other_tenant_table() else None


def get_current_field(doctype: str, fieldname: str) -> str:
    """As ``get_current_name``, for a field of a server."""

    if doctype in SERVER_DOCTYPES and not frappe.db.has_column(doctype, INSTALLED):
        old_names = {new: old for old, new in TOKEN_FIELDS.items()}
        return old_names.get(fieldname, fieldname)
    return fieldname
