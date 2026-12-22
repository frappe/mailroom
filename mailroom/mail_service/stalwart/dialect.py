"""Names that differ between Stalwart releases.

Mailroom writes every payload with the newest names: 1.0's, and the relay ``auth`` object of 1.2.2.
An older server gets them renamed back, and its answers are renamed forward, so the rest of
Mailroom reads one set of names. Taken from the
schema each release ships (``resources/schema/schema.json.gz`` at its tag), limited to what
Mailroom writes or reads.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

import frappe
from frappe import _

from mailroom.utils import get_config, is_older_version

if TYPE_CHECKING:
    from frappe.model.document import Document

FIRST_V1_VERSION = "v1.0.0"
# A relay route's credentials are one ``auth`` object from here on, two properties before.
RELAY_AUTH_VERSION = "v1.2.2"

# The events Mailroom's WebHooks list that only one release line has; each server gets the rest.
V0_ONLY_EVENTS = frozenset({"arc.sealer-not-found", "dns.build-error", "store.cache-entry-too-large"})
V1_ONLY_EVENTS = frozenset(
    {
        "ai.breaker-open",
        "cache.swap-error",
        "dkim2.signing-failed",
        "http.x-forwarded-invalid",
        "limit.memory-budget",
        "scim.bulk-aborted",
        "scim.rollback-failed",
        "task-manager.task-stalled",
        "telemetry.events-dropped",
    }
)
# Properties Mailroom writes that a 1.0 server lacks: MySQL there has an idle timeout, no connect one.
V1_DROPPED = {"MySql": frozenset({"connectTimeout"})}
# Properties a 0.16 server sets itself and refuses to be sent, by object.
V0_DROPPED = {"AcmeProvider": frozenset({"description"})}


@dataclass(frozen=True)
class Renames:
    """From one release's names to another's.

    ``objects`` renames the top-level properties of an object type, ``items`` the properties of the
    items of one of its lists (``{"0": item, ...}``), and ``variants`` the properties of any object
    whose ``@type`` it names, wherever that object sits: a store inside Bootstrap, a region inside
    a store.
    """

    objects: dict[str, dict[str, str]]
    items: dict[tuple[str, str], dict[str, str]]
    variants: dict[str, dict[str, str]]

    def reversed(self) -> Renames:
        return Renames(
            objects={type: invert(names) for type, names in self.objects.items()},
            items={
                (type, self.objects.get(type, {}).get(key, key)): invert(names)
                for (type, key), names in self.items.items()
            },
            variants={variant: invert(names) for variant, names in self.variants.items()},
        )

    def apply(self, object_type: str, payload: dict, variant: str | None = None) -> dict:
        """``payload`` renamed; ``variant`` is the object's ``@type`` when a patch leaves it out."""

        names = self.objects.get(object_type, {})
        renamed = {}
        for key, value in payload.items():
            if (item_names := self.items.get((object_type, key))) and isinstance(value, dict):
                value = {index: rename(item, item_names) for index, item in value.items()}
            renamed[names.get(key, key)] = self.apply_variants(value)
        return rename(renamed, self.variants.get(renamed.get("@type") or variant, {}))

    def apply_variants(self, value):
        if isinstance(value, list):
            return [self.apply_variants(item) for item in value]
        if not isinstance(value, dict):
            return value
        value = rename(value, self.variants.get(value.get("@type"), {}))
        return {key: self.apply_variants(item) for key, item in value.items()}


def invert(names: dict[str, str]) -> dict[str, str]:
    return {old: new for new, old in names.items()}


def rename(value, names: dict[str, str]):
    if not isinstance(value, dict) or not names:
        return value
    return {names.get(key, key): item for key, item in value.items()}


STORE_TIMEOUT = {"connectTimeout": "timeout"}

# 1.0 names to 0.16 names.
V0_NAMES = Renames(
    objects={
        "Bootstrap": {"defaultHostname": "serverHostname"},
        "Domain": {"enable": "isEnabled"},
        "MtaConnectionStrategy": {"localIps": "sourceIps"},
        "MtaMilter": {
            "host": "hostname",
            "connectTimeout": "timeoutConnect",
            "commandTimeout": "timeoutCommand",
            "dataTimeout": "timeoutData",
        },
        "NetworkListener": {"implicitTls": "tlsImplicit"},
    },
    items={
        ("Account", "aliases"): {"enable": "enabled"},
        ("MailingList", "aliases"): {"enable": "enabled"},
        ("MtaConnectionStrategy", "localIps"): {"localIp": "sourceIp"},
    },
    variants={
        "Relay": {"host": "address"},  # MtaRoute
        "Http": {"url": "endpoint"},  # Metrics.openTelemetry
        "Route53": {"secretKey": "secretAccessKey"},
        "Godaddy": {"apiKeyId": "apiKey"},
        "PostgreSql": STORE_TIMEOUT,
        "MySql": STORE_TIMEOUT,
        "Redis": STORE_TIMEOUT,
        "RedisCluster": STORE_TIMEOUT,
        "RedisSentinel": STORE_TIMEOUT,
        "Meilisearch": {"maxPolls": "maxRetries"},
        "S3": {"accessKeyId": "accessKey"},
        "Custom": {"url": "customEndpoint", "region": "customRegion"},  # an S3 store's region
    },
)
V1_NAMES = V0_NAMES.reversed()


