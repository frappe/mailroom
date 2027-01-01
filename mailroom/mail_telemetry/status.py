"""Whether servers report: the telemetry API notes when each host last sent each kind of telemetry,
and the node, gateway and cluster forms show one indicator per kind.

Metrics and the scan shipper send on a schedule, so a gap past the silence window is a fault.
Events come only when something happens, so a quiet server is normal.

A node's IP blocklist is not telemetry: its script reports each run to ``mailroom.api.ip_blocklist``
whether telemetry is on or not, and the node record keeps the last report.
"""

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import frappe
from frappe import _
from frappe.utils import cint, get_datetime, now_datetime, pretty_date

from mailroom.mail_service.cluster import rspamd, server_token
from mailroom.mail_service.cluster.telemetry import get_reporting_servers
from mailroom.utils import get_config

if TYPE_CHECKING:
    from frappe.model.document import Document

CACHE_KEY = "mailroom_telemetry_contact"  # one hash per stream, host IP to its last batch
METRICS = "metrics"
EVENTS = "events"
SCAN_CHECK_IN = "scan_check_in"  # each run of a node's scan shipper, records or not
SCAN_RECORDS = "scan_records"  # a shipper request that carried records
STREAMS = (METRICS, EVENTS, SCAN_CHECK_IN, SCAN_RECORDS)
SERVER_DOCTYPES = ("Stalwart Node", "Egress Gateway")
DEFAULT_SILENCE_MINUTES = 30  # the settings' default, used until the site has it
STATES = ("silent", "failed", "outdated", "unknown", "quiet", "off", "ok")  # worst first
TELEMETRY = "telemetry"  # the one indicator while telemetry is off
IP_BLOCKLIST = "ip_blocklist"
IP_BLOCKLIST_FIELDS = (
    "ip_blocklist_reported_at",
    "ip_blocklist_loaded_at",
    "ip_blocklist_networks",
    "ip_blocklist_has_table",
    "ip_blocklist_error",
)
BLOCKS_LAST = timedelta(days=1)  # the timeout of the sets on the node
COLORS = {
    "silent": "red",
    "failed": "red",
    "outdated": "orange",
    "unknown": "blue",
    "quiet": "gray",
    "off": "gray",
    "ok": "green",
}


def record_contact(host_ip: str, stream: str) -> None:
    """Called by the API for every accepted batch; the cache costs one write, the database would
    cost a row update per request."""

    frappe.cache.hset(f"{CACHE_KEY}:{stream}", host_ip, {"seen_at": now_datetime().isoformat()})


def forget_contacts() -> None:
    for stream in STREAMS:
        frappe.cache.delete_value(f"{CACHE_KEY}:{stream}")


def get_seen_at(host_ip: str, stream: str) -> datetime | None:
    contact = frappe.cache.hget(f"{CACHE_KEY}:{stream}", host_ip) or {}
    return get_datetime(contact["seen_at"]) if contact else None


def get_silence() -> timedelta:
    """How long a server that reports on a schedule may stay quiet; the forms and the alerts share it."""

    return timedelta(minutes=cint(get_config("telemetry_silence_minutes")) or DEFAULT_SILENCE_MINUTES)


def is_recent(seen: datetime) -> bool:
    return now_datetime() - seen <= get_silence()


def get_label(stream: str) -> str:
    labels = {
        TELEMETRY: _("Telemetry"),
        METRICS: _("Metrics"),
        EVENTS: _("Events"),
        SCAN_CHECK_IN: _("Outbound scan"),
        SCAN_RECORDS: _("Scan records"),
        IP_BLOCKLIST: _("IP blocklist"),
    }
    return labels[stream]


def indicator(stream: str, state: str, detail: str) -> dict:
    """Keep ``detail`` short: Frappe squeezes an indicator's dot when its text wraps."""

    text = f"{get_label(stream)}: {detail}"
    return {"stream": stream, "state": state, "text": text, "color": COLORS[state]}


def server_status(server: Document) -> dict:
    """``indicators`` holds one ``{stream, state, text, color}`` per kind of telemetry the server
    sends: metrics and events, and for a node the outbound scan and its records. A node has one
    more for its IP blocklist, whatever telemetry is set to."""

    if not cint(get_config("enable_telemetry")):
        indicators = [indicator(TELEMETRY, "off", _("off"))]
    else:
        indicators = [metrics_indicator(server), events_indicator(server)]
        if server.doctype == "Stalwart Node":
            indicators.extend(scan_indicators(server))
    if server.doctype == "Stalwart Node":
        indicators.append(indicator(IP_BLOCKLIST, *ip_blocklist_state(server)))
    return {"hostname": server.hostname, "indicators": indicators}


def metrics_indicator(server: Document) -> dict:
    seen = get_seen_at(server.ipv4_address, METRICS)
    if not seen:
        return indicator(METRICS, "unknown", _("none received yet"))
    if is_recent(seen):
        return indicator(METRICS, "ok", pretty_date(seen))
    return indicator(METRICS, "silent", _("none since {0}").format(pretty_date(seen)))


def events_indicator(server: Document) -> dict:
    seen = get_seen_at(server.ipv4_address, EVENTS)
    if not seen:
        return indicator(EVENTS, "unknown", _("none received yet"))
    if is_recent(seen):
        return indicator(EVENTS, "ok", pretty_date(seen))
    return indicator(EVENTS, "quiet", _("last {0}").format(pretty_date(seen)))


