# Client

Module `mailroom.api.client`. An app such as Suite Cloud uses it to create tenants, to manage them, and to give them domains in Mailroom's own zone. The [overview](README.md) describes the verbs, parameters, responses and errors.

## Set up a client

1. Create a **User** for the app. Give it only the **Mailroom Client** role.
2. On the User, click **Generate Keys**. Copy the API secret, because Frappe shows it only once.
3. Set **Restrict IP** on the User to the addresses of the app. Frappe also checks them for requests with the API key.
4. Set **Tenant Mail Zone** in Mailroom Settings, if the app needs hosted domains.

## Authentication

The app sends the keys on every request:

```http
Authorization: token <api key>:<api secret>
```

The role has no DocType permissions, so the key works only on this API. A client reaches only the tenants that name it as their **Client**. Any other tenant is a 404. Tenant credentials get a 403 here.

Each client can make 300 requests per minute.

To let a client manage a tenant that it did not create, set the **Client** and the **Client Reference** on the Mail Tenant.

## `ping`

`GET client.ping`

Checks the key. `tenant_mail_zone` is the zone of hosted domains, or `null` when there is none.

```json
{"client": "suite-cloud@example.com", "tenant_mail_zone": "example.com"}
```

## `list_mail_regions`

`GET client.list_mail_regions`

Returns the regions that have an active cluster, as `[{"code": "bom", "title": "Mumbai"}]`. A cluster without a region, which only an external cluster can be, is in none: it takes tenants only as the default cluster.

## `create_tenant`

`POST client.tenants.create_tenant`

