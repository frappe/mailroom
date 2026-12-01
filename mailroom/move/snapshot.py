"""The state of the moved data as counts and digests, under Mailroom's names before and after the
move, so that the two can be compared. Reads only."""

import hashlib
from pathlib import Path

import frappe
from frappe.utils import cstr, get_files_path
from frappe.utils.password import decrypt

from mailroom.mail_telemetry import TABLES
from mailroom.mail_telemetry.warehouse import DATA_SOURCE
from mailroom.move.names import (
    INSTALLED,
    OLD_DATA_SOURCE,
    OLD_SETTINGS,
    SET_ASIDE_TENANT,
    SETTINGS,
    TENANT,
    TOKEN_FIELDS,
    get_current_field,
    get_current_name,
    get_doctypes,
    get_fields,
    get_other_tenant_table,
)

STANDARD_COLUMNS = ("name", "owner", "creation", "modified", "modified_by", "docstatus", "idx")
CHILD_COLUMNS = ("parent", "parentfield", "parenttype")
# What the move changes on purpose.
CHANGED = {
    TENANT: {"client", "client_reference"},
    "Server Job": {"variables_builder", "retries"},
    "Stalwart Node": {INSTALLED},
    "Egress Gateway": {INSTALLED},
}
CHANGED_SETTINGS = {"public_url"}
KEPT_ROWS = {"DNS Record": "ifnull(managed_by_doctype, '') != 'Suite Site'"}
HISTORY = {"Version": "ref_doctype", "Comment": "reference_doctype", "File": "attached_to_doctype"}


def take() -> dict:
    doctypes = {name: doc for name, doc in get_doctypes().items() if not doc.get("issingle")}
    return {
        "tables": {name: get_table(name, doc) for name, doc in doctypes.items()},
        "broken_links": get_broken_links(doctypes),
        "history": get_history(),
        "secrets": get_secrets(),
        "settings": get_settings(SETTINGS if frappe.db.exists("DocType", SETTINGS) else OLD_SETTINGS),
        "telemetry": get_telemetry(),
        "set_aside": get_set_aside(),
    }


def get_table(doctype: str, doc: dict) -> dict:
    """How many rows there are, and a digest of every value the move must keep."""

    columns = [*STANDARD_COLUMNS, *(CHILD_COLUMNS if doc.get("istable") else ())]
    columns += sorted(
        f["fieldname"] for f in get_fields(doc) if f["fieldname"] not in CHANGED.get(doctype, ())
    )
    selected = ", ".join(f"`{get_current_field(doctype, column)}`" for column in columns)
    return get_rows(
        f"select {selected} from `tab{get_current_name(doctype)}` "
        f"where {KEPT_ROWS.get(doctype, '1=1')} order by name"
    )


def get_set_aside() -> dict[str, dict]:
    """The Mail Tenant table that another app left behind, with every column, under any name."""

    name = get_other_tenant_table()
    return {TENANT: get_rows(f"select * from `tab{name}` order by name")} if name else {}


def get_rows(query: str) -> dict:
    digest, rows = hashlib.sha256(), 0
    with frappe.db.unbuffered_cursor():
        for row in frappe.db.sql(query, as_list=True, as_iterator=True):
            digest.update(repr(tuple(row)).encode())
            rows += 1
    return {"rows": rows, "digest": digest.hexdigest()}


def get_broken_links(doctypes: dict[str, dict]) -> dict[str, int]:
    """How many values of each link have no target."""

    broken = {}
    for doctype, doc in doctypes.items():
        for field in get_fields(doc):
            fieldname, target = field["fieldname"], field.get("options")
            if field["fieldtype"] != "Link" or fieldname in CHANGED.get(doctype, ()):
                continue
            if target not in doctypes and target != "User":
                continue
            count = frappe.db.sql(
                f"""select count(*) from `tab{get_current_name(doctype)}` source
                left join `tab{get_current_name(target)}` target on target.name = source.`{fieldname}`
                where ifnull(source.`{fieldname}`, '') != '' and target.name is null"""
            )[0][0]
            if count:
                broken[f"{doctype}.{fieldname}"] = count
    return broken


