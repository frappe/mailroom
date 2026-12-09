# Tenant

Module `mailroom.api.tenant`. The conventions are in the [overview](README.md).

## `ping`

`GET tenant.ping`

Confirms the credentials and returns the tenant profile, including where its mail lives.

```json
{
  "tenant": "0199e1a2-3b4c-7d5e-8f60-123456789abc",
  "cluster": "c1.frappemail.com",
  "status": "Active",
  "title": "Acme",
  "contact_email": "it@acme.example",
  "enabled": true,
  "allowed_ips": ["203.0.113.10/32"],
  "jmap_url": "https://c1.frappemail.com",
  "mail_hostname": "c1.frappemail.com",
  "limits": {
    "max_domains": 5,
    "max_accounts": 100,
    "max_groups": 20,
    "max_mailing_lists": 20,
    "max_disk_gb": 500,
    "default_disk_quota_gb": 5,
    "default_daily_send_limit": 50,
    "max_daily_send_limit": 250,
    "send_limits": [50, 250]
  },
  "usage": {
    "domains": 2,
    "accounts": 41,
    "groups": 3,
    "mailing_lists": 1,
    "used_disk_bytes": 734003200,
    "allocated_disk_gb": 205
  }
}
```

`status` is `Active`, `Suspended` or `Archived`. `enabled` is `false` only for an archived tenant, whose secret no longer works. `cluster` is the mail cluster of the tenant, `jmap_url` its URL and `mail_hostname` its hostname. A limit of `null` means no limit. `max_disk_gb` is the disk that the tenant's accounts and groups can have together, and `allocated_disk_gb` is the sum of the disk quotas that they have now. See [disk quotas](accounts.md#quotas). `default_disk_quota_gb` is the disk quota of a new account or group that names none; 0 gives it none. `default_daily_send_limit` is the [send limit](accounts.md#send-limits) a new account starts at. `max_daily_send_limit` is the highest send limit an account of the tenant may have, and 0 when there is none. Only an operator or the tenant's client changes it. A new tenant starts with low limits, which rise as the tenant ages unless an operator or its client holds them. `send_limits` lists the values that an account's limit and `default_daily_send_limit` may take, which are those of the mail server up to `max_daily_send_limit`. `used_disk_bytes` is the figure [`get_disk_usage`](#get_disk_usage) answers, or `null` when the mail server cannot answer.

## `get_disk_usage`

`GET tenant.get_disk_usage`

| Parameter | Type | Default | Meaning |
| --- | --- | --- | --- |
| `fresh` | boolean | `false` | Asks the mail server now instead of answering from the cache |

Answers the disk the tenant's accounts and groups use together, as the mail server reports it:

```json
{
  "used_disk_bytes": 734003200,
  "fetched_at": "2026-03-04T05:06:07Z"
}
```

Mailroom asks the mail server for every account and group of the tenant in as few calls as the server allows, then keeps the sum for 5 minutes. A call inside that time answers the kept figure and `fetched_at` says when it was read. `fresh` reads the mail server again and replaces the kept figure. When the mail server cannot answer, the call fails with a 503 and nothing is kept, so a partial sum is never served.

## `get_send_usage`

`GET tenant.get_send_usage`

| Parameter | Type | Default | Meaning |
| --- | --- | --- | --- |
| `months` | integer | `12` | UTC months to answer, this one included, at most 24 |

Answers the recipients the tenant's accounts and groups sent per UTC month, newest first. A month with nothing sent is left out:

```json
{
  "months": [
    {"month": "2026-11", "sent": 18240},
    {"month": "2026-10", "sent": 51003}
  ]
}
```

A month sums the days Mailroom keeps, so it reaches back only as far as the Mail Usage Retention, 90 days by default; an older month comes back partly or not at all. A deleted account's usage stays in its tenant's months. [`get_send_usage`](accounts.md#get_send_usage) on an account answers its days.

A tenant on a mail server that Mailroom does not run gets no months here and no days from `get_mail_activity`: such a server does not report what it sent. Its send limits still hold.

## `get_mail_activity`

`GET tenant.get_mail_activity`

| Parameter | Type | Default | Meaning |
| --- | --- | --- | --- |
| `days` | integer | `30` | Days to answer, today included, at most 90 |

Answers what the tenant's accounts and groups sent and received per day, newest first. A day with no mail is left out:

```json
{
  "days": [
    {"date": "2026-12-03", "sent": 412, "failed": 3, "received": 958, "spam": 41}
  ]
}
```

| Field | Counts |
| --- | --- |
| `sent` | Recipients of the messages the mail servers accepted from the addresses of the tenant's accounts and groups, the count the bill uses |
| `failed` | Recipients a message did not reach, on the day the delivery failed for good |
| `received` | Messages stored in a mailbox of an account or group, spam included |
| `spam` | The received messages the spam filter marked |

The counts are the sums of the tenant's [Mail Usage](../sending-limits.md#mail-usage) rows, deleted accounts and groups included. A day is a UTC day. The days reach back only as far as the Mail Usage Retention. The counts do not need telemetry.

## `update_tenant_profile`

`PATCH tenant.update_tenant_profile`

| Parameter | Type | Meaning |
| --- | --- | --- |
| `title` | string | The tenant's workspace name, shown to operators. It cannot be empty. |
| `contact_email` | string | Where Mailroom sends tenant-specific notices. An empty string clears it. |
| `default_daily_send_limit` | integer | The [send limit](accounts.md#send-limits) a new account starts at, one of `send_limits`, so never above `max_daily_send_limit`. The accounts that exist keep theirs. |
| `default_disk_quota_gb` | number | The [disk quota](accounts.md#quotas) of a new account or group that names none. 0 gives it none. It cannot be above `max_disk_gb`. The accounts and groups that exist keep theirs. |

Only the fields passed change. Returns the tenant profile as `ping` does.
