# Outbound spam scan

Mailroom scans each message that a signed-in Mail Account sends, before Stalwart queues it. A message that scores as spam is refused while the client is still connected. The scan is on for every Mail Account. A System Manager can turn it off for one trusted account with **Skip Outbound Spam Scan**. Inbound mail is not affected: Stalwart's built-in spam filter scans it, as before.

An [external cluster](../README.md#an-external-cluster) has no scan: Rspamd runs on the nodes Mailroom installs, and it has none. Its plan holds no milter, and **Skip Outbound Spam Scan** is refused for its accounts.

Stalwart's built-in filter never scores a signed-in sender, whatever `MtaStageData.enableSpamFilter` says (`spam_classify` in `crates/smtp/src/inbound/spam.rs`). So each node runs Rspamd as a milter on `127.0.0.1:11332`.

The code is in `mailroom/mail_service/cluster/outbound_scan.py` (the milter and the trusted accounts), `mailroom/mail_service/cluster/rspamd.py` (the node files and the install state of each node) and `mailroom/mail_telemetry/outbound_scans.py` (the scan records). The scan recorder and its shipper are in `mailroom/provisioning/rspamd/`. The playbook is `mailroom/provisioning/playbooks/install-rspamd.yml`.

## Request flow

1. A Mail Account signs in over SMTP submission, or sends with JMAP. A JMAP `EmailSubmission/set` opens a local SMTP session, so it takes the same path.
2. At RCPT, the [sending-limit throttles](sending-limits.md) count each recipient.
3. At DATA, Stalwart evaluates the milter's `enable` expression. It is true for a signed-in session whose login is not a key of the `mailroom-outbound-scan-exempt` namespace.
4. Stalwart connects to `127.0.0.1:11332` and sends the session and the message, with `{auth_authen}` set to the login.
5. Rspamd scans the message with the outbound profile. It answers `accept`, or `554 5.7.1` when the score reaches the reject score. The refusal names the score, the reject score and the three rules that added the most, each with its description.
6. On accept, Stalwart signs and queues the message. On a refusal, Stalwart sends the reply to the client and drops the message.
7. If the scan fails, Stalwart defers the message with a `451`, and the client tries again later. No signed-in sender's mail leaves without the scan, except a trusted account's (see [Scan failure](#scan-failure)).

| Client | Refused message |
| --- | --- |
| SMTP | `554 5.7.1 Message refused as spam: score 21.50, limit 15. Top rules: URIBL_BLACK (+7.50): A domain in the message body is in the URIBL blacklist; ... Contact your administrator if this is wrong.` The client shows its send error and keeps the message |
| JMAP | `EmailSubmission/set` returns `notCreated` with `type: forbiddenToSend` and `description: Server rejected DATA: 554 5.7.1 ...`. The draft stays in Drafts. A JMAP client must show `description` |

## Scan failure

| Failure | Reply |
| --- | --- |
| The scan takes longer than `task_timeout` (8 s), such as slow blocklist lookups under load | `soft_reject_on_timeout` makes Rspamd defer the message. `MAILROOM_REJECT_REPLY` sets the reply: `451 4.7.1 Message not accepted: the spam check could not finish in time. Send it again in a few minutes. If this keeps happening, contact your administrator.` A message that reached the reject score before the timeout is still refused |
| Rspamd is down, cannot be reached, or does not answer within `timeoutData` (12 s) | `tempFailOnError` makes Stalwart defer the message with its own fixed reply, `451 4.3.5 Unable to accept message at this time.` Stalwart has no setting for this text. `milter.io-error` or `milter.timeout` shows on the warnings stream |

An SMTP client keeps the message and shows the send error. A JMAP `EmailSubmission/set` returns `notCreated` with `description: Server rejected DATA: 451 ...`. The deferral applies in Observe too: Observe refuses nothing, but it still scans every message.

## Refusal reply

The idempotent symbol `MAILROOM_REJECT_REPLY` in `rspamd.local.lua` runs after the score. When the action is `reject`, it sets `smtp_message`, and the milter sends it instead of the proxy's `reject_message`. The reply holds the score, the reject score and the three rules with the highest positive score, highest first, each with its score and its Rspamd description. A description is cut at 80 characters and holds printable ASCII only, so the reply stays under the 512 bytes of an SMTP reply line. A rule without a description shows only its name and score. A refusal without a positive rule, such as GTUBE, shows only the score and the reject score. The proxy's `reject_message` is the reply when the symbol sets none.

## Settings

The **Outbound Spam Scan** section is on the Stalwart tab of Mailroom Settings.

| Field | Default | Purpose |
| --- | --- | --- |
| **Outbound Spam Scan Mode** | Enforce | Off: no scan. Observe: scan and log the score, refuse nothing. Enforce: refuse at the reject score |
| **Outbound Spam Scan Reject Score** | 15 | The Rspamd score at which Enforce refuses a message. Observe refuses nothing and counts the messages at or over it on the dashboard. It must be above 0 in Observe and Enforce |
| **Rspamd Version** | blank | The package version to install. Blank installs the current stable release |

A change from Off to another mode, or back, changes only the cluster plan. Mailroom queues a push to each Active cluster. A change between Observe and Enforce, or of the reject score in Enforce, changes the Rspamd files. Run **Install Outbound Scanners** on each cluster to apply it. The cluster form lists each running node whose files do not match the current settings.

## Stalwart config

The cluster plan holds one operation, from `outbound_scan.cluster_operations()`:

| Operation | Purpose |
| --- | --- |
| `upsert` MtaMilter `outbound-scan` | `127.0.0.1:11332`, `stages: data`, `tempFailOnError: true`, `timeoutConnect: 1000`, `timeoutCommand: 5000`, `timeoutData: 12000`, `protocolVersion: v6`. MtaMilter has no description, so the plan matches it on `hostname` and `port` |

`enable` stays off while the mode is Off, or while a Provisioned, Active or Draining node of the cluster lacks **Outbound Scanner Installed**. MtaMilter is not one of the objects Stalwart provisions itself, so the recovery plan carries it too, switched off. `timeoutData` is longer than Rspamd's `task_timeout` (8 s), so Rspamd sends its clear reply before Stalwart gives up. `timeoutData` is the wait for each read of Rspamd's answer. Only the DATA stage is used: Stalwart opens a new milter connection for each stage and replays the session on it.

## Trusted accounts

Mail Account owns **Skip Outbound Spam Scan** (`skip_outbound_scan`). It is at permlevel 1: only a System Manager can read or set it. The tenant API does not take it and `to_api()` does not return it.

Stalwart holds a copy as Memory Lookup Keys:

```json
{"namespace": "mailroom-outbound-scan-exempt", "key": "jane@acme.example", "isGlobPattern": false}
```

| Event | Call |
| --- | --- |
| Insert with the field set | `set_exempt(cluster, email, True, key_id)` |
| Update that changes the field | `set_exempt(cluster, email, value, key_id)`, before the other changes go to the cluster |
| Delete with the field set | `set_exempt(cluster, email, False, key_id)` |

Stalwart cannot find a key by its name, so Mail Account keeps its key's id in **Outbound Scan Key**, and `set_exempt` returns it. Adding creates the key; a key already holding the address is found from Stalwart's `primaryKeyViolation`, which names it. Removing deletes by the id, and reads the namespace only for an account from before ids were kept. Each call runs in the request and runs `ReloadLookupStores` after a change. `ReloadSettings` does not rebuild the lookup stores, so a key without it has no effect. A failure raises, and the save rolls back. Each config push ends with `sync_exempt_accounts()`, which reads the namespace with a `namespace` query filter, creates the missing keys, deletes the extra ones, records each account's key id, and reloads only when it changed a key. This repairs a key that a failed call or a hand edit left wrong.

## Rspamd on each node

`install-stalwart.yml` imports `install-rspamd.yml`, so provisioning (`bootstrap-cluster.yml`, `configure-node.yml`) and `upgrade-stalwart.yml` install Rspamd too. Only a Stalwart Node's variables set `install_rspamd`. An Egress Gateway skips the play: it relays mail that a node scanned already.

The playbook adds the `rspamd.com/apt-stable` repository (the Ubuntu package is old and unsupported), installs `rspamd` (pinned to **Rspamd Version** when set), removes every Rspamd file it does not write, writes the files below, runs `rspamadm configtest`, starts Rspamd or reloads it on a change, waits for port 11332, and starts `mailroom-scans.timer`. Rspamd listens on loopback only, so the firewall does not change. It resolves through the node's Unbound. Without an **Outbound Scan Store** it runs without Redis, so Bayes, neural, rate limits, replies, fuzzy hashes and the stored history are off (see [Shared Redis](#shared-redis)).

Mailroom owns the node's Rspamd configuration. The playbook deletes each file in `/etc/rspamd/local.d/` and `/etc/rspamd/override.d/` that it does not write, except the `*.example` files, and `/etc/rspamd/rspamd.conf.local`, `rspamd.conf.local.override` and `rspamd.conf.override`. A hand edit on a node is removed by the next install. Before this, a hand-made `actions.conf` (every threshold at 1000) and an `rspamd.conf.override` (the settings from a remote map) on the test node let a message with a score of 16.41 through in Enforce.

The files up to `arc.conf` are in `/etc/rspamd/local.d/`.

| File | Content |
| --- | --- |
| `worker-proxy.inc` | Milter on `127.0.0.1:11332`, `self_scan`, one process per vCPU, the reject message |
| `worker-normal.inc` | `enabled = false` |
| `worker-controller.inc` | `127.0.0.1:11334` |
| `options.inc` | DNS at `127.0.0.1` with a 1 s timeout, `task_timeout = 8s` (Rspamd's default) and `soft_reject_on_timeout = true` |
| `actions.conf` | `reject` at the reject score (`null` in Observe and Off). `add_header` and `greylist` are off. The milter sends only signed-in senders' mail, so these are the outbound thresholds |
| `settings.conf` | The `outbound` profile for `authenticated = yes`: the `neural`, `statistics`, `asn` and `mx_check` groups off, and `fuzzy` too without an Outbound Scan Store. The stock fuzzy rule sends hashes of the mail to rspamd.com |
| `logging.inc` | Notice level to `/var/log/rspamd/rspamd.log`, one line with the user, score and symbols per message |
| `dkim_signing.conf`, `arc.conf` | `enabled = false`: Stalwart signs the message after the scan |
| `/etc/rspamd/rspamd.local.lua` | The scan recorder: one JSON line per scanned message to `/var/lib/rspamd/mailroom-scans.jsonl`. It also sets the reply of a refused message (see [Refusal reply](#refusal-reply)) |
| `/usr/local/lib/mailroom/ship_outbound_scans.py` | The shipper: sends the recorded lines to Mailroom |
| `/etc/systemd/system/mailroom-scans.service` and `.timer` | Run the shipper each minute, with the node's Mailroom token from `/etc/stalwart/stalwart.env` |

The profile keeps the URL blocklists, phishing, MIME and attachment checks, and the header and body rules. A taken-over account sends mostly links, so the URL checks are the most useful ones. `milter_headers` keeps `skip_authenticated = true`, so outbound mail gets no `X-Spam-*` header.

Mailroom renders the files for each cluster in Python (`rspamd.get_rspamd_files(cluster)`) and passes them as job variables with their SHA-1 (`rspamd_digest`). Ansible templates the variables it is given, so the files must not hold `{{`, `{%` or `{#`. The playbook puts the node's vCPU count in place of `__CPU_COUNT__`.

## Shared Redis

The **Outbound Scan Store** on the Stalwart Cluster links a Mail Store of kind In-Memory and type Redis. The nodes' Rspamd share it for two things: the fuzzy hashes that an operator learns in the web UI, and one scan history for the cluster. When the field is blank, Rspamd runs without Redis.

Rspamd cannot use Redis Cluster. With Sentinel it also needs the master's address, which a Sentinel store does not hold. So the cluster refuses both. Mailroom reads the connection from the store's URL: `redis://user:password@host:6379/1`. `rediss://` turns on TLS, and `#insecure` at the end skips the certificate check.

| File | Content |
| --- | --- |
| `local.d/worker-fuzzy.inc` | A fuzzy storage worker on `127.0.0.1:11335` that keeps its hashes in the store for 90 days. Only loopback can learn |
| `override.d/fuzzy_check.conf` | Only the rule `local` on that worker. The stock rule that asks rspamd.com is gone. One learn counts in full |
| `local.d/fuzzy_group.conf` | The scores: `LOCAL_FUZZY_DENIED` 12, `LOCAL_FUZZY_PROB` 5, `LOCAL_FUZZY_WHITE` -2.1 |
| `local.d/history_redis.conf` | The last 1000 scans of the cluster under `rs_history_<cluster>`, so the web UI of each node shows them all |

Only these two modules get the servers, and the `redis` section stays empty. So Bayes, neural, rate limits and replies stay off, and no other module writes to the store. A hash learned on one node matches on each node. The fuzzy keys use Rspamd's prefix `fz`, so clusters that share a store share their hashes too.

`worker-fuzzy.inc` and `history_redis.conf` hold the Redis password. The playbook writes them as `root:_rspamd` with mode `0640`. The job snapshot hides `rspamd_files`, and the job log masks the password. The password cannot hold `{{`, `{%` or `{#`, because Ansible templates the variables.

The store can be the cluster's In-Memory Store. Then Rspamd's keys share memory with Stalwart's coordination and sending counters. If Redis runs out of memory, it can evict Stalwart's keys, so leave room. For a clean split, use another DB number in the URL, or another Redis.

A change to the field or the store changes the files, so the nodes show **scanner out of date** until **Install Outbound Scanners** runs. When the field is cleared, the install deletes the Redis files.

To learn a message:

1. Open a tunnel to a node: `ssh -L 11334:127.0.0.1:11334 <user>@<node>`.
2. Open `http://localhost:11334` and go to **Learning**.
3. Paste the message under **Fuzzy hashes**.
4. Set the flag: 11 for spam, 12 for probable spam, 13 for good mail. Keep the weight at 1.

## Node state

| Stalwart Node field | Set by |
| --- | --- |
| **Outbound Scanner Installed** | A passed `install-rspamd.yml`, provisioning or upgrade job |
| **Outbound Scanner Digest** | The `rspamd_digest` of that job's variables, not of the settings when the callback runs |

**Install Outbound Scanner** on a node, or **Install Outbound Scanners** on a cluster for each running node, creates a Server Job with the callback `after_install_outbound_scanner`. When the last running node of a cluster gets its scanner, Mailroom queues a cluster push, which switches the milter on.

## Form status

The Stalwart Node, Egress Gateway and Stalwart Cluster forms show one indicator for each kind of telemetry, from `mailroom/mail_telemetry/status.py`. The API notes in the cache when each server last sent each kind. The silence window is **Telemetry Silence Minutes** (30 by default).

| Indicator | Green | Other states |
| --- | --- | --- |
| Metrics | Received within the window | Red: none since then. Blue: none received yet |
| Events | Received within the window | Grey: none since then, which is normal for an idle server. Blue: none received yet |
| Outbound scan (nodes only) | The shipper checked in within the window | Grey: the mode is Off, or the scanner is not installed. Orange: the scanner is out of date. Red: the shipper is silent. Blue: no check-in yet |
| Scan records (beside a green Outbound scan, once records arrived) | Records received within the window | Grey: none since then, which is normal while nobody sends |

The cluster form shows one indicator for each kind over its Active and Draining nodes and Active gateways. It takes the worst state and names the servers that need a look by their short name, for example `Metrics: 1 reporting, 1 silent (n2)`. Keep each text short: Frappe squeezes an indicator's dot when its text wraps. While telemetry is off, each form shows only `Telemetry: off`. A red Metrics or Outbound scan indicator also opens a **Server Alert** of type Metrics Silent or Outbound Scan Silent at the next five-minute check (see [the alerts](api/telemetry.md#alerts)).

## Telemetry

The events WebHook sends `milter.action-accept`, `milter.action-reply-code`, `milter.action-reject`, `milter.action-discard` and `milter.action-temp-fail` at info level. `milter.io-error` and `milter.timeout` are on the warnings stream. `Elapsed` on `milter.action-accept` is the scan time; the target is a p95 of 150 ms or less for a message without links. `milter.action-reply-code` counts the refused messages. An event carries `span_id` but not the account, so a query joins it to the `smtp.mail-from` event of the same span to get the sender.

## Scan records

Each node records every message it scans for a signed-in sender, and Mailroom stores the records in the telemetry warehouse. The **Outbound Spam Scan** dashboard of the Stalwart Mail workbook in Insights reads them.

1. The recorder registers the idempotent symbol `MAILROOM_SCAN_RECORD`. Rspamd runs it after the score, so it also records refused messages. It appends one JSON line to `/var/lib/rspamd/mailroom-scans.jsonl` and opens and closes the file for each line. The line is written in one call, so two proxy processes never mix their lines.
2. Each minute the timer runs the shipper. The shipper moves the spool to `/var/lib/rspamd/mailroom-scans.pending/` and posts it to `mailroom.api.telemetry.outbound_scans`, at most 2000 records for each request, with the node's Mailroom token. A run with nothing to send posts an empty batch, which is the shipper's check-in.
3. If a send fails, the file stays for the next run. The same file gives the same body, so Mailroom gives the batch the same id and stores it once. Past 100 MB of files the shipper deletes the oldest. This happens while telemetry is off, because the API then refuses the token.
4. The API stages a row for each record in `outbound_scans`, and a row for each matched rule in `outbound_scan_symbols`. The warehouse loads both tables every five minutes and prunes them with the other telemetry tables.

Nothing in the scan waits for Mailroom: the recorder only writes a local file. If Mailroom is down, sending is not slower.

| Record field | Column | Content |
| --- | --- | --- |
| `time` | `timestamp` | When Rspamd finished the scan, in UTC |
| `user` | `account` | The signed-in login, in lowercase. `account_domain` is its domain |
| `envelope_from` | `envelope_from` | The SMTP `MAIL FROM` address |
| `header_from` | `header_from` | The address of the `From` header |
| `message_id` | `message_id` | The `Message-ID` header |
| `queue_id` | `queue_id` | Stalwart's queue id, when the milter sends it |
| `client_ip` | `client_ip` | The address the sender connected from |
| `recipients` | `recipients` | The number of SMTP recipients. The addresses are not recorded |
| `size` | `size` | The message size in bytes |
| `action` | `action` | Rspamd's action: `reject` when it refused the message, else `no action` |
| `score` | `score` | Rspamd's score |
| `scan_time` | `scan_time` | Milliseconds from the start of the scan to the record |
| `symbols` | `symbols`, and the `outbound_scan_symbols` rows | `{rule: score}` of each matched rule |
| | `mode`, `reject_score` | The settings when the batch arrived |

The subject, the body and the recipient addresses are not recorded.

The `outbound_scan_settings` table holds one row: the mode and reject score in Mailroom Settings now. The loader rewrites it every five minutes, and the Outbound Scans query joins it as `outbound_scan_settings_reject_score`. The charts count a message as over the reject score against this current score, not the stored one, so a new reject score applies to every day shown within five minutes. This lets you try a score in Observe on the mail already scanned.

| Dashboard chart | Shows |
| --- | --- |
| Outbound Scan Readings | Scanned, refused and over-the-score messages, refused and over-the-score as a percentage of scanned, and the median scan time |
| Outbound Scan Results | Passed, over the current reject score but not refused, and refused messages per day |
| Outbound Scores | Messages per score band of one point. Use it to set the reject score |
| Rules That Raised Scores | The rules that added to a score most often |
| Outbound Scan Time (ms) | The median and slowest scan per hour |
| Outbound Scores by Account | Each sender's message count, average, median and highest score, messages over the reject score and refusals, each also as a percentage of the messages |
| Scanned Messages | One row per message, newest first |
| Rules per Message | Each rule that matched each message and what it added |

The filters are Date Range (the last 7 days by default), Host, Account and Message ID. To check one test message, put its `Message-ID` in the Message ID filter: Scanned Messages shows its score and action, and Rules per Message shows why. The records reach the dashboard up to six minutes after the send: one minute for the timer and five for the warehouse load.

## Accepted gaps

| Case | Effect |
| --- | --- |
| Rspamd is down or slow | Stalwart defers every signed-in sender's message on that node until Rspamd answers again (see [Scan failure](#scan-failure)) |
| The mode is Off, or a running node has no scanner yet | The milter is off for the whole cluster, so Stalwart sends the message without the scan. The sending limits still cap the account |
| A trusted account | Its mail is never scanned |
| Mail that Stalwart makes itself (Sieve redirects, vacation replies, forwards, bounces) | Not scanned |
| An Egress Gateway | It does not scan. The node scanned the message before it relayed it |
| A sender who sends test messages | Can learn what the scanner refuses. The refusal names the top rules, so this takes fewer tries |
| No Bayes, neural or reply learning | Scores come from rules, blocklists and, with an Outbound Scan Store, the learned fuzzy hashes |
| A refused message | The sending-limit throttles counted its recipients at RCPT, so they count against the daily limit. Mail Usage does not count them: the message was never queued |
| Records while telemetry is off, or Mailroom is down for a long time | The node keeps 100 MB of them, then deletes the oldest |

## Roll-out

1. Deploy and migrate. The patch `fill_outbound_scan_defaults` sets Enforce and 15 on an existing site. Nothing changes on a cluster, because no node has the scanner installed.
2. Set **Outbound Spam Scan Mode** to Observe.
3. On the test cluster, save the hand-installed Rspamd config of `n1` if it is still needed. The playbook deletes every Rspamd file it does not write (see [Rspamd on each node](#rspamd-on-each-node)). Then run **Install Outbound Scanners**.
4. Check on the live server that the plan matches the MtaMilter again on `hostname` and `port`, that `protocolVersion` takes `"v6"`, and, with `rspamadm configdump`, the proxy's `reject_message`, `enabled = false` for the normal worker and the group names. With an Outbound Scan Store, check that `rspamadm configdump fuzzy_check` shows only the rule `local`.
5. Send GTUBE over SMTP and JMAP, then clean mail, then stop Rspamd and send again, then mark the account as trusted and send GTUBE. Expect a refusal (in Enforce), `milter.action-accept` times under 150 ms, `451 4.3.5` with a `milter.io-error` warning, and `250`. Within six minutes each scanned message shows on the **Outbound Spam Scan** dashboard under its Message-ID. If it does not, check `journalctl -u mailroom-scans` on the node.
6. Run **Install Outbound Scanners** on each production cluster. Leave Observe on for a week and read the scores of signed-in senders on the **Outbound Spam Scan** dashboard. Mark the trusted accounts.
7. Set the reject score from the Outbound Scores chart, set the mode to Enforce, and run **Install Outbound Scanners** on each cluster again.
8. Watch the refusals and the scan time on the **Outbound Spam Scan** dashboard for the first days.
