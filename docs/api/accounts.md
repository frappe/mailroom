# Accounts

Module `mailroom.api.mail.accounts`, plus `mail.meta.get_account_options`. The conventions are in the [overview](README.md).

| Method | Verb | Purpose |
| --- | --- | --- |
| `mail.accounts.list_accounts` | GET | A page of accounts |
| `mail.accounts.get_account` | GET | One account with its disk usage |
| `mail.accounts.get_quotas` | GET | Disk quota and usage for up to 500 addresses at once |
| `mail.accounts.get_send_usage` | GET | Sent recipients per day and month |
| `mail.accounts.create_account` | POST | Creates a mailbox |
| `mail.accounts.update_account` | PATCH | Changes the name, description, quotas, send limits, locale, time zone or receiving |
| `mail.accounts.set_account_enabled` | PUT | Enables or disables login and delivery |
| `mail.accounts.set_password` | PUT | Sets the account's own password |
| `mail.accounts.rotate_app_password` | POST | Makes the tenant's own app password, and replaces the one made before |
| `mail.accounts.list_app_passwords` | GET | The account's app passwords, without secrets |
| `mail.accounts.create_app_password` | POST | Creates an app password, returned once |
| `mail.accounts.update_app_password` | PATCH | Changes the description, expiry or allowed IPs of one |
| `mail.accounts.delete_app_password` | DELETE | Revokes one app password |
| `mail.accounts.list_api_keys` | GET | The account's API keys, without secrets |
| `mail.accounts.create_api_key` | POST | Creates an API key, returned once |
| `mail.accounts.update_api_key` | PATCH | Changes the description, expiry or allowed IPs of one |
| `mail.accounts.delete_api_key` | DELETE | Revokes one API key |
| `mail.accounts.set_aliases` | PUT | Replaces the alias set |
| `mail.accounts.add_alias` | POST | Adds one alias |
| `mail.accounts.remove_alias` | DELETE | Removes one alias |
| `mail.accounts.set_alias_enabled` | PUT | Turns one alias on or off |
| `mail.accounts.set_groups` | PUT | Replaces the account's group memberships |
| `mail.accounts.delete_account` | DELETE | Removes the account and its mail |
| `mail.meta.get_account_options` | GET | The locales, time zones and optional quota names the cluster accepts |

## The account object

```json
{
  "email": "jane@acme.example",
  "domain": "acme.example",
  "enabled": true,
  "disable_receiving": false,
  "display_name": "Jane Doe",
  "description": null,
  "disk_quota_gb": 5,
  "quotas": { "maxDiskQuota": 5368709120, "maxEmails": 100000 },
  "used_disk_bytes": 734003200,
  "daily_send_limit": 500,
  "send_usage": { "day": 120, "month": 2340 },
  "locale": "en-US",
  "time_zone": "Europe/Berlin",
  "aliases": [ { "email": "j.doe@acme.example", "enabled": true, "description": null } ],
  "groups": ["sales@acme.example"],
  "mailing_lists": ["all@acme.example"],
  "created_at": "2026-02-01T09:00:00+00:00"
}
```

`used_disk_bytes` comes from the cluster. `get_account` asks for it on every call; a `list_accounts` page fetches it for the whole page in one cluster call; `create_account` and the write methods answer `null` for it. `mailing_lists` names the lists that deliver to any of the account's addresses, primary or alias.

### Quotas

An account's disk quota is what the tenant sets: `disk_quota_gb` of 0 means no limit. A new account that names none gets the tenant's `default_disk_quota_gb`, when the tenant has one.

A tenant with a `max_disk_gb` shares it out among its accounts and groups. Each of them must then have a disk quota, and their quotas together cannot be above `max_disk_gb`. A create or an update that names no quota where one is needed, lifts a quota, or asks for more than is free is a 422 that names the free disk. The [tenant object](tenant.md) reports the sum as `usage.allocated_disk_gb`.

`quotas` is an object of Stalwart `StorageQuota` names to limits. `maxDiskQuota` (bytes) is the disk quota; the others are counts (messages, mailboxes, Sieve scripts, calendars, contact cards, app passwords and so on). `get_account_options` lists the other names. On a create or update, `quotas` replaces the other rows (`{}` lifts them all) and keeps the disk row unless it names `maxDiskQuota`; `disk_quota_gb` sets the disk row in GB and wins over a `maxDiskQuota` inside `quotas`. A limit of 0 lifts it. A new account gets `maxAppPasswords` and `maxApiKeys` of 10 unless `quotas` names them.

