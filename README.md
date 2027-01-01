# Mailroom

Mailroom is the app that runs the mail servers behind [Frappe Suite](https://github.com/frappe/suite).
It sets up [Stalwart](https://stalw.art) mail clusters, keeps them configured, and lets many Suite
tenants share one cluster safely.

## How it works, in short

- **A Mail Tenant** records each Suite tenant: its limits, the key and secret it authenticates
  with, and, once it is set up for Mail, the Stalwart cluster it uses.
- **A Suite tenant** never talks to the mail server's admin API itself. When it wants to add a
  domain, create a mailbox, change a password and so on, it asks Mailroom. Mailroom checks
  that the tenant owns what it is touching, saves the change in its own records, and pushes it to
  the cluster in the same step.
- **End users** (the people reading and sending mail) connect straight to the cluster with their
  own app passwords. Mailroom is not in that path.
- **Operators** use the desk to create clusters, add servers, manage DNS and watch jobs.

```
                             Mailroom ◀────────────── Suite tenant (admin changes)
                                  │
                                  │ pushes configuration and directory changes
                                  ▼
                           Stalwart cluster ◀──────────── end users (mail clients)
                                  ▲
Mailroom ── SSH + Ansible ─────┘ (installs and updates the servers)
Mailroom ── DNS provider API ──▶ publishes records in each DNS Zone
Mailroom ── public resolvers ──▶ checks the records a customer domain must carry
```

The app has three modules:

| Module | Folder | Holds |
| --- | --- | --- |
| **Mailroom** | `mailroom/mailroom` | What the other two modules share: DNS Zone, DNS Record, Server Job, Mail Tenant, Mailroom Settings, plus `provisioning` (Ansible over SSH) and `dns` (provider client, resolver). |
| **Mail Service** | `mailroom/mail_service` | Mail Store, Cluster, Node, Egress Gateway and IP Pool, the mail directory (Mail Domain, Mail Account, Mail Group, Mailing List), and the `stalwart`, `cluster` and `tenancy` packages. |
| **Mail Telemetry** | `mailroom/mail_telemetry` | The events and metrics Stalwart pushes: the rows made from its WebHook and OTLP requests, the spool that stages a batch as parquet, the `Warehouse` that loads the files into Frappe Insights' DuckDB and prunes them, the Insights dashboards for Stalwart, and `install`, which installs each server's Mailroom token and rolls the telemetry push out. |

The tenant API has two parts: `mailroom.api.tenant` (authentication, `ping`, the tenant profile) and `mailroom.api.mail` for the mail directory.
`mailroom.api.client` is for apps that manage tenants. `mailroom.api.telemetry` and
`mailroom.api.send_usage` are for Stalwart.

## The pieces

| Record | What it is |
| --- | --- |
| **DNS Zone** | A domain you own (for example `frappemail.com`) plus the login for the DNS provider that manages it. Mailroom publishes server records there. You can have several zones; each cluster picks one. |
| **Mail Store** | Where a cluster keeps its data: a PostgreSQL or MySQL database, an S3 bucket for message bodies, Redis for shared memory, and optionally a search engine. A cluster can also give its outbound spam scanner a Redis store. |
| **Mail Region** | A place with a cluster, for example `bom` (Mumbai). Its code names the cluster's hosts under the DNS zone, and a new tenant can be placed in it. |
| **Stalwart Cluster** | One mail service per Mail Region, shared by the tenants placed there: its public hostname (`mail.bom.frappemail.com`), its stores, its admin credentials and an SSH key for its servers. A cluster of the type **External** is a Stalwart that someone else runs: it holds only the server's management URL and a login, see [An external cluster](#an-external-cluster). |
| **Stalwart Node** | One server (VPS) that runs Stalwart for a cluster. Nodes share the same stores, so any node can serve any user. |
| **Egress Gateway** and **Egress IP Pool** | Optional extra servers used only for sending. A pool is a set of IP addresses; a domain, a tenant or a whole cluster can be told to send through it. |
| **DNS Record** | One record Mailroom keeps in a zone (a node's address, the cluster's round-robin entry, the SPF list, and so on). Records are created and removed together with the thing that needs them. |
| **Server Job** | One run of an install or update script on a node or gateway, with the result of every step. Secrets are looked up when the job runs and never stored in it. |
| **Mail Tenant** | One customer of the mail service, for example a Frappe Suite site: its secret, its title and contact email, its total disk quota, and, once set up for Mail, its Stalwart cluster and mail limits (domains, accounts, groups, lists). Without a cluster every mail call is refused. Its id is the TXT value its domains are verified with. |
| **Mail Domain, Mail Account, Mail Group, Mailing List** | The mail directory of a tenant. Saving one of these pushes it to the cluster in the same step, so the records and the cluster never drift apart. Each carries the id Stalwart gave it. |
| **DMARC Report** | One DMARC aggregate report another receiver sent about a domain, copied hourly from the cluster that intercepted it (Stalwart parses reports mailed to `postmaster@`). Attributed to the tenant that holds the domain, and only when the report was addressed to one of that tenant's domains; kept for the configured retention, and read by tenants through the API. |
| **TLS Report** | One TLS aggregate report (RFC 8460) a sending server made about delivering to a domain: sessions that negotiated TLS as the domain's MTA-STS or DANE policy asks, sessions that failed and why. Copied, attributed, kept and served the same way as DMARC reports, with its own retention; a report whose policies name more than one domain is shown to no tenant. |
| **ARF Report** | One feedback report (RFC 5965) a mailbox provider sent about a message it received: a recipient's spam complaint (`abuse`), or one of the other kinds (`auth-failure`, `fraud`, `not-spam`, `virus`, `other`). Copied hourly from the cluster, which reads the reports mailed to `abuse@` and `postmaster@` of any of its domains. Attributed to the account or group whose address sent the message, and through it to the tenant; else to the tenant of the domain the report names; else to nobody. An `auth-failure` report names a domain only. The attribution stays after the account or domain is deleted. Stalwart does not keep the reported message and Mailroom stores none of it. Read by operators only: there is no tenant API for it. Kept for its own retention. |
| **Mail Suppression** | An address a receiving server refused for good with a hard bounce (enhanced status `5.1.1`, `5.1.2`, `5.1.3`, `5.1.6`, `5.1.10` or `5.2.1`) to mail one of a tenant's accounts or groups sent. One per tenant and address, keeping the first bounce (the code, the server's reply, the sender and when) and counting the later ones. Recorded from the failures each node and gateway sends to the usage WebHook. A policy refusal (`5.7.x`), a full mailbox, a reply without an enhanced code and an expired message suppress nothing. Kept until the tenant [removes it](docs/api/suppressions.md) or is deleted. Once its count reaches **Hard Bounces Before Suppression** in Mailroom Settings (1 by default), the cluster [refuses the address](docs/suppressions.md) at RCPT TO when the same tenant sends to it again. |
| **Mail Tenant Limit Step** | The limits of a tenant from an age on: its send limit, domains, accounts, groups, mailing lists and total disk quota. A new tenant starts at the step for 0 days, and a daily job holds it to the step of its age while its **Raise Limits With Age** is on. See [new tenants](docs/sending-limits.md#new-tenants). |
| **Sending Review** | Not a record but fields of Mail Tenant: a daily job flags an Active tenant whose bounce or complaint rate over the last days is over the limits in Mailroom Settings, records the rates, and mails the Server Alert Recipients once. It only flags; an operator clears it. See [tenant sending review](docs/sending-review.md), and [stopping a tenant's mail](docs/stopping-a-tenant.md) for suspending one. |
| **Mail Delivery Test** | One [delivery test](docs/api/delivery.md) a tenant ran: the address, whether it was deliverable, the stages Stalwart reported, and the IP address of the request. Only operators read it. Kept for the Delivery Test Retention. |
| **Egress IP Warmup** and **Egress IP Warmup Step** | The [warm-up](docs/ip-warmup.md) of a new pool address: it leaves its pool's rotation and sends only the mail of sender domains Mailroom picks each UTC day, up to the daily limit of the step it reached. It backs off a step after too many bounces or complaints, pauses while blocklisted, and joins the rotation after the last step. |
| **Blocklist** | One DNS blocklist (DNSBL) that Mailroom asks about IP addresses or domains, by its zone, for example `zen.spamhaus.org`. A new site gets the blocklists of Stalwart's spam filter that list IP addresses or domains, and a few more. For IP addresses: Spamhaus ZEN, SpamCop, Barracuda, PSBL, Mailspike, UCEPROTECT Level 1, SpamEatingMonkey, VirusFree, blocklist.de and SenderScore. For domains: Spamhaus DBL, SURBL, URIBL, and SpamEatingMonkey URIBL and Fresh15. Stalwart's other DNSBL servers are left out: the DNSWL lists are allowlists, SenderScore's `score` zone and Mailspike's `rep` zone rate reputation rather than list, and MSBL EBL and SURBL HASHBL take hashed email addresses and URLs. Disable one to stop asking it. An IP blocklist is asked about IPv6 addresses only when it has an **IPv6 Zone**: the Zone itself for a list that takes both, a zone of its own for one such as SpamEatingMonkey. A Spamhaus list also has a **DQS Zone** (`zen.dq.spamhaus.net`, `dbl.dq.spamhaus.net`), which Mailroom asks instead while Mailroom Settings has a **Spamhaus DQS Key**. |
| **Blocklist Check** | What each enabled blocklist said about one IP address or domain: Listed (with the codes it answered and the text it publishes, usually a link to delist), Not Listed, or Error. Spamhaus, SURBL, URIBL and SenderScore refuse public resolvers (Spamhaus answers `127.255.255.254`, URIBL `127.0.0.1`, SenderScore `127.255.255.255`), so their answers are errors, never listings; point **Blocklist Nameservers** in Mailroom Settings at a resolver of your own. Spamhaus's free zones are also for non-commercial use only; with a **Spamhaus DQS Key** in Mailroom Settings, the Spamhaus lists are asked as `<key>.<DQS Zone>`, which answers through any resolver. The key is masked out of every stored result. An hourly job checks the addresses of every enabled node and gateway and every IP pool address, and keeps a Blocklisted Server Alert open for each one listed; a daily job checks every enabled DNS Zone. Operators check any other address or domain by creating one. Kept for the Blocklist Check Retention. |
| **Mailroom Settings** | Defaults: DNS time-to-live, Stalwart version and download URLs, certificate settings, the public URL of this Mailroom, job timeout, the Tenant User, and the hourly limits and retention of the tenants' delivery tests, the nameservers, Spamhaus DQS key and retention of Blocklist Checks, the bounce and complaint rates an IP warm-up backs off at, the limits and window of the tenant sending review, and the telemetry switch, retention, request limit, metrics interval, webhook discard time, and alert thresholds and recipients. |
| **Telemetry** | Not a record but a store: the events and metrics Stalwart on each node and gateway pushes to the [telemetry API](docs/api/telemetry.md), kept as the `events` and `metrics` tables of the `mailroom_telemetry` data source in Frappe Insights, which a deployed cluster needs, beside `current_metrics`, the newest gauge readings of each server, and `nodes` and `mail_domains` copies of the Stalwart Node, Egress Gateway (a node with the role `gateway`) and Mail Domain records so a dashboard can group by cluster or tenant. Every batch is staged as a parquet file under the site's private files and loaded every five minutes; rows older than the retention are deleted daily. The shipped **Stalwart Mail** Insights workbook holds the dashboards: Overview, Network, Delivery, Deliverability, Authentication, Spam, SMTP, Security, Ingest, Performance, Node Health, Tenants, Clusters, Sending Usage, and DMARC and TLS, which read the stored DMARC and TLS reports through Insights' Site DB source. |
| **Server Alert** | One condition the five-minute checks or the hourly blocklist check found on a server: Metrics Silent (metrics pushed in the last day, but none for the configured minutes), Outbound Scan Silent (a node's scan shipper stopped checking in), Error Rate (at least the configured number of error events in the last hour), or Blocklisted (the hourly blocklist check found a node, gateway or IP pool address listed; a list that listed it and now gives no answer still counts, so a DNS failure never resolves it), or IP Blocklist Failing (a node's [IP blocklist](docs/ip-blocklist.md#monitoring) loaded no list for the configured minutes, or never reported). Resolved by the check when the condition clears, or by hand for a server taken out of service; the configured recipients are mailed on both. |

## Install

```sh
bench get-app insights
bench get-app https://github.com/frappe/mailroom
bench --site yoursite install-app mailroom
```

Installing Mailroom installs [Frappe Insights](https://github.com/frappe/insights) too, where the bench has it. Insights holds the telemetry that the servers of a deployed cluster push, so a deployed cluster cannot be created without it, and it cannot be uninstalled while one exists. A site with only [external clusters](#an-external-cluster) needs no Insights: `bench --site yoursite uninstall-app insights` removes it. Without Insights, Mailroom loads no telemetry and checks for no server alerts. Installing Insights again creates the telemetry data source.

Ansible comes with the app: `pyproject.toml` pins it, and Server Jobs run that copy even when the
host has its own. The bench host
only needs an SSH client (`apt install openssh-client`; Frappe Cloud installs it from
`pyproject.toml`).

Operators are System Managers. Installing creates three roles without desk access. **Mailroom Client**
is for an app that creates and manages tenants. It has no DocType permissions, so it reaches only the
[client API](docs/api/client.md). **Mailroom Trusted Client**, given with it, also lets the app set
the Total Disk Quota of its tenants. **Mail Tenant** is for the **Tenant User** of Mailroom Settings:
a request signed with a tenant's id and secret runs as that user, whichever tenant it is. Installing
creates the user, and an operator may name another that holds the role and is no System Manager.
The role opens the tenant-owned DocTypes (domains, accounts, groups, lists, reports) and the Mail
Tenant, and the app narrows each of them to the rows of the tenant whose secret signed the request
in; outside such a request the user reaches nothing. On the Mail Tenant itself a tenant may change
only the title, the contact email and its defaults; everything else sits at permission level 1, for
System Managers.

## Setting up a cluster, step by step

1. **Settings.** Enter the email address that should receive certificate notices. While testing,
   switch the ACME directory to the Let's Encrypt staging URL so you do not hit rate limits.
2. **DNS Zone.** Create a zone for the domain your servers will live under (`frappemail.com`) and
   enter the DNS provider credentials for it. Mark it as the default. Add more zones later if some
   clusters should live under a different domain.
3. **Stores.** Create a PostgreSQL (or MySQL) data store, an S3 blob store and a Redis in-memory
   store. Redis also coordinates the nodes. RocksDB and local files only work for a single-node
   cluster.
4. **Cluster.** Create a Mail Region (`bom`, Mumbai), then a Stalwart Cluster in it. The region
   and the zone make the hostname, `mail.bom.frappemail.com`; a second cluster in the region gets
   `mail.bom-2`. The hostname is also the default domain that nodes, gateways and pools get their
   names under, so one wildcard certificate covers them all. A new tenant without a region goes to the
   default cluster. Copy the SSH public key.
5. **First node.** Put that public key on a fresh VPS and set the reverse DNS (PTR) of its IP to the
   node's hostname. Create a Stalwart Node (`n1.mail.bom.frappemail.com` with its IPv4), click
   **Verify SSH**, then **Provision**. The first Verify SSH records the server's host keys; every
   later connection must match them, and a changed address or port asks for a fresh verification. The job installs Stalwart and its CLI, sets up the system
   service, starts Stalwart once to write the store settings, applies the cluster
   configuration (roles, coordinator, certificate provider, wildcard certificate, system settings),
   and restarts it normally with the temporary admin credential removed.
   A data store restored from another Stalwart is already initialised. The job then skips the
   first start and applies the cluster configuration at once, stores included, so the hostname,
   the stores and the admin password become this cluster's. To keep serving the old server's
   hostname, list it in **Additional Hostnames**: the cluster's certificate then carries it too.
6. **Finish bootstrap.** Once the certificate is issued, **Finish Bootstrap** (also tried every
   five minutes) creates the management API key and marks the cluster **Active**. The cluster
   hostname now points at this node.
7. **More nodes.** Create and provision them the same way. They only receive the database
   connection; everything else is read from the shared database. A node is added to the cluster
   hostname's DNS as soon as Stalwart reports it active.

Day-to-day buttons: **Drain** takes a node out of DNS before maintenance, **Upgrade Nodes** rolls a
new Stalwart version out one node at a time (each node is drained first, except the last one in the
cluster hostname's DNS, which the health check after the upgrade needs), **Sync Config** pushes the generated configuration
again, **Check Drift** reports what differs from it without changing anything, **Sync Stores** writes the cluster's blob, search and in-memory Mail Stores to the running cluster (Stalwart opens a store only when it starts, so restart the nodes afterwards; nothing is copied to a store that changed, and the data store is in each node's `config.json`, which provisioning writes), **Restart Nodes** restarts Stalwart on every Provisioned, Active or Draining node in parallel jobs and leaves the gateways running, **Restart** on a node or gateway form restarts Stalwart on that server alone, and **Install Mailroom Tokens**
installs each server's Mailroom token; the cluster, node and gateway forms show when each server last
reported. Stalwart enforces the [sending limits](docs/sending-limits.md) of Mail Accounts through
inbound throttles in the cluster plan, and a WebHook sends Mailroom what it queued, for billing. Rspamd on each node runs the [outbound spam scan](docs/outbound-spam-scan.md) of signed-in senders through an MtaMilter in the cluster plan; **Install Outbound Scanners** installs it. A timer on each node can [drop new connections from the networks of an IP blocklist](docs/ip-blocklist.md) to its client ports; **IP Blocklist URL** in Mailroom Settings turns it on, and each node reports its runs, which its form shows. A Sieve script at RCPT, with lookup keys that copy each tenant's Mail Suppressions, [refuses a suppressed recipient](docs/suppressions.md).

Mailroom writes the newest Stalwart names it knows (1.0's, and 1.2.2's relay `auth` object) and renames them for an older server ([`dialect.py`](mailroom/mail_service/stalwart/dialect.py)); the **Stalwart Version** of a cluster or gateway decides which it gets. New clusters and gateways default to 1.3.2; one created before that keeps 0.16.27, and an external cluster names the release its server runs. Metrics pushed by 1.0.1 and later (`stalwart.*`, durations in seconds) are stored under the 0.16 names, in milliseconds. From 1.3.1 Stalwart honours a domain's `enable` flag, so a suspended tenant's or unverified domain's mail is refused and its accounts cannot sign in. Once a cluster or gateway leaves Pending, a version change between 0.16 and 1.0 is refused: 1.0 cannot open a 0.16 data store, which must be moved with `stalwart-migrate`, and Mailroom does not run that yet.

### Telemetry

Stalwart pushes its own events and metrics to the [telemetry API](docs/api/telemetry.md). Three WebHooks send the events: one lists the events the dashboards read, one every other event Stalwart logs at error level, and one every other event it logs at warn level. OTLP sends the metrics every **Metrics Push Interval (Seconds)**. The cluster plan holds both, and the gateway plan holds its own.

Each node and gateway has its own Mailroom token, `<key>.<secret>`, made with the record. Provisioning and upgrades write it to `/etc/stalwart/stalwart.env` as `MAILROOM_TOKEN`. Stalwart sends it on every request it makes to Mailroom: the WebHooks, OTLP and the [sending-usage WebHook](docs/sending-limits.md). A config reload that names a variable a running server lacks fails. So the plan switches them on only once every Provisioned, Active and Draining node of the cluster, or the gateway, has **Mailroom Token Installed**. Until then it writes them switched off and OTLP disabled. The telemetry WebHooks and OTLP also need **Enable Telemetry**; the sending-usage WebHook does not.

OTLP starts only when Stalwart starts. These jobs restart Stalwart:

1. **Install Mailroom Tokens** on a cluster runs a job per Active or Draining node and Active gateway. Each job writes the token to `stalwart.env` and restarts Stalwart when the file changed.
2. When the last server of the cluster, or the gateway, has its token, a job pushes the config and, while telemetry is on, restarts Stalwart on each server once more.
3. **Install Mailroom Tokens** on a cluster where every server has its token pushes and restarts again. Run it when step 2 failed. Its error shows on the cluster's form.

The servers restart in parallel jobs, not one at a time. **Rotate Mailroom Token** on a node or gateway form makes a new secret and restarts Stalwart on that server. A change of the metrics interval or of **Public URL** takes effect after Install Mailroom Tokens. A Sync Config alone does not restart Stalwart.

### An external cluster

A Stalwart that Mailroom did not install can serve tenants too, for example the server a customer
already runs. Mailroom manages it only through its management API. It never reaches it over SSH,
and has no node, store, DNS record, certificate or gateway for it.

1. On the server, pick or make an account with the **Admin** role. It signs in with its full
   address, for example `ops@example.com`. An API key of that account is optional.
2. Create a **Stalwart Cluster** with **Cluster Type** External. The type cannot be changed later.
   Enter the **Base URL** of the management API (`https://mail.example.com`, without a path), the
   **Admin Username** and **Admin Password**, and the **API Key** when there is one. The
   **Hostname** names the record and is what tenants are told as their mail host; left blank, it is
   the host of the URL. A **Mail Region** is optional and fixed once saved: with one, the cluster
   takes the tenants placed in that region; without one, it takes tenants only as the default
   cluster.
3. Click **Verify Connection**. Mailroom signs in with each credential, checks that the login may
   manage the server, pushes its own settings and reloads them. Only then is the cluster
   **Active**, and only an Active cluster takes tenants. A failure says what went wrong (the
   server did not answer, it refused the credentials, the login is not an administrator, or it
   refused the settings) and leaves the cluster Pending.

Mailroom uses the Base URL for every call, also where the server's session names another URL as
its own. Tenants get the same URL as `jmap_url`, so it must be one their users can reach. On an
Active cluster a save that changes the URL or a credential signs in again first, and is refused
when that fails. With an API key Mailroom works with the key; the admin login is still what app
passwords and API keys of accounts are made with (a sign-in as `account%admin`), so a cluster
that holds only a key refuses those with a message that says so.

Of the server's settings Mailroom writes only these, each under a name of its own:

- the role of a disabled account, `mailroom-disabled`;
- one inbound throttle per [Mail Send Limit](docs/sending-limits.md) of the cluster
  (`mailroom-send-limit-<n>`) and the submission rate (`mailroom-submission-rate`);
- the accounts' limit keys, in the lookup namespace `mailroom-send-limit`;
- the directory of its tenants: their domains, accounts, groups and mailing lists.

Listeners, certificates, stores, DNS settings, routes, the spam filter, hooks and every other
throttle or role stay as the server's operator made them. **Sync Config** deletes only a
`mailroom-send-limit-` throttle whose limit is gone. **Preview Plan** shows the whole plan.

| On an external cluster | |
| --- | --- |
| Domains, accounts, aliases, groups, mailing lists, quotas, app passwords | As on any cluster, through the desk and the [tenant API](docs/api/README.md). |
| A domain's DNS records | Shown as the server gives them. The SPF record is the server's own, not an `include:` of a Mailroom zone, and is verified as it is written. Mailroom publishes nothing for the cluster. A hosted domain is still published in the Tenant Mail Zone, pointing at the server. |
| Sending limits | Enforced by Stalwart. Nothing is counted: the usage WebHook needs a token on the server, so Mail Usage stays empty, and `get_send_usage` and `get_mail_activity` answer no months and no days. |
| DMARC, TLS and ARF reports, **Check Drift**, **Reconcile Directory**, **Adopt Directory** | As on any cluster; they only read through the API. Reconcile also lists what the operator keeps on the server outside Mailroom. |
| Bounces | Stalwart writes and sends the bounce notices itself, from the server's own settings, so a sender still gets them. Mailroom is told of no delivery: it has no telemetry events and no count of failed recipients from the server. |
| Nodes, gateways, IP pools, upgrades, **Rotate API Key**, **Replace DKIM Keys** of the cluster, Mailroom tokens, telemetry, the [outbound spam scan](docs/outbound-spam-scan.md) and **Skip Outbound Spam Scan** | Refused, and absent from the form: they need a server Mailroom runs. Enter a new API key by hand. |
| Server status on the form, and Server Alerts | None. Both come from what a server reports with its Mailroom token, and no server of an external cluster has one. So the cluster form shows no metrics, events or scan indicators, and nothing of the cluster can be found silent or noisy. |
| Split delivery (`allow_relaying` on a domain) | Refused: it needs a route, and the routes are the operator's. A domain adopted with relaying on keeps it. |

### Adopting a server that already has a directory

A Stalwart that a Suite tenant administered directly, before Mailroom, holds domains, accounts,
groups and lists that Mailroom never created. Register it as a cluster, create the Mail Tenant
for it, then use **Adopt Directory** on the Mail Tenant (or run
`mailroom.mail_service.tenancy.adopt.adopt_directory` with the tenant name). Every object on the
cluster is recorded with the id it already has, and nothing is pushed back. The cluster must serve
that one tenant, since nothing on it says which tenant an object belongs to; an object whose record
already exists anywhere is skipped, and each object imports on its own, so one that cannot (an
alias on a domain the tenant does not own, say) is reported while the rest go in. Adopted domains
are marked verified; adopted accounts and groups keep the cluster's quotas. Passwords and app
passwords stay on the cluster and keep working.

### Moving a cluster from Suite Cloud

Mailroom uses new names for the objects and files that Suite Cloud made on its servers. Stalwart matches objects by name, so each push deletes the old ones. Do these steps in order on each cluster that came from Suite Cloud. Do them on one cluster first.

1. Make sure that **Mailroom Token Installed** is clear on each node and gateway.
2. Set **Public URL** in Mailroom Settings.
3. Click **Sync Config** on the cluster, then on each of its gateways. This deletes the old WebHooks. It also copies the keys for send limits and trusted accounts before the reload, and deletes the old keys after it. The role of disabled accounts is renamed from `suite-disabled` to `mailroom-disabled`, and the accounts keep it.
4. Click **Install Mailroom Tokens**. Stalwart restarts on all the servers of the cluster at the same time. Usage and telemetry stay off until every server has its token.
5. If the outbound spam scan is in use, click **Install Outbound Scanners**. This replaces the old scan shipper and deletes its unsent records.
6. When you are sure that you will not go back to Suite Cloud, click **Rotate API Key**. This deletes the old key, which Suite Cloud still uses.

Do not install a token, upgrade a node or provision a server before step 3. Each job replaces `SUITE_CLOUD_TOKEN` with `MAILROOM_TOKEN`, and the old WebHooks still need the old variable. **Install Mailroom Tokens** pushes the config first, but a job for one server does not.

Mailroom keeps one old name. The app password that a tenant uses for the mail access of an account is still called `Suite Cloud`. Do not change it: the next rotation of each account would make a second password, and the one in use would stay.

`mailroom/mail_service/cluster/old_names.py` lists the old names. Delete it, and the cleanup tasks in `install-rspamd.yml`, after every cluster is moved.

### Sending through dedicated IPs

1. Create an Egress Gateway (`out1.c1.frappemail.com`) on a VPS that already has the extra public
   IPs configured, and provision it.
2. Create an Egress IP Pool listing those IPs with a hostname for each (`ded1.c1.frappemail.com`,
   with reverse DNS set at the provider).
3. Assign the pool to a Mail Domain, to a Mail Tenant, or as the cluster default.

Mail from the matching sender domains is relayed to the gateway over an authenticated, encrypted
connection and leaves from the pool's addresses. The `spf.c1.frappemail.com` record that customer
domains include always lists every node and pool address, so SPF stays valid whichever path a
message takes.

Mailroom sets up no firewall on a server, and a job removes the ufw that earlier versions turned on. To filter, use the provider's firewall. A node needs SSH from the Mailroom server and, from everyone, the ports of its listeners: 25, 465, 993, 995, 443 and 4190 on a new cluster, with 587, 143 or 110 where an older one has those listeners. A gateway needs SSH and 443, and each pool's relay port from the cluster's nodes only: Stalwart on a gateway listens on the other mail ports too, and nothing else closes them. Stalwart also listens on port 8080 on every address, without TLS: its admin interface and API in normal running, and the bootstrap and recovery listener. Both ask for a password, which travels unencrypted there. Mailroom itself uses the port only from the server, so open it at the provider only to reach it yourself.

A gateway sends only from addresses with **PTR Verified** set, because receivers reject mail from an IP whose reverse DNS does not match its EHLO hostname. The daily check and the **Verify PTR** button set it, but neither pushes the gateway: click **Sync Config** on the Egress Gateway afterwards. To send from an address without a verified PTR, set **Allow Without PTR** on it and save the pool. A gateway that has no ready address without an **Only for MX Hosts** list does not host the pool.

An address's **Only for MX Hosts** lists MX host suffixes, one per line, such as `.google.com`. The gateway sends from that address only to MX hosts that end with one of them, and sends to every other MX host from the addresses that have no list. Each gateway of the pool must keep at least one address without a list. Use it when an IP is on a blocklist that some receivers check but keeps a good reputation where it counts: an IP on Spamhaus CSS with a good history at Gmail can keep `.google.com` while new IPs take the receivers that check Spamhaus. The rule matches the MX host, not the recipient's domain, so `.google.com` also covers Google Workspace domains.

A new address has no reputation yet. Create an [Egress IP Warmup](docs/ip-warmup.md) for it to keep it out of the rotation and raise its volume over about six weeks.

## API

Mailroom serves one REST API at `/api/v2/method/mailroom.api.<module>.<method>`, documented in [docs/api](docs/api/README.md).

The **[client API](docs/api/client.md)** lets an app, such as Suite Cloud, create and manage its own tenants, and give them domains in the Tenant Mail Zone. It uses the API key of a User with the **Mailroom Client** role.

The **tenant API** lets a Mail Tenant manage its own domains, accounts, groups, mailing lists and DMARC and TLS reports, and test whether its cluster can deliver to an address. The tenant authenticates with its id and secret in an `Authorization: Tenant <id>:<secret>` header; it only ever sees its own objects, and a request from outside its allowed addresses is refused.

The verb follows the method name (`list_` and `get_` are GETs, `update_` a PATCH, `set_` a PUT, `delete_` and `remove_` a DELETE, the rest POSTs), parameters travel as JSON, the result sits under `data`, and an error answers `{"errors": [{"type", "message"}]}` with a REST status code. Each tenant may make 300 requests per minute.

### How a domain goes live

1. The tenant calls `check_domain`. Nothing is stored yet: the answer is a TXT record the domain
   owner must publish at the apex, `frappe-mail-verification=<tenant id>`. The id is fixed for
   the life of the tenant, so every domain it adds asks for the same record and no other tenant
   can produce it. This is what keeps one tenant from claiming another tenant's domain on a shared
   cluster. Operators adding a domain from the desk vouch for it themselves and skip this step.
   So does a cloud with **Skip Domain Verification** on in Mailroom Settings: it takes a
   tenant's word for its domains, which also count as verified without the DNS check below -
   for a development cloud, whose test domains exist in no public DNS, never for a shared one.
   Turning it off re-checks the domains it vouched for, so one without records goes offline.
2. Once the record resolves, `create_domain` creates the Mail Domain and the domain on the
   cluster, disabled.
3. `get_dns_records` lists what the owner must publish next: an MX record pointing at the
   cluster, an SPF record of the form `v=spf1 include:spf.<zone> -all`, the DKIM keys Stalwart
   generated for the domain, and DMARC and TLS reporting records. The rows come from Stalwart's
   `dnsZoneFile`, with SPF rewritten so egress gateways are covered. A domain that already has an
   SPF record adds the include to it instead: SPF verifies when the domain has exactly one
   `v=spf1` record and it includes the cluster's before any `all`. Stalwart generates and holds
   the keys; they use fixed selectors, `frappemail-rsa` and `frappemail-ed25519`, and never rotate,
   so the records an owner publishes stay valid for the life of the domain. Should a key leak,
   **Replace DKIM Keys** on the Mail Domain (and on a cluster or gateway, for their own domains)
   generates new keys under the same selectors; the owner republishes the records, and the domain
   is offline from the next hourly check until they resolve.
4. The owner publishes them. `verify_dns_records` checks on public resolvers; once SPF, DMARC and
   at least one DKIM selector resolve, the domain is verified. MX is optional: a domain may use the
   cluster for sending only.
5. A domain is **active** when it is enabled and verified; only then does Stalwart accept mail for
   it, and only then may the tenant create accounts, groups and lists on it. Disabling a domain drops
   its verification on purpose, so enabling it again needs a fresh check.
6. Verification is retried every hour, and a DKIM key the cluster was still generating when the
   records were read is picked up hourly. A temporary DNS failure never turns a working domain off.
   **Skip Scheduled Verification** on the Mail Domain keeps a domain out of the hourly check, so
   one a manager verified by hand stays verified; **Verify DNS Records** still runs on demand.

A domain carries three delivery settings a tenant may change: a catch-all address for local parts
that match no account, sub-addressing (`user+tag@`), and relaying, which makes the cluster forward
mail for addresses it does not hold to the domain's MX instead of rejecting it, so a domain can
keep some mailboxes on another server (split delivery). Relayed mail leaves like any other the
cluster sends, through the egress pool of its sender when there is one.

Records for mail client auto-setup (SRV, autoconfig, MTA-STS) are listed only when the domain has
`publish_client_discovery_records` turned on, because the cluster has no certificate for customer
hostnames.

## Configuration

All configuration lives in Mailroom Settings; `site_config.json` is not consulted. On a development site that talks to a cluster with a staging certificate, turn off **Verify Stalwart TLS Certificates** in the Stalwart tab.

## Scheduled work

| When | What |
| --- | --- |
| Every 5 minutes | Retry failed Server Jobs; poll nodes that are provisioning or draining, and gateways that are provisioning; load staged telemetry; check for server alerts, and for nodes whose IP blocklist stopped loading; move the IP warm-ups. |
| Hourly | Verify unverified domains, except those set to skip it; refresh the DNS records of domains whose DKIM keys are not all stored yet; copy the DMARC, TLS and ARF reports each cluster received since the last run; check the servers' sending addresses against the blocklists and open or resolve their Blocklisted alerts. |
| Daily | Verify every DNS Record in the zones; check every cluster for configuration drift; check the PTR records of nodes and pool addresses; check the DNS zones against the blocklists; drop DMARC, TLS and ARF reports, delivery tests and blocklist checks older than their retention; delete expired telemetry and sending usage. |

## Development

[docs/development.md](docs/development.md) sets up a development site step by step: the bench, tests and lint, DNS zones, a Stalwart cluster, a Cloudflare tunnel and telemetry.

```sh
bench --site yoursite run-tests --app mailroom --test-category all
```

Tests live next to their module: `mailroom/tests` for the generic app (settings, fixtures)
`mailroom/mail_telemetry/tests` for telemetry, and `mailroom/mail_service/tests` for mail, including the fake Stalwart
(`mailroom/mail_service/tests/fake_stalwart.py`), an in-process JMAP management server the real
client talks to unchanged. Nothing reaches a real server or a real DNS provider. Tests that create
tenants use names under `.frappe.test` and clean up only those, so they can run on a site that also
holds real clusters.

The fake keeps the routes it is sent but cannot follow them, so `test_delivery` starts a Stalwart
of its own to see where they take a message: from a temporary directory, on loopback ports, with
a local sink as its only way out. `test_external_stalwart` registers such a Stalwart as an
[external cluster](#an-external-cluster) and takes a tenant from a domain to an account that signs
in and gets its mail. Both need a `stalwart` on `PATH` of the version new clusters install and are
skipped without one; CI installs it.

CI (`.github/workflows/ci.yml`) runs one job per module folder (Core, Mail, Telemetry) plus
Ruff, so a future product adds a matrix entry rather than a workflow.

The bootstrap path has been run end to end against a real single-node cluster on Stalwart
v0.16.20 (DigitalOcean DNS, Let's Encrypt wildcard certificate through DNS-01). Lessons that
are now built in: Stalwart encodes every `Set` as `{"value": true}` and every `List` as an
index-keyed object; secrets are `{"@type": "Value", "secret": ...}` unions; Let's Encrypt
rejects a wildcard order that also names a host it covers; the built-in roles are provisioned
only on a normal start that finds no Role objects, so the recovery-stage plan creates none;
bootstrap's admin password is never disclosed, so the recovery-stage plan sets it; the first
normal start fails without the cluster role it names and imports the spam filter rules once,
from the latest release unless told otherwise, so a short recovery stage before it creates the
roles, points DNS at Unbound and pins the release the server supports; and Stalwart queries
all its DNS servers by measured speed rather than in order, so nodes resolve through a local
Unbound only (a public fallback would answer too, and blocklists refuse public resolvers).

Egress gateways and IP pools (relay listeners, connection strategy), multi-node registry leases with a Redis coordinator, and node upgrades have been tested on a live production cluster.

## License

AGPL-3.0
