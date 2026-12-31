# IP blocklist

Each Stalwart Node can refuse new connections from the networks a list names. The list is a URL in Mailroom Settings, **IP Blocklist URL**, that returns `{"message": ["192.0.2.0/24", "2001:db8::/32", ...]}`. A timer on the node loads it every five minutes into the node's own nftables table. A blank URL turns the blocklist off and removes it from the nodes.

Stalwart cannot do this by itself: its HTTP lists match exact strings, not networks, and its listeners only read its own `BlockedIp` objects.

The code is in `mailroom/mail_service/cluster/ip_blocklist.py` (the node files, the trusted networks and the install jobs). The node script is `mailroom/provisioning/ip_blocklist/update_ip_blocklist.py`. The playbook is `mailroom/provisioning/playbooks/install-ip-blocklist.yml`, which `install-stalwart.yml` imports, so bootstrapping, configuring and upgrading a node run it too.

## What is blocked

| Traffic | Result |
| --- | --- |
| A new connection from a listed network to port 465, 587, 143, 993, 110, 995, 443 or 4190 | Dropped. The client sees a timeout |
| A connection that was open before its network was listed | Stays open until it closes: only new connections are matched |
| A new connection from a listed network to port 25 | Accepted. A firewall cannot answer with an SMTP error, so a listed mail server would only see its mail time out and bounce days later |
| A connection from a trusted network | Accepted, whatever the list says |
| A connection the node opens to a listed address, and its replies | Accepted. The node still delivers to every address |
| SSH | Accepted. The list cannot lock Mailroom out of a node |

The blocked ports are `BLOCKED_PORTS` in `ip_blocklist.py`: the ports a node opens, without 25.

**Trusted Networks** in Mailroom Settings holds the addresses and networks that are never blocked, one per line: the Mailroom server and the Suite servers. Mailroom adds the addresses of the cluster's own nodes.

An Egress Gateway gets no blocklist: only the cluster's nodes reach its relay ports.

## On the node

| File | Purpose |
| --- | --- |
| `/usr/local/lib/mailroom/update_ip_blocklist.py` | Fetches the list and loads it. Python standard library only |
| `/etc/mailroom/ip-blocklist.json` | The URL, the blocked ports and the trusted networks |
| `mailroom-ip-blocklist.service` and `.timer` | Run the script at boot and every five minutes |

The script replaces the table `inet mailroom_ip_blocklist` in one `nft` load, so there is no moment without blocks. The table has its own chain on the input hook, before ufw's rules, and ufw's rules stay as they are.

| Failure | Result |
| --- | --- |
| The URL cannot be fetched, redirects away from HTTPS, or answers with more than 16 MiB | The run fails and the blocks of the last good run stay |
| The answer is not `{"message": [...]}`, or an entry is not a network written as text | The same. One bad entry refuses the whole list |
| The list is empty, or holds a network wider than `/8` (IPv4) or `/16` (IPv6) | The same: such a list is a mistake, not a block |
| No good run for a day | The blocks end. A node that cannot reach the list does not block forever |
| A reboot | The table is gone until the timer's first run, seconds after the network is up |

To see the state on a node:

```bash
journalctl -u mailroom-ip-blocklist -n 5
```

```bash
nft list chain inet mailroom_ip_blocklist incoming
```

The counters in the chain start from zero on every run.

## Roll-out

A new node gets the blocklist when it is provisioned. A change of **IP Blocklist URL** or **Trusted Networks** queues a Server Job on every Provisioned, Active and Draining node. **Install IP Blocklist** on a Stalwart Node queues the job for that node.

That job fails when the node cannot load the list. A provisioning or upgrade job does not: its **Load the IP blocklist** task shows as Skipped with the error, the job goes on, and the timer tries again every five minutes.

A node's trusted networks are written by its last job. After a node is added to a cluster, run **Install IP Blocklist** on the cluster's other nodes if they should trust it.

Mailroom does not watch the timer. A node whose runs keep failing stops blocking after a day, and only its journal says so.
