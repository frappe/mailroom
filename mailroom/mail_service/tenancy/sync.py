"""Pushes directory documents to their cluster.

Every push runs inside the document's own save, so a Stalwart refusal rolls the database
change back. Ids come back from Stalwart and are stored on the document.
"""

from typing import TYPE_CHECKING

import frappe
from frappe import _

from mailroom.mail_service.stalwart import get_client
from mailroom.mail_service.stalwart.directory import RECEIVE_PERMISSION, EmailAlias
from mailroom.mail_service.stalwart.errors import StalwartRejectedError
from mailroom.mail_service.tenancy.addresses import assert_address_available, validate_email_address

if TYPE_CHECKING:
    from frappe.model.document import Document


def client_for(doc: Document):
    cluster = frappe.get_cached_doc("Stalwart Cluster", doc.cluster)
    return get_client(cluster)


def push_create(doc: Document, service: str, payload) -> str:
    created = getattr(client_for(doc), service).create(payload)
    doc.db_set("stalwart_id", created["id"], update_modified=False)
    return created["id"]


def push_update(doc: Document, service: str, patch: dict) -> None:
    getattr(client_for(doc), service).update(doc.stalwart_id, patch)


def push_destroy(doc: Document, service: str) -> None:
    """A missing object is fine: Mailroom is the source of truth and is deleting anyway."""

    if not doc.stalwart_id:
        return
    try:
        getattr(client_for(doc), service).delete(doc.stalwart_id)
    except StalwartRejectedError as e:
        if e.error_type != "notFound":
            raise


# --- shared payload pieces ----------------------------------------------------------------


def domain_stalwart_id(domain_name: str) -> str:
    stalwart_id = frappe.db.get_value("Mail Domain", domain_name, "stalwart_id")
    if not stalwart_id:
        frappe.throw(_("Domain {0} is not on the mail server yet. Try again shortly.").format(domain_name))
    return stalwart_id


def validate_aliases(doc: Document) -> None:
    """Aliases must sit on one of the tenant's domains and be free everywhere."""

    seen = set()
    for row in doc.aliases:
        row.alias_email = validate_email_address(row.alias_email)
        if row.alias_email == doc.email:
            frappe.throw(_("{0} is already the primary address.").format(row.alias_email))
        if row.alias_email in seen:
            frappe.throw(_("Alias {0} is listed twice.").format(row.alias_email))
        seen.add(row.alias_email)

        alias_domain = row.alias_email.split("@", 1)[1]
        if frappe.db.get_value("Mail Domain", alias_domain, "tenant") != doc.tenant:
            frappe.throw(_("Alias domain {0} does not belong to this tenant.").format(alias_domain))
        assert_address_available(row.alias_email, exclude=(doc.doctype, doc.name))


def aliases(doc: Document) -> list[EmailAlias]:
    return [
        EmailAlias(
            name=row.alias_email.split("@", 1)[0],
            domain_id=domain_stalwart_id(row.alias_email.split("@", 1)[1]),
            enabled=bool(row.enabled),
            description=row.description or None,
        )
        for row in doc.aliases
    ]


def aliases_payload(doc: Document) -> dict:
    return {str(i): alias.to_dict() for i, alias in enumerate(aliases(doc))}


def aliases_changed(before: Document, after: Document) -> bool:
    key = lambda rows: sorted((r.alias_email, bool(r.enabled), r.description or "") for r in rows)  # noqa: E731
    return key(before.aliases) != key(after.aliases)


def disabled_permissions(doc: Document) -> list[str]:
    """What an account or group is denied whatever its roles grant. For an account that includes
    the disabled role: one that is locked and does not receive either gets no mail at all."""

    return [RECEIVE_PERMISSION] if doc.disable_receiving else []


def receiving_permissions(doc: Document, service: str) -> dict:
    """The permissions the cluster holds for an account or group with only "Email: Receive emails"
    changed: an adopted one keeps whatever else was granted to it or denied it by hand."""

    return getattr(client_for(doc), service).changed_permissions(
        doc.stalwart_id, RECEIVE_PERMISSION, bool(doc.disable_receiving)
    )


def group_ids(doc: Document) -> list[str]:
    ids = []
    for row in doc.groups:
        stalwart_id = frappe.db.get_value("Mail Group", row.group, "stalwart_id")
        if not stalwart_id:
            frappe.throw(_("Group {0} is not on the mail server yet. Try again shortly.").format(row.group))
        ids.append(stalwart_id)
    return ids


def group_ids_payload(doc: Document) -> dict:
    return {gid: True for gid in group_ids(doc)}
