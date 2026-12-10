# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class EgressIPWarmupDay(Document):
    # begin: auto-generated types
    # This code is auto-generated. Do not modify anything in this block.

    from typing import TYPE_CHECKING

    if TYPE_CHECKING:
        from frappe.types import DF

        complaints: DF.Int
        daily_limit: DF.Int
        date: DF.Date | None
        domains: DF.SmallText | None
        failed: DF.Int
        note: DF.SmallText | None
        outcome: DF.Literal["", "Advanced", "Held", "Backed Off", "Paused", "Completed"]
        parent: DF.Data
        parentfield: DF.Data
        parenttype: DF.Data
        sent: DF.Int
        warmup_day: DF.Int
    # end: auto-generated types
