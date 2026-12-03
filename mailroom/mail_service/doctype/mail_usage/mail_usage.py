# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

"""What an account or group sent and received: one row per mailbox and UTC day, unique on the two
with the type, for billing and for a tenant's activity; a month is the sum of its days. Mail sent
from a group's address counts for the group, since Stalwart names the address and not the member
who signed in. A row keeps the mailbox's tenant and cluster, and outlives the mailbox.
``mailroom.mail_service.mail_usage`` adds what each event of the usage WebHook counts; rows are kept
for the retention in Mailroom Settings."""

import hashlib
from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import NamedTuple

import frappe
from frappe.model.document import Document
from frappe.query_builder import Case, Order
from frappe.query_builder.functions import Sum
from frappe.utils import add_months, cint
from pypika.terms import Values

from mailroom.utils import get_config

DEFAULT_RETENTION_DAYS = 90
COUNTERS = ("sent", "failed", "received", "spam")
# An account has a daily limit to store with its day; a group has none.
MAILBOX_FIELDS = {"Mail Account": ["daily_send_limit"], "Mail Group": []}


class Mailbox(NamedTuple):
    """The account or group a row counts for."""

    doctype: str
    name: str


class MailUsage(Document):
    # begin: auto-generated types
    # This code is auto-generated. Do not modify anything in this block.

    from typing import TYPE_CHECKING

    if TYPE_CHECKING:
        from frappe.types import DF

        account: DF.DynamicLink
        account_type: DF.Literal["Mail Account", "Mail Group"]
        cluster: DF.Link | None
        date: DF.Date
        failed: DF.Int
        received: DF.Int
        reported_at: DF.Datetime | None
        send_limit: DF.Int
        sent: DF.Int
        spam: DF.Int
        tenant: DF.Link | None
    # end: auto-generated types

    pass


def on_doctype_update() -> None:
    """The upsert finds a day's row by this key. The type is last, so a read by account uses it too."""

    frappe.db.add_unique(
        "Mail Usage", ["account", "date", "account_type"], constraint_name="account_date_type"
    )


def usage_name(mailbox: Mailbox, day: date) -> str:
    """A fixed-length name, since a mailbox's name and a date together can pass the name column."""

    return hashlib.sha1(f"{mailbox.doctype}:{mailbox.name}:{day.isoformat()}".encode()).hexdigest()


def utc_date(moment: datetime) -> date:
    return moment.astimezone(UTC).date()


def utc_today() -> date:
    return utc_date(datetime.now(UTC))


def sent_by_account(accounts: list[str]) -> dict[str, dict[str, int]]:
    """``{account: {day, month}}``: recipients sent today and this month, UTC, in one query."""

    usage = {account: {"day": 0, "month": 0} for account in accounts}
    if not accounts:
        return usage
    today = utc_today()
    rows = frappe.get_all(
        "Mail Usage",
        filters={
            "account_type": "Mail Account",
            "account": ("in", accounts),
            "date": (">=", today.replace(day=1)),
        },
        fields=["account", "date", "sent"],
    )
    for row in rows:
        usage[row.account]["month"] += row.sent
        if row.date == today:
            usage[row.account]["day"] = row.sent
    return usage


def usage_history(account: str, days: int) -> dict[str, list[dict]]:
    """The account's totals of the last ``days`` UTC days, today included, each with the daily limit
    it had that day, and of their months, newest first. A month sums every day stored for it."""

    today = utc_today()
    first_day = today - timedelta(days=days - 1)
    rows = frappe.get_all(
        "Mail Usage",
        filters={
            "account_type": "Mail Account",
            "account": account,
            "date": ("between", (first_day.replace(day=1), today)),
        },
        fields=["date", "sent", "send_limit"],
        order_by="date desc",
    )
    months = defaultdict(int)
    for row in rows:
        months[f"{row.date:%Y-%m}"] += row.sent
    return {
        "days": [
            {"date": row.date.isoformat(), "sent": row.sent, "limit": row.send_limit}
            for row in rows
            if row.date >= first_day
        ],
        "months": [{"month": month, "sent": sent} for month, sent in months.items()],
    }


def tenant_usage_by_month(tenant: str, months: int) -> list[dict]:
    """The tenant's recipients per UTC month for the last ``months``, this one included, newest
    first: each month sums every day kept for the tenant's accounts and groups, deleted ones
    included."""

    first = add_months(utc_today().replace(day=1), -(months - 1))
    usage = frappe.qb.DocType("Mail Usage")
    rows = (
        frappe.qb.from_(usage)
        .select(usage.date, Sum(usage.sent).as_("sent"))
        .where((usage.tenant == tenant) & (usage.date >= first))
        .groupby(usage.date)
        .run(as_dict=True)
    )
    totals = defaultdict(int)
    for row in rows:
        totals[f"{row.date:%Y-%m}"] += int(row.sent)
    return [{"month": month, "sent": totals[month]} for month in sorted(totals, reverse=True)]


