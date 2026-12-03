"""Stalwart's usage WebHook: each node sends the messages it queued for signed-in senders, the
recipients it gave up on and the messages it stored in a mailbox, and Mailroom adds them to Mail
Usage. A gateway sends only the recipients it gave up on. Stalwart enforces the limits itself.

The bearer is the calling server's Mailroom token, which the ``authenticate`` auth hook checks; the
server's cluster is the caller's. It is accepted whether telemetry is on or not.
"""

import frappe

from mailroom.api.telemetry import hook_api
from mailroom.mail_service import mail_usage


@frappe.whitelist(methods=["POST"])
@hook_api
def record(events: list) -> dict:
    """``{"events": [{id, createdAt, type, data}]}``. A failure answers 500, and Stalwart sends the
    batch again with the events that came after it."""

    return {"counted": mail_usage.record_events(frappe.local.stalwart_server, events)}