### Send limits

`daily_send_limit` caps the recipients the account may send to per UTC day; a message to 50 recipients counts as 50. It is one of the limits an operator set up for the tenant's cluster, which the [tenant object](tenant.md) lists as `send_limits`. Any other value is a 422 naming them. The mail server enforces it: over the limit, it refuses each recipient that does not fit with `452 4.4.5 Rate limit exceeded, try again later.` and sends the message to the rest, until the UTC day ends. A change applies at once. `send_usage` is what the account sent today and this month, in recipients of the messages the mail server accepted, up to about a minute old. There is no monthly limit. A new account starts at the tenant's default limit unless `create_account` sets one; `update_account` leaves it as it is when not given. A tenant passes a limit, or sets its default with [`update_tenant_profile`](tenant.md#update_tenant_profile), only when an operator or the tenant's [client](client.md#create_tenant) allowed it, `custom_send_limits` in the tenant object; otherwise the call is a 403.

### Aliases

An alias is an extra address that delivers to the account. The input to `create_account` and `set_aliases` is a JSON array of addresses, or of objects `{"email", "enabled", "description"}` with `enabled` defaulting to true. At most 100 aliases per object. An address may be a primary address or an alias exactly once across the whole directory; a taken one is a 409.

`set_aliases` replaces the whole set. `add_alias`, `remove_alias` and `set_alias_enabled` change one alias under a row lock, so two admins editing the same account never drop each other's rows. Adding an alias that is already there, or removing one that is not, changes nothing and returns the account.

## `list_accounts`

| Parameter | Type | Default | Meaning |
| --- | --- | --- | --- |
| `domain` | string | | Only accounts on this domain |
| `search` | string | | Matches the address or display name |
| `start` | integer | 0 | Offset |
| `limit` | integer | 50 | Page length, at most 200 |

Answers `{"items": [account, …], "total": n}` ordered by address.

## `get_account`

Takes `email`. Returns the account object with its usage.

## `get_quotas`

| Parameter | Type | Meaning |
| --- | --- | --- |
| `emails` | array of strings, required | Up to 500 addresses, as a JSON body on a QUERY, or as the array's JSON text on a GET short enough for a request line |

Answers `{"<email>": {"disk_quota_gb": 5, "used_disk_bytes": 734003200}, …}` for the tenant's accounts among them; a `disk_quota_gb` of 0 means no limit. Addresses that are not the tenant's accounts are left out. The quotas are one query and the usage one cluster call per batch, so a list page can show both for every row.

## `get_send_usage`

| Parameter | Type | Default | Meaning |
| --- | --- | --- | --- |
| `email` | string, required | | The account |
| `days` | integer | 30 | UTC days back from today, at most 400 |

Answers the account's history, newest first, as far back as Mailroom keeps it (the operator's Sending Usage Retention, 90 days by default):

```json
{
  "days": [{ "date": "2026-10-27", "sent": 120, "limit": 500 }],
  "months": [{ "month": "2026-10", "sent": 2340 }]
}
```

`sent` counts the recipients of the messages the mail server accepted. `limit` is the daily limit the account had while the day was current. `months` holds the months the days fall in. A day with nothing sent is left out.

## `create_account`

| Parameter | Type | Default | Meaning |
| --- | --- | --- | --- |
| `email` | string, required | | On an active domain of the tenant |
| `password` | string, required | | At least 8 characters; never stored by Mailroom |
| `display_name` | string | | |
| `description` | string | | |
| `aliases` | array | | See aliases |
| `groups` | array of strings | | Group addresses of the tenant, at most 500 |
| `mailing_lists` | array of strings | | List addresses of the tenant the account joins as a recipient, at most 500 |
| `disk_quota_gb` | number | the tenant's default, or no limit | See quotas |
| `quotas` | object | | See quotas |
| `locale` | string | `en-US` | One of `get_account_options` |
| `time_zone` | string | | One of `get_account_options` |
| `disable_receiving` | boolean | `false` | Send-only: the account logs in and sends, and mail addressed to it bounces |
| `daily_send_limit` | integer | the tenant's default | Recipients per UTC day, one of the tenant object's `send_limits`. Needs `custom_send_limits`. See send limits |