def scan_indicators(node: Document) -> list[dict]:
    """The scanner's install state first: a shipper that checks in from an outdated scanner still
    needs an install. The records show beside a working shipper once some have arrived."""

    if get_config("outbound_scan_mode") == "Off":
        return [indicator(SCAN_CHECK_IN, "off", _("off"))]
    if not node.outbound_scanner_installed:
        return [indicator(SCAN_CHECK_IN, "off", _("not installed"))]
    if node.outbound_scanner_digest != rspamd.get_config_digest(node.get_cluster()):
        return [indicator(SCAN_CHECK_IN, "outdated", _("scanner out of date"))]

    checked_in = get_seen_at(node.ipv4_address, SCAN_CHECK_IN)
    if not checked_in:
        return [indicator(SCAN_CHECK_IN, "unknown", _("not checked in yet"))]
    if not is_recent(checked_in):
        return [indicator(SCAN_CHECK_IN, "silent", _("silent since {0}").format(pretty_date(checked_in)))]
    indicators = [indicator(SCAN_CHECK_IN, "ok", pretty_date(checked_in))]
    if seen := get_seen_at(node.ipv4_address, SCAN_RECORDS):
        indicators.append(records_indicator(seen))
    return indicators


def records_indicator(seen: datetime) -> dict:
    if is_recent(seen):
        return indicator(SCAN_RECORDS, "ok", pretty_date(seen))
    return indicator(SCAN_RECORDS, "quiet", _("last {0}").format(pretty_date(seen)))


def ip_blocklist_state(node: Document) -> tuple[str, str]:
    """``(state, detail)`` from what the node's script last reported. Only a running node is
    expected to block, and only while the URL is set: a report without the URL comes from a
    blocklist that was left on the node. A node that never reported has until the silence after
    its last job, which may still be installing the script."""

    reported = node.ip_blocklist_reported_at and get_datetime(node.ip_blocklist_reported_at)
    if not get_config("ip_blocklist_url"):
        is_left = reported and is_recent(reported)
        return ("outdated", _("still on the node")) if is_left else ("off", _("off"))
    if node.status not in server_token.RUNNING_STATUSES:
        return "off", _("node not running")
    if not reported:
        return ("unknown", _("not reported yet")) if has_recent_job(node) else ("failed", _("never reported"))
    return blocking_state(node)


def blocking_state(node: Document) -> tuple[str, str]:
    """ok while the list loads, outdated while the node still blocks the list of an older run,
    failed once it blocks nothing: the table is gone, or the blocks ended a day after the run."""

    loaded = node.ip_blocklist_loaded_at and get_datetime(node.ip_blocklist_loaded_at)
    if not (loaded and node.ip_blocklist_has_table) or now_datetime() - loaded >= BLOCKS_LAST:
        return "failed", _("not blocking")
    if is_recent(loaded):
        return "ok", _("{0} networks, {1}").format(node.ip_blocklist_networks, pretty_date(loaded))
    return "outdated", _("old list, loaded {0}").format(pretty_date(loaded))


def has_recent_job(node: Document) -> bool:
    """A Server Job of the node waits, runs or ended within the silence."""

    jobs = frappe.get_all(
        "Server Job",
        filters={"server_doctype": "Stalwart Node", "server": node.name},
        or_filters={
            "status": ("in", ("Pending", "Running")),
            "ended_at": (">", now_datetime() - get_silence()),
        },
        limit=1,
    )
    return bool(jobs)


def cluster_summary(cluster: Document) -> dict:
    """One indicator per kind of telemetry over the servers that report; each takes the worst state
    of its servers and names the servers in a state that needs a look. None for an external
    cluster: its servers are not Mailroom's and report nothing here."""

    if cluster.is_external:
        return {"indicators": [], "statuses": []}
    statuses = [server_status(server) for server in get_reporting_servers(cluster)]
    by_stream = {}
    for status in statuses:
        name = status["hostname"].removesuffix(f".{cluster.hostname}")  # n1, not n1.mail.example.com
        for item in status["indicators"]:
            by_stream.setdefault(item["stream"], []).append((name, item))
    indicators = [summarize(entries) for entries in by_stream.values()]
    return {"indicators": indicators, "statuses": statuses}


def summarize(entries: list[tuple[str, dict]]) -> dict:
    words = {
        "ok": _("{0} reporting"),
        "silent": _("{0} silent ({1})"),
        "failed": _("{0} failing ({1})"),
        "outdated": _("{0} out of date ({1})"),
        "unknown": _("{0} not reported yet ({1})"),
        "quiet": _("{0} quiet"),
        "off": _("{0} off"),
    }
    parts = []
    for state in reversed(STATES):  # the healthy ones first, as a reader counts them
        hosts = [hostname for hostname, item in entries if item["state"] == state]
        if hosts:
            parts.append(words[state].format(len(hosts), ", ".join(hosts)))
    worst = next(state for state in STATES if any(item["state"] == state for _host, item in entries))
    return indicator(entries[0][1]["stream"], worst, ", ".join(parts))


@frappe.whitelist()
def get_server_status(doctype: str, name: str) -> dict:
    if doctype not in SERVER_DOCTYPES:
        frappe.throw(_("Not a server doctype: {0}").format(doctype), frappe.ValidationError)
    server = frappe.get_doc(doctype, name)
    server.check_permission("read")
    return server_status(server)


@frappe.whitelist()
def get_cluster_summary(cluster: str) -> dict:
    doc = frappe.get_doc("Stalwart Cluster", cluster)
    doc.check_permission("read")
    return cluster_summary(doc)
