import frappe
import pyarrow
from frappe import _

from mailroom.mail_telemetry import TABLES
from mailroom.mail_telemetry.warehouse import Warehouse, is_insights_installed

UTC_ZONES = ("UTC", "Etc/UTC")


def execute() -> None:
    """The telemetry tables held naive times of the system timezone, and now hold naive UTC, so
    the rows they already have are moved to UTC.

    A staged file was written before this change, so every one is loaded first. A file that stays
    behind would be loaded later as UTC, so the patch fails and the next migrate tries again. An
    hour that a clock change repeated reads as one of its two UTC hours.
    """

    zone = frappe.utils.get_system_timezone()
    if zone in UTC_ZONES or not is_insights_installed():
        return
    warehouse = Warehouse()
    if not frappe.db.exists("Insights Data Source v3", warehouse.data_source):
        return

    warehouse.load_pending()
    if any(warehouse.spool.get_pending(table, 1) for table in TABLES):
        frappe.throw(_("Staged telemetry could not be loaded. Run the migrate again."))

    with warehouse.write_connection() as db:
        db.con.begin()
        for table in TABLES:
            times = [field.name for field in table.schema if pyarrow.types.is_timestamp(field.type)]
            assignments = ", ".join(
                f'"{name}" = timezone(\'UTC\', timezone($zone, "{name}"))' for name in times
            )
            db.con.execute(f'UPDATE "{table.name}" SET {assignments}', {"zone": zone})
        db.con.commit()
