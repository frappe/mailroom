from collections import Counter, defaultdict
from datetime import date, timedelta

import frappe
from frappe.utils import cint, create_batch

from mailroom.mail_service.doctype.mail_usage.mail_usage import Mailbox, add_usage, retention_days, utc_today
from mailroom.mail_service.mail_usage import (
    FAILED_EVENT,
    RECEIVED_COUNTS,
    get_mailboxes_by_id,
    get_senders_by_address,
)
from mailroom.mail_service.stalwart.service import id_text
from mailroom.mail_telemetry import EVENTS, data_text
from mailroom.mail_telemetry.warehouse import Warehouse, get_node_rows, is_insights_installed

ROWS_PER_STATEMENT = 1000

# What each server counted per UTC day: failed recipients by their sender, stored messages by the
# number of their mailbox. A WebHook can send an event again, so what it names is counted once.
COUNTS = f"""
    SELECT host_ip, CAST("timestamp" AS DATE) AS day, event,
        CASE WHEN event = $failed THEN lower(trim({data_text("from")})) ELSE {data_text("accountId")} END AS owner,
        count(DISTINCT concat_ws(
            ':', {data_text("queueId")}, CASE WHEN event = $failed THEN {data_text("to")} END
        )) AS counted
    FROM "{EVENTS.name}"
    WHERE source = 'stalwart' AND list_contains($events, event) AND "timestamp" >= $since
        AND {data_text("queueId")} IS NOT NULL
    GROUP BY host_ip, day, event, owner
    HAVING owner IS NOT NULL
"""


def execute() -> None:
    """Mail Usage counted only sent mail until now. The telemetry events Mailroom still has name
    the rest, so the failed and the received mail of the days in the Mail Usage Retention is added
    from them, for the accounts and groups that exist. ``sent`` stays: it never came from telemetry.

    The usage WebHook starts to send these events with the next Sync Config of a cluster or a
    gateway, which is after this patch, so nothing is counted twice. A day that gets its first row here takes the account's
    daily limit of today.
    """

    if not is_insights_installed():
        return
    warehouse = Warehouse()
    if not frappe.db.exists("Insights Data Source v3", warehouse.data_source):
        return

    warehouse.load_pending()
    since = utc_today() - timedelta(days=retention_days() - 1)
    parameters = {"failed": FAILED_EVENT, "events": [FAILED_EVENT, *RECEIVED_COUNTS], "since": since}
    clusters = {row["host_ip"]: row["cluster"] for row in get_node_rows()}
    counts = defaultdict(Counter)
    for host_ip, day, event, owner, counted in warehouse.query(COUNTS, parameters):
        if host_ip in clusters:
            counts[clusters[host_ip]][(event, owner, day)] += counted

    for cluster, of_cluster in counts.items():
        for rows in create_batch(list(get_totals(cluster, of_cluster).items()), ROWS_PER_STATEMENT):
            add_usage(dict(rows))


def get_totals(cluster: str, counts: Counter) -> dict[tuple[Mailbox, date], Counter]:
    """``{(mailbox, day): {counter: count}}`` from the cluster's ``{(event, owner, day): count}``;
    an owner that is no account or group of the cluster, such as a deleted one, is left out."""

    senders = get_senders_by_address(cluster, {owner for event, owner, _ in counts if event == FAILED_EVENT})
    takers = get_mailboxes_by_id(
        cluster, {id_text(cint(owner)) for event, owner, _ in counts if event != FAILED_EVENT}
    )
    totals = defaultdict(Counter)
    for (event, owner, day), counted in counts.items():
        if event == FAILED_EVENT:
            mailbox, counters = senders.get(owner), ("failed",)
        else:
            mailbox, counters = takers.get(id_text(cint(owner))), RECEIVED_COUNTS[event]
        if mailbox:
            totals[(mailbox, day)].update(dict.fromkeys(counters, counted))
    return totals
