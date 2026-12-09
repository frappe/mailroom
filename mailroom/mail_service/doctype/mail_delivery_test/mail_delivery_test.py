# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from uuid import uuid7

import frappe
from frappe.model.document import Document
from frappe.utils import add_days, cint, now_datetime

from mailroom.utils import get_config


class MailDeliveryTest(Document):
    """One Delivery Test a tenant ran, kept for operators for the retention in Mailroom Settings."""

    # begin: auto-generated types
    # This code is auto-generated. Do not modify anything in this block.

    from typing import TYPE_CHECKING

    if TYPE_CHECKING:
        from frappe.types import DF

        cluster: DF.Link
        completed: DF.Check
        deliverable: DF.Check
        request_ip: DF.Data | None
        stages: DF.JSON | None
        target: DF.Data
        tenant: DF.Link
    # end: auto-generated types

    def autoname(self) -> None:
        self.name = str(uuid7())


def prune_expired_tests() -> None:
    """Scheduled daily: drops the tests older than the Delivery Test Retention."""

    days = cint(get_config("delivery_test_retention_days"))
    if days < 1:
        frappe.throw(frappe._("Delivery Test Retention must be at least one day."))
    frappe.db.delete("Mail Delivery Test", {"creation": ["<", add_days(now_datetime(), -days)]})
