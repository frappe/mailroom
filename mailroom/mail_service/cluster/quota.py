"""The sending limits on the cluster's side. Stalwart enforces them: one inbound throttle per Mail
Send Limit of the cluster counts each signed-in account's recipients per UTC day, and a Memory
Lookup Key-Value names each account's limit. An account without a key gets the cluster's default. A
WebHook sends what each node sent and received to Mailroom, which counts it. Mail Account owns the
limit; the keys are a copy."""

from typing import TYPE_CHECKING

import frappe
from frappe import _
from frappe.utils import cint

from mailroom.mail_service.cluster import server_token
from mailroom.mail_service.cluster.lookup_keys import create_key, delete_key
from mailroom.mail_service.cluster.plan import as_list, as_set
from mailroom.mail_service.cluster.telemetry import public_url
from mailroom.mail_service.mail_usage import SERVER_EVENTS
from mailroom.mail_service.stalwart.errors import StalwartRejectedError

if TYPE_CHECKING:
    from frappe.model.document import Document

    from mailroom.mail_service.stalwart.client import StalwartClient

LIMIT_NAMESPACE = "mailroom-send-limit"
LIMIT_PREFIX = "mailroom-send-limit-"
SUBMISSION_DESCRIPTION = "mailroom-submission-rate"
LOOKUP_KEY = "MemoryLookupKeyValue"
USAGE_METHOD = "/api/v2/method/mailroom.api.send_usage.record"
# WebHook has no description, and its URL follows the Public URL, so this header names it.
HOOK_HEADER = "X-Mailroom-Hook"
USAGE_DISCARD_AFTER_MS = 24 * 3_600_000  # a lost batch is unbilled mail, so it waits out a long outage
USAGE_THROTTLE_MS = 30_000
USAGE_TIMEOUT_MS = 30_000
DAY_MS = 86_400_000
MINUTE_MS = 60_000
NEVER = {"match": as_list([]), "else": "false"}


def cluster_operations(cluster: Document) -> list[dict]:
    return [throttle_operation(cluster), usage_webhook_operation(cluster, "Stalwart Node")]


def throttle_operation(cluster: Document) -> dict:
    """One throttle per Mail Send Limit, checked at RCPT since its ``match`` reads ``rcpt``, plus
    the cap on messages per minute."""

    limits = get_cluster_limits(cluster.name)
    if not any(limit.is_default for limit in limits):
        frappe.throw(_("Cluster {0} has no default Mail Send Limit.").format(cluster.name))
    throttles = {limit_ref(limit): limit_throttle(limit) for limit in limits}
    throttles["submission-rate"] = submission_throttle(cluster)
    return throttles_operation(throttles)


def submission_throttle(cluster: Document) -> dict:
    """Messages per signed-in sender and minute, checked at MAIL FROM, whatever its limit."""

    return throttle(
        SUBMISSION_DESCRIPTION, "!is_empty(authenticated_as)", cint(cluster.submission_rate), MINUTE_MS
    )


def limit_throttle(limit: Document | dict) -> dict:
    """The default takes every signed-in account without a key; the others, the accounts whose key
    holds their limit."""

    value = cint(limit.daily_limit)
    if limit.is_default:
        condition = f"!is_empty(authenticated_as) && !is_empty(rcpt) && !key_exists('{LIMIT_NAMESPACE}', authenticated_as)"
    else:
        condition = f"!is_empty(rcpt) && key_get('{LIMIT_NAMESPACE}', authenticated_as) == '{value}'"
    return throttle(limit_description(limit), condition, value, DAY_MS)


def throttles_operation(throttles: dict[str, dict]) -> dict:
    return {"@type": "upsert", "object": "MtaInboundThrottle", "matchOn": ["description"], "value": throttles}


def throttle(description: str, condition: str, count: int, period: int) -> dict:
    """Keyed on the login. Without ``match`` every unauthenticated session would share one bucket,
    since Stalwart hashes an empty login too."""

    return {
        "enable": True,
        "description": description,
        "key": as_set(["authenticatedAs"]),
        "match": {"match": as_list([{"if": condition, "then": "true"}]), "else": "false"},
        "rate": {"count": count, "period": period},
    }


def usage_webhook_operation(owner: Document, server_doctype: str) -> dict:
    """The WebHook of a cluster's nodes or of a gateway, with the events Mailroom counts from that
    kind of server. Off until every running server of the plan has its Mailroom token, as the reload
    needs it. Telemetry being off does not switch it off: it bills."""

    webhook = {
        "enable": server_token.has_every_token(owner),
        "url": f"{public_url()}{USAGE_METHOD}",
        "level": "info",
        "events": as_set(SERVER_EVENTS[server_doctype]),
        "eventsPolicy": "include",
        "httpAuth": server_token.bearer_auth(),
        "httpHeaders": {HOOK_HEADER: "sending-usage"},
        "signatureKey": {"@type": "None"},
        "throttle": USAGE_THROTTLE_MS,
        "timeout": USAGE_TIMEOUT_MS,
        "discardAfter": USAGE_DISCARD_AFTER_MS,
        "lossy": False,
        "allowInvalidCerts": False,
    }
    return {
        "@type": "upsert",
        "object": "WebHook",
        "matchOn": ["httpHeaders"],
        "value": {"sending-usage": webhook},
    }


# --- after a push --------------------------------------------------------------------------------


