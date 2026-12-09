"""Egress IP warm-up: a new pool address sends only the mail of chosen sender domains, up to a daily
limit that the Egress IP Warmup Steps raise with each healthy day.

Stalwart cannot cap one source IP: its outbound throttles run before the address is picked, and hold
what is over the limit until the window ends rather than send it from another address. So a warming
address leaves its pool's rotation and the gateway sends from it only the mail of the domains Mailroom
picks for the day (``egress.warmup_connection_plan``).
"""

from collections import defaultdict
from datetime import date, timedelta
from itertools import pairwise

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt

from mailroom.mail_service.doctype.mail_usage.mail_usage import utc_today

STEP = "Egress IP Warmup Step"
WARMUP = "Egress IP Warmup"
# Kept out of the pool's rotation: a paused address sends nothing.
OUT_OF_ROTATION = ("Warming", "Paused")
# A domain's volume is its busiest day of this many before today.
VOLUME_DAYS = 7
# ``(warm-up day, daily limit)``: about six weeks from 50 recipients a day to 1,00,000.
DEFAULT_STEPS = (
    (0, 50),
    (1, 100),
    (2, 200),
    (3, 400),
    (5, 750),
    (7, 1500),
    (10, 3000),
    (14, 6000),
    (18, 10000),
    (22, 20000),
    (26, 35000),
    (30, 50000),
    (35, 75000),
    (42, 100000),
)


# --- steps --------------------------------------------------------------------------------------


def get_steps() -> list[tuple[int, int]]:
    """``(warm-up day, daily limit)`` of each step, first day first."""

    rows = frappe.get_all(STEP, fields=["warmup_day", "daily_limit"], order_by="warmup_day asc")
    return [(row.warmup_day, row.daily_limit) for row in rows]


def get_daily_limit(warmup_day: int, steps: list[tuple[int, int]]) -> int:
    return max((limit for day, limit in steps if day <= warmup_day), default=0)


def get_back_off_day(warmup_day: int, steps: list[tuple[int, int]]) -> int:
    """The first day of the step before the one reached."""

    reached = [day for day, _limit in steps if day <= warmup_day]
    return reached[-2] if len(reached) > 1 else 0


def validate_step(step: Document) -> None:
    """With this step saved, the steps start on day 0 and each allows more than the one before."""

    saved = (cint(step.warmup_day), cint(step.daily_limit))
    steps = sorted([*(s for s in get_steps() if s[0] != saved[0]), saved])
    if steps[0][0] != 0:
        frappe.throw(_("The first Egress IP Warmup Step must be for day 0."))
    for (_day, limit), (next_day, next_limit) in pairwise(steps):
        if next_limit <= limit:
            frappe.throw(
                _("The Daily Limit of the step for day {0} must be above that of the step before it.").format(
                    next_day
                )
            )


def add_default_steps() -> None:
    """Adds the default steps where there are none."""

    if frappe.db.count(STEP):
        return
    for day, limit in DEFAULT_STEPS:
        frappe.get_doc({"doctype": STEP, "warmup_day": day, "daily_limit": limit}).insert(
            ignore_permissions=True
        )


# --- usage --------------------------------------------------------------------------------------


def get_usage(domains: list[str], start: date, end: date) -> dict[str, dict[date, frappe._dict]]:
    """``{domain: {day: {sent, failed}}}``: the recipients that the domains' accounts and groups
    sent, and those that failed, on each UTC day from ``start`` to ``end``, from Mail Usage."""

    if not domains:
        return {}
    domain_of = {}
    for doctype in ("Mail Account", "Mail Group"):
        rows = frappe.get_all(doctype, {"domain": ["in", domains]}, ["name", "domain"])
        domain_of.update({(doctype, row.name): row.domain for row in rows})
    if not domain_of:
        return {}
    usage = frappe.get_all(
        "Mail Usage",
        {"account": ["in", [name for _doctype, name in domain_of]], "date": ["between", [start, end]]},
        ["account_type", "account", "date", "sent", "failed"],
    )
    totals = defaultdict(lambda: defaultdict(lambda: frappe._dict(sent=0, failed=0)))
    for row in usage:
        if domain := domain_of.get((row.account_type, row.account)):
            day = totals[domain][row.date]
            day.sent += cint(row.sent)
            day.failed += cint(row.failed)
    return totals


def get_sent_and_failed(domains: list[str], day: date) -> tuple[int, int]:
    days = [usage[day] for usage in get_usage(domains, day, day).values() if day in usage]
    return sum(d.sent for d in days), sum(d.failed for d in days)


def is_over_rate(count: int, sent: int, max_rate_percent: float) -> bool:
    return bool(sent) and count * 100 > flt(max_rate_percent) * sent


def pick_domains(candidates: list[str], daily_limit: int, max_bounce_rate: float) -> dict[str, int]:
    """``{domain: busiest day}``: the busiest domains whose busiest recent days fit the limit together.

    A domain that sent nothing lately adds nothing; one that bounced more than the warm-up allows
    stays on warmed addresses."""

    end = utc_today() - timedelta(days=1)
    usage = get_usage(candidates, end - timedelta(days=VOLUME_DAYS - 1), end)
    volumes = []
    for domain, days in usage.items():
        sent, failed = sum(d.sent for d in days.values()), sum(d.failed for d in days.values())
        if not is_over_rate(failed, sent, max_bounce_rate):
            volumes.append((max(d.sent for d in days.values()), domain))
    picked, total = {}, 0
    for busiest, domain in sorted(volumes, key=lambda volume: (-volume[0], volume[1])):
        if busiest and total + busiest <= daily_limit:
            picked[domain] = busiest
            total += busiest
    return picked


# --- what the gateways send -----------------------------------------------------------------


def get_warming_addresses(pool: str) -> dict[str, list[str]]:
    """``{address: sender domains}`` of the pool's addresses that are out of its rotation; a paused
    one has no domains."""

    warmups = frappe.get_all(
        WARMUP, {"egress_pool": pool, "status": ["in", OUT_OF_ROTATION]}, ["name", "status"]
    )
    addresses = {warmup.name: [] for warmup in warmups}
    warming = [warmup.name for warmup in warmups if warmup.status == "Warming"]
    if warming:
        rows = frappe.get_all(
            "Egress IP Warmup Domain",
            {"parenttype": WARMUP, "parent": ["in", warming]},
            ["parent", "mail_domain"],
            order_by="parent, idx",
        )
        for row in rows:
            addresses[row.parent].append(row.mail_domain)
    return addresses
