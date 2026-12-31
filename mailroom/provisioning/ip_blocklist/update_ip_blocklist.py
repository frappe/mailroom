"""Refuses new connections from the networks an IP blocklist names; mailroom-ip-blocklist.timer
runs it every five minutes. Installed by install-ip-blocklist.yml with the Python standard library
only, for Python 3.8 and later.

Only new inbound connections to the blocked ports are dropped, so the node still reaches every
address and gets its replies. A run that fails leaves the blocks of the last good run, which end a
day after it: a node that cannot reach the list does not block forever.

Ansible reads this file as a template, so it holds no doubled brace.
"""

import ipaddress
import json
import subprocess
import sys
import urllib.request

REQUEST_TIMEOUT_SECONDS = 20
MAX_RESPONSE_BYTES = 16 * 1024 * 1024  # a list of 7,000 networks is about 130 kB
# A wider network than these is a mistake in the list, not a block: the old blocks stay.
WIDEST_PREFIX = {4: 8, 6: 16}
TABLE = "inet mailroom_ip_blocklist"
DELETE_TABLE = "delete table inet mailroom_ip_blocklist\n"
# The table is the node's own, so the rules of ufw stay as they are, and it runs before them.
# nft 0.9.3 (Ubuntu 20.04) finds the sets only from "add rule", so the rules are not in the table.
RULESET = """table inet mailroom_ip_blocklist {
  set blocked4 { type ipv4_addr; flags interval, timeout; timeout 1d; }
  set blocked6 { type ipv6_addr; flags interval, timeout; timeout 1d; }
  set trusted4 { type ipv4_addr; flags interval; }
  set trusted6 { type ipv6_addr; flags interval; }
  chain incoming { type filter hook input priority -10; policy accept; }
}
add rule inet mailroom_ip_blocklist incoming iifname "lo" accept
add rule inet mailroom_ip_blocklist incoming ip saddr @trusted4 accept
add rule inet mailroom_ip_blocklist incoming ip6 saddr @trusted6 accept
add rule inet mailroom_ip_blocklist incoming ct state new tcp dport { PORTS } ip saddr @blocked4 counter drop
add rule inet mailroom_ip_blocklist incoming ct state new tcp dport { PORTS } ip6 saddr @blocked6 counter drop
"""


def main(config_path):
    with open(config_path) as file:
        config = json.load(file)
    blocked = parse_networks(fetch(config["url"]))
    for network in blocked:
        if network.prefixlen < WIDEST_PREFIX[network.version]:
            sys.exit(f"The list holds {network}, which is too wide. The old blocks stay")
    if not blocked:
        sys.exit("The list is empty. The old blocks stay")
    error = replace_table(get_ruleset(blocked, parse_networks(config["trusted"]), config["ports"]))
    if error:
        sys.exit(error)
    print(f"Blocking {len(blocked)} networks")


def fetch(url):
    if not url.startswith("https://"):
        sys.exit("The IP blocklist URL must start with https://")
    request = urllib.request.Request(url, headers={"User-Agent": "mailroom-ip-blocklist"})
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
        if not response.geturl().startswith("https://"):
            sys.exit("The IP blocklist URL redirects away from https://. The old blocks stay")
        body = response.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        sys.exit("The list is too large. The old blocks stay")
    listed = json.loads(body)["message"]
    if not isinstance(listed, list):
        sys.exit("The list is not a JSON list. The old blocks stay")
    return listed


def parse_networks(values):
    """A bad entry raises here, before it reaches nft: only text is read as a network, since a
    number is an address to ``ip_network``. Networks that overlap are merged: nft refuses them in
    one set."""

    networks = [ipaddress.ip_network(str(value)) for value in values]
    return [
        network
        for version in (4, 6)
        for network in ipaddress.collapse_addresses(n for n in networks if n.version == version)
    ]


def get_ruleset(blocked, trusted, ports):
    ruleset = RULESET.replace("PORTS", ", ".join(str(int(port)) for port in ports))
    for name, networks in (("blocked", blocked), ("trusted", trusted)):
        for version in (4, 6):
            elements = ", ".join(str(network) for network in networks if network.version == version)
            if elements:
                ruleset += (
                    f"add element inet mailroom_ip_blocklist {name}{version} " + "{ " + elements + " }\n"
                )
    return ruleset


def replace_table(ruleset):
    """nft loads all of a ruleset or nothing, so the old blocks stay after an error.

    The table is deleted and made again in one load, so there is no moment without blocks:
    Linux 5.4 keeps removed networks when a set is flushed and filled at once. A table that is
    not there yet, as on the first run and after a boot, is made by itself: nft 0.9.3 refuses to
    make, delete and make a table in one load.
    """

    if not has_table():
        return load(ruleset)
    error = load(DELETE_TABLE + ruleset)
    # nft 0.9.3 can compare the new networks with the ones it deletes. Then they go first.
    if "interval overlaps" in error:
        load(DELETE_TABLE)
        error = load(ruleset)
    return error


def has_table():
    tables = subprocess.run(["nft", "list", "tables"], check=True, encoding="utf-8", stdout=subprocess.PIPE)
    return "table " + TABLE in tables.stdout.splitlines()


def load(ruleset):
    result = subprocess.run(["nft", "-f", "-"], input=ruleset, encoding="utf-8", stderr=subprocess.PIPE)
    return result.stderr if result.returncode else ""


if __name__ == "__main__":
    main(sys.argv[1])
