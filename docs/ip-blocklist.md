# IP blocklist

Each Stalwart Node can refuse new connections from the networks a list names. The list is a URL in Mailroom Settings, **IP Blocklist URL**, that returns `{"message": ["192.0.2.0/24", "2001:db8::/32", ...]}`. A timer on the node loads it every five minutes into the node's own nftables table. A blank URL turns the blocklist off and removes it from the running nodes.

The URL is not a secret: it is written to a file every user of the node can read, and to the variables of each Server Job. Mailroom accepts only a lowercase `https://` URL.

Stalwart cannot do this by itself: its HTTP lists match exact strings, not networks, and its listeners only read its own `BlockedIp` objects.

The code is in `mailroom/mail_service/cluster/ip_blocklist.py` (the node files, the trusted networks, the install jobs and the run reports). The state on the forms is in `mailroom/mail_telemetry/status.py` and the alert in `mailroom/mail_telemetry/alerts.py`. The node script is `mailroom/provisioning/ip_blocklist/update_ip_blocklist.py`. The playbook is `mailroom/provisioning/playbooks/install-ip-blocklist.yml`, which `install-stalwart.yml` imports, so bootstrapping, configuring and upgrading a node run it too.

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

**Trusted Networks** in Mailroom Settings holds the addresses and networks that are never blocked, one per line: the Mailroom server and the Suite servers. Mailroom adds the addresses of the cluster's own nodes. A list can name wide networks, so fill it before the URL: without it, a listed Mailroom server loses the management API of every node on port 443, and saving warns about that. SSH stays open, so the setting can still be corrected.

An Egress Gateway gets no blocklist: only the cluster's nodes reach its relay ports.

## On the node

| File | Purpose |
| --- | --- |
| `/usr/local/lib/mailroom/update_ip_blocklist.py` | Fetches the list and loads it. Python standard library only |
| `/etc/mailroom/ip-blocklist.json` | The URL, the blocked ports, the trusted networks and where to report each run |
| `mailroom-ip-blocklist.service` and `.timer` | Run the script at boot and every five minutes. The service reads the node's Mailroom token from `/etc/stalwart/stalwart.env` |

The script replaces the table `inet mailroom_ip_blocklist` in one `nft` load, so a refresh leaves no moment without blocks. A table that is not there yet, on the first run and after a boot, is made by itself: nft 0.9.3 refuses to make and replace a table in one load. When nft 0.9.3 reports an interval overlap with the networks it is deleting, the script deletes the table in a load of its own and then makes it, with a moment without blocks between the two. The table has its own chain on the input hook and touches no other table, so a firewall of the server's own keeps its rules.

The playbook installs the `nftables` package, which Ubuntu 20.04 keeps in `universe`. The install does not enable the package's own `nftables.service`. Leave it so: it loads `/etc/nftables.conf`, which starts with `flush ruleset`.

| Failure | Result |
| --- | --- |
| The URL cannot be fetched, redirects to anything but `https://`, or answers with more than 16 MiB | The run fails and the blocks of the last good run stay |
| The answer is not `{"message": [...]}`, or an entry is not a network written as text: digits, hex letters, `.`, `:` and `/` only, with no host bits and no IPv6 scope | The same. One bad entry refuses the whole list |
| The list is empty, or covers a network wider than `/8` (IPv4) or `/16` (IPv6), in one entry or in entries that merge into one | The same: such a list is a mistake, not a block |
| No good run for a day | The blocks end. A node that cannot reach the list does not block forever |
| A reboot | The table is gone until the timer's first run, a minute or two after the network is up. Mailroom sees it only when that run fails |
| nft cannot reach the kernel | The run fails with `Unable to initialize Netlink socket: Protocol not supported` in the journal: the running kernel has no `nf_tables`. `modprobe nf_tables` says why. Seen on a virtual machine whose host starts it with a newer kernel than the modules on its disk, so `uname -r` is not in `/lib/modules`: installing that kernel's `linux-modules` package brings it back |
| nft refuses the ruleset | The run fails with the first lines of nft's answer in the journal. Seen only in test namespaces: nft 1.0.6 and older could not load a list of 7,000 networks without real root, as on a node that is an unprivileged container, while 1.0.9 could |

To see the state on a node:

```bash
journalctl -u mailroom-ip-blocklist -n 5
```

```bash
nft list chain inet mailroom_ip_blocklist incoming
```

The counters in the chain start from zero on every run.

## Monitoring

The script ends every run, good or failed, with a report to Mailroom: `POST mailroom.api.ip_blocklist.report` with the node's Mailroom token, which is taken whether **Enable Telemetry** is on or not. A good run sends the number of networks it blocks. A failed run sends its reason and whether the table of the last good run is still on the node. A report that cannot be sent never fails the run. Mailroom keeps the last report on the Stalwart Node, under **IP Blocklist**.

The node form shows one indicator, and the cluster form sums it over its nodes:

| Indicator | Meaning |
| --- | --- |
| Green, `6912 networks, 3 minutes ago` | A run loaded the list within **Silent After (Minutes)**, 30 by default |
| Orange, `old list, loaded 2 hours ago` | No good run within that time. The node still blocks the list of its last good run, until a day after it |
| Red, `not blocking` | The last good run is over a day old, or a failed run found no table, as after a boot, or no run ever loaded the list |
| Red, `never reported` | A running node sent no report, and none of its Server Jobs is waiting, running or ended within **Silent After (Minutes)** |
| Blue, `not reported yet` | The same, while such a job may still be installing the script |
| Orange, `still on the node` | The URL is blank and the node reported a run within **Silent After (Minutes)**: its blocklist was not removed |
| Gray, `off` or `node not running` | The URL is blank, or the node is not Provisioned, Active or Draining |

Every five minutes Mailroom opens an **IP Blocklist Failing** Server Alert for each Provisioned, Active or Draining node whose indicator is orange or red while the URL is set, and resolves it after the node's next good run. The alert's details say since when, whether the node still blocks and the last error, and they follow the node while the alert is open. **Server Alert Recipients** get a mail when it opens and when it resolves, not in between. A blocklist left on a node while the URL is blank shows on the form only.

A node whose files are older than the report never reports, so its alert opens: run **Install IP Blocklist** on it. An Egress Gateway has no blocklist, no indicator and no alert, and the report refuses its token.

## Roll-out

A new node gets the blocklist when it is provisioned. A change of **IP Blocklist URL** or **Trusted Networks** queues a Server Job on every Provisioned, Active and Draining node. **Install IP Blocklist** on a Stalwart Node queues the job for that node.

That job fails when the blocklist cannot be installed or loaded. A provisioning or upgrade job does not: the play runs before Stalwart is configured, so there every blocklist task that fails shows as Skipped with its error and the job still succeeds. Such a node shows `not blocking` or `never reported` and gets an alert. Its first load may run before `/etc/stalwart/stalwart.env` holds the token, so a new node's first report can come from the timer's next run. The timer is started before the first load, so a node whose files were written tries again every five minutes.

A node's trusted networks are written by its last job. After a node is added to a cluster, changes its address or leaves, the cluster's other nodes keep their old list until **Install IP Blocklist** runs on them. Mailroom sets up nothing that makes one node connect to another on the client ports, so this matters only for what else runs on a node's address.

A blank URL removes the blocklist from Provisioned, Active and Draining nodes. A node in another status keeps its timer and its blocks until it is provisioned again, and its form shows `still on the node` while it reports.

Mailroom knows a node's blocklist only by its reports. A node that cannot reach Mailroom looks like one whose runs fail, and a table that something else removed between two runs shows only at the next failed run. Nothing tests from outside that a listed address is refused.
