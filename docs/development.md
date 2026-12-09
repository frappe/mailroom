# Development setup

This guide sets up a development site for Mailroom. Each part builds on the parts before it, so stop when you have what your work needs:

| Work on | You need |
| --- | --- |
| The tenant API, DocTypes and the test suite | [A bench and a site](#1-a-bench-and-a-site) and [tests and lint](#2-tests-and-lint) |
| Mail on a real Stalwart cluster | Also [DNS zones](#3-dns-zones) and [a Stalwart cluster](#4-a-stalwart-cluster) |
| Usage and telemetry from a real cluster | Also [a Cloudflare tunnel](#5-a-cloudflare-tunnel) |
| The telemetry API and the Insights dashboards | [A bench and a site](#1-a-bench-and-a-site), [tests and lint](#2-tests-and-lint) and [telemetry](#6-telemetry) |

The tests need none of the outside services. They use fakes of Stalwart and the DNS providers.

## 1. A bench and a site

Mailroom runs on Frappe `develop` with Python 3.14, MariaDB and Redis. A deployed cluster needs [Frappe Insights](https://github.com/frappe/insights) `develop`, which holds the telemetry the nodes push. Mailroom installs it by default, and a site with only external clusters can uninstall it.

1. Create a bench: `bench init --python python3.14 suite-bench`.
2. Get the apps: `bench get-app insights` and `bench get-app https://github.com/frappe/mailroom`.
3. Install the development tools: `bench setup requirements --dev`.
4. Create a site: `bench new-site mailroom.localhost`.
5. Install the app: `bench --site mailroom.localhost install-app mailroom`. This installs Insights first, where the bench has it.
6. Turn on developer mode: `bench --site mailroom.localhost set-config developer_mode 1`.
7. Start the bench: `bench start`.

Open `http://mailroom.localhost:8000/desk` and log in as Administrator. All settings are in **Mailroom Settings**. The app does not read `site_config.json`.

Run `bench --site mailroom.localhost migrate` after you pull changes or edit a DocType's JSON.

## 2. Tests and lint

The tests run on a site that allows them:

```sh
bench --site mailroom.localhost set-config allow_tests true
bench --site mailroom.localhost run-tests --app mailroom --module mailroom.mail_service.tests.test_tenancy
```

CI runs each test module on its own, in three jobs: Core (`mailroom/tests`), Mail (`mailroom/mail_service/tests`) and Telemetry (`mailroom/mail_telemetry/tests`). Run the modules of the folder you changed.

The tests create records under `.frappe.test` and delete only those. So you can run them on the site that holds your real cluster and zones.

`test_delivery` sends mail through a local Stalwart, and `test_external_stalwart` registers one as an external cluster. They need the `stalwart` binary of the default Stalwart version on your `PATH`: **Mailroom Settings > Stalwart Version**, or `DEFAULT_CONFIG` in `mailroom/utils/__init__.py` when that is blank. Without it, they are skipped.

While tests run, Mailroom reaches a cluster only at a host name under `.test`, so a test can never touch a real one. `test_external_stalwart` gives its local Stalwart such a name and resolves it to `127.0.0.1` for the test.

Lint with the Ruff version CI pins:

```sh
uvx ruff@0.14.10 check .
uvx ruff@0.14.10 format --check .
```

Or install the hooks once with `pre-commit install`. They run the same Ruff version on each commit.

## 3. DNS zones

A DNS Zone is a domain whose records Mailroom writes through the DNS provider's API. You need one zone for a cluster. To give tenants a mail domain of their own, you also need a zone for those domains.

1. Get a domain for development. Do not use a production domain.
2. Point the domain's name servers at a provider that Mailroom supports. Use DigitalOcean or Cloudflare: only these two can publish MX records.
3. Create an API token at the provider with write access to the domain's records.
4. In the desk, create a **DNS Zone** with the domain as **Domain Name**.
5. Select the **DNS Provider** and enter the **Token**. For Cloudflare, also enter the **Zone ID**.
6. Make sure that **Enabled** is checked.

The development site at Frappe uses two DigitalOcean zones:

| Zone | Used for |
| --- | --- |
| `frappe.email` | The cluster (`mail.bom.frappe.email`) |
| `frappesuite.com` | The tenants' mail domains, for example `acme.frappesuite.com` |

The tenant mail zone must not be a cluster's zone. Set it in **Mailroom Settings > Tenant Mail Zone**.

No tenant can add a zone or a name under it as a mail domain. Blocklists such as Spamhaus want a contact address on the domain in the servers' PTR records, which is the cluster's zone. To get `postmaster@` and `abuse@` there, set **Mail Service Tenant** in Mailroom Settings to the operator's own tenant. That tenant can then add the zone apex, for example `frappe.email`, as a normal mail domain and publish its records. Names under the zone stay reserved.

`abuse@` is also the address to register with a mailbox provider's feedback loop, such as Yahoo's Complaint Feedback Loop. Every cluster Mailroom deployed reads the ARF reports mailed to `abuse@` or `postmaster@` of any of its domains, and Mailroom copies them hourly into **ARF Report**. Three things to know when you register the address:

- The address must take mail, as an account or an alias. Mail to an address nobody holds is refused before Stalwart looks at it.
- Register the plain address. Stalwart matches the whole address, so it does not read a report mailed to `abuse+yahoo@`.
- The report is still delivered to the mailbox. Mailroom keeps what the report says about the message; the message itself is only in that mailbox.

Mailroom writes these addresses on the next **Sync Config** of a cluster that was set up before. On an external cluster it writes nothing: its operator sets **Reporting > Report Addresses** in Stalwart.

## 4. A Stalwart cluster

A cluster is one or more Stalwart servers that Mailroom installs and configures over SSH. For development, one node with RocksDB is enough.

You need a VPS:

- Debian or Ubuntu, with a public IPv4 address.
- SSH as `root`, or as a user with passwordless `sudo`.
- Inbound ports 25, 465, 587, 143, 993, 110, 995, 443 and 4190 open at the provider. The provisioning job sets the server's own firewall.
- Outbound port 25 open. Many providers block it on new accounts. Ask them to open it.

Then set up the cluster:

1. In **Mailroom Settings > Certificates**, enter the **ACME Contact Email**.
2. For a throwaway cluster, set **ACME Directory URL** to the Let's Encrypt staging URL, `https://acme-staging-v02.api.letsencrypt.org/directory`. This keeps you below the production rate limits.
3. With a staging certificate, clear **Mailroom Settings > Stalwart > Verify Stalwart TLS Certificates**.
4. Create a **Mail Store** with **Kind** Data and **Type** RocksDb.
5. Create a **Mail Region** with the code `bom` and the title Mumbai, then a **Stalwart Cluster** in it with your zone and that store. Its hostname is `mail.bom.<zone>`.
6. Copy the cluster's SSH public key into `~/.ssh/authorized_keys` on the VPS.
7. At the VPS provider, set the reverse DNS (PTR) of the IPv4 address to the node's hostname, for example `n1.mail.bom.example.com`.
8. Create a **Stalwart Node** with that hostname and the IPv4 address.
9. Click **Verify SSH**, then **Provision**. The Server Job shows each Ansible task as it runs.
10. Wait for the certificate. Then **Finish Bootstrap** runs, by hand or from the five-minute job, and the cluster turns **Active**.

The [README](../README.md#setting-up-a-cluster-step-by-step) explains each step and how to add more nodes.

### An external cluster instead

Without a VPS you can still try the directory and the tenant API against a Stalwart you run yourself, as an [external cluster](../README.md#an-external-cluster). Mailroom does not install or configure such a server; it needs only the URL of its management API and an administrator's login.

1. Run Stalwart where the bench reaches it, for example the release binary on a loopback port, and set it up with its own setup page.
2. On the server, make an account with the **Admin** role and a password.
3. Create a **Stalwart Cluster** with **Cluster Type** External, the **Base URL** (`http://127.0.0.1:8080`) and that account's address and password.
4. Click **Verify Connection**. The cluster turns **Active**.

There are no nodes, DNS records, telemetry or outbound scan to try on it.

## 5. A Cloudflare tunnel

The Stalwart servers send their usage and telemetry to Mailroom. They cannot reach `localhost`, so you expose your bench through a tunnel.

1. Install `cloudflared`, for example `brew install cloudflared`.
2. Start a quick tunnel to your site:

   ```sh
   cloudflared tunnel --url http://127.0.0.1:8000 --http-host-header mailroom.localhost
   ```

3. Copy the `https://<words>.trycloudflare.com` address that it prints.
4. Paste the address into **Mailroom Settings > General > Public URL**.

`--http-host-header` makes Frappe find your site. Without it, the bench gets the tunnel's host name and answers with an error.

A quick tunnel gets a new address each time it starts. After a restart, update **Public URL** and click **Install Mailroom Tokens** on the cluster. For an address that does not change, use a named Cloudflare tunnel.

## 6. Telemetry

Stalwart on each node and gateway pushes events and metrics to the [telemetry API](api/telemetry.md). Mailroom stages each batch as a parquet file under `private/files/telemetry/` and the five-minute job copies the files into the `mailroom_telemetry` DuckDB data source in Insights, which `migrate` creates.

1. In **Mailroom Settings > Telemetry**, make sure **Enable Telemetry** is on. It is on by default on a new site. Take the **Mailroom Key** and **Mailroom Secret** from a Stalwart Node (`frappe.get_doc("Stalwart Node", name).get_password("mailroom_secret")` in a console).
2. Send a batch as Stalwart's WebHook does:

   ```sh
   curl -X POST "http://mailroom.localhost:8000/api/v2/method/mailroom.api.telemetry.webhook?stream=events" \
     -H "Authorization: Bearer <key>.<secret>" -H "Content-Type: application/json" \
     -d '{"events": [{"id": "1", "createdAt": "2026-10-20T09:59:00Z", "type": "delivery.delivered", "data": {"domain": "example.com"}}]}'
   ```

3. Load it without waiting for the scheduler: `bench --site mailroom.localhost execute mailroom.mail_telemetry.warehouse.load_staged_batches`.
4. To see an alert, set **Server Alert Recipients** and run `bench --site mailroom.localhost execute mailroom.mail_telemetry.alerts.check_server_alerts` once the node from step 1 has pushed no metrics for the configured minutes: a **Server Alert** of type Metrics Silent opens, and resolves on the next check after another push.
5. Open Insights and the **Stalwart Mail** workbook. Its dashboards read the `events` and `metrics` tables live. The `nodes`, `mail_domains` and `outbound_scan_settings` tables beside them are copies of the Stalwart Node, Egress Gateway and Mail Domain records and the outbound scan settings, refreshed by the same job, which the Clusters dashboard and the **Refused Over a Limit** chart join on; a gateway is a node of its cluster with the role `gateway`. A refusal is attributed to the tenant by its sender domain. The Tenants and Sending Usage dashboards read the [Mail Usage](sending-limits.md#mail-usage) records, and the DMARC and TLS dashboards the DMARC Report and TLS Report records, live through the `Site DB` data source Insights ships; they need no telemetry.

The workbook ships in `mailroom/mail_telemetry/insights_workbook/stalwart/stalwart.json`. With developer mode on, every change you save in the Insights UI writes that file again, so edit the dashboards there and commit the file. A migrate imports the file only when its `modified` is later than the workbook on the site. If you edit the file by hand, set `modified` to the current time, or no site takes the change. A new workbook becomes a shipped one with `frappe.get_doc("Insights Workbook", name).mark_as_standard(name="<file name>", module="Mail Telemetry")` in a console. The shipped name never changes: a rename deletes the workbook on every site and creates a new one.

## Troubleshooting

**Background jobs end with "Work-horse terminated unexpectedly" (signal 6 or 11) on macOS.** RQ runs each job in a forked process. On macOS, the first HTTPS call in a forked process reads the system proxy settings through CoreFoundation, which crashes after a fork. Start the workers with these variables:

```sh
export no_proxy='*'
export OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES
```

Or run the bench in a mode that runs jobs in threads, for example Pilot's lite mode. The process stops before the step commits, so nothing is marked failed.

**Stalwart rejects requests with a certificate error.** The cluster uses a staging certificate. Clear **Verify Stalwart TLS Certificates**.

## Clean up

Delete the Stalwart VPS at its provider when you no longer need the cluster. A VPS costs money until you delete it.
