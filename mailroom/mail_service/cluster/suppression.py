"""Suppressions on the cluster's side: a recipient on the sender's tenant's Mail Suppression list,
with as many hard bounces as Mailroom Settings asks for, is refused at RCPT TO. A Sieve script
that only rejects runs at RCPT when an expression finds the key ``<tenant>|<recipient>``, the
tenant being looked up from the sender's domain. So two namespaces of Memory Lookup Keys hold a
copy of what Mail Suppression and Mail Domain own: each enforced suppression, and the domains of
each tenant that has one.

Measured on Stalwart 0.16.27 (``docs/suppressions.md``): an SMTP client gets the reply below for
that recipient alone, and a JMAP EmailSubmission is created but reports it, undelivered, in its
``deliveryStatus``; no bounce is sent. An external cluster's RCPT stage is its operator's, so only
a cluster Mailroom deployed enforces the list."""

from typing import TYPE_CHECKING

import frappe
from frappe.utils import cint

from mailroom.mail_service.cluster import external, push
from mailroom.mail_service.cluster.plan import as_list
from mailroom.mail_service.stalwart import has_credentials
from mailroom.utils import get_config

if TYPE_CHECKING:
    from frappe.model.document import Document

    from mailroom.mail_service.stalwart.client import StalwartClient

SUPPRESSED_NAMESPACE = "mailroom-suppressed"
DOMAIN_NAMESPACE = "mailroom-domain-tenant"
SUPPRESSED_KEY = "MemoryLookupKey"
DOMAIN_KEY = "MemoryLookupKeyValue"
SCRIPT_NAME = "mailroom-suppressed"
REPLY = "550 5.1.1 Recipient address suppressed after a hard bounce"
SEPARATOR = "|"


def cluster_operations() -> list[dict]:
    """The script first, so the RCPT stage never names one the cluster lacks."""

    return [script_operation(), rcpt_stage_operation()]


def script_operation() -> dict:
    """A reason that starts with a reply code is sent as the reply. No trailing newline: Stalwart
    stores the script trimmed, and the drift check compares it as written."""

    script = {
        "name": SCRIPT_NAME,
        "description": "Mailroom: refuses a recipient the sender's tenant suppresses",
        "contents": f'require ["reject"];\nreject "{REPLY}";',
        "isActive": True,
    }
    return {"@type": "upsert", "object": "SieveSystemScript", "value": {SCRIPT_NAME: script}}


def rcpt_stage_operation() -> dict:
    """A sender with no tenant key looks up ``|<recipient>``, which is never a key; mail that did
    not sign in is never checked."""

    tenant = f"key_get('{DOMAIN_NAMESPACE}', sender_domain)"
    found = f"key_exists('{SUPPRESSED_NAMESPACE}', {tenant} + '{SEPARATOR}' + rcpt)"
    rule = {"if": f"!is_empty(authenticated_as) && {found}", "then": f"'{SCRIPT_NAME}'"}
    return {
        "@type": "update",
        "object": "MtaStageRcpt",
        "value": {"script": {"match": as_list([rule]), "else": "false"}},
    }


def suppressed_key(tenant: str, email: str) -> str:
    return f"{tenant}{SEPARATOR}{email}"


# --- keys -------------------------------------------------------------------------------------------


def get_bounce_limit() -> int:
    """Hard bounces from an address before its tenant's mail to it is refused."""

    return cint(get_config("bounces_before_suppression"))


def enforced_filters() -> dict:
    """The Mail Suppressions the cluster refuses: those whose bounces reached the limit. The others
    are watched, and wait for another bounce."""

    return {"bounce_count": (">=", get_bounce_limit())}


def sync_every_cluster_after_commit() -> None:
    """A new limit changes which suppressions every cluster enforces."""

    deployed = {"status": "Active", "cluster_type": ("!=", external.EXTERNAL)}
    for name in frappe.get_all("Stalwart Cluster", deployed, pluck="name"):
        sync_after_commit(name)


def sync_after_commit(cluster: str | None) -> None:
    """How a change to a suppression, or to the domains of a tenant with one, reaches the cluster:
    one waiting job per cluster, after commit, like a config push."""

    if not cluster:
        return
    if frappe.flags.do_not_enqueue:
        sync_job(cluster)
        return
    frappe.db.after_commit.add(lambda: queue_sync(cluster))


def queue_sync(cluster: str) -> None:
    if frappe.cache.set(pending_key(cluster), 1, nx=True, ex=push.PENDING_PUSH_TTL):
        frappe.enqueue(sync_job, cluster=cluster, queue="long")


def sync_job(cluster: str) -> None:
    """Under the push lock, in a fresh transaction, so it reads all that was committed meanwhile."""

    from mailroom.mail_service.doctype.stalwart_cluster.stalwart_cluster import push_lock

    frappe.cache.delete(pending_key(cluster))
    with push.recorded_failure(cluster), push_lock(cluster):
        if not frappe.in_test:
            frappe.db.commit()  # nothing written yet: this only starts a fresh snapshot
        doc = frappe.get_doc("Stalwart Cluster", cluster)
        if doc.status == "Active" and not doc.is_external and has_credentials(doc):
            sync_keys(doc)


def sync_keys(cluster: Document) -> bool:
    """Makes both namespaces match Mailroom; True when it changed any key. A full config push runs
    it too, so it also repairs a cluster."""

    client = cluster.get_client()
    suppressed = get_suppressed(cluster.name)
    tenants = set(suppressed.values())
    domains = frappe.get_all(
        "Mail Domain", {"cluster": cluster.name, "tenant": ("in", tenants or [""])}, ["domain_name", "tenant"]
    )
    changed = sync_namespace(client, SUPPRESSED_KEY, SUPPRESSED_NAMESPACE, dict.fromkeys(suppressed))
    changed |= sync_namespace(
        client, DOMAIN_KEY, DOMAIN_NAMESPACE, {row.domain_name: row.tenant for row in domains}
    )
    if changed:
        client.reload_lookup_stores()
    return changed


def get_suppressed(cluster: str) -> dict[str, str]:
    """``{key: tenant}`` of the enforced suppressions of the cluster's tenants."""

    tenants = frappe.get_all("Mail Tenant", {"stalwart_cluster": cluster}, pluck="name")
    filters = {"tenant": ("in", tenants or [""]), **enforced_filters()}
    rows = frappe.get_all("Mail Suppression", filters, ["tenant", "email"])
    return {suppressed_key(row.tenant, row.email): row.tenant for row in rows}


def sync_namespace(client: StalwartClient, object_type: str, namespace: str, wanted: dict) -> bool:
    """Creates, updates and deletes the namespace's keys to hold ``{key: value}``; a value of None
    is a key without one. True when it changed any."""

    service = client.objects(object_type)
    found = {key["key"]: key for key in service.get_all(filter={"namespace": namespace})}
    extra = [key["id"] for name, key in found.items() if name not in wanted]
    changed = bool(extra)
    for name, value in wanted.items():
        payload = {"namespace": namespace, "key": name, "isGlobPattern": False}
        if value is not None:
            payload["value"] = value
        if name not in found:
            service.create(payload)
            changed = True
        elif value is not None and found[name].get("value") != value:
            service.update(found[name]["id"], {"value": value})
            changed = True
    if extra:
        service.delete(extra)
    return changed


def pending_key(cluster: str) -> str:
    return f"{frappe.local.site}:mailroom:suppression-sync-pending:{cluster}"