class Dialect:
    """What one Stalwart release calls the objects Mailroom writes."""

    def __init__(self, version: str) -> None:
        self.version = version

    @classmethod
    def pinned(cls) -> Dialect:
        """The release Mailroom Settings, or the app, installs."""

        return cls(get_config("stalwart_version"))

    @property
    def is_v0(self) -> bool:
        return is_older_version(self.version, FIRST_V1_VERSION)

    @property
    def is_cluster_node_destroyable(self) -> bool:
        """1.0 keeps its node registry read-only: a lease ends on its own."""

        return self.is_v0

    @property
    def has_relay_auth_object(self) -> bool:
        return not is_older_version(self.version, RELAY_AUTH_VERSION)

    def to_server(self, object_type: str, payload: dict, variant: str | None = None) -> dict:
        if object_type == "WebHook" and "events" in payload:
            unknown = V1_ONLY_EVENTS if self.is_v0 else V0_ONLY_EVENTS
            payload = {
                **payload,
                "events": {e: on for e, on in payload["events"].items() if e not in unknown},
            }
        if is_relay(object_type, payload, variant) and not self.has_relay_auth_object:
            payload = flat_relay_auth(payload)
        if self.is_v0:
            dropped = V0_DROPPED.get(object_type, frozenset())
            payload = {key: item for key, item in payload.items() if key not in dropped}
            return V0_NAMES.apply(object_type, payload, variant)
        return drop_v1_missing(payload, variant)

    def from_server(self, object_type: str, obj: dict) -> dict:
        if is_relay(object_type, obj) and not self.has_relay_auth_object:
            obj = nested_relay_auth(obj)
        return V1_NAMES.apply(object_type, obj) if self.is_v0 else obj

    def as_held(self, object_type: str, payload: dict) -> dict:
        """``payload`` as this server keeps it, in 1.0 names: without what its release lacks, so a
        comparison with what it answers finds no difference there."""

        return self.from_server(object_type, self.to_server(object_type, payload))

    def property_names(self, object_type: str, names: list[str] | None) -> list[str] | None:
        if not (names and self.is_v0):
            return names
        renamed = V0_NAMES.objects.get(object_type, {})
        return [renamed.get(name, name) for name in names]

    def plan_to_server(self, plan: list[dict]) -> list[dict]:
        """A stalwart-cli plan in this release's names."""

        return [self.operation_to_server(operation) for operation in plan]

    def operation_to_server(self, operation: dict) -> dict:
        object_type = operation["object"]
        operation = dict(operation)
        if operation["@type"] in ("upsert", "create"):
            operation["value"] = {
                ref: self.to_server(object_type, value) for ref, value in operation["value"].items()
            }
            if "matchOn" in operation:
                operation["matchOn"] = self.property_names(object_type, operation["matchOn"])
        elif operation["@type"] == "update":
            operation["value"] = self.to_server(object_type, operation["value"])
        return operation


def is_relay(object_type: str, payload: dict, variant: str | None = None) -> bool:
    return object_type == "MtaRoute" and (payload.get("@type") or variant) == "Relay"


def flat_relay_auth(payload: dict) -> dict:
    """A relay route's ``auth`` as the ``authUsername`` and ``authSecret`` of releases before 1.2.2."""

    if "auth" not in payload:
        return payload
    payload = dict(payload)
    auth = payload.pop("auth") or {}
    if auth.get("@type") == "Basic":
        payload.update(authUsername=auth.get("username"), authSecret=auth.get("secret"))
    return payload


def nested_relay_auth(obj: dict) -> dict:
    if "authUsername" not in obj and "authSecret" not in obj:
        return obj
    obj = dict(obj)
    username, secret = obj.pop("authUsername", None), obj.pop("authSecret", None)
    if username is None and secret is None:
        obj["auth"] = {"@type": "None"}
    else:
        obj["auth"] = {"@type": "Basic", "username": username, "secret": secret}
    return obj


def drop_v1_missing(value, variant: str | None = None):
    if isinstance(value, list):
        return [drop_v1_missing(item) for item in value]
    if not isinstance(value, dict):
        return value
    missing = V1_DROPPED.get(value.get("@type") or variant, frozenset())
    return {key: drop_v1_missing(item) for key, item in value.items() if key not in missing}


def get_dialect(target: Document | None = None) -> Dialect:
    """The dialect of a cluster or gateway's release; the pinned release when it names none."""

    version = target.get("stalwart_version") if target else None
    return Dialect(version) if version else Dialect.pinned()


def assert_same_store_layout(doc: Document) -> None:
    """Refuses to move a cluster or gateway between 0.16 and 1.0 once it left Pending. The two lay
    the data store out differently: a server crosses only through stalwart-migrate, never by
    swapping the binary. A Pending one has no store yet, so it may take either."""

    before = doc.get_doc_before_save()
    if not before or before.status == "Pending":
        return
    old, new = before.stalwart_version, doc.stalwart_version
    if old and new and Dialect(old).is_v0 != Dialect(new).is_v0:
        frappe.throw(
            _(
                "Stalwart {0} cannot open the data store of {1}. Moving across 1.0 needs the data "
                "migrated with stalwart-migrate, which Mailroom does not run yet."
            ).format(new, old)
        )
