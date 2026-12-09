# Sending limits

A Mail Account's **Send Limit** counts recipients per UTC day. A message to 50 recipients counts as 50. Stalwart enforces it. Mailroom only counts what Stalwart accepted, in Mail Usage, for billing. Mail Usage also counts the recipients a message did not reach and the mail each account and group received. A failure or outage of Mailroom does not change what an account may send.

A tenant's **Max Daily Send Limit** is the highest limit its accounts may have, and a [new tenant](#new-tenants) starts with a low one.

The code is in `mailroom/mail_service/doctype/mail_send_limit/` (the limits), `mailroom/mail_service/cluster/quota.py` (the Stalwart config and the lookup keys), `mailroom/mail_service/tenancy/send_limits.py` (a tenant's Max Daily Send Limit), `mailroom/mail_service/tenancy/limit_steps.py` (the limits of a new tenant and the daily job that raises them), `mailroom/mail_service/mail_usage.py` (the counting), `mailroom/api/send_usage.py` (the WebHook endpoint) and `mailroom/mail_service/doctype/mail_usage/mail_usage.py` (the stored totals).

## Mail Send Limit

A **Mail Send Limit** is one daily limit the accounts of one cluster may have, such as 1,000 recipients per day. Stalwart has one throttle per Mail Send Limit, so an operator keeps the list short. An account links to one of its cluster's limits; accounts with the same limit share its throttle, each with its own counter.

| Field | Rule |
| --- | --- |
| Mail Send Limit **Daily Limit** | At least 1, with no upper bound. Fixed once saved: to change a limit, add another and move the accounts to it. A limit an account or tenant links to cannot be deleted |
| Mail Send Limit **Default** | One per cluster. A tenant's Default Send Limit starts as it, and Stalwart applies it to every signed-in account that has no key. The default cannot be deleted. Marking another as the default clears the old one and pushes the cluster |
| Mail Account **Send Limit** | A link to any of its cluster's limits within the tenant's Max Daily Send Limit; an admin sets it on the form, and the tenant through the API. Blank on save takes the tenant's Default Send Limit. **Daily Send Limit** shows its value |
| Mail Tenant **Default Send Limit** | One of the cluster's limits, which an admin or the tenant may change. Left blank, it takes the cluster's default; changing the cluster clears it. It is only the default for new accounts, and it is within the Max Daily Send Limit. The tenant object answers its value as `default_daily_send_limit` and lists the cluster's limits, up to the Max Daily Send Limit, as `send_limits` |
| Mail Tenant **Max Daily Send Limit** | The highest daily limit an account of the tenant may have; 0 means none. See [new tenants](#new-tenants). The tenant object answers it as `max_daily_send_limit` |
| Mail Tenant **Raise Limits With Age** | On for a new tenant. On, the daily job holds the tenant to the Tenant Limit Steps for its age, whatever its limits were. Off, the job leaves the tenant's limits where they are. An operator or the tenant's client changes it |
| **Mail Tenant Limit Step** | A tenant's limits from an age in days on, the Max Daily Send Limit among them. See [new tenants](#new-tenants) |
| Stalwart Cluster **Submission Rate (Messages per Minute)** | At least 1, 90 by default. The messages each signed-in sender may submit per minute, whatever its limit. A saved change pushes the cluster |

An [external cluster](../README.md#an-external-cluster) has the limits and the throttles, and no WebHook: its server has no Mailroom token to send with. Stalwart enforces the limits there, and Mail Usage counts nothing. A sync of it deletes only the throttles named `mailroom-send-limit-`, so the ones its operator made stay.

A new cluster starts with 50 (the default), 250, 500, 1,000, 2,500, 5,000, 10,000, 25,000, 50,000 and 1,00,000. An admin adds a limit for anything else. The cluster form lists its limits, accounts, groups and lists under Connections. An admin sets an account's limit on its form; a tenant sets it through the API, by its value, which must be one of `send_limits`. Neither can give an account more than the tenant's Max Daily Send Limit. There is no monthly limit. Mail Usage still keeps monthly totals.

## New tenants

Anyone can sign up, so a new tenant starts with low limits and gets more as it ages: its **Max Daily Send Limit**, **Max Domains**, **Max Accounts**, **Max Groups**, **Max Mailing Lists** and **Total Disk Quota**. The Max Daily Send Limit bounds the tenant's Default Send Limit and the limit an admin or the tenant gives an account. It adds nothing to Stalwart: the accounts' own limits enforce it, so a failure or outage of Mailroom does not change it. An [external cluster](../README.md#an-external-cluster) has the limits and the keys, so it works there too.

The **Mail Tenant Limit Step** documents hold the numbers, one for each tenant age; an operator finds them as Tenant Limit Steps in the sidebar. A step is named by its age, such as `Day 7`, and the age is fixed once saved. The install adds these to a new site, and the patch `add_default_tenant_limit_steps` adds them to a site that predates them. Neither touches a site that has a step. The send limits are those a new cluster starts with, up to 1,00,000 a day:

| Tenant Age (Days) | Max Daily Send Limit | Max Domains | Max Accounts | Max Groups | Max Mailing Lists | Total Disk Quota (GB) |
| --- | --- | --- | --- | --- | --- | --- |
| 0 | 50 | 1 | 10 | 5 | 5 | 15 |
| 7 | 250 | 3 | 50 | 10 | 10 | 60 |
| 14 | 500 | 5 | 100 | 25 | 25 | 125 |
| 30 | 1,000 | 10 | 200 | 50 | 50 | 250 |
| 60 | 2,500 | 25 | 500 | 100 | 100 | 600 |
| 120 | 5,000 | 50 | 1,000 | 250 | 250 | 1,250 |
| 180 | 10,000 | 100 | 2,000 | 500 | 500 | 2,500 |
| 240 | 25,000 | 250 | 5,000 | 1,000 | 1,000 | 6,000 |
| 300 | 50,000 | 500 | 10,000 | 2,500 | 2,500 | 12,500 |
| 365 | 1,00,000 | 1,000 | 20,000 | 5,000 | 5,000 | 25,000 |

The first step is for 0 days, so it is added first and deleted last. A limit of 0 in a step is not set by that step, so the step before it holds; a step that would lower a limit is refused. The default Total Disk Quota is 1 GB for each account and group the tenant may have. Only the steps and an operator set it: a client cannot. A tenant with one needs a [disk quota](api/accounts.md#quotas) on each account and group, so give a new tenant a Default Disk Quota, or name a quota with each of them. Without steps, a new tenant has no limits and the daily job does nothing.

| Event | Effect |
| --- | --- |
| A tenant is created | Each limit that its creator left at 0 takes that of the step for 0 days. A limit that the step does not set stays 0, which is unlimited. On the form, a new tenant has **Raise Limits With Age** on, so its limits are read-only. With the check off, an operator gives the limits, but not 0 where the step sets a limit: create the tenant, then set 0. A client's [`create_tenant`](api/client.md#limits) keeps a limit that it names as 0, but it cannot name the Total Disk Quota. With **Raise Limits With Age** on, a limit that the creator gave holds only until the next run of the daily job |
| The daily job `limit_steps.raise_aged_tenants` | Each Active tenant that has **Raise Limits With Age** on gets the limits of the steps its age has reached, whatever its limits were: the job raises a lower limit, lowers a higher one and sets one of 0. A limit that no step sets stays. A lowered Max Daily Send Limit takes the Default Send Limit and the accounts above it down with it. A Total Disk Quota that the accounts and groups do not fit in is refused, and so the tenant keeps all its limits. A tenant that fails gets an Error Log, and the others go on. A Suspended tenant waits until it is Active again |
| An operator changes a limit on the tenant | Any value, and 0 lifts the limit. While **Raise Limits With Age** is on, the form shows the limits read-only, since the next run of the job sets them back to the steps'; turn it off to set a limit |
| The tenant's client calls [`update_tenant`](api/client.md#limits) with `limits` | The same as the operator's change |
| An operator or the client turns **Raise Limits With Age** off on the tenant | The job no longer touches this tenant, so a limit that was set by hand stays. Both still change the limits by hand. Turned on again, the next run sets the tenant to the steps for its age |
| The Max Daily Send Limit is raised | The accounts that were at the old limit take the new one, and so does the Default Send Limit when it was there. An account or a default that was set lower stays. A Sync Config of the cluster starts in the background and writes the accounts' keys; until it ends, Stalwart holds them to the old limit |
| The Max Daily Send Limit is lifted | Nothing moves. The accounts keep their limits, and `send_limits` lists all of the cluster's |
| A Max Daily Send Limit is set on a tenant that had none, or lowered | Refused while the Default Send Limit or an account is above it. Lower those first |

The Max Daily Send Limit does not have to be one of the cluster's limits. An account at the limit has the cluster's highest Mail Send Limit within it: with a limit of 300, that is 250. A limit below every Mail Send Limit of the cluster is refused, so a tenant cannot be created on a cluster whose lowest limit is above the first step's.

The job reads only the tenant's age. It does not read what the tenant sent or how its mail scored: Mail Usage counts nothing on an external cluster, and the [outbound spam scan](outbound-spam-scan.md) records need Insights. It sets a limit that a client gave for a plan back to the step's, so a client that sets plan limits turns **Raise Limits With Age** off.

The tenants that existed before the steps keep their limits: the patch turns **Raise Limits With Age** off for them.

### What a whole tenant can send

Nothing counts the recipients of a tenant together. A tenant sends at most its **Max Accounts** times its **Max Daily Send Limit** in a day: 5 accounts at 50 are 250 recipients. A group has no limit of its own, so groups add nothing. A tenant whose Max Accounts or Max Daily Send Limit is 0 has no such bound. With the default steps, a new tenant sends at most 10 times 50, which is 500 recipients, on its first day. A client that names a higher `max_accounts` for a new tenant raises that bound with it.

This gap is accepted. Stalwart (checked on v0.16.27) keys the counter of a throttle on the listener, the remote or local IP, the login, the EHLO domain, the sender, the sender's domain, the recipient or the recipient's domain, and on the rate itself. A tenant is none of these, and the throttle's own id is not in the key: one throttle per tenant without a key would give every tenant with the same rate one shared counter. A counter per sender domain is possible, and would give a tenant with several domains its limit once for each. A count in Mailroom would stop holding when Mailroom is down.

## Stalwart config

The cluster plan holds two operations, from `quota.cluster_operations()`:

| Operation | Purpose |
| --- | --- |
| `upsert` MtaInboundThrottle, matched on `description` | `mailroom-send-limit-<daily limit>` for each Mail Send Limit: key `authenticatedAs`, `rate` the limit per day. The default takes every signed-in account without a key: `!key_exists('mailroom-send-limit', authenticated_as)`. Each other limit takes the accounts whose key holds it: `key_get('mailroom-send-limit', authenticated_as) == '<daily limit>'`. Each `match` also reads `rcpt`, so Stalwart checks it once per recipient at RCPT. `mailroom-submission-rate` caps each signed-in sender at the cluster's **Submission Rate (Messages per Minute)**, 90 by default, checked at MAIL FROM, whatever its limit |
| `upsert` WebHook `sending-usage`, matched on the header `X-Mailroom-Hook: sending-usage` | Sends `queue.authenticated-message-queued`, `delivery.dsn-perm-fail`, `message-ingest.ham` and `message-ingest.spam` to `mailroom.api.send_usage.record` with the calling node's `MAILROOM_TOKEN`. It stays switched off until every Provisioned, Active and Draining node of the cluster has **Mailroom Token Installed**. **Enable Telemetry** does not matter. `discardAfter` is 24 hours |

Each account not on its cluster's default has a `MemoryLookupKeyValue` in the namespace `mailroom-send-limit`: the key is its address, the value its daily limit. Mail Account owns the limit and the key is a copy. A save that changes the limit, an insert and a delete write the key at once and run `ReloadLookupStores`. Stalwart cannot find a key by its name, so Mail Account keeps the key's id in **Send Limit Key** and writes by it. A key gone from Stalwart is created again; a key that holds the address while the account lost its id is found from Stalwart's `primaryKeyViolation`, which names it. Only Sync Config reads the whole namespace, and records each account's id. An account on the cluster's default has no key, so creating or deleting one makes no call. Stalwart reads keys only after that action; `ReloadSettings` does not reload them. A refused write fails the save.

A key whose limit has no throttle would leave the account unlimited. So before it writes the key, a save creates the limit's throttle when the cluster lacks it, then runs `ReloadSettings`. A new Mail Send Limit is not pushed on its own: the first account that takes it, its **Sync Throttle** button or the next Sync Config creates the throttle. Deleting a limit pushes the cluster, which deletes its throttle.

Sync Config applies the plan, then `quota.sync_send_limits()`: it deletes every MtaInboundThrottle that is not one of the plan's (one per Mail Send Limit and the submission rate), so Stalwart's default **Sender IP throttle** and **Sender address to recipient throttle**, the old `mailroom-quota-backstop` and the throttles of deleted limits go. Stalwart adds its defaults again only on a start that finds no throttle. It also deletes the old RCPT MtaHook (header `X-Mailroom-Hook: sending-limits`) and makes the keys match the accounts. Then it reloads the settings.

Recovery mode leaves the throttles out: Stalwart adds its default throttles only on a normal start that finds none. The first push after it adds them.

An Egress Gateway throttles nothing: it takes mail only from the cluster's nodes, which have applied the accounts' limits already. Stalwart's defaults would cap each node at 5 messages a second (**Sender IP throttle**) and each sender domain at 25 messages an hour to one recipient. So the gateway plan keeps one disabled throttle, `mailroom-gateway-no-throttle`, and its Sync Config deletes every other. Stalwart adds its defaults again on any start that finds no throttle, disabled ones counted, so the placeholder keeps them out.

The gateway plan holds the `sending-usage` WebHook too, with one event: `delivery.dsn-perm-fail`. A gateway makes the deliveries of the mail that the nodes relay to it, so only the gateway sees a remote server refuse a recipient. The WebHook stays switched off until a Provisioned, Active or Draining gateway has **Mailroom Token Installed**.

## Over a limit

A recipient over the account's limit, or a message over the submission rate, gets `452 4.4.5 Rate limit exceeded, try again later.` The text is fixed in Stalwart. 452 is temporary, so an SMTP client keeps the message and tries again later. The other recipients of the same message that fit are accepted. A JMAP `EmailSubmission/set` succeeds even when every recipient is refused: Stalwart writes the refusal only to `EmailSubmission.deliveryStatus.<address>`.

A throttle window is fixed: it starts at the UTC day, since Stalwart divides the time by the period. A refused recipient still counts in the window, so an account stays refused until the day ends. Each throttle has its own counter, so a limit change starts the account at zero in its new limit for the rest of the day.

## Counting

1. Stalwart queues a message from a signed-in sender and logs `queue.authenticated-message-queued` with `queueId`, `from` and the `to` list. Only recipients the throttles accepted are in it. Later it logs `delivery.dsn-perm-fail` for each recipient the message will not reach. On a cluster that sends through an Egress Gateway, the gateway logs that event for the mail it took from a node. For each message it stores in a mailbox it logs `message-ingest.ham`, or `message-ingest.spam`.
2. The WebHook sends the waiting events at most every 30 seconds:

   ```http
   POST /api/v2/method/mailroom.api.send_usage.record
   Authorization: Bearer <key>.<secret>
   Content-Type: application/json

   {"events": [{"id": "...", "createdAt": "2026-11-20T09:59:00Z", "type": "queue.authenticated-message-queued", "data": {"queueId": 1234, "from": "jane@acme.example", "to": ["a@example.com", "b@example.com"]}}]}
   ```

3. The `authenticate` auth hook takes the bearer as the Mailroom token of the calling node or gateway (`mailroom/mail_service/cluster/server_token.py`). An unknown key or a wrong secret is a 401.
4. Each event adds to one counter of one mailbox. The table below names them. An event of another type, and one whose sender or mailbox is not of the caller's cluster, is skipped. From a gateway, only `delivery.dsn-perm-fail` counts: a gateway also queues each relayed message for a signed-in sender, the node, which has counted it.
5. `SET NX` on `mail_usage:<server>:<key>` in the Redis cache, for 3 days, marks each event counted. A batch Stalwart sends again counts only its new events. Stalwart gives an event a new `id` each time it sends it, so the key comes from the event's data.
6. The counts are added to the mailbox's row for the UTC day the event was created, in one statement. If the write fails, the marks are deleted and the request fails, so the retried batch counts them.

| Event | Counter | Mailbox | Key |
| --- | --- | --- | --- |
| `queue.authenticated-message-queued` | `sent`, by the length of `to` | The Mail Account or Mail Group that `from` is the address or an alias of | `queued:<queueId>` |
| `delivery.dsn-perm-fail` | `failed`, by 1 | The Mail Account or Mail Group that `from` is the address or an alias of | `failed:<queueId>:<to>` |
| `message-ingest.ham` | `received`, by 1 | The Mail Account or Mail Group that `accountId` names | `received:<queueId>:<accountId>` |
| `message-ingest.spam` | `received` and `spam`, by 1 | The Mail Account or Mail Group that `accountId` names | `received:<queueId>:<accountId>` |

Stalwart adds the keys of a delivery (`queueId`, `from` and the `to` list) to each event of that delivery, so a failed recipient names its sender. It logs `delivery.dsn-perm-fail` once for each recipient it gives up on, whether a server refused the recipient or the message expired in the queue. `accountId` is the number of the mailbox that stored the message. The **Stalwart ID** of a Mail Account or Mail Group is the same number in base 32 with Stalwart's alphabet, and a cluster numbers its accounts and groups together. Mail to a group is stored once, in the group's own mailbox, so it counts for the group and not for its members. A sent message names only the address it was sent from, not the account that signed in. So a message that a member sends from a group's address counts for the group.

The answer is `{"data": {"counted": 2}}`, the number of events counted.

## Mail Usage

One row per mailbox and UTC day, unique on `account`, `date` and `account_type`. **Account Type** is Mail Account or Mail Group, and **Account** links to it. A row keeps the mailbox's `tenant` and `cluster`, and stays when the mailbox is deleted: `ignore_links_on_delete` in `hooks.py` lets the delete go through. So a tenant's totals, and the dashboard, keep its deleted accounts.

| Field | Counts | Mail Account | Mail Group |
| --- | --- | --- | --- |
| `sent` | Recipients of the messages Stalwart queued from the mailbox's address or alias for a signed-in sender | Yes | Yes |
| `failed` | Recipients a message did not reach, on the day the delivery failed for good | Yes | Yes |
| `received` | Messages stored in the mailbox, spam included | Yes | Yes |
| `spam` | The received messages the spam filter marked | Yes | Yes |

A group has no limit of its own: Stalwart counts what a member sends from the group's address against the member's limit, while Mail Usage counts it for the group. So the `sent` of a member's row can be less than what Stalwart counted against the member's limit. The counters only grow. `send_limit` is the account's daily limit while the day was current, and 0 for a group. A month's usage, for an account or a tenant, is the sum of its days: Mailroom stores no month rows. Mail Usage does not count refused recipients; the dashboard shows them from Stalwart's events (below). [`get_mail_activity`](api/tenant.md#get_mail_activity) answers a tenant's days.

The Mail Account form shows today's and this month's totals: orange from 80% of the daily limit, red at 100%. Mailroom keeps each mailbox's days for **Mail Usage Retention (Days)** in Mailroom Settings (90 by default) and deletes older days daily, one day per transaction. A month the retention has partly passed sums only the days kept. In Insights, the **Tenants** dashboard of the Stalwart Mail workbook sums the four counters for each tenant, and its **Cluster** filter picks the tenants of a cluster. The **Sending Usage** dashboard shows the rows that sent mail, of accounts and of groups. A group has no limit, so its row shows a limit of 0 and is not in the limit readings or the **Accounts Nearest Their Limits** table. Its readings and limit tables show today, the UTC day; its **Date Range** filter, the last 7 days by default, picks the days of the Sending by Day, Account Sending History and **Refused Over a Limit** charts.

**Refused Over a Limit** counts, per account, the recipients Stalwart refused over its daily limit and the messages refused over the submission rate. It reads `smtp.rate-limit-exceeded` from the telemetry warehouse. Stalwart names only the throttle's rate in that event (`limit_count` and `limit_period` in the events table), so after each load the warehouse fills the refusal's `account` from its session: the `auth.success` login, else the `smtp.mail-from` sender of a JMAP submission. A refusal whose session is not loaded yet is named on a later load. It needs **Enable Telemetry**.

## Accepted losses

| Case | Effect |
| --- | --- |
| Mailroom down for less than 24 hours | Stalwart keeps the events and sends them later. They count on the day they were queued |
| Mailroom down for more than 24 hours, or Stalwart restarts with events waiting | Those messages are sent but not counted |
| A message refused at DATA, such as by the outbound spam scan | Not queued, so not counted |
| A message queued and then bounced | Counted |
| The same address twice in one message | Counted once: Stalwart keeps one recipient |
| A message appended over IMAP or JMAP | Not received mail, so not counted |
| A cluster whose config is older than Mail Usage | Its hook sends only queued messages, so `failed`, `received` and `spam` stay 0 until its next Sync Config |
| A gateway whose config is older than Mail Usage | It has no hook, so the recipients a remote server refused are not in `failed` until its next Sync Config |

## Moving from Mail Send Usage

The patch `rename_mail_send_usage_to_mail_usage` renames the DocType with its rows, which all become rows of a Mail Account, replaces the unique key and moves the retention setting to **Mail Usage Retention (Days)** with its value. The patch `fill_mail_usage_from_telemetry` then adds the failed and the received mail of the days in the retention from the telemetry events that Mailroom still has. It counts `delivery.dsn-perm-fail` by the sender and the `message-ingest` events by `accountId`, each one time, for the accounts and groups that exist. It leaves `sent` as it is, so the mail sent from a group's address before the deploy stays uncounted. A day that gets its first row from the patch takes the daily limit that the account has now. A site without the telemetry store keeps the new counters at 0. After the deploy, run **Sync Config** on each cluster, which adds the three new events to its hook, and on each gateway, which adds its hook. Mail that arrives between the migrate and the Sync Config of a cluster is not counted. The same applies to a recipient that fails on a gateway before its Sync Config.

## Moving from the RCPT hook

The patch `create_default_mail_send_limits` gives each cluster the default limits plus one Mail Send Limit for each value its accounts and tenant defaults hold, and links them, so no account's limit changes. An account with 0, and a tenant without a default, take the cluster's default. A cluster that already has a default keeps it. It also drops the `refused` column of Mail Send Usage. The old **Max Daily Send Limit** is gone; a cluster's **Submission Rate** starts at 90. The patch `move_send_usage_to_dates` gives each day row of Mail Send Usage its date, deletes the month rows, and drops the old `period` column and its unique key; `fill_send_usage_owners` gives each row its account's tenant and cluster; `drop_old_send_limit_columns` drops the columns of the removed fields; the `sent` totals stay. Both patches write the rows directly, so no config push runs. After the deploy, run **Sync Config** on each cluster. Until then each cluster keeps the old hook, which calls an endpoint that no longer exists: Stalwart accepts every recipient, and only the old backstop caps the accounts.
