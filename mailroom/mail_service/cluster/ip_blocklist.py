"""The IP blocklist on each Stalwart Node: a timer loads the networks that Mailroom Settings' IP
Blocklist URL lists into the node's own nftables table, which drops their new connections to the
client ports. Mailroom renders the files and ``install-ip-blocklist.yml`` writes them, or removes
them while the URL is blank. The node's script reports each run, which Mailroom keeps on the node
for its form and the alerts (``mailroom.mail_telemetry.status``)."""

import ipaddress
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from mailroom.mail_service.cluster import server_token, telemetry
from mailroom.mailroom.doctype.server_job.server_job import create_server_job
from mailroom.utils import get_config

if TYPE_CHECKING:
    from frappe.model.document import Document

PLAYBOOK = "install-ip-blocklist.yml"
NODE_BUILDER = "mailroom.mail_service.cluster.bootstrap.build_node_variables"
SOURCE = Path(__file__).resolve().parents[2] / "provisioning" / "ip_blocklist" / "update_ip_blocklist.py"
SCRIPT_PATH = "/usr/local/lib/mailroom/update_ip_blocklist.py"
CONFIG_PATH = "/etc/mailroom/ip-blocklist.json"
UNIT = "mailroom-ip-blocklist"
REPORT_METHOD = "/api/v2/method/mailroom.api.ip_blocklist.report"
ERROR_LIMIT = 2000  # the script sends at most five lines of 300 characters
# Where people sign in. Port 25 stays open: a listed mail server would only see its mail time out.
BLOCKED_PORTS = (465, 587, 143, 993, 110, 995, 443, 4190)
SETTINGS = ("ip_blocklist_url", "ip_blocklist_trusted_networks")
# Digits, hex letters and the separators of an address. ip_network also takes any text after a %
# as an IPv6 scope, which a node cannot use and Ansible could read as a template.
NETWORK = re.compile(r"[0-9A-Fa-f:./]+")
JINJA = re.compile(r"\{[{%#]")

SERVICE = f"""[Unit]
Description=Block the networks of Mailroom's IP blocklist
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
EnvironmentFile=-/etc/stalwart/stalwart.env
ExecStart=/usr/bin/python3 {SCRIPT_PATH} {CONFIG_PATH}
TimeoutStartSec=90
NoNewPrivileges=yes
ProtectSystem=full
ProtectHome=read-only
PrivateTmp=yes
"""

TIMER = """[Unit]
Description=Update the blocked networks every 5 minutes

[Timer]
OnActiveSec=0
OnUnitActiveSec=5min
RandomizedDelaySec=1min

[Install]
WantedBy=timers.target
"""


def get_node_variables(cluster: Document) -> dict:
    """What install-ip-blocklist.yml needs. An Egress Gateway's variables lack
    ``install_ip_blocklist``: only the cluster's nodes reach its relay ports."""

    return {
        "install_ip_blocklist": bool(get_config("ip_blocklist_url")),
        "ip_blocklist_files": get_files(cluster),
        "ip_blocklist_unit": UNIT,
    }


def get_files(cluster: Document) -> dict[str, str]:
    """``{path: content}`` of every file the playbook writes, or deletes while the URL is blank.
    Ansible reads each as a template, and a template runs on the Mailroom server."""

    config = {
        "url": get_config("ip_blocklist_url") or "",
        "report_url": f"{telemetry.public_url()}{REPORT_METHOD}",
        "ports": list(BLOCKED_PORTS),
        "trusted": get_trusted_networks(cluster),
    }
    files = {
        SCRIPT_PATH: SOURCE.read_text(),
        CONFIG_PATH: json.dumps(config, indent=1) + "\n",
        f"/etc/systemd/system/{UNIT}.service": SERVICE,
        f"/etc/systemd/system/{UNIT}.timer": TIMER,
    }
    if any(JINJA.search(content) for content in files.values()):
        frappe.throw(_("The IP blocklist files cannot hold {{, {% or {#: Ansible reads them as a template."))
    return files


def get_trusted_networks(cluster: Document) -> list[str]:
    """Never blocked: the cluster's own nodes, and what Mailroom Settings names, such as the
    Mailroom and Suite servers."""

    nodes = frappe.get_all(
        "Stalwart Node",
        {"cluster": cluster.name, "status": ("!=", "Disabled")},
        ["ipv4_address", "ipv6_address"],
    )
    addresses = [ip for node in nodes for ip in (node.ipv4_address, node.ipv6_address) if ip]
    named = parse_networks(get_config("ip_blocklist_trusted_networks"))
    return sorted({*parse_networks(" ".join(addresses)), *named})


def parse_networks(text: str | None) -> list[str]:
    """Networks from text that holds one network or address a line; a bad one raises ValueError."""

    networks = []
    for line in (text or "").split():
        if not NETWORK.fullmatch(line):
            raise ValueError(f"{line!r} is not an address or a network")
        networks.append(str(ipaddress.ip_network(line)))
    return networks


def record_report(node: str, networks: int, error: str | None, has_table: bool) -> None:
    """What a node's script said about its last run. A run without an error loaded the list."""

    now = now_datetime()
    values = {
        "ip_blocklist_reported_at": now,
        "ip_blocklist_error": (error or "")[:ERROR_LIMIT] or None,
        "ip_blocklist_has_table": cint(bool(has_table)),
    }
    if not error:
        values.update({"ip_blocklist_loaded_at": now, "ip_blocklist_networks": cint(networks)})
    frappe.db.set_value("Stalwart Node", node, values, update_modified=False)


def install(node: Document) -> Document:
    """A Server Job that writes the node's blocklist files, or removes them while the URL is blank."""

    return create_server_job(
        node,
        PLAYBOOK,
        title=f"Install the IP blocklist on {node.hostname}",
        context={"node": node.name},
        variables_builder=NODE_BUILDER,
    )


def enqueue_install_on_every_node() -> None:
    """The URL or the trusted networks changed. In the background: it creates a job for each
    running node of the site."""

    frappe.enqueue(install_on_every_node, queue="long", enqueue_after_commit=True)


def install_on_every_node() -> list[str]:
    nodes = frappe.get_all(
        "Stalwart Node", {"status": ("in", server_token.RUNNING_STATUSES)}, pluck="name", order_by="name asc"
    )
    return [install(frappe.get_doc("Stalwart Node", name)).name for name in nodes]
