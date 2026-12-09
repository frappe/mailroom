# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder.functions import Count
from frappe.utils import cint, now

from mailroom.mail_service.stalwart.directory import MailingList as StalwartMailingList
from mailroom.mail_service.tenancy import status_sync, sync
from mailroom.mail_service.tenancy.addresses import (
    assert_address_available,
    assert_addresses_deliverable,
    assert_domain_live,
    get_tenant_domain,
    validate_email_address,
)
from mailroom.utils import alias_payloads, child_rows, utc_iso

# Keys per JMAP patch when recipients change in bulk; keeps requests well under server limits.
PATCH_BATCH = 1000
RECIPIENT_COLUMNS = [
    "name",
    "mailing_list",
    "email",
    "enabled",
    "tenant",
    "creation",
    "modified",
    "owner",
    "modified_by",
]


class MailingList(Document):
    # begin: auto-generated types
    # This code is auto-generated. Do not modify anything in this block.

    from typing import TYPE_CHECKING

    if TYPE_CHECKING:
        from frappe.types import DF

        from mailroom.mail_service.doctype.mail_address_alias.mail_address_alias import MailAddressAlias

        aliases: DF.Table[MailAddressAlias]
        cluster: DF.Link | None
        description: DF.Data | None
        domain: DF.Link | None
        email: DF.Data
        tenant: DF.Link | None
        stalwart_id: DF.Data | None
    # end: auto-generated types

    def autoname(self) -> None:
        # Naming runs before validate, so the address is normalised here too.
        self.email = validate_email_address(self.email)
        self.name = self.email

    def validate(self) -> None:
        self.email = validate_email_address(self.email)
        domain = get_tenant_domain(self.tenant, self.email.split("@", 1)[1]) if self.tenant else None
        if domain is None:
            domain = frappe.get_cached_doc("Mail Domain", self.email.split("@", 1)[1])
        self.domain = domain.name
        self.tenant = domain.tenant
        self.cluster = domain.cluster
        if self.is_new() and not self.flags.adopting:
            assert_domain_live(domain)
            frappe.get_cached_doc("Mail Tenant", self.tenant).assert_can_add_mailing_list()
        assert_address_available(self.email, exclude=None if self.is_new() else (self.doctype, self.name))
        sync.validate_aliases(self)

    def after_insert(self) -> None:
        if self.flags.skip_push:  # adopted
            return
        sync.push_create(self, "mailing_lists", self.stalwart_payload())

    def on_update(self) -> None:
        if self.is_new() or not self.stalwart_id or self.flags.skip_push:
            return
        before = self.get_doc_before_save()
        if not before:
            return
        patch = {}
        if before.description != self.description:
            patch["description"] = self.description
        if sync.aliases_changed(before, self):
            patch["aliases"] = sync.aliases_payload(self)
        if patch:
            sync.push_update(self, "mailing_lists", patch)

    def on_trash(self) -> None:
        # The recipients go with the list; the cluster object carries them, so no patch per row.
        frappe.db.delete("Mailing List Recipient", {"mailing_list": self.name})
        sync.push_destroy(self, "mailing_lists")

    def stalwart_payload(self) -> StalwartMailingList:
        return StalwartMailingList(
            name=self.email.split("@", 1)[0],
            domain_id=sync.domain_stalwart_id(self.domain),
            description=self.description or None,
            aliases=sync.aliases(self),
            recipients=self.recipient_emails() if not self.is_new() else [],
        )

    # --- recipients ---------------------------------------------------------------------------------

    def recipient_count(self, enabled_only: bool = False) -> int:
        filters = {"mailing_list": self.name}
        if enabled_only:
            filters["enabled"] = 1
        return frappe.db.count("Mailing List Recipient", filters)

    def recipient_emails(self, enabled_only: bool = True) -> list[str]:
        filters = {"mailing_list": self.name}
        if enabled_only:
            filters["enabled"] = 1
        return frappe.get_all("Mailing List Recipient", filters, pluck="email", order_by="email asc")

    def add_recipients(self, emails: list[str], push: bool = True) -> list[str]:
        """Adds the addresses not yet on the list and pushes them in one patch. Returns the added ones.

        Rows are written in bulk: a batch of thousands must not cost a document insert each, nor
        a read of the whole list. The checks the row's controller would run happen here instead.
        ``push=False`` records addresses the cluster already delivers to (adoption).
        """

        wanted = list(dict.fromkeys(validate_email_address(e) for e in emails))
        if self.email in wanted:
            frappe.throw(_("A mailing list cannot be its own recipient."))
        assert_addresses_deliverable(self.tenant, wanted)
        existing = set(
            frappe.get_all(
                "Mailing List Recipient", {"mailing_list": self.name, "email": ["in", wanted]}, pluck="email"
            )
        )
        candidates = [email for email in wanted if email not in existing]
        if candidates:
            stamp, user = now(), frappe.session.user
            frappe.db.bulk_insert(
                "Mailing List Recipient",
                RECIPIENT_COLUMNS,
                (
                    (
                        frappe.generate_hash(length=10),
                        self.name,
                        email,
                        1,
                        self.tenant,
                        stamp,
                        stamp,
                        user,
                        user,
                    )
                    for email in candidates
                ),
                ignore_duplicates=True,  # a concurrent import may have landed some rows meanwhile
            )
        # What this call actually added is what is on the list now and was not before.
        present = set(
            frappe.get_all(
                "Mailing List Recipient",
                {"mailing_list": self.name, "email": ["in", candidates or [""]]},
                pluck="email",
            )
        )
        added = [email for email in candidates if email in present]
        if push:
            self.push_recipient_changes(added=added)
        return added

    def remove_recipients(self, emails: list[str]) -> list[str]:
        """Removes the addresses that are on the list and pushes the enabled ones in one patch.
        Returns every address removed."""

        wanted = {validate_email_address(e) for e in emails}
        rows = frappe.get_all(
            "Mailing List Recipient",
            {"mailing_list": self.name, "email": ["in", list(wanted)]},
            ["name", "email", "enabled"],
        )
        if rows:
            frappe.db.delete("Mailing List Recipient", {"name": ["in", [row.name for row in rows]]})
        self.push_recipient_changes(removed=[row.email for row in rows if row.enabled])
        return [row.email for row in rows]

    def set_recipients(self, emails: list[str]) -> None:
        """Makes the list exactly ``emails``: a full replace, meant for small lists."""

        wanted = {validate_email_address(e) for e in emails}
        current = set(self.recipient_emails(enabled_only=False))
        self.remove_recipients(sorted(current - wanted))
        self.add_recipients(sorted(wanted - current))

    def push_recipient_changes(
        self, added: list[str] | None = None, removed: list[str] | None = None
    ) -> None:
        """Patches the cluster's recipient set key by key, in batches; never re-sends the whole set.
        The cluster holds none while the tenant is not Active: see ``push_recipients``."""

        if not self.stalwart_id or not status_sync.is_active(self.tenant):
            return
        changes = {**{e: True for e in added or []}, **{e: None for e in removed or []}}
        keys = list(changes)
        for start in range(0, len(keys), PATCH_BATCH):
            batch = keys[start : start + PATCH_BATCH]
            sync.push_update(self, "mailing_lists", {f"recipients/{e}": changes[e] for e in batch})

    def push_recipients(self) -> None:
        """The cluster's whole copy of the recipients, for a change of the tenant's status. A list
        has no role to take, so under a tenant that is not Active it has no recipient: Stalwart
        then refuses mail for it."""

        if status_sync.is_active(self.tenant):
            self.push_recipient_changes(added=self.recipient_emails())
        else:
            sync.push_update(self, "mailing_lists", {"recipients": {}})

    def to_api(self) -> dict:
        return list_payload(
            self, aliases=alias_payloads(self.aliases), recipient_count=self.recipient_count()
        )


