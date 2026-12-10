# IP warm-up

A new Egress IP Pool address has no sending reputation, and receivers throttle or junk a cold IP that sends a lot at once. An **Egress IP Warmup** keeps the address out of its pool's rotation and has the gateway send from it only the mail of a few sender domains, up to a daily limit that grows with each healthy day, over about six weeks. Then the address joins the rotation like any other.

The code is in `mailroom/mail_service/cluster/warmup.py` (the steps, the usage and the choice of domains), `mailroom/mail_service/doctype/egress_ip_warmup/` (the warm-up and its five-minute job) and `egress.warmup_connection_plan()` (what the gateway sends from the address).

## Why domains, not a cap in Stalwart

Stalwart 0.16.27 cannot cap one source IP. This was measured against the pinned binary on 2026-12-09:

| Mechanism | What Stalwart does |
| --- | --- |
| MtaOutboundThrottle keyed on `localIp`, or matched on `local_ip == '<address>'` | The throttle runs before the source IP is picked: the match never holds, and a key of `localIp` gives every address one shared counter. Mail over the limit waits as `rateLimited` until the window ends (00:00 UTC for a daily rate); it is not sent from another address |
| An address listed twice in a strategy's `sourceIps` | Stalwart splits a strategy's mail evenly between its addresses, but a repeat does not weight it: 3 to 1 gave 65/35 |
| A connection rule on `sender_domain` | Exact: all mail of the named domains left from the address, none of the rest |

So the gateway picks the address by sender domain, and Mailroom chooses the domains so that their usual volume fits the day's limit.

## Egress IP Warmup Step

One daily limit from a warm-up day on, like the [Tenant Limit Steps](sending-limits.md#new-tenants). A step is named by its day, such as `Day 7`, and the day is fixed once saved. The first step is for day 0, each step allows more than the one before, and the step for day 0 is deleted last. The install adds these to a new site, and the patch `add_ip_warmup_defaults` adds them to a site that predates them. An operator finds them as IP Warm-up Steps in the sidebar.

| Warm-up Day | 0 | 1 | 2 | 3 | 5 | 7 | 10 | 14 | 18 | 22 | 26 | 30 | 35 | 42 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Daily Limit | 50 | 100 | 200 | 400 | 750 | 1,500 | 3,000 | 6,000 | 10,000 | 20,000 | 35,000 | 50,000 | 75,000 | 1,00,000 |

A warm-up day counts only a day the address sent mail without too many bounces or complaints, so a warm-up takes at least 43 days.

## Egress IP Warmup

An operator creates one for an address, by its **IP Address**, and finds them as IP Warm-ups in the sidebar or under the pool's Connections. It is named by the address.

| Field | Rule |
| --- | --- |
| **IP Address** | An address of an Egress IP Pool without **Only for MX Hosts**. Its gateway must keep another ready address of the pool without that list, not warming, for the pool's other mail. Refused otherwise |
| **Status** | Warming: the address sends only for its domains. Paused: it sends nothing. Completed: it is back in its pool's rotation. **Pause** and **Resume** on the form change it |
| **Warm-up Day** | The healthy days so far. **Daily Limit** is that of the last step it reached |
| **Domains** | The sender domains it sends for today, each with its busiest day of the week before |
| **Days** | One row per UTC day: the limit, the domains, what they sent and failed, the complaints, and the outcome |

Deleting a warm-up puts the address back in its pool's rotation at once.

### Picking the domains

Each UTC day, and on **Resume**, the warm-up takes the enabled domains whose mail leaves through its pool, but for those another warm-up has. It reads each domain's Mail Usage for the 7 days before today: its busiest day, and its failed recipients of all it sent. A domain over the **Max Bounce Rate** is left out, and so is one that sent nothing. The rest are taken busiest first while their busiest days fit the daily limit together, less what the address sent today. A domain whose busiest day does not fit is skipped for a smaller one.

### Every five minutes

`egress_ip_warmup.update_warmups` runs each warming address in a transaction of its own; one that fails gets an Error Log, and the others go on.

| Case | Effect |
| --- | --- |
| The address is no longer in an Egress IP Pool | Paused |
| Its last Blocklist Check found it listed | Paused, with the blocklists. The hourly [Blocklist Check](../README.md#the-pieces) also keeps its Blocklisted alert open |
| A UTC day ended since the last run | The open day is closed (below), and a warm-up still warming starts today: its limit and its domains |
| Otherwise | **Sent Today** is what today's domains sent today. At the daily limit the domains are cleared, so the address sends nothing more until tomorrow |

Closing a day reads what that day's domains sent and failed, from Mail Usage, and the ARF reports of type abuse or fraud about mail from the address that Mailroom received on it:

| Outcome | When | Effect |
| --- | --- | --- |
| Backed Off | Failed recipients over the **Max Bounce Rate**, or complaints over the **Max Complaint Rate**, of those sent | Back to the first day of the step before the one reached |
| Held | Nothing sent | Stays |
| Advanced | Otherwise | One day on |
| Completed | Otherwise, on the last step | Status Completed: the address joins its pool's rotation |
| Paused | The warm-up was paused that day | Stays |

Mailroom Settings holds the rates in its IP Warm-up section: **Max Bounce Rate** (5% by default) and **Max Complaint Rate** (0.3%).

## The gateway

A change of the status or the domains pushes the config of the address's gateway, in a job after commit; jobs queued meanwhile for the gateway are one push. The gateway plan leaves a warming or paused address out of its pool's strategies. A warming address with domains gets a strategy of its own, `<pool>-warmup<n>`, and a rule before the pool's others:

```json
{"if": "received_via_port == 2525 && (sender_domain == 'big.com' || sender_domain == 'small.com')", "then": "'p1-warmup1'"}
```

The cluster still routes each domain to its pool, so the domains a warm-up takes reach the gateway as before. A gateway with no other ready address that takes any MX host keeps the warming address in the rotation rather than stop sending the pool's mail; creating the warm-up refuses that case, so it happens only when the other addresses lose their PTR later.

## Accepted gaps

| Case | Effect |
| --- | --- |
| The daily limit | Soft. Mail Usage counts what the nodes queued, and the five-minute job clears the domains after it: the address can send up to five minutes of its domains' mail over the limit |
| A domain that sends much more than in its week before | Sends it from the address until the limit clears it |
| Mailroom down | The gateway keeps the day's domains on the address. Stalwart sends the usage events later (within 24 hours), so the limit applies once Mailroom is back |
| A day's count | Every recipient the day's domains sent that UTC day, including before the warm-up started or a domain was picked: the limit is reached early, never late |
| Bounces | A recipient counts as failed on the day the delivery failed for good, which may be a day after it was sent |
| Complaints | Counted on the day Mailroom received the ARF report, which is often a day after the mail |
| Node addresses and a gateway's own address | Not warmed: only Egress IP Pool addresses are |
