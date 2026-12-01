"""What the move renames. The keys are Suite Cloud's names, and the values are Mailroom's."""

import json
from pathlib import Path

import frappe

OLD_APP = "suite_cloud"
OLD_TENANT, TENANT = "Suite Tenant", "Mail Tenant"  # the DocType and the role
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
    """The name the site has the DocType under: Suite Cloud's until the move renames it."""

    return OLD_TENANT if doctype == TENANT and not frappe.db.table_exists(TENANT) else doctype


def get_current_field(doctype: str, fieldname: str) -> str:
    """As ``get_current_name``, for a field of a server."""

    if doctype in SERVER_DOCTYPES and not frappe.db.has_column(doctype, INSTALLED):
        old_names = {new: old for old, new in TOKEN_FIELDS.items()}
        return old_names.get(fieldname, fieldname)
    return fieldname
