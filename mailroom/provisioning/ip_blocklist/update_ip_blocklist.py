"""Refuses new connections from the networks an IP blocklist names; mailroom-ip-blocklist.timer
runs it every five minutes. Installed by install-ip-blocklist.yml with the Python standard library
only, for Python 3.8 and later.

Only new inbound connections to the blocked ports are dropped, so the node still reaches every
address and gets its replies. A run that fails leaves the blocks of the last good run, which end a
day after it: a node that cannot reach the list does not block forever. Each run, good or failed,
is reported to Mailroom, which shows it on the node's form and alerts when the good runs stop.

Ansible reads this file as a template, so it holds no doubled brace.
"""

import ipaddress
import json
import os
import re
import subprocess
import sys
import urllib.request

REQUEST_TIMEOUT_SECONDS = 20
REPORT_TIMEOUT_SECONDS = 10
MAX_RESPONSE_BYTES = 16 * 1024 * 1024  # a list of 7,000 networks is about 130 kB
MAX_ERROR_LINES = 5  # nft repeats the line it refuses, and a line of networks is about 100 kB
MAX_ERROR_LINE_LENGTH = 300
# Digits, hex letters and the separators of an address. ip_network also takes a number as an
# address and, from Python 3.9 on, any text after a % as an IPv6 scope.
NETWORK = re.compile(r"[0-9A-Fa-f:./]+")
# A wider network than these, listed or merged from what is listed, is a mistake in the list and
# not a block: the old blocks stay.
WIDEST_PREFIX = {4: 8, 6: 16}
TABLE = "inet mailroom_ip_blocklist"
DELETE_TABLE = "delete table inet mailroom_ip_blocklist\n"
# The table is the node's own, so any other firewall's rules stay as they are, and it runs first.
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
    try:
        blocked = update(config)
    except (Exception, SystemExit) as failure:
        report(config, error=describe(failure))
        raise
    report(config, networks=blocked)
    print(f"Blocking {blocked} networks")


def update(config):
    """Loads the list and returns the number of networks it blocks."""

    blocked = merge(parse_networks(fetch(config["url"])))
    if not blocked:
        sys.exit("The list is empty. The old blocks stay")
    for network in blocked:
        if network.prefixlen < WIDEST_PREFIX[network.version]:
            sys.exit(f"The list covers {network}, which is too wide. The old blocks stay")
    trusted = merge(parse_networks(config["trusted"]))
    error = replace_table(get_ruleset(blocked, trusted, config["ports"]))
    if error:
        sys.exit(shorten(error))
    return len(blocked)


def describe(failure):
    """A failed run's reason: what sys.exit was given, or the exception with its type."""

    if isinstance(failure, SystemExit):
        return str(failure.code)
    return shorten(f"{type(failure).__name__}: {failure}")


def report(config, networks=0, error=""):
    """Tells Mailroom how the run went and, after a failed one, whether the table of the last
    good run is still there. A report that cannot be sent never fails the run."""

    url, token = config.get("report_url"), os.environ.get("MAILROOM_TOKEN")
    if not (url and token):
        return
    try:
        blocking = not error or has_table()
    except (Exception, SystemExit):  # nft cannot list the tables, or is not installed
        blocking = False
    body = json.dumps({"networks": networks, "error": error, "has_table": blocking}).encode()
    headers = {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        "User-Agent": "mailroom-ip-blocklist",
    }
    request = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with urllib.request.build_opener(HttpsRedirects).open(request, timeout=REPORT_TIMEOUT_SECONDS):
            pass
    except Exception as problem:
        print(f"Mailroom did not take the report: {problem}", file=sys.stderr)


class HttpsRedirects(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to another https:// URL. urllib raises any other as an HTTPError."""

    def redirect_request(self, request, response, code, message, headers, new_url):
        if not new_url.startswith("https://"):
            return None
        return super().redirect_request(request, response, code, message, headers, new_url)


def fetch(url):
    if not url.startswith("https://"):
        sys.exit("The IP blocklist URL must start with https://")
    request = urllib.request.Request(url, headers={"User-Agent": "mailroom-ip-blocklist"})
    opener = urllib.request.build_opener(HttpsRedirects)
    with opener.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
        body = response.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        sys.exit("The list is too large. The old blocks stay")
    listed = json.loads(body)["message"]
    if not isinstance(listed, list):
        sys.exit("The list is not a JSON list. The old blocks stay")
    return listed


def parse_networks(values):
    """A bad entry raises here, so nothing but networks reaches nft."""

    networks = []
    for value in values:
        if not isinstance(value, str) or not NETWORK.fullmatch(value):
            raise ValueError(f"{value!r} is not a network")
        networks.append(ipaddress.ip_network(value))
    return networks


def merge(networks):
    """Networks that overlap or touch become one: nft refuses overlapping ones in one set."""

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


def shorten(error):
    return "\n".join(line[:MAX_ERROR_LINE_LENGTH] for line in error.splitlines()[:MAX_ERROR_LINES])


def has_table():
    tables = subprocess.run(["nft", "list", "tables"], encoding="utf-8", capture_output=True)
    if tables.returncode:
        sys.exit(shorten(tables.stderr) or f"nft list tables failed with status {tables.returncode}")
    return "table " + TABLE in tables.stdout.splitlines()


def load(ruleset):
    result = subprocess.run(["nft", "-f", "-"], input=ruleset, encoding="utf-8", stderr=subprocess.PIPE)
    return result.stderr if result.returncode else ""


if __name__ == "__main__":
    main(sys.argv[1])
