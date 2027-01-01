# Telemetry

Module `mailroom.api.telemetry`. Each Stalwart node and egress gateway pushes its own events through a WebHook and its own metrics over OTLP. Mailroom stages every accepted batch as a parquet file, copies the files into Frappe Insights' DuckDB every five minutes and deletes rows older than the retention in **Mailroom Settings > Telemetry** daily. Operators read the data in the Insights dashboards Mailroom ships. The loader copies the event data keys the dashboards read (`remoteIp`, `listenerId`, `domain`, `hostname`, `details` or `reason`, `code`, `accountName` or `accountId`, `from`, `to`, `elapsed`) into columns of the `events` table, with the SMTP code and the sender and recipient domains, so a chart does not parse the JSON of every row. Each dashboard opens on yesterday and today. The DMARC and TLS dashboards, which read daily reports, open on the last week. Every time in the telemetry tables is UTC, so a chart shows UTC days and hours whatever the site's time zone is. Insights names the days of a date filter by the site's date. On a site whose time zone is not UTC, in the hours when its date differs from the UTC date, Today is the next or the previous UTC day.

| Method | Verb | Caller | Purpose |
| --- | --- | --- | --- |
| `telemetry.webhook` | POST | Stalwart | Stages a batch of events |
| `telemetry.otlp` | POST | Stalwart | Stages one OTLP metrics push |

