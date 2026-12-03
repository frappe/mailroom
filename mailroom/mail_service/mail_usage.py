"""Mail usage, for billing and for a tenant's activity: Stalwart enforces each account's Mail Send
Limit (``mailroom.mail_service.cluster.quota``), and Mailroom counts what the nodes sent and
received, from the events a node's usage WebHook pushes, into Mail Usage."""

from collections import Counter, defaultdict
from datetime import date, datetime
from functools import cache
from typing import NamedTuple

import frappe
import redis
from frappe.utils import cint

from mailroom.mail_service.doctype.mail_usage.mail_usage import (
    MAILBOX_FIELDS,
    Mailbox,
    add_usage,
    utc_date,
)
from mailroom.mail_service.stalwart.service import id_text

QUEUED_EVENT = "queue.authenticated-message-queued"
# Stalwart reports each recipient it gave up on once, whether a server refused it or it expired.
FAILED_EVENT = "delivery.dsn-perm-fail"
RECEIVED_COUNTS = {
    "message-ingest.ham": {"received": 1},
    "message-ingest.spam": {"received": 1, "spam": 1},
}
EVENTS = (QUEUED_EVENT, FAILED_EVENT, *RECEIVED_COUNTS)
# A gateway makes the deliveries of the mail a node relays to it, so only it sees a remote server
# refuse a recipient. It queues that mail for a signed-in sender too, the node, which counted it.
SERVER_EVENTS = {"Stalwart Node": EVENTS, "Egress Gateway": (FAILED_EVENT,)}
SEEN_TTL = 3 * 86400  # longer than a WebHook keeps a batch it could not send


class Counted(NamedTuple):
    """What one event adds to a UTC day. A sent or failed message names the address it was sent
    from, a received one the Stalwart id of the mailbox that took it."""

    key: str  # the same when a later batch brings the event again
    day: date
    counts: dict[str, int]
    sender: str = ""
    mailbox_id: str = ""


def record_events(server: frappe._dict, events: list[dict]) -> int:
    """Adds what each event of the node or gateway counts to the Mail Usage of its account or group,
    and returns how many events it counted. An event is counted once, even when a later batch
    brings it again."""

    cluster, kinds = server.cluster, SERVER_EVENTS[server.doctype]
    counted = [item for event in events if event.get("type") in kinds and (item := parse_event(event))]
    senders = get_senders_by_address(cluster, {item.sender for item in counted if item.sender})
    takers = get_mailboxes_by_id(cluster, {item.mailbox_id for item in counted if item.mailbox_id})
    owned = [
        (mailbox, item)
        for item in counted
        if (mailbox := senders.get(item.sender) or takers.get(item.mailbox_id))
    ]
    is_new = mark_seen(server.name, [item.key for _mailbox, item in owned])
    fresh = [pair for pair, new in zip(owned, is_new, strict=True) if new]
    totals = defaultdict(Counter)
    for mailbox, item in fresh:
        totals[(mailbox, item.day)].update(item.counts)
    try:
        add_usage(totals)
    except Exception:
        forget_seen(server.name, [item.key for _mailbox, item in fresh])  # the retried batch counts them
        raise
    return len(fresh)


def parse_event(event: dict) -> Counted | None:
    """``{type, createdAt, data}``, where ``data`` has the event's own keys and those of the delivery
    it belongs to: ``queueId``, ``from`` and ``to``. An event of another type, or one that does not
    name its message, is None.

    The WebHook gives an event a new id each time it sends it, so the key is built from the data.
    """

    kind = event.get("type")
    data = event.get("data") or {}
    if kind not in EVENTS or not data.get("queueId"):
        return None
    day = utc_date(datetime.fromisoformat(event["createdAt"]))
    sender = str(data.get("from") or "").strip().lower()
    if kind == QUEUED_EVENT:
        to = data.get("to") or []
        recipients = len(to) if isinstance(to, list) else 1
        return Counted(f"queued:{data['queueId']}", day, {"sent": recipients}, sender=sender)
    if kind == FAILED_EVENT:
        return Counted(f"failed:{data['queueId']}:{data.get('to')}", day, {"failed": 1}, sender=sender)
    if data.get("accountId") is None:
        return None
    return Counted(
        f"received:{data['queueId']}:{data['accountId']}",
        day,
        RECEIVED_COUNTS[kind],
        mailbox_id=id_text(cint(data["accountId"])),
    )


def get_senders_by_address(cluster: str, addresses: set[str]) -> dict[str, Mailbox]:
    """``{address: account or group}`` for the addresses that are an account or a group of the
    cluster, or an alias of one. An outside sender and a bounce, which has none, match nothing.

    Stalwart names only the address a message was sent from, so what a member sends from a group's
    address counts for the group.
    """

    if not addresses:
        return {}
    aliases = frappe.get_all(
        "Mail Address Alias",
        filters={"parenttype": ("in", list(MAILBOX_FIELDS)), "alias_email": ("in", list(addresses))},
        fields=["alias_email", "parenttype", "parent"],
    )
    senders = {}
    for doctype in MAILBOX_FIELDS:
        owners = {address: address for address in addresses}
        owners.update({row.alias_email: row.parent for row in aliases if row.parenttype == doctype})
        filters = {"cluster": cluster, "name": ("in", list(set(owners.values())))}
        names = set(frappe.get_all(doctype, filters, pluck="name"))
        senders.update({address: Mailbox(doctype, name) for address, name in owners.items() if name in names})
    return senders


def get_mailboxes_by_id(cluster: str, ids: set[str]) -> dict[str, Mailbox]:
    """``{Stalwart id: account or group}`` of the cluster. Stalwart numbers the two together."""

    if not ids:
        return {}
    mailboxes = {}
    for doctype in ("Mail Account", "Mail Group"):
        rows = frappe.get_all(
            doctype, {"cluster": cluster, "stalwart_id": ("in", list(ids))}, ["name", "stalwart_id"]
        )
        mailboxes.update({row.stalwart_id: Mailbox(doctype, row.name) for row in rows})
    return mailboxes


def mark_seen(server: str, keys: list[str]) -> list[bool]:
    """Marks each key as counted, and says for each whether nothing had marked it before."""

    client = get_client()
    with client.pipeline(transaction=False) as pipe:
        for key in keys:
            pipe.set(seen_key(server, key), 1, nx=True, ex=SEEN_TTL)
        return [bool(new) for new in pipe.execute()]


def forget_seen(server: str, keys: list[str]) -> None:
    if keys:
        get_client().delete(*(seen_key(server, key) for key in keys))


def seen_key(server: str, key: str) -> bytes:
    return frappe.cache.make_key(f"mail_usage:{server}:{key}")


def get_client() -> redis.Redis:
    """The cache's connections, without Frappe's pickling wrapper."""

    return get_pool_client(frappe.cache.connection_pool)


@cache
def get_pool_client(pool: redis.ConnectionPool) -> redis.Redis:
    return redis.Redis(connection_pool=pool)