| Parameter | Type | Meaning |
| --- | --- | --- |
| `reference` | string, required | The client's own ID for the tenant, for example the ID of the Suite Tenant |
| `title` | string, required | The name that operators see |
| `contact_email` | string, required | Where to reach the customer |
| `mail_region` | string | A code from `list_mail_regions`. Without one, or when the region has no active cluster, the tenant goes to the default cluster. |
| `limits` | object | See [limits](#limits) |
| `allowed_ips` | array | The only addresses or CIDR ranges that can use the tenant's secret, at most 100. Without them, any address can. |
| `raise_limits_with_age` | boolean | Whether Mailroom sets the tenant's limits by its age. True unless you pass false. See [limits](#limits) |
| `client_type` | string | The kind of app that you are: `Frappe Cloud`, `Suite Cloud` or `Other`. `Other` unless you pass one. Any other value is a 400. Operators see it on the tenant and filter by it |

Answers 201 with the [tenant profile](tenant.md#ping), the `reference`, `client_type`, `raise_limits_with_age` and the `secret`. The app stores the `tenant` and the `secret`.

Each reference gives one tenant. The same reference again answers 200 with the same tenant and a **new secret**. The old secret stops, and the other parameters are ignored. So an app that lost the answer can repeat the call. Do not repeat the call after you store the secret. Make one call at a time for each reference, or an old answer can replace the working secret.

| Status | Type | Meaning |
| --- | --- | --- |
| 409 | `TenantBeingCreatedError` | Another request is creating the same tenant. Try again. |
| 409 | `DuplicateEntryError` | The tenant with this reference is archived. Use a new reference. |
| 422 | `ValidationError` | A value is not valid, for example an unknown region |
| 503 | `NoClusterError` | No cluster takes new tenants. Nothing was created. Try again later. |

## `get_tenant`

`GET client.tenants.get_tenant`

Takes `tenant`, or the `reference` that you gave to `create_tenant`. Returns the tenant profile with the `reference`, `client_type` and `raise_limits_with_age`, without the secret. Use the `reference` after a `create_tenant` call whose answer you did not get: a 404 means that no tenant was created.

## `update_tenant`

`PATCH client.tenants.update_tenant`

Takes `tenant`, and any of `title`, `contact_email`, `limits`, `allowed_ips` and `raise_limits_with_age`. It changes only what you pass. An empty `allowed_ips` array allows any address. The title and the contact email cannot be empty. Returns the profile as `get_tenant` does.

### Limits

`limits` is an object with any of `max_domains`, `max_accounts`, `max_groups`, `max_mailing_lists`, `default_disk_quota_gb` and `max_daily_send_limit`. Limits that you do not name stay as they are.

Each value is a number from 0 to 2147483647, and only `default_disk_quota_gb` can have a fraction. **0 means unlimited.** Any other value, such as text or `null`, is a 400, and so is a limit with another name.

On `create_tenant`, a limit that is not named takes that of a new tenant, which the operators set: by default 1 domain, 10 accounts, 5 groups, 5 mailing lists and 50 recipients a day for each account. A limit that the operators set no start for is unlimited, and so is one that you name as 0. Each day, Mailroom then sets the limits to those of the tenant's age, whatever they were. A limit that you named, on create or on update, therefore holds only until the next day, and so does one of 0. To keep the limits of a plan, pass `raise_limits_with_age` as false; you then raise them yourself. See [new tenants](../sending-limits.md#new-tenants).

`max_disk_gb` in the profile is the disk that the accounts and groups of the tenant can have together. A client cannot set it, and neither can the tenant: a new tenant gets that of a new tenant, by default 15 GB, Mailroom raises it with the tenant's age, and an operator can change it. With a `max_disk_gb`, each account and group must have a [disk quota](accounts.md#quotas), and their quotas together cannot be above it. `default_disk_quota_gb` is the disk quota of a new account or group that names none. 0 gives it none, and it cannot be above `max_disk_gb`. The tenant can also set it. A client whose tenants do not name a disk quota with each account and group passes a `default_disk_quota_gb` on `create_tenant`.

`max_daily_send_limit` is the highest [send limit](accounts.md#send-limits) an account of the tenant may have, in recipients per UTC day. It does not have to be one of the tenant's `send_limits`: an account at the limit gets the highest of them within it. 0 means none.

| Change | Effect |
| --- | --- |
| A higher value | The accounts that were at the old limit take the new one, and so does `default_daily_send_limit` when it was there. The mail server applies it shortly after, in the background |
| 0 | No limit. The accounts keep theirs. With `raise_limits_with_age` true, Mailroom sets the limit back the next day |
| A lower value, or a value on a tenant that had 0 | A 422 while `default_daily_send_limit` or an account is above it |
| A value below the lowest of the cluster's limits | A 422 |

No limit counts the recipients of a tenant together. A tenant sends at most `max_accounts` times `max_daily_send_limit` in a day.

## `rotate_secret`

`POST client.tenants.rotate_secret`

Takes `tenant`. Returns `{"tenant": "...", "secret": "..."}`. The old secret stops at once.

## `suspend_tenant`, `resume_tenant`, `archive_tenant`

`POST client.tenants.suspend_tenant`, `resume_tenant` and `archive_tenant`

Each takes `tenant` and returns `{"tenant": "...", "status": "..."}`.

- `suspend_tenant` stops the tenant API for the tenant at once. A background job then stops its mail, normally within a minute: its accounts and groups can no longer sign in, send or receive, and its mailing lists take no mail. Mail sent to them bounces. Nothing new can be added to the tenant. Mailboxes, credentials and DNS state stay as they are.
- `resume_tenant` makes a suspended tenant active again. The same job gives its accounts, groups and mailing lists back what they had. An account that was disabled before the suspension stays disabled.
- The calls do not wait for the mail server. If the job fails, Mailroom runs it again every five minutes until the mail server has taken the status.
- `archive_tenant` stops the secret for good, and stops the tenant's mail as a suspension does. An archived tenant cannot be resumed. With `delete_data` set to `true`, Mailroom also deletes the domains, mailboxes, groups and mailing lists of the tenant in the background. **This cannot be undone.** Without it, the data stays on the mail server.

## Hosted domains

A hosted domain is one label in the Tenant Mail Zone, for example `acme.example.com`. Mailroom publishes its DNS records, so there is no ownership to prove. The tenant API cannot change or delete it. It counts towards `max_domains`.

### `check_hosted_domain`

`GET client.domains.check_hosted_domain`

| Parameter | Type | Meaning |
| --- | --- | --- |
| `label` | string, required | Lowercase letters, digits and dashes |
| `tenant` | string | When set, a hosted domain that this tenant already has is also available |

Returns `{"domain": "acme.example.com", "is_available": true}`. A name is taken when a Mail Domain has it, or when Mailroom has a DNS Record at it or under it. Mailroom does not check records that another app published in the zone. It does not reserve words either, so the app must keep its own list.

### `create_hosted_domain`

`POST client.domains.create_hosted_domain`

Takes `tenant` and `label`. Adds the domain and queues its DNS records. Answers 201 with `{"domain": "acme.example.com", "is_live": false}`. The same call again answers 200 with the same domain. A name that is taken is a 409. The tenant must be active.

### `verify_hosted_domain`

`POST client.domains.verify_hosted_domain`

Takes `tenant` and `domain`. Does one step, and returns:

```json
{"domain": "acme.example.com", "records_published": true, "is_live": false}
```

Call it every few minutes until `is_live` is `true`. The tenant must be active.

Mailroom asks public resolvers only after the DNS provider confirms every record. A resolver that does not find a record can remember that for 30 minutes.