def get_history() -> dict[str, int]:
    """What points at the tenants by the name of their DocType."""

    current = get_current_name(TENANT)
    return {doctype: frappe.db.count(doctype, {field: current}) for doctype, field in HISTORY.items()}


def get_secrets() -> dict:
    """A digest of the encrypted values, which the move keeps as they are, and those that the
    site's key cannot decrypt."""

    new_fields = {old: new for old, new in TOKEN_FIELDS.items()}
    values, unreadable = {}, []
    for doctype, doc in get_doctypes().items():
        passwords = {f["fieldname"] for f in get_fields(doc) if f["fieldtype"] == "Password"}
        rows = frappe.db.sql(
            "select name, fieldname, password from `__Auth` where doctype = %s and encrypted = 1",
            get_current_name(doctype),
        )
        for name, fieldname, password in rows:
            fieldname = new_fields.get(fieldname, fieldname)
            if fieldname not in passwords:
                continue
            key = f"{doctype} {name} {fieldname}"
            values[key] = password
            if not is_readable(password):
                unreadable.append(key)
    digest = hashlib.sha256(repr(sorted(values.items())).encode()).hexdigest()
    return {"rows": len(values), "digest": digest, "unreadable": sorted(unreadable)}


def is_readable(password: str) -> bool:
    try:
        decrypt(password)
    except frappe.ValidationError:
        frappe.clear_last_message()
        return False
    return True


def get_settings(doctype: str) -> dict[str, str]:
    """The settings that are set and that Mailroom has. An install fills the others with their
    defaults."""

    fields = {f["fieldname"] for f in get_fields(get_doctypes()[SETTINGS])} - CHANGED_SETTINGS
    rows = frappe.db.sql("select field, value from tabSingles where doctype = %s", doctype)
    return {field: cstr(value) for field, value in rows if field in fields and cstr(value)}


def get_telemetry_path() -> Path:
    current = DATA_SOURCE if frappe.db.exists("Insights Data Source v3", DATA_SOURCE) else OLD_DATA_SOURCE
    return Path(get_files_path(f"{current}.duckdb", is_private=1))


def get_telemetry() -> dict[str, int]:
    """The rows of each telemetry table, and the batches that wait to be loaded. The copies of other
    records beside them are left out, because each load makes them again."""

    from insights.insights.doctype.insights_data_source_v3.connectors.duckdb import open_local_duckdb

    staged = Path(get_files_path("telemetry", is_private=1)).rglob("*.parquet")
    state = {"staged": sum(1 for _ in staged)}
    path = get_telemetry_path()
    if not path.exists():
        return state
    db = open_local_duckdb(str(path))
    try:
        existing = set(db.list_tables())
        for table in TABLES:
            if table.name in existing:
                state[table.name] = db.con.execute(f'select count(*) from "{table.name}"').fetchone()[0]
    finally:
        db.disconnect()
    return state


def compare(before: dict, after: dict) -> list[str]:
    """What differs, a line for each. Settings may only be added."""

    problems = []
    for section in ("tables", "broken_links", "history", "telemetry", "settings", "set_aside"):
        old, new = before[section], after[section]
        names = old if section == "settings" else {**old, **new}
        problems += [
            f"- {section}: {name} was {old.get(name)} and is {new.get(name)}"
            for name in sorted(names)
            if old.get(name) != new.get(name)
        ]
    if before["secrets"] != after["secrets"]:
        problems.append(f"- secrets: were {before['secrets']} and are {after['secrets']}")
    return problems


def summarize(state: dict) -> str:
    rows = sum(table["rows"] for table in state["tables"].values())
    summary = (
        f"{rows} rows in {len(state['tables'])} tables, {state['secrets']['rows']} secrets, "
        f"{len(state['settings'])} settings, telemetry {state['telemetry']}."
    )
    for name, table in state["set_aside"].items():
        summary += (
            f" The {name} table of another app is kept as {SET_ASIDE_TENANT}, with {table['rows']} rows."
        )
    return summary
