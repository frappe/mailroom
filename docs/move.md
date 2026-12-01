# Move the data from Suite Cloud

Mailroom gets its own site. You restore a copy of the Suite Cloud site, and then install Mailroom on the copy. The install moves the mail data to Mailroom and checks it. The Suite Cloud site does not change, so you can go back to it until you allow writes again.

**Never install Mailroom on the live Suite Cloud site, and never uninstall Suite Cloud there.** Uninstalling an app deletes its tables.

## What moves

- Every mail, DNS, server and telemetry record, with its name, values and encrypted secrets. The ID of a tenant does not change, because the DNS records of its domains contain it.
- The settings that Mailroom has. **Public URL** is left blank, because it is the address of the live site.
- The telemetry database, the batches that wait to be loaded, and the Insights queries that people made. The shipped **Stalwart Mail** dashboards are replaced by Mailroom's. The batches keep their place in the private files.

The install also makes these changes:

| Change on the copy | Reason |
| --- | --- |
| Suite Tenant becomes Mail Tenant. This includes the role, custom fields and comments. | The new name |
| The user `suite-cloud@mailroom.internal` becomes the [client](api/client.md) of every tenant. The reference of each tenant is its ID. | Suite Cloud can manage the tenants that it had |
| **Mailroom Token Installed** is cleared on each node and gateway | No server has the token under its new variable yet |
| Failed Server Jobs have no retries left | A retry could replace the token of a server too early |
| The Frappe Cloud login is deleted | The copy must not create servers or sites |
| Unsent emails are marked as **Error** | The live site sends them |
| A **Mail Tenant** table of another app is renamed **Old Mail Tenant**, with the records that refer to it | Frappe keeps the table of a DocType that it removes, and Frappe Mail had a DocType with this name. No row is deleted. |
| The DNS Records of Suite sites are removed from the copy only | Suite Cloud manages them. They stay at the DNS provider. |

The servers and the DNS provider do not change. The install does not contact them.

## Before you start

1. Rehearse every step on another copy first. Make sure that the copy cannot reach the mail servers, the DNS provider or Frappe Cloud.
2. Make sure that the copy's bench has the same commits of Frappe, Insights and Suite Cloud as the live site, and Mailroom.
3. Make sure that you can set `encryption_key` in the copy's `site_config.json`. Without it, no secret can be read.
4. Run `bench migrate` on the live site, so that every Suite Cloud patch has run.
5. Tell people that admin changes and signups will stop. Mail clients connect to Stalwart directly, so mail keeps working.

## Copy the site

1. On the live site, turn on maintenance mode and pause the scheduler.
2. Wait until no background job runs, and no Server Job is Pending or Running. Then stop the workers.
3. Back up the live site **with its private files**: `bench --site <live> backup --with-files`.
4. Copy `encryption_key` from the live site's `site_config.json`. Keep it secret.
5. Create the copy on a bench where no worker runs. Before you restore the backup, set these values in the copy's `site_config.json`:

   ```json
   {
     "pause_scheduler": 1,
     "maintenance_mode": 1,
     "encryption_key": "<the key of the live site>",
     "mailroom_move_site": "<the name of the copy>"
   }
   ```

   Make sure that `developer_mode` is off. A paused scheduler does not stop workers.

6. Restore the database, the public files and the private files on the copy. Then check the four values again, because a restore can change them.

## Move the data

1. Run `bench --site <copy> install-app mailroom`.

   The install first checks the copy. If it finds a problem, it lists every problem that it can and changes nothing. Fix them, and run it again.

   **If it says that the Mail Tenant table can have Suite Cloud's tenants, do not rename or delete that table.** It looks like the result of a move that stopped: it has a column that only Suite Cloud's tenants have, or the copy has the user that the move adds. Restore the copy again. If the message comes back, the backup has the table. Find out what it contains before you continue.

2. Make sure that the output contains `Mailroom: the moved data matches.` and the numbers of rows, secrets and settings. Compare the numbers with the live site.

   **If the line is missing, stop, even if `list-apps` shows Mailroom.** Delete the copy and restore it again. A move that stopped cannot continue, because MariaDB cannot undo a renamed table.

3. Uninstall Suite Cloud from the copy: `bench --site <copy> uninstall-app suite_cloud`. Use `--dry-run` first to see what it deletes. It must list only DocTypes for hosting, Suite Cloud Settings and Tenant Email. Mailroom checks its data again first, and stops the uninstall if anything is different.
4. Run `bench --site <copy> migrate`.
5. Run `bench --site <copy> execute mailroom.move.verify`. It must print the same line again. It changes nothing. It works only until the data changes, for example when a background job runs.

`mailroom_move.json` in the site's folder has the counts and digests from before the move. It contains no secrets. Keep it until the switch is done.

The check compares the copy before and after the move. It does not compare the copy with the live site, so step 2 is important.

## Start Mailroom

Do these steps before you start the workers or the scheduler:

1. Set **Public URL** in Mailroom Settings to the new site's address.
2. Check everything that both sites would do. Examples are incoming and outgoing Email Accounts, Notifications, Auto Email Reports, Webhooks, Server Scripts, Insights alerts and backups. Turn off what only the live site must do.
3. On the user `suite-cloud@mailroom.internal`, generate the API keys for Suite Cloud. Set **Restrict IP** to its address.
4. Check who can sign in. The copy has the users, passwords and API keys of the live site.
5. Open a tenant, a domain, an account and the Insights dashboards. Compare them with the live site.

Before the next steps, deploy the Suite Cloud version that uses Mailroom. **Do not turn on the live site's old scheduler, or both sites manage the same servers.**

6. Turn off maintenance mode and start the workers. Keep the scheduler paused.
7. Move one cluster, and then the others. Follow the steps in the [README](../README.md#moving-a-cluster-from-suite-cloud).
8. Turn on the scheduler. Then allow changes on both sites.

## Go back

Before you allow writes, you can go back to the live site, because it did not change. Stop the workers of the copy. If the live site already has the Suite Cloud release that uses Mailroom, follow **Go back** in that release's `docs/mailroom.md` first. The order of its steps is important: the wrong order loses mail settings. Then start the live site again. If a cluster already has Mailroom's config, its servers must also go back:

1. If you rotated the cluster's API key in Mailroom, Suite Cloud's key no longer works. Click **Rotate API Key** on the cluster in Suite Cloud.
2. In Stalwart, delete Mailroom's WebHooks. Their headers start with `X-Mailroom-`. Suite Cloud does not delete them, and they need a variable that step 4 removes. Do the same on each gateway.
3. Clear **Suite Cloud Token Installed** on each node and gateway of the cluster. The form cannot change it, so use `bench --site <live> console`. Then run **Sync Config** on the cluster and on each gateway.

   ```python
   for doctype in ("Stalwart Node", "Egress Gateway"):
       frappe.db.set_value(doctype, {"cluster": "<cluster>"}, "suite_cloud_token_installed", 0)
   frappe.db.commit()
   ```

4. In Suite Cloud, run **Install Suite Cloud Tokens**. If the outbound spam scan is in use, run **Install Outbound Scanners** too. Then delete Mailroom's scan timer on each node.

These steps were not rehearsed on a real cluster. Try them on a cluster that is not in production first.

After you allow writes, the live site does not have the new changes. Going back loses them, unless you copy them by hand.

## After the move

Keep the backup and the old tables of the live site until you are sure. When no site needs the move, delete `mailroom/move`, its hooks, its CI job and this page.
