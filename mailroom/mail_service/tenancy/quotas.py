"""What an account or group may hold: Stalwart's storage quotas, kept as Mail Quota rows.

Disk space (``maxDiskQuota``, in bytes) is one of the rows; the other rows (messages, mailboxes,
Sieve scripts, calendars and so on) are counts. Every row is optional: an absent one means no
limit on the cluster, and every push sends the complete map, so removing a row lifts its limit.
"""

from typing import Any

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt

from mailroom.mail_service.stalwart.directory import DISK_QUOTA, GB, STORAGE_QUOTAS


class QuotaHolder:
    """Mixed into Mail Account and Mail Group: the disk quota, read and written in GB.

    Named so no column of an older schema (``disk_quota_gb``) can shadow a method on load."""

    def disk_row(self):
        return next((row for row in self.quotas if row.quota == DISK_QUOTA), None)

    def disk_quota_bytes(self) -> int:
        row = self.disk_row()
        return cint(row.value) if row else 0

    def set_disk_quota_gb(self, gb: float) -> None:
        """0 or less lifts the limit: the row goes, and with it the key on the cluster."""

        row = self.disk_row()
        if flt(gb) <= 0:
            if row is not None:
                self.remove(row)
            return
        if row is None:
            row = self.append("quotas", {"quota": DISK_QUOTA})
        row.value = int(flt(gb) * GB)

    def quota_map(self) -> dict[str, int]:
        return {row.quota: cint(row.value) for row in self.quotas}


def validate(doc: Document) -> None:
    """Known names, listed once, above 0."""

    seen = set()
    for row in doc.quotas:
        if row.quota not in STORAGE_QUOTAS:
            frappe.throw(_("{0} is not a known quota name.").format(row.quota))
        if row.quota in seen:
            frappe.throw(_("Quota {0} is listed twice.").format(row.quota))
        seen.add(row.quota)
        if cint(row.value) <= 0:
            frappe.throw(_("Quota {0} must be above 0. Leave it out for no limit.").format(row.quota))


def changed(before: Document, after: Document) -> bool:
    return before.quota_map() != after.quota_map()


def apply(doc: Document, disk_quota_gb: float | None, quotas: Any) -> None:
    """API input: ``quotas`` replaces the other rows (the disk row stays unless it names one),
    ``disk_quota_gb`` sets the disk row and wins over a ``maxDiskQuota`` inside ``quotas``.
    A limit of 0 in either lifts it; the names lifted are kept on ``doc.flags.lifted_quotas`` so
    a default is not put back in their place."""

    if isinstance(quotas, str) and not quotas.strip():
        quotas = None  # a form field left empty is not a request to lift every limit
    if quotas is not None:
        wanted = as_map(quotas)
        disk = doc.disk_row()
        doc.flags.lifted_quotas = {name for name, limit in wanted.items() if limit <= 0}
        rows = [{"quota": name, "value": limit} for name, limit in wanted.items() if limit > 0]
        if DISK_QUOTA not in wanted and disk is not None:
            rows.append({"quota": DISK_QUOTA, "value": disk.value})
        doc.set("quotas", rows)
    if disk_quota_gb is not None:
        doc.set_disk_quota_gb(disk_quota_gb)


def as_map(value: Any) -> dict[str, int]:
    """``{"maxEmails": 1000, ...}`` or its JSON text; names are checked on save."""

    if isinstance(value, str):
        value = frappe.parse_json(value) if value.strip() else {}
    if value is None:
        return {}
    if not isinstance(value, dict):
        frappe.throw(
            _('Send quotas as a JSON object of quota names to limits, for example {"maxEmails": 1000}.')
        )
    return {str(name): cint(limit) for name, limit in value.items()}


def disk_quota_gb_by_name(doctype: str, names: list[str]) -> dict[str, float]:
    """The disk quota of many accounts or groups in one query; 0 for one without a limit."""

    if not names:
        return {}
    rows = frappe.get_all(
        "Mail Quota",
        filters={"parenttype": doctype, "parent": ["in", names], "quota": DISK_QUOTA},
        fields=["parent", "value"],
    )
    return {name: 0.0 for name in names} | {row.parent: round(cint(row.value) / GB, 6) for row in rows}
