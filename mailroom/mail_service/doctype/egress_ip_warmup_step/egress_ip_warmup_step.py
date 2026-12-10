# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from mailroom.mail_service.cluster import warmup


class EgressIPWarmupStep(Document):
    """A warming address's daily limit from a warm-up day on (``mailroom.mail_service.cluster.warmup``)."""

    # begin: auto-generated types
    # This code is auto-generated. Do not modify anything in this block.

    from typing import TYPE_CHECKING

    if TYPE_CHECKING:
        from frappe.types import DF

        daily_limit: DF.Int
        warmup_day: DF.Int
    # end: auto-generated types

    def autoname(self) -> None:
        self.name = f"Day {cint(self.warmup_day)}"

    def validate(self) -> None:
        warmup.validate_step(self)

    def on_trash(self) -> None:
        """The steps start on day 0, so its step goes last."""

        if not cint(self.warmup_day) and frappe.db.exists(self.doctype, {"name": ("!=", self.name)}):
            frappe.throw(_("Delete the other Egress IP Warmup Steps before the one for day 0."))