Answers 201 with the account object. The account has no app password and no API key: `rotate_app_password` or `create_app_password` makes one when the tenant asks. Mailroom does not store the account's own password. An inactive domain, a reached limit or a send limit not in `send_limits` is a 422; a send limit the tenant may not set is a 403; a taken address is a 409; an unknown group or list is a 404.

## `update_account`

Takes `email` and any of `display_name`, `description`, `disk_quota_gb`, `quotas`, `daily_send_limit`, `locale`, `time_zone` and `disable_receiving`. Only the fields passed change. A send limit needs `custom_send_limits`. Returns the account object.

## `set_account_enabled`

Takes `email` and `enabled`. A disabled account cannot log in; mail addressed to it is still delivered unless `disable_receiving` is set. Its data stays. Returns the account object.

## `set_password`

Takes `email` and `password` (at least 8 characters). Answers 200 with `{"data": null}`.

## App passwords and API keys

An app password is a login for the account's mail clients; an API key is a Bearer token for its JMAP access. The cluster holds both; Mailroom keeps their descriptions and never a secret. A new account has neither. The description `Suite Cloud` is reserved: the app password with it is the tenant's own login, which exists only after a call to `rotate_app_password`, and an API key with it exists only when a Mailroom operator mints one. Creating a credential with that description, or renaming one to it, is a 422. The account's `maxAppPasswords` and `maxApiKeys` quotas, 10 each unless `quotas` set another value, count the tenant's login too; one more is a 422.

```json
{
  "id": "b",
  "description": "Phone",
  "expires_at": "2027-01-01T00:00:00Z",
  "allowed_ips": ["203.0.113.0/24"],
  "created_at": "2026-10-15T09:00:00Z"
}
```

The methods come in two sets, `*_app_password` and `*_api_key`, with the same parameters and answers.

| Method | Parameters | Answer |
| --- | --- | --- |
| `list_app_passwords`, `list_api_keys` | `email` | `{"items": [...]}` as the cluster holds them, the tenant's login first |
| `create_app_password`, `create_api_key` | `email`, `description` (app passwords default to `Suite`), `expires_at` (ISO 8601, optional), `allowed_ips` (JSON array, optional) | 201 with the object plus `secret`, returned once |
| `update_app_password`, `update_api_key` | `email`, `id` and any of `description`, `expires_at`, `allowed_ips`; an empty value clears it | The object |
| `delete_app_password`, `delete_api_key` | `email`, `id` | 204 |
| `rotate_app_password` | `email` | `{"app_password": "…"}`, returned once. It makes the tenant's login, and the login that an earlier call made stops working |

An unknown `id` is a 404.

`allowed_ips` holds the only addresses that can use the credential. Without them, any address can. Each item is an IPv4 or IPv6 address, or a network in CIDR form with a prefix of `/8` or longer. Mailroom answers with the form that the mail server keeps: `203.0.113.9/24` becomes `203.0.113.0/24`, `198.51.100.7/32` becomes `198.51.100.7`, and a repeated item is kept once. Anything else is a 422.

## `set_aliases`, `add_alias`, `remove_alias`, `set_alias_enabled`

| Method | Parameters |
| --- | --- |
| `set_aliases` | `email`, `aliases` (array; empty or omitted removes every alias) |
| `add_alias` | `email`, `alias`, `description` |
| `remove_alias` | `email`, `alias`; the primary address cannot be removed (422) |
| `set_alias_enabled` | `email`, `alias`, `enabled`; an alias that is not there is a 404 |

Each returns the account object.

## `set_groups`

Takes `email` and `groups`, an array of the tenant's group addresses (at most 500; empty or omitted leaves every group). Returns the account object.

## `delete_account`

Takes `email`. Answers 204. The mailbox and its mail are removed from the cluster. Its send usage stays, in the tenant's [`get_send_usage`](tenant.md#get_send_usage).

## `get_account_options`

Takes no parameters. Answers the values the cluster accepts, cached for an hour:

```json
{
  "locales": [ { "value": "en-US", "label": "English (United States)" } ],
  "time_zones": [ { "value": "Europe/Berlin", "label": "Europe/Berlin" } ],
  "quotas": [ { "value": "maxEmails", "label": "Maximum number of emails" } ]
}
```
