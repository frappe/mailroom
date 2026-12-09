# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from uuid import uuid7

from frappe.model.document import Document


class BlocklistCheckResult(Document):
    # begin: auto-generated types
    # This code is auto-generated. Do not modify anything in this block.

    from typing import TYPE_CHECKING

    if TYPE_CHECKING:
        from frappe.types import DF

        blocklist: DF.Link
        codes: DF.Data | None
        parent: DF.Data
        parentfield: DF.Data
        parenttype: DF.Data
        reason: DF.SmallText | None
        status: DF.Literal["Listed", "Not Listed", "Error"]
    # end: auto-generated types

    def autoname(self) -> None:
        self.name = str(uuid7())