Stalwart's sending-usage WebHook, `mailroom.api.send_usage.record`, goes through the same auth hook with the Mailroom token of the calling node or gateway, whether telemetry is on or not. See [Sending limits](../sending-limits.md). So does `mailroom.api.ip_blocklist.report`, where each node's IP blocklist script reports its runs. See [IP blocklist](../ip-blocklist.md#monitoring).

## Authentication

Every Stalwart Node and Egress Gateway has its own **Mailroom Key** and **Mailroom Secret**, made when the record is created. Provisioning writes them to the server's `/etc/stalwart/stalwart.env`:

```sh
MAILROOM_TOKEN=<key>.<secret>
```

The WebHooks, the OTLP push and the sending-usage WebHook read the variable on the server that sends, so each request names its one server:

```http
Authorization: Bearer <key>.<secret>
```

The token opens only `webhook`, `otlp`, `outbound_scans`, the sending-usage WebHook and the IP blocklist report, and runs as a user without any role. The server record gives every row its `source` (`stalwart`), `host_ip` (the server's IPv4 address) and `hostname`. The request carries none of them. With **Enable Telemetry** off, every `webhook` and `otlp` request gets a 401. **Rotate Mailroom Token** on a node or gateway form replaces the secret at once and queues a job that writes it to the server and restarts Stalwart. Until the job ends, Stalwart sends the old token, gets a 401 and tries again.

## WebHook

Stalwart sends every event waiting for a WebHook in one request, at most one request every 30 seconds per WebHook. The warehouse loads every five minutes, so more frequent requests would only stage more small files:

```http
POST /api/v2/method/mailroom.api.telemetry.webhook?stream=events
Authorization: Bearer <key>.<secret>
Content-Type: application/json

{"events": [{"id": "...", "createdAt": "2026-10-20T09:59:00Z", "type": "delivery.delivered", "data": {"queueId": 1234, "remoteIp": "198.51.100.7", "spanId": 42}}]}
```

Each server has three WebHooks:

| `stream` | Sends | Row level |
| --- | --- | --- |
| `events` | The events the Stalwart workbook and the alerts read: `WEBHOOK_EVENTS` in `mailroom/mail_telemetry/__init__.py` | The level Stalwart logs the event at, from `EVENT_LEVELS` beside the list |
| `errors` | Every other event Stalwart logs at error level: `ERROR_EVENTS`, taken from `EventType::level()` in Stalwart's `trc` crate | `error` |
| `warnings` | Every other event Stalwart logs at warn level: `WARN_EVENTS`, from the same table | `warn` |

Stalwart ignores the `level` of a WebHook. Only its event list decides what it sends, so every WebHook uses `eventsPolicy: include`. Each WebHook has its own queue, so a burst of warnings, such as rate-limit events during an attack, does not hold back the errors. Stalwart never hands `telemetry.webhook-error` to a WebHook, so `WARN_EVENTS` leaves it out. A new Stalwart release can add error or warn events, so check `ERROR_EVENTS` and `WARN_EVENTS` when you upgrade. Right after a start, Stalwart also hands every WebHook the events it logged before the WebHooks existed. Mailroom keeps only the events on the stream's own list.

An event becomes one row: `timestamp` from `createdAt` as a UTC time, `event` from `type`, `span_id` from `data.spanId` and `data` without `spanId`. The event names and the `data` keys are the ones Stalwart writes in its log file, so the dashboards read them as before. An event that does not parse is skipped. The request still succeeds, and one Error Log per request counts the skipped events. A refused request would make Stalwart send the whole batch again.

The answer is `{"data": {"accepted": 2, "skipped": 0}}`. The batch id is a UUIDv5 derived from the server, the first and last event ids and the event count. The same request sent again replaces its staged file, and the warehouse loads a batch once. Stalwart does not send a failed batch again on its own, though: it adds the newer events, so the retry gets a new id. A request that times out after Mailroom staged it therefore stores its events twice. Mailroom answers in milliseconds, far inside the 30-second timeout, so this takes a stalled request.

## OTLP

Stalwart pushes its metrics every **Metrics Push Interval (Seconds)**, 60 by default, as a protobuf `ExportMetricsServiceRequest` (`Content-Type: application/x-protobuf`, no compression). Mailroom answers 200 with an empty body.

| OTLP point | Row |
| --- | --- |
| Sum | `type` `counter`, `value` the running total since Stalwart started |
| Gauge | `type` `gauge`, `value` the reading |
| Histogram | `type` `histogram`, `value` the mean (`sum / count`), with `count` and `sum` |
| Exponential histogram, summary | Skipped and counted in an Error Log |

`timestamp` comes from the point's `time_unix_nano`, as a UTC time, and `labels` from its attributes. The batch id is a UUIDv5 of the server and the body, so a push sent again is loaded once. The metric names are Stalwart's own, such as `server.memory`, `queue.count` and `http.request-time`. Mailroom keeps no percentiles.

Counters and histograms are running totals, so the loader adds two columns to each `metrics` row: `increase`, the change of a counter's `value` or a histogram's `sum` since the previous point of its series, and `samples_added`, the change of a histogram's `count`. A series is one `host_ip`, `name` and `labels`. The previous point is the newest stored or loaded row of the series with an earlier `timestamp`. Stalwart pushes a counter or histogram once it is above zero and then on every push, so a series the server's previous push lacked was zero then, and its first point's totals are its change. Only a server's first push gets NULL, as does every gauge. A total that fell means Stalwart restarted, so the point's own totals are its change. A restart whose first total is above the old one is missed, which is rare at one push a minute. A late file gets its change against the stored row before it, and the row after it keeps its own. A chart sums `increase` per period, and a histogram's mean over a period is `sum(increase) / sum(samples_added)`. Stalwart's timings are in milliseconds; it counts `delivery.total-time` in whole seconds. The Community edition, which the clusters run, leaves `queue.count` and the ingest, indexing, DNS and store timings out of its push. The Performance dashboard reads the ingest and DNS timings from the `elapsed` of events instead: `message-ingest.ham` and `message-ingest.spam`, and `delivery.mx-lookup` and `delivery.ip-lookup`, which Stalwart logs at debug level. The queue size, the indexing time and the store timings have no event in 0.16.27, so the workbook leaves them out. A table loaded before these columns existed gets them filled on the next load.

After each load and each migrate, `current_metrics` holds the newest value of every gauge of each server that pushed in the last 10 minutes. A migrate creates the tables a new store lacks; when a dashboard holds the file past the write lock's timeout, it logs that and the next load creates them. The current-value cards read it and take the Host filter but not the Date Range. They lag Stalwart by up to about six minutes: a 60-second push plus the five-minute load. `METRIC_NAMES` in `mailroom/mail_telemetry/__init__.py` lists the metrics the workbook reads.

## Errors

| Status | Type | Meaning |
| --- | --- | --- |
| 400 | `InvalidInputError` | A `stream` other than `events`, `errors` or `warnings`, more than 65,536 events, or a body that is not an OTLP metrics request |
| 401 | `AuthenticationError` | The key or secret is wrong, or telemetry is off |
| 403 | `PermissionError` | A verb other than POST |
| 413 | | The body is larger than the site's `max_file_size`, 25 MB by default |
| 429 | `TooManyRequestsError` | The server sent more requests in the current minute than **Server Requests per Minute** allows |
| 500 | | The batch could not be written, for example because the disk is full. Nothing was staged |

**Server Requests per Minute** (300 by default) counts every request of one server in fixed one-minute windows: WebHooks and OTLP together. Three WebHooks and the metrics push make at most 7 requests a minute. The sending-usage WebHook is not throttled.

## Agent data

The agents shipped Stalwart's log lines and the machine's metrics until Stalwart pushed its own. Their batch ids were UUIDv7. The patch `delete_agent_telemetry` deletes those rows, loaded or staged, so they do not mix with the pushed ones. The `host.*` metrics and the `.p50`, `.p95` and `.p99` gauges went with them.

## Losses

Stalwart keeps undelivered events in memory and tries again every 30 seconds until **Webhook Discard After (Minutes)**, 10 by default, which covers a Mailroom deploy. A retry is never split: Stalwart sends the failed events again together with every newer one, so the request keeps growing until events pass the discard time. A batch of more than 65,536 events, or a body over the site's `max_file_size`, is refused, and so is every retry after it until enough events are discarded. A short discard time keeps that backlog small. Events are lost when Stalwart restarts (up to 30 seconds of them), when Mailroom is down for longer than the discard time, or while the backlog is too large to accept. A change to the metrics interval, the URL or the token takes effect when Stalwart restarts. The log files on each server, kept for 14 days, stay the source of truth for debugging.

## Alerts

Every five minutes Mailroom checks the telemetry and keeps a **Server Alert** record per condition, open until it clears (`mailroom/mail_telemetry/alerts.py`):

| Alert | Condition |
| --- | --- |
| Metrics Silent | A server that pushed metrics in the last day pushed none for **Silent After (Minutes)**, 30 by default. OTLP pushes every interval even on an idle server. The alert stays open until a newer push proves the server is back, even once the retention has deleted its last rows |
| Outbound Scan Silent | An Active or Draining node with the current outbound scanner had no check-in from its scan shipper for **Silent After (Minutes)**. The shipper checks in every minute, records or not. The check-ins are in the cache the forms read: a node the cache lost opens nothing, and keeps an open alert until it checks in again. Nothing is checked while telemetry or the scan is off |
| Error Rate | A server logged at least **Errors per Hour Alert** error events in the last hour, 100 by default. Stalwart pushes only the listed events, so a share of all events would mean nothing. Events come only when something happens, so a quiet events feed raises no alert |

A Blocklisted alert comes from the hourly [blocklist check](../../README.md#the-pieces) of the sending addresses, and an IP Blocklist Failing alert from the run reports of each node's [IP blocklist](../ip-blocklist.md#monitoring). Neither reads the telemetry, so both work without Insights.

Resolve a silence alert by hand when the server was taken out of service. It then stays resolved until the server reports again. **Server Alert Recipients** get a mail when an alert opens and when it resolves. With no recipients, the records are kept and nobody is mailed.
