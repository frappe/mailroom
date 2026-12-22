"""What clusters, gateways and servers still hold under the names Suite Cloud gave them. A plan
matches its objects by name, so it creates them again under Mailroom's and leaves the old ones.

Remove this module once every cluster and gateway was synced and every API key rotated.
"""

from typing import TYPE_CHECKING

from mailroom.mail_service.cluster.plan import DISABLED_ROLE_DESCRIPTION

if TYPE_CHECKING:
    from mailroom.mail_service.stalwart.client import StalwartClient

API_KEY_DESCRIPTION = "suite-cloud"
ROLE_DESCRIPTION = "suite-disabled"
DNS_SERVER_PREFIX = "suite-cloud-"
HOOK_HEADERS = {"X-Suite-Cloud-Hook", "X-Suite-Cloud-Stream"}
LOOKUP_NAMESPACES = {
    "MemoryLookupKeyValue": "suite-cloud-send-limit",
    "MemoryLookupKey": "suite-cloud-outbound-scan-exempt",
}


def rename_disabled_role(client: StalwartClient) -> None:
    """Before the role is created or looked up. It keeps its id, so the disabled accounts keep it."""

    roles = {role.get("description"): role["id"] for role in client.roles.get_all()}
    if ROLE_DESCRIPTION in roles and DISABLED_ROLE_DESCRIPTION not in roles:
        client.roles.update(roles[ROLE_DESCRIPTION], {"description": DISABLED_ROLE_DESCRIPTION})


def delete_hooks(client: StalwartClient) -> None:
    """Before the reload: the old WebHooks name a token variable that servers no longer get, and a
    reload that names a missing variable fails. MtaHook is the sending-limit hook of earlier releases."""

    for object_type in ("WebHook", "MtaHook"):
        service = client.objects(object_type)
        old = [hook["id"] for hook in service.get_all() if HOOK_HEADERS & set(hook.get("httpHeaders") or {})]
        if old:
            service.delete(old)


def delete_unused(client: StalwartClient) -> None:
    """After the reload: until then the live throttles and milter read the old keys, and the domain
    uses the old DNS server."""

    service = client.objects("DnsServer")
    old = [
        server["id"]
        for server in service.get_all()
        if (server.get("description") or "").startswith(DNS_SERVER_PREFIX)
    ]
    if old:
        service.delete(old)
    if delete_lookup_keys(client):
        client.reload_lookup_stores()


def delete_lookup_keys(client: StalwartClient) -> bool:
    """True when it deleted any."""

    deleted = False
    for object_type, namespace in LOOKUP_NAMESPACES.items():
        service = client.objects(object_type)
        if old := [key["id"] for key in service.get_all(filter={"namespace": namespace})]:
            service.delete(old)
            deleted = True
    return deleted