def list_payload(row, aliases: list[dict], recipient_count: int) -> dict:
    return {
        "email": row.email,
        "domain": row.domain,
        "description": row.description,
        "recipient_count": recipient_count,
        "aliases": aliases,
        "created_at": utc_iso(row.creation),
    }


LIST_FIELDS = ["name", "email", "domain", "description", "creation"]


def list_payloads(names: list[str]) -> list[dict]:
    """A page of lists in three queries: the lists, their aliases, and one grouped recipient count."""

    if not names:
        return []
    rows = frappe.get_all("Mailing List", filters={"name": ["in", names]}, fields=LIST_FIELDS)
    by_name = {row.name: row for row in rows}
    rows = [by_name[n] for n in names if n in by_name]
    aliases = child_rows(
        "Mail Address Alias", "Mailing List", names, ["alias_email", "enabled", "description"]
    )
    recipient = frappe.qb.DocType("Mailing List Recipient")
    counts = dict(
        frappe.qb.from_(recipient)
        .select(recipient.mailing_list, Count("*"))
        .where(recipient.mailing_list.isin(names))
        .groupby(recipient.mailing_list)
        .run()
    )
    return [
        list_payload(
            row, aliases=alias_payloads(aliases[row.name]), recipient_count=cint(counts.get(row.name))
        )
        for row in rows
    ]
