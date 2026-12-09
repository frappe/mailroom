# Delivery test

Module `mailroom.api.mail.delivery`. The conventions are in the [overview](README.md).

## `check_delivery`

`GET mail.delivery.check_delivery`

| Parameter | Type | Meaning |
| --- | --- | --- |
| `address` | string | An email address, or a domain to test its mail servers without a recipient |

Tells whether the tenant's cluster can deliver to the address. It runs Stalwart's own Delivery Test on the cluster, so the answer comes from the servers that would send the mail. No message is sent.

The test looks up the domain's MX records, its MTA-STS policy and its TLS reporting record. Then it tries each mail server in order of preference: it checks that the MTA-STS policy allows the server, looks up the server's addresses and its TLSA record, connects on port 25, reads the greeting, sends EHLO, starts TLS (and checks DANE when the domain uses it) and sends EHLO again. For an address, it then sends `MAIL FROM:<>` and `RCPT TO:<address>`. It ends with QUIT and stops at the first server that takes the address.

```json
{
  "target": "jane@example.com",
  "deliverable": true,
  "completed": true,
  "stages": [
    {"type": "mxLookupStart", "domain": "example.com"},
    {"type": "mxLookupSuccess", "mxs": [{"exchanges": ["mx.example.com"], "preference": 10}], "elapsed": 4},
    {"type": "deliveryAttemptStart", "hostname": "mx.example.com"},
    {"type": "connectionStart", "remoteIp": "192.0.2.25"},
    {"type": "connectionSuccess", "elapsed": 20},
    {"type": "rcptToStart"},
    {"type": "rcptToSuccess", "elapsed": 14},
    {"type": "quitStart"},
    {"type": "quitCompleted", "elapsed": 5}
  ]
}
```

| Field | Meaning |
| --- | --- |
| `target` | The address or domain tested, lowercased, with the domain IDNA encoded |
| `deliverable` | For an address, whether a mail server of its domain accepted it at `RCPT TO`. For a domain, whether one of its mail servers took the connection, STARTTLS and EHLO. A server that does not offer STARTTLS counts as a failure. |
| `completed` | Whether the test ran to its end. It is `false` when Mailroom stopped it at the time limit. |
| `stages` | What the test did, in order, as Stalwart reports it |

Each stage has a `type` and the fields Stalwart gives it. `elapsed` is in milliseconds, and a failed stage carries a `reason`, such as the mail server's reply. The types come in `Start` and `Success`, `Error` or `NotFound` sets: `mxLookup`, `mtaStsFetch`, `tlsRptLookup`, `deliveryAttemptStart` (with `hostname`), `mtaStsVerify`, `ipLookup` (with `remoteIps`), `tlsaLookup`, `connection` (`connectionStart` names the `remoteIp`), `readGreeting`, `ehlo`, `startTls`, `daneVerify`, `mailFrom`, `rcptTo`, and `quitStart` and `quitCompleted`. The stages of the example above are cut short.

Each step on the mail server may take up to 10 seconds. Mailroom stops reading after 60 seconds and answers with the stages it has and `completed: false`.

### Limits

The test connects from the cluster's addresses to other mail servers and asks them about an address. To keep it from being used to probe addresses in bulk, Mailroom counts the tests in each clock hour (UTC):

| Limit | Default | Counts |
| --- | --- | --- |
| Delivery Tests per Tenant per Hour | 20 | The tests of one tenant, from any address |
| Delivery Tests per IP Address per Hour | 100 | The tests requested from one IP address, for every tenant that calls from it |

An operator changes them in Mailroom Settings. A test over a limit gets a 429 with the type `TooManyRequestsError`. The message says which limit it hit and the time in UTC when the next hour starts, for example `Tenant <id> has run its 20 delivery tests for this hour. Try again after 15:00 UTC.` The tenant's limit is checked first, so a test the tenant's limit refused does not count against the address. An address that is not valid gets a 422 and counts against neither. Every test also counts toward the tenant's [300 requests per minute](README.md#rate-limit).

### Record

Each test that runs is kept as a **Mail Delivery Test** for operators, under Delivery Tests in the desk: the tenant, the cluster, the target, the IP address of the request, the outcome and the stages. A test that a limit refused, or whose address was not valid, is not kept. Tenants cannot read the records. They are deleted once older than the Delivery Test Retention in Mailroom Settings, 30 days by default.

### Errors

| Status | Type | Meaning |
| --- | --- | --- |
| 422 | `ValidationError` | The address is neither an email address nor a domain name |
| 429 | `TooManyRequestsError` | The tenant or the client address has run all its tests for this hour |
| 502 | `ClusterMisconfiguredError` | The cluster refused Mailroom's credentials. On a cluster that Mailroom does not run, its API key may lack Stalwart's `liveDeliveryTest` permission. |
| 503 | `ClusterUnavailableError` | The cluster could not be reached. Try again in a few minutes. |

A mail server that cannot be reached or refuses the address is not an error. The call answers 200 with `deliverable: false`, and the stages show where the test stopped.
