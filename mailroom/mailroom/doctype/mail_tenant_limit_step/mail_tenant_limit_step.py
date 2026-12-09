# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from mailroom.mail_service.tenancy import limit_steps


class MailTenantLimitStep(Document):
    """The limits of a tenant from an age on (``mailroom.mail_service.tenancy.limit_steps``)."""

    # begin: auto-generated types
    # This code is auto-generated. Do not modify anything in this block.

    from typing import TYPE_CHECKING

    if TYPE_CHECKING:
        from frappe.types import DF

        max_accounts: DF.Int
        max_daily_send_limit: DF.Int
        max_disk_gb: DF.Float
        max_domains: DF.Int
        max_groups: DF.Int
        max_mailing_lists: DF.Int
        tenant_age_days: DF.Int
    # end: auto-generated types

    def autoname(self) -> None:
        self.name = f"Day {cint(self.tenant_age_days)}"

    def validate(self) -> None:
        limit_steps.validate_step(self)

    def on_trash(self) -> None:
        """The steps start at a new tenant, so the one for 0 days goes last."""

        if not cint(self.tenant_age_days) and frappe.db.exists(self.doctype, {"name": ("!=", self.name)}):
            frappe.throw(_("Delete the other Tenant Limit Steps before the one for 0 days."))
