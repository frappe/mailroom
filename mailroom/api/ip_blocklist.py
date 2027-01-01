"""The IP blocklist's report: each Stalwart Node's update script says how its run went, every five
minutes, and Mailroom keeps it on the node for its form and the alerts.

The bearer is the node's Mailroom token, which the ``authenticate`` auth hook checks. It is accepted
whether telemetry is on or not: the report says whether the node blocks, not what it measured.
"""

import frappe
from frappe import _
from frappe.utils import cint

from mailroom.api.telemetry import push_api
from mailroom.api.tenant import InvalidInputError
from mailroom.mail_service.cluster import ip_blocklist


@frappe.whitelist(methods=["POST"])
@push_api
def report(networks: int = 0, error: str | None = None, has_table: bool = False) -> dict:
    """``{"networks": 6912}`` after a run that loaded the list. ``{"error": "...", "has_table":
    true}`` after one that failed, ``has_table`` saying whether the last good run's table is still
    on the node."""

    server = frappe.local.stalwart_server
    if server.doctype != "Stalwart Node":
        frappe.throw(_("Only a Stalwart Node has an IP blocklist."), frappe.PermissionError)
    if not error and cint(networks) < 1:
        frappe.throw(_("A run without an error blocks at least one network."), InvalidInputError)
    ip_blocklist.record_report(server.name, cint(networks), error, bool(has_table))
    return {"recorded": True}