def sync_send_limits(cluster: Document) -> None:
    """Leaves only the plan's throttles, one per limit and the submission rate: Stalwart's own
    defaults, the old backstop and those of deleted limits go. Stalwart adds its defaults again only
    on a start that finds no throttle. Then makes the keys match the accounts. Runs after the plan is applied and before the reload.

    On an external cluster only the throttles of deleted limits go: the others are its operator's."""

    client = cluster.get_client()
    wanted = {limit_description(limit) for limit in get_cluster_limits(cluster.name)} | {
        SUBMISSION_DESCRIPTION
    }
    stale = [
        item["id"]
        for item in client.objects("MtaInboundThrottle").get_all()
        if item.get("description") not in wanted
        and (not cluster.is_external or (item.get("description") or "").startswith(LIMIT_PREFIX))
    ]
    if stale:
        client.objects("MtaInboundThrottle").delete(stale)
    sync_limit_keys(cluster, client)


def sync_limit_keys(cluster: Document, client: StalwartClient) -> bool:
    """Makes the cluster's keys match its accounts' limits, and each account keep its key's id;
    True when it changed any key."""

    keys = get_limit_keys(client)
    default = frappe.db.get_value("Mail Send Limit", {"cluster": cluster.name, "is_default": 1})
    accounts = frappe.get_all(
        "Mail Account",
        {"cluster": cluster.name},
        ["name", "email", "send_limit", "daily_send_limit", "send_limit_key"],
    )
    wanted = {row.email: str(cint(row.daily_send_limit)) for row in accounts if row.send_limit != default}
    missing = {email: value for email, value in wanted.items() if email not in keys}
    moved = {
        email: value for email, value in wanted.items() if email in keys and keys[email]["value"] != value
    }
    extra = [key["id"] for email, key in keys.items() if email not in wanted]
    service = client.objects(LOOKUP_KEY)
    ids = {email: keys[email]["id"] for email in wanted if email in keys}
    for email, value in missing.items():
        ids[email] = service.create(limit_key(email, value))["id"]
    for email, value in moved.items():
        service.update(keys[email]["id"], {"value": value})
    if extra:
        service.delete(extra)
    for row in accounts:
        if (row.send_limit_key or None) != ids.get(row.email):
            frappe.db.set_value(
                "Mail Account", row.name, "send_limit_key", ids.get(row.email), update_modified=False
            )
    if not (missing or moved or extra):
        return False
    client.reload_lookup_stores()
    return True


# --- one account -----------------------------------------------------------------------------------


def ensure_throttle(cluster: Document, limit: Document) -> bool:
    """Creates the limit's throttle when the cluster lacks it, as before a first account takes the
    limit: a key with no throttle of its own would leave the account unlimited. True when it did."""

    client = cluster.get_client()
    description = limit_description(limit)
    if any(item.get("description") == description for item in client.objects("MtaInboundThrottle").get_all()):
        return False
    client.apply([throttles_operation({limit_ref(limit): limit_throttle(limit)})])
    client.reload_settings()
    return True


def set_send_limit(cluster: Document, email: str, limit: int | None, key_id: str | None) -> str | None:
    """Writes one account's key by the id the account keeps, and returns the key's id; None, for
    the cluster's default or a deleted account, removes it. Stalwart cannot find a key by its name,
    so only a removal without an id, for an account from before ids were kept, reads the namespace.
    Stalwart reads keys only when it reloads its lookup stores, which ``ReloadSettings`` does not do."""

    client = cluster.get_client()
    service = client.objects(LOOKUP_KEY)
    if limit:
        key_id = write_key(service, email, str(limit), key_id)
    else:
        key_id = key_id or (get_limit_keys(client).get(email) or {}).get("id")
        if not key_id:
            return None
        delete_key(service, key_id)
        key_id = None
    client.reload_lookup_stores()
    return key_id


def write_key(service, email: str, value: str, key_id: str | None) -> str:
    """Updates the key by its id. A key gone from Stalwart is created again; one already holding
    the address, whose id the account lost, is found from Stalwart's refusal and updated."""

    if key_id:
        try:
            service.update(key_id, {"value": value})
            return key_id
        except StalwartRejectedError as error:
            if error.error_type != "notFound":
                raise
    key_id, is_new = create_key(service, limit_key(email, value))
    if not is_new:
        service.update(key_id, {"value": value})
    return key_id


def get_limit_keys(client: StalwartClient) -> dict[str, dict]:
    """``{address: {id, value}}`` of the namespace's keys."""

    found = client.objects(LOOKUP_KEY).get_all(filter={"namespace": LIMIT_NAMESPACE})
    return {key["key"]: {"id": key["id"], "value": key.get("value")} for key in found}


def limit_key(email: str, value: str) -> dict:
    return {"namespace": LIMIT_NAMESPACE, "key": email, "value": value, "isGlobPattern": False}


def get_cluster_limits(cluster: str) -> list[dict]:
    return frappe.get_all(
        "Mail Send Limit", {"cluster": cluster}, ["daily_limit", "is_default"], order_by="daily_limit"
    )


def limit_description(limit: Document | dict) -> str:
    return f"{LIMIT_PREFIX}{cint(limit.daily_limit)}"


def limit_ref(limit: Document | dict) -> str:
    return f"send-limit-{cint(limit.daily_limit)}"
