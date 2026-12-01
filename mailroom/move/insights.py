"""Renames what Insights knows by Suite Cloud's names: the telemetry data source with its file, and
the tenants' table. Insights names a table record after its data source and its table."""

from pathlib import Path

import frappe
from frappe.utils import get_files_path

from mailroom.mail_telemetry.warehouse import DATA_SOURCE
from mailroom.move.names import OLD_DATA_SOURCE, OLD_TENANT, TENANT

SOURCE, TABLE = "Insights Data Source v3", "Insights Table v3"
# The fields that hold a data source by its name, and are not links to it.
SOURCE_FIELDS = ("Insights Query Reference", "Insights Query Execution Log", "Insights Table Import Log")
# The fields that hold queries, with the names of data sources and tables inside.
QUERY_FIELDS = {
    "Insights Query v3": "operations",
    "Insights Chart v3": "config",
    "Insights Dashboard v3": "items",
    "Insights Workbook": "data_backup",
}
OLD_TENANT_TABLE, TENANT_TABLE = f"tab{OLD_TENANT}", f"tab{TENANT}"


def rename() -> None:
    rename_file()
    rename_data_source()
    rename_tables()
    rename_in_queries()


def rename_file() -> None:
    """DuckDB's write-ahead log, if there is one, goes with its file."""

    for suffix in (".duckdb", ".duckdb.wal"):
        path = Path(get_files_path(f"{OLD_DATA_SOURCE}{suffix}", is_private=1))
        if path.exists():
            path.rename(path.with_name(f"{DATA_SOURCE}{suffix}"))


def rename_data_source() -> None:
    frappe.rename_doc(
        SOURCE, OLD_DATA_SOURCE, DATA_SOURCE, force=True, show_alert=False, rebuild_search=False
    )
    frappe.db.set_value(
        SOURCE,
        DATA_SOURCE,
        {"title": frappe.unscrub(DATA_SOURCE), "database_name": DATA_SOURCE},
        update_modified=False,
    )
    for doctype in SOURCE_FIELDS:
        frappe.db.set_value(
            doctype, {"data_source": OLD_DATA_SOURCE}, "data_source", DATA_SOURCE, update_modified=False
        )


def rename_tables() -> None:
    from insights.insights.doctype.insights_table_v3.insights_table_v3 import get_table_name

    frappe.db.set_value(TABLE, {"table": OLD_TENANT_TABLE}, "table", TENANT_TABLE, update_modified=False)
    frappe.db.set_value(
        "Insights Query Reference",
        {"table_name": OLD_TENANT_TABLE},
        "table_name",
        TENANT_TABLE,
        update_modified=False,
    )
    rows = frappe.get_all(TABLE, or_filters={"data_source": DATA_SOURCE, "table": TENANT_TABLE}, fields=["*"])
    for row in rows:
        name = get_table_name(row.data_source, row.table)
        if name != row.name:
            frappe.rename_doc(TABLE, row.name, name, force=True, show_alert=False, rebuild_search=False)


def rename_in_queries() -> None:
    """Queries that people made too. Mailroom's own come with its workbook."""

    for doctype, field in QUERY_FIELDS.items():
        for old, new in (
            (f'"{OLD_DATA_SOURCE}"', f'"{DATA_SOURCE}"'),
            (OLD_TENANT_TABLE, TENANT_TABLE),
        ):
            frappe.db.sql(
                f"update `tab{doctype}` set `{field}` = replace(`{field}`, %s, %s) where `{field}` like %s",
                (old, new, f"%{old}%"),
            )
