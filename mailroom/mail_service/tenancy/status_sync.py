"""A tenant's status on the cluster's side.

Stalwart has no switch for a tenant, and takes mail for a domain that is turned off. So every
account and group of a tenant that is not Active gets a role that grants nothing: it cannot sign
in or send, and mail for it bounces. A mailing list has no role, so its recipients are taken off
the cluster instead. Mail the tenant sent that is still in the queue is cancelled. Mail Tenant
owns the status. The cluster's copy is written by a job, and ``cluster_status`` records the status
it last wrote.

Measured on Stalwart 0.16.27: the role is checked at sign-in only. An SMTP session signed in before
the job keeps sending until it ends, at most 10 messages or 10 minutes by Stalwart's defaults, and
what it sends after the job is not cancelled.
"""

from typing import TYPE_CHECKING

import frappe
from frappe.query_builder.functions import IfNull

from mailroom.mail_service.cluster import old_names, plan
from mailroom.mail_service.cluster.plan import DISABLED_ROLE_DESCRIPTION, STATUS_ROLES
from mailroom.mail_service.stalwart import get_client
from mailroom.mail_service.stalwart.directory import roles_payload
from mailroom.mail_service.stalwart.errors import StalwartError
from mailroom.mail_service.tenancy import sync

if TYPE_CHECKING:
    from frappe.model.document import Document

    from mailroom.mail_service.stalwart.client import StalwartClient

ACTIVE = "Active"


def is_active(tenant: str) -> bool:
    return frappe.db.get_value("Mail Tenant", tenant, "status") == ACTIVE


def get_role_description(status: str, is_enabled: bool = True) -> str | None:
    """The role of an account or group, None for Stalwart's own. The tenant's status comes before
    the account's own switch: the two roles together would grant what the disabled one does."""

    return STATUS_ROLES.get(status) or (None if is_enabled else DISABLED_ROLE_DESCRIPTION)


def get_role_ids(client: StalwartClient, description: str | None) -> list[str]:
    if not description:
        return []
    role = client.roles.find_by_description(description)
    if not role:
        raise StalwartError(f"The cluster has no {description} role.", "Role")
    return [role["id"]]


# --- the job -------------------------------------------------------------------------------------


def queue_sync(tenant: str) -> None:
    """In a job after commit, so the save never waits on the cluster. A job that fails is run
    again by ``sync_pending_tenants``."""

    if frappe.flags.do_not_enqueue:
        sync_tenant(tenant)
        return
    frappe.enqueue(
        sync_tenant,
        tenant=tenant,
        job_id=f"sync-tenant-status:{tenant}",
        deduplicate=True,
        enqueue_after_commit=True,
    )


def sync_pending_tenants() -> None:
    """Every few minutes: the tenants whose cluster has not taken their status. That is one whose
    job failed, and one suspended or archived before the roles existed."""

    tenant = frappe.qb.DocType("Mail Tenant")
    pending = (
        frappe.qb.from_(tenant)
        .select(tenant.name)
        .where(tenant.status != IfNull(tenant.cluster_status, ACTIVE))
        .run(pluck=True)
    )
    for name in pending:
        queue_sync(name)


def sync_tenant(tenant: str) -> None:
    """Makes the cluster match the tenant's status. Safe to repeat. The tenant stays locked, so a
    change of status waits for this run and is synced by the next."""

    doc = frappe.get_doc("Mail Tenant", tenant, for_update=True)
    sync_domains(doc)
    sync_roles(doc)
    sync_mailing_lists(doc)
    cancel_queued_mail(doc)
    doc.db_set("cluster_status", doc.status, update_modified=False)


def sync_domains(tenant: Document) -> None:
    """Stalwart 0.16 and 1.2 keep a domain's switch and ignore it. It is still set, for the release
    that reads it: a domain that is off refuses mail outright, where a role bounces it."""

    filters = {"tenant": tenant.name, "stalwart_id": ["is", "set"]}
    for name in frappe.get_all("Mail Domain", filters, pluck="name"):
        domain = frappe.get_doc("Mail Domain", name)
        sync.push_update(domain, "domains", {"isEnabled": domain.takes_mail()})


def sync_roles(tenant: Document) -> None:
    """Every account and group in one update per ``maxObjectsInSet`` of them."""

    filters = {"tenant": tenant.name, "stalwart_id": ["is", "set"]}
    accounts = frappe.get_all("Mail Account", filters, ["stalwart_id", "enabled"])
    groups = frappe.get_all("Mail Group", filters, pluck="stalwart_id")
    if not (accounts or groups):
        return  # building a client already fetches the session

    client = get_client(tenant.get_cluster())
    old_names.rename_disabled_role(client)
    client.apply([plan.roles_operation()])  # a cluster not pushed since the roles were added lacks them
    role_ids = {
        is_enabled: get_role_ids(client, get_role_description(tenant.status, is_enabled))
        for is_enabled in (True, False)
    }
    patches = {a.stalwart_id: {"roles": roles_payload(role_ids[bool(a.enabled)])} for a in accounts}
    patches.update({g: {"roles": roles_payload(role_ids[True], default="Default")} for g in groups})
    client.accounts.update_many(patches)


def sync_mailing_lists(tenant: Document) -> None:
    filters = {"tenant": tenant.name, "stalwart_id": ["is", "set"]}
    for name in frappe.get_all("Mailing List", filters, pluck="name"):
        frappe.get_doc("Mailing List", name).push_recipients()


def cancel_queued_mail(tenant: Document) -> None:
    """Stalwart retries what it already took without asking the sender's role again. A cancelled
    message is dropped with no notice to its sender, and a resume does not bring it back. The queue
    filters only on a case-sensitive substring, so the whole queue is read; a message that leaves it
    meanwhile shifts the pages and may hide another one."""

    domains = frappe.get_all("Mail Domain", {"tenant": tenant.name}, pluck="domain_name")
    if tenant.status == ACTIVE or not domains:
        return
    queue = get_client(tenant.get_cluster()).objects("QueuedMessage")
    messages = queue.get_many(list(queue.iter_ids(sort_by="due")), properties=["returnPath"])
    sent = [m["id"] for m in messages if m.get("returnPath", "").rpartition("@")[2].lower() in domains]
    if sent:
        queue.delete(sent)
