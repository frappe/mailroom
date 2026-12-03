"""A tenant's mail per day, counted from the events in the telemetry warehouse.

The counts are the ones the Tenants dashboard shows. An event names its tenant by a domain: the
sender's for a delivery, the recipient's for a message that came in.
"""

from datetime import timedelta

import frappe
from frappe.utils import now_datetime

from mailroom.mail_telemetry import EVENTS
from mailroom.mail_telemetry.install import is_telemetry_enabled
from mailroom.mail_telemetry.warehouse import Warehouse

CACHE_SECONDS = 300  # the warehouse loads every five minutes, so nothing newer is there to read
SENT = ("delivery.delivered",)
FAILED = ("delivery.failed", "delivery.dsn-perm-fail")
RECEIVED = ("message-ingest.ham", "message-ingest.spam")
SPAM = ("message-ingest.spam",)
COUNTS = {"sent": SENT, "failed": FAILED, "received": RECEIVED, "spam": SPAM}


def quoted(events: tuple[str, ...]) -> str:
    return ", ".join(f"'{event}'" for event in events)


ACTIVITY = f"""
    SELECT strftime("timestamp", '%Y-%m-%d') AS day,
        {", ".join(f"count(*) FILTER (WHERE event IN ({quoted(events)})) AS {name}" for name, events in COUNTS.items())}
    FROM "{EVENTS.name}"
    WHERE source = 'stalwart' AND "timestamp" >= $since
        AND event IN ({quoted(tuple(dict.fromkeys(SENT + FAILED + RECEIVED)))})
        AND list_contains(
            $domains, lower(CASE WHEN event LIKE 'delivery.%' THEN sender_domain ELSE recipient_domain END)
        )
    GROUP BY day
    ORDER BY day DESC
"""


def get_tenant_activity(tenant: str, days: int, warehouse: Warehouse | None = None) -> dict:
    """The tenant's mail per day of the system timezone for the last ``days``, today included,
    newest first; a day with no mail is left out. ``tracked`` is false, with no days, while
    telemetry is off, since then nothing counts the mail. The answer is kept for five minutes."""

    if not is_telemetry_enabled() or "insights" not in frappe.get_installed_apps():
        return {"tracked": False, "days": []}
    key = f"mailroom:mail_activity:{tenant}:{days}"
    activity = frappe.cache.get_value(key)
    if activity is None:
        activity = {"tracked": True, "days": read_days(tenant, days, warehouse or Warehouse())}
        frappe.cache.set_value(key, activity, expires_in_sec=CACHE_SECONDS)
    return activity


def read_days(tenant: str, days: int, warehouse: Warehouse) -> list[dict]:
    domains = frappe.get_all("Mail Domain", {"tenant": tenant}, pluck="name")
    if not domains:
        return []
    since = now_datetime().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
    rows = warehouse.query(ACTIVITY, {"since": since, "domains": domains})
    return [dict(zip(("date", *COUNTS), row, strict=True)) for row in rows]
