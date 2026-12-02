# Moving tenants to another cluster

`mailroom.mail_service.tenancy.cluster_move` moves the domains and accounts of a tenant from one cluster to another. The code is the source of truth for the rules below.

## What moves

| Item | Result on the target cluster |
| --- | --- |
| Mail Domain | Created again. Stalwart makes new DKIM keys with the same selectors. The DNS records of the domain are read again. |
| Mail Account | Created again with the same address, aliases, quotas, locale, time zone, enabled state and receive setting. |
| Password | Copied as the hash that the source cluster holds. Users keep their passwords. |
| Send Limit | Changed to the limit of the target cluster with the same daily figure. The default stays the default. |
| App passwords and API keys | Not copied. Stalwart makes these secrets itself and does not accept them. The Mail Credential rows are deleted. |
| Mailbox contents | Not copied. Mailboxes on the target cluster start empty. |
| DMARC and TLS reports | Not changed. They stay as records of the source cluster. |

The move refuses a tenant that has a Mail Group or a Mailing List, or an Egress Pool on the tenant or on a domain. Each tenant moves in one transaction. If a step fails, the move deletes what it made on the target cluster and changes no record. The objects on the source cluster are deleted after the transaction commits.

## Before the move

1. On the target cluster, add the hostname of the source cluster to **Additional Hostnames**, for example `mail.c3.frappemail.com`, and save. The next config push gets a certificate that includes this name. The name must be in the **DNS Zone** of the target cluster, because the certificate uses a DNS-01 challenge.
2. Make sure that the certificate includes the name: `openssl s_client -connect <target hostname>:993 -servername mail.c3.frappemail.com </dev/null | openssl x509 -noout -ext subjectAltName`.
3. Make sure that the target cluster has a Send Limit for each daily figure that the accounts use.
4. Clear the **Egress Pool** of each tenant and domain on the source cluster.
5. On each node of the source cluster, let Stalwart show password hashes. Run `systemctl edit stalwart`, add `[Service]` and `Environment=STALWART_INCLUDE_SECRETS=1`, then run `systemctl restart stalwart`. Without this, the move stops before it changes anything.

## Move

Move one tenant first:

```bash
bench --site <site> execute mailroom.mail_service.tenancy.cluster_move.move_tenant --kwargs '{"tenant": "<tenant>", "cluster": "<target cluster>"}'
```

Then move the remaining tenants. Each tenant commits on its own. The command stops at the first tenant that fails.

```bash
bench --site <site> execute mailroom.mail_service.tenancy.cluster_move.move_cluster_tenants --kwargs '{"source": "<source cluster>", "target": "<target cluster>"}'
```

The output lists the domains and accounts of each tenant. `needs_new_login` lists the accounts that had the `Suite Cloud` app password.

## After the move

1. For each account in `needs_new_login`, get a new login with the `rotate_app_password` API ([accounts](api/accounts.md)) and give it to the Suite Cloud site. Until then, the site cannot open the mailbox.
2. Tell users that their own app passwords and API keys do not work. They must make new ones.
3. Publish the new DNS records of each domain immediately: the DKIM records, the SPF include and the MX record. Mailroom publishes the records of hosted domains. Until the DKIM and SPF records change, receivers can reject the outgoing mail of the domain, because the target cluster signs with the new keys and sends from addresses that the old SPF include does not list.
4. Remove the `STALWART_INCLUDE_SECRETS` override from each source node with `systemctl revert stalwart`, then run `systemctl restart stalwart`.
5. To send clients of the old hostname to the target cluster, click **Drain** on each node of the source cluster. This removes the ingress records of the old hostname. Then add A and AAAA records for the old hostname with the ingress addresses of the target cluster. Do not use a CNAME record: MX records of domains that were not changed point to the old hostname, and an MX target must not be a CNAME. If you do not drain the nodes first, Mailroom can publish the old addresses again. If the target cluster gets a new ingress node, add its addresses to the old hostname too.
6. Disable the source cluster. Its health check uses its hostname, which now goes to the target cluster.
