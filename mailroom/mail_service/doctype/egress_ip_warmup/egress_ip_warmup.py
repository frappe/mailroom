# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import ipaddress
from datetime import date, datetime, time, timedelta

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, getdate

from mailroom.mail_service.cluster import egress, warmup
from mailroom.mail_service.doctype.mail_usage.mail_usage import utc_today
from mailroom.utils import get_config, local_datetime, log_exception

# The feedback of a recipient who did not want the mail.
COMPLAINT_TYPES = ("abuse", "fraud")


class EgressIPWarmup(Document):
    """One pool address warming up: it sends only for the domains picked each UTC day, up to the
    daily limit of the step it reached (``mailroom.mail_service.cluster.warmup``)."""

    # begin: auto-generated types
    # This code is auto-generated. Do not modify anything in this block.

    from typing import TYPE_CHECKING

    if TYPE_CHECKING:
        from frappe.types import DF

        from mailroom.mail_service.doctype.egress_ip_warmup_day.egress_ip_warmup_day import EgressIPWarmupDay
        from mailroom.mail_service.doctype.egress_ip_warmup_domain.egress_ip_warmup_domain import (
            EgressIPWarmupDomain,
        )

        daily_limit: DF.Int
        days: DF.Table[EgressIPWarmupDay]
        domains: DF.Table[EgressIPWarmupDomain]
        egress_pool: DF.Link | None
        gateway: DF.Link | None
        ip_address: DF.Data
        last_evaluated_date: DF.Date | None
        sent_today: DF.Int
        started_on: DF.Date | None
        status: DF.Literal["Warming", "Paused", "Completed"]
        status_reason: DF.SmallText | None
        warmup_day: DF.Int
    # end: auto-generated types

    def before_insert(self) -> None:
        self.ip_address = get_ip_address(self.ip_address)
        address = self.get_address()
        if not address:
            frappe.throw(_("{0} is not an address of an Egress IP Pool.").format(self.ip_address))
        if address.mx_host_suffixes:
            frappe.throw(
                _(
                    "{0} is kept for some MX hosts. Only an address that takes all other mail warms up."
                ).format(self.ip_address)
            )
        if not warmup.get_steps():
            frappe.throw(_("Add the Egress IP Warmup Steps first."))
        self.egress_pool, self.gateway = address.parent, address.gateway
        self.assert_pool_keeps_an_address()
        self.status, self.warmup_day, self.started_on = "Warming", 0, utc_today()
        self.start_day()

    def autoname(self) -> None:
        self.name = self.ip_address

    def on_update(self) -> None:
        before = self.get_doc_before_save()
        if before is None or get_routing(before) != get_routing(self):
            egress.queue_gateway_push(self.gateway)

    def after_delete(self) -> None:
        egress.queue_gateway_push(self.gateway)  # the address is back in its pool's rotation

    # --- actions ----------------------------------------------------------------

    @frappe.whitelist()
    def pause(self) -> None:
        frappe.only_for("System Manager")
        if self.status != "Warming":
            frappe.throw(_("Only a warming address can be paused."))
        self.set_paused(_("Paused by {0}.").format(frappe.session.user))
        self.save()

    @frappe.whitelist()
    def resume(self) -> None:
        """Warms on from the day it reached, with domains for the rest of today's limit."""

        frappe.only_for("System Manager")
        if self.status != "Paused":
            frappe.throw(_("Only a paused address can be resumed."))
        self.status, self.status_reason = "Warming", None
        self.start_day()
        self.save()

    # --- progress ---------------------------------------------------------------

    def update_progress(self) -> None:
        """Pauses a listed address. On a new UTC day, moves the warm-up by the last day's results and
        starts today's; otherwise stops today's sending at the daily limit."""

        if not self.get_address():
            self.set_paused(_("{0} is no longer an address of an Egress IP Pool.").format(self.ip_address))
        elif listed_on := self.get_blocklist_listing():
            self.set_paused(_("Listed on {0}.").format(listed_on))
        elif getdate(self.last_evaluated_date) < utc_today() - timedelta(days=1):
            self.close_day()
            if self.status == "Warming":
                self.start_day()
        else:
            self.hold_to_daily_limit()
        self.save(ignore_permissions=True)

    def start_day(self) -> None:
        """Today's daily limit, its row in the history, and the domains that fit what is left of it."""

        today = utc_today()
        self.daily_limit = warmup.get_daily_limit(self.warmup_day, warmup.get_steps())
        self.last_evaluated_date = today - timedelta(days=1)
        last = self.days[-1] if self.days else None
        row = last if last and getdate(last.date) == today else self.append("days", {"date": today})
        row.update({"warmup_day": self.warmup_day, "daily_limit": self.daily_limit, "outcome": None})
        picked = warmup.pick_domains(
            self.get_candidate_domains(),
            self.daily_limit - cint(row.sent),
            get_config("warmup_max_bounce_rate"),
        )
        self.set("domains", [{"mail_domain": d, "daily_volume": volume} for d, volume in picked.items()])
        row.domains = "\n".join(sorted({*get_day_domains(row), *picked}))
        self.sent_today = cint(row.sent)
        self.status_reason = (
            None if picked else _("No domain of the pool fits what is left of today's limit.")
        )

    def hold_to_daily_limit(self) -> None:
        row = self.get_open_day()
        if not row:
            return
        row.sent, row.failed = warmup.get_sent_and_failed(get_day_domains(row), getdate(row.date))
        self.sent_today = row.sent
        if self.domains and row.sent >= self.daily_limit:
            self.set("domains", [])
            self.status_reason = _("Reached today's limit. It sends again tomorrow.")

    def close_day(self) -> None:
        """Records the open day's results and moves the warm-up by them."""

        self.last_evaluated_date = utc_today() - timedelta(days=1)
        row = self.get_open_day()
        if not row:
            return
        day = getdate(row.date)
        row.sent, row.failed = warmup.get_sent_and_failed(get_day_domains(row), day)
        row.complaints = self.get_complaint_count(day)
        row.outcome, row.note = self.get_outcome(row)
        self.apply_outcome(row.outcome)

    def get_outcome(self, row: Document) -> tuple[str, str | None]:
        if warmup.is_over_rate(row.failed, row.sent, get_config("warmup_max_bounce_rate")):
            return "Backed Off", _("{0} of {1} recipients failed.").format(row.failed, row.sent)
        if warmup.is_over_rate(row.complaints, row.sent, get_config("warmup_max_complaint_rate")):
            return "Backed Off", _("{0} complaints for {1} recipients.").format(row.complaints, row.sent)
        if not row.sent:
            return "Held", _("It sent nothing.")
        last_step_day = warmup.get_steps()[-1][0]
        return ("Completed" if self.warmup_day >= last_step_day else "Advanced"), None

    def apply_outcome(self, outcome: str) -> None:
        if outcome == "Backed Off":
            self.warmup_day = warmup.get_back_off_day(self.warmup_day, warmup.get_steps())
        elif outcome in ("Advanced", "Completed"):
            self.warmup_day += 1
        if outcome == "Completed":
            self.status, self.status_reason = "Completed", _("Warmed up. It is back in its pool's rotation.")
            self.set("domains", [])

    def set_paused(self, reason: str) -> None:
        self.status, self.status_reason = "Paused", reason
        self.set("domains", [])
        if row := self.get_open_day():
            row.outcome, row.note = "Paused", reason

    # --- lookups ----------------------------------------------------------------

    def get_address(self) -> frappe._dict | None:
        return frappe.db.get_value(
            "Egress IP Pool Address",
            {"parenttype": "Egress IP Pool", "ip_address": self.ip_address},
            ["parent", "gateway", "mx_host_suffixes"],
            as_dict=True,
        )

    def assert_pool_keeps_an_address(self) -> None:
        """The gateway sends the pool's other mail from another ready address that takes any MX host."""

        pool = frappe.get_doc("Egress IP Pool", self.egress_pool)
        warming = warmup.get_warming_addresses(pool.name)
        others = [
            a
            for a in pool.addresses_on(self.gateway)
            if a.ip_address != self.ip_address and a.ip_address not in warming
            if a.is_ready_to_send and not a.mx_suffixes
        ]
        if not others:
            frappe.throw(
                _(
                    "Pool {0} needs another address on gateway {1} for its other mail while {2} warms up."
                ).format(pool.name, self.gateway, self.ip_address)
            )

    def get_candidate_domains(self) -> list[str]:
        """The domains whose mail leaves through the pool, but for those another warm-up sends for."""

        cluster = frappe.get_cached_doc(
            "Stalwart Cluster", frappe.db.get_value("Egress IP Pool", self.egress_pool, "cluster")
        )
        taken = frappe.get_all(
            "Egress IP Warmup Domain",
            {"parenttype": self.doctype, "parent": ["!=", self.name]},
            pluck="mail_domain",
        )
        return [d for d in egress.domains_by_pool(cluster).get(self.egress_pool, []) if d not in taken]

    def get_open_day(self) -> Document | None:
        last = self.days[-1] if self.days else None
        return last if last and not last.outcome else None

    def get_blocklist_listing(self) -> str | None:
        """The blocklists the address's last Blocklist Check found it on."""

        check = frappe.db.get_value(
            "Blocklist Check",
            {"target": self.ip_address},
            ["is_listed", "listed_on"],
            as_dict=True,
            order_by="creation desc",
        )
        return check.listed_on if check and check.is_listed else None

    def get_complaint_count(self, day: date) -> int:
        """The ARF reports of mail from the address that Mailroom received on the UTC day."""

        start = datetime.combine(day, time())
        return frappe.db.count(
            "ARF Report",
            [
                ["source_ip", "=", self.ip_address],
                ["feedback_type", "in", COMPLAINT_TYPES],
                ["received_at", ">=", local_datetime(start)],
                ["received_at", "<", local_datetime(start + timedelta(days=1))],
            ],
        )


def get_routing(doc: Document) -> tuple:
    """What the gateway's plan reads from a warm-up."""

    return doc.status, tuple(row.mail_domain for row in doc.domains)


def get_day_domains(row: Document) -> list[str]:
    return (row.domains or "").split()


def get_ip_address(value: str | None) -> str:
    try:
        return str(ipaddress.ip_address((value or "").strip()))
    except ValueError:
        frappe.throw(_("{0} is not an IP address.").format(value))


def update_warmups() -> None:
    """Every 5 minutes: each warming address, in a transaction of its own."""

    for name in frappe.get_all("Egress IP Warmup", {"status": "Warming"}, pluck="name"):
        try:
            frappe.get_doc("Egress IP Warmup", name, for_update=True).update_progress()
        except Exception:
            if not frappe.in_test:
                frappe.db.rollback()
            log_exception(f"Warm-up of {name} was not updated")
        if not frappe.in_test:
            frappe.db.commit()