def tenant_usage_by_day(tenant: str, days: int) -> list[dict]:
    """The tenant's counts per UTC day for the last ``days``, today included, newest first: each
    day sums its accounts and groups, deleted ones included. A day without a row is left out."""

    usage = frappe.qb.DocType("Mail Usage")
    rows = (
        frappe.qb.from_(usage)
        .select(usage.date, *(Sum(usage[counter]).as_(counter) for counter in COUNTERS))
        .where((usage.tenant == tenant) & (usage.date >= utc_today() - timedelta(days=days - 1)))
        .groupby(usage.date)
        .orderby(usage.date, order=Order.desc)
        .run(as_dict=True)
    )
    return [
        {"date": row.date.isoformat(), **{counter: int(row[counter]) for counter in COUNTERS}} for row in rows
    ]


def add_usage(totals: Mapping[tuple[Mailbox, date], Mapping[str, int]]) -> int:
    """Adds ``{(mailbox, day): {counter: count}}`` to the stored rows in one statement and returns
    how many rows it wrote. Today's row takes the account's daily limit as it is now; a past day
    keeps the limit it was stored with."""

    mailboxes = get_mailboxes(mailbox for mailbox, _day in totals)
    # One lock order for every writer, so two batches of the same mailboxes do not deadlock.
    keys = sorted(key for key in totals if key[0] in mailboxes)  # the others were deleted meanwhile
    if not keys:
        return 0
    now = frappe.utils.now()
    user = frappe.session.user
    usage = frappe.qb.DocType("Mail Usage")
    counters = [usage[counter] for counter in COUNTERS]
    limit_while_current = (
        Case().when(usage.date == utc_today(), Values(usage.send_limit)).else_(usage.send_limit)
    )
    query = frappe.qb.into(usage).columns(
        usage.name,
        usage.account_type,
        usage.account,
        usage.tenant,
        usage.cluster,
        usage.date,
        *counters,
        usage.send_limit,
        usage.reported_at,
        usage.creation,
        usage.modified,
        usage.owner,
        usage.modified_by,
    )
    for mailbox, day in keys:
        limit, tenant, cluster = mailboxes[mailbox]
        counts = [cint(totals[(mailbox, day)].get(counter)) for counter in COUNTERS]
        query = query.insert(
            usage_name(mailbox, day),
            *mailbox,
            tenant,
            cluster,
            day,
            *counts,
            limit,
            now,
            now,
            now,
            user,
            user,
        )
    for counter in counters:
        query = query.on_duplicate_key_update(counter, counter + Values(counter))
    query = (
        query.on_duplicate_key_update(usage.send_limit, limit_while_current)
        .on_duplicate_key_update(usage.reported_at, Values(usage.reported_at))
        .on_duplicate_key_update(usage.modified, Values(usage.modified))
    )
    query.run()
    return len(keys)


def get_mailboxes(mailboxes: Iterable[Mailbox]) -> dict[Mailbox, tuple[int, str, str]]:
    """``{mailbox: (daily limit, tenant, cluster)}`` for the ones that exist; a group's limit is 0."""

    names = defaultdict(set)
    for mailbox in mailboxes:
        names[mailbox.doctype].add(mailbox.name)
    found = {}
    for doctype, of_type in names.items():
        rows = frappe.get_all(
            doctype,
            filters={"name": ("in", list(of_type))},
            fields=["name", "tenant", "cluster", *MAILBOX_FIELDS[doctype]],
        )
        for row in rows:
            found[Mailbox(doctype, row.name)] = (cint(row.get("daily_send_limit")), row.tenant, row.cluster)
    return found


def prune_usage_job() -> None:
    """Scheduled daily, and the only place that commits: one expired day per transaction, so a
    shortened retention never deletes months of rows at once."""

    cutoff = utc_today() - timedelta(days=retention_days())
    expired = frappe.get_all(
        "Mail Usage", filters={"date": ("<", cutoff)}, pluck="date", distinct=True, order_by="date"
    )
    for day in expired:
        frappe.db.delete("Mail Usage", {"date": day})
        if not frappe.in_test:
            frappe.db.commit()


def retention_days() -> int:
    """The configured retention; anything under a day falls back to the default, since a negative
    number would move the cutoff into the future and delete today's counts."""

    days = cint(get_config("mail_usage_retention_days"))
    return days if days > 0 else DEFAULT_RETENTION_DAYS
