"""The loader: whole batches into Insights' DuckDB once, bad files aside, old rows out."""

import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid5, uuid7

import frappe
from duckdb import IOException
from frappe.tests import IntegrationTestCase
from frappe.utils import get_files_path

from mailroom.mail_service.tests.fixtures import error_log_count, make_cluster, make_node
from mailroom.mail_telemetry import (
    CURRENT_METRICS,
    EVENT_DATA_COLUMNS,
    EVENTS,
    METRICS,
    OUTBOUND_SCAN_SYMBOLS,
    OUTBOUND_SCANS,
    TelemetryTable,
)
from mailroom.mail_telemetry.outbound_scans import get_scan_rows
from mailroom.mail_telemetry.spool import Spool
from mailroom.mail_telemetry.tests.test_workbooks import shipped_workbook
from mailroom.mail_telemetry.warehouse import DATA_SOURCE, Warehouse
from mailroom.patches import fill_mail_usage_from_telemetry, store_telemetry_times_in_utc
from mailroom.tests.fixtures import configure_settings
from mailroom.utils import utc_now

NOW = utc_now()
ENVELOPE = {"received_at": NOW, "source": "stalwart", "host_ip": "203.0.113.5", "hostname": "n1"}
STALWART_DATA = (
    '{"accountName": "ana", "remoteIp": "198.51.100.7", "listenerId": "smtp", "domain": "example.com", '
    '"hostname": "mx.example.com", "details": "Remote said: 550 5.1.1 no such user", '
    '"from": "ana@acme.test", "to": "bo@example.com", "elapsed": 412}'
)
# remote_ip, listener, domain, mx, reason, code, account, sender, recipient, sender_domain,
# recipient_domain, elapsed, limit_count, limit_period
STALWART_COLUMNS = (
    "198.51.100.7",
    "smtp",
    "example.com",
    "mx.example.com",
    "Remote said: 550 5.1.1 no such user",
    "550",
    "ana",
    "ana@acme.test",
    "bo@example.com",
    "acme.test",
    "example.com",
    412.0,
    None,
    None,
)
CODE_ONLY_COLUMNS = (
    None,
    None,
    None,
    None,
    "550 rejected",
    "421",
    None,
    None,
    None,
    None,
    None,
    None,
    None,
    None,
)
NO_DATA_COLUMNS = (None,) * len(EVENT_DATA_COLUMNS)
TABLE_NAMES = {
    "events",
    "metrics",
    "outbound_scans",
    "outbound_scan_symbols",
    "nodes",
    "mail_domains",
    "outbound_scan_settings",
    "current_metrics",
}


def event(**fields) -> dict:
    return {
        "timestamp": NOW,
        "level": "info",
        "event": "delivery.delivered",
        "span_id": None,
        "data": None,
        **fields,
    }


def minutes(count: int) -> datetime:
    return NOW - timedelta(minutes=60 - count)


def counter(at: int, value: float, **fields) -> dict:
    return metric(
        **{"timestamp": minutes(at), "name": "auth.success", "type": "counter", "value": value, **fields}
    )


def histogram(at: int, count: int, total: float) -> dict:
    return metric(
        timestamp=minutes(at),
        name="delivery.total-time",
        type="histogram",
        value=total / count,
        count=count,
        sum=total,
    )


def metric(**fields) -> dict:
    return {
        "timestamp": NOW,
        "name": "server.memory",
        "type": "gauge",
        "value": 1.0,
        "count": None,
        "sum": None,
        "labels": None,
        **fields,
    }


@skipUnless("insights" in frappe.get_installed_apps(), "needs the insights app")
class TestWarehouse(IntegrationTestCase):
    def setUp(self) -> None:
        configure_settings(telemetry_retention_days=30)
        self.name = f"telemetry_test_{uuid7().hex[:8]}"
        self.addCleanup(self.remove_store)
        self.spool = Spool(Path(get_files_path(self.name, is_private=1)))
        self.warehouse = Warehouse(self.name, self.spool)
        self.warehouse.ensure_data_source()
        self.warehouse.refresh_tables()

    def remove_store(self) -> None:
        shutil.rmtree(self.spool.root, ignore_errors=True)
        Path(get_files_path(f"{self.name}.duckdb", is_private=1)).unlink(missing_ok=True)

    def stage(self, table: TelemetryTable, rows: list[dict], batch_id: str | None = None) -> Path:
        batch_id = batch_id or str(uuid7())
        return self.spool.write(table, table.get_batch({**ENVELOPE, "batch_id": batch_id}, rows), batch_id)

    def count(self, table: TelemetryTable) -> int:
        with self.warehouse.write_connection() as db:
            return db.con.execute(f'SELECT count(*) FROM "{table.name}"').fetchone()[0]

    def registered(self) -> set[str]:
        return set(frappe.get_all("Insights Table v3", {"data_source": self.name}, pluck="table"))

    def test_the_store_is_set_up_once_and_its_tables_are_listed_in_insights(self) -> None:
        self.warehouse.ensure_data_source()  # a second migrate changes nothing

        self.assertTrue(frappe.db.exists("Insights Data Source v3", self.name))
        self.assertEqual(self.registered(), TABLE_NAMES)
        self.assertEqual((self.count(EVENTS), self.count(METRICS)), (0, 0))

    def test_without_insights_the_setup_fails_in_plain_words(self) -> None:
        with (
            patch("mailroom.mail_telemetry.warehouse.frappe.get_installed_apps", return_value=["frappe"]),
            self.assertRaisesRegex(frappe.ValidationError, "Install the insights app"),
        ):
            Warehouse("telemetry_missing").ensure_data_source()

    def test_a_migrate_creates_every_table_the_workbook_reads_in_a_new_store(self) -> None:
        Path(get_files_path(f"{self.name}.duckdb", is_private=1)).unlink()

        self.warehouse.ensure_data_source()

        tables = {name for (name,) in self.warehouse.query("SELECT table_name FROM duckdb_tables()", {})}
        self.assertEqual(tables, TABLE_NAMES)

    def test_a_migrate_the_store_file_is_locked_for_logs_it_and_leaves_the_tables_to_the_load(self) -> None:
        errors = error_log_count()

        with patch.object(Warehouse, "write_connection", side_effect=IOException("Could not set lock")):
            self.warehouse.ensure_data_source()

        self.assertEqual(self.registered(), TABLE_NAMES)
        self.assertEqual(error_log_count(), errors + 1)

    def test_a_load_inserts_every_staged_file_and_deletes_it(self) -> None:
        self.stage(EVENTS, [event(), event(level="warn"), event()])
        self.stage(EVENTS, [event(span_id="7", data='{"a":1}')])
        self.stage(METRICS, [metric(type="histogram", count=3, sum=9.5)])

        added = self.warehouse.load_pending()

        self.assertEqual(added, {"events": 4, "metrics": 1})
        self.assertEqual((self.count(EVENTS), self.count(METRICS)), (4, 1))
        self.assertEqual(self.spool.get_pending(EVENTS, 10) + self.spool.get_pending(METRICS, 10), [])

    def test_the_first_load_into_a_new_store_creates_its_tables(self) -> None:
        Path(get_files_path(f"{self.name}.duckdb", is_private=1)).unlink()
        self.warehouse.ensure_data_source()
        self.stage(EVENTS, [event()])

        added = self.warehouse.load_pending()

        self.assertEqual(added, {"events": 1})
        self.assertEqual((self.count(EVENTS), self.count(METRICS)), (1, 0))

    def test_a_load_extracts_the_event_data_the_dashboards_read(self) -> None:
        self.stage(
            EVENTS,
            [
                event(data=STALWART_DATA),
                event(data='{"code": "421", "details": "550 rejected", "elapsed": "soon"}'),
                event(),
            ],
        )

        self.warehouse.load_pending()

        self.assertEqual(self.event_data_columns(), [STALWART_COLUMNS, CODE_ONLY_COLUMNS, NO_DATA_COLUMNS])

    def test_a_refusal_over_a_limit_takes_its_session_s_account(self) -> None:
        """Stalwart names only the throttle's rate; the sign-in, or a JMAP submission's sender, names
        the account. A refusal whose session comes in a later load is named then."""

        refused = '{"id": "MtaInboundThrottle with id t1", "limit": [500, 86400000]}'
        self.stage(
            EVENTS,
            [
                event(event="auth.success", span_id="s1", data='{"accountName": "ana@acme.test"}'),
                event(event="smtp.mail-from", span_id="s1", data='{"from": "sales@acme.test"}'),
                event(event="smtp.rate-limit-exceeded", span_id="s1", data=refused),
                event(event="smtp.mail-from", span_id="s2", data='{"from": "bo@acme.test"}'),
                event(
                    event="smtp.rate-limit-exceeded", span_id="s2", data=refused.replace("86400000", "60000")
                ),
                event(event="smtp.rate-limit-exceeded", span_id="s3", data=refused),
            ],
        )
        self.warehouse.load_pending()
        self.stage(
            EVENTS, [event(event="auth.success", span_id="s3", data='{"accountName": "cy@acme.test"}')]
        )
        self.warehouse.load_pending()  # s3's sign-in arrives late; nothing else is loaded

        with self.warehouse.write_connection() as db:
            rows = db.con.execute(
                "SELECT span_id, account, limit_count, limit_period FROM events"
                " WHERE event = 'smtp.rate-limit-exceeded' ORDER BY span_id"
            ).fetchall()
        self.assertEqual(
            rows,
            [
                ("s1", "ana@acme.test", 500, 86_400_000),
                ("s2", "bo@acme.test", 500, 60_000),
                ("s3", "cy@acme.test", 500, 86_400_000),
            ],
        )

    def test_a_load_takes_the_outbound_scans_and_their_rules(self) -> None:
        record = {
            "time": NOW.replace(tzinfo=UTC).timestamp(),
            "user": "ana@acme.test",
            "action": "reject",
            "score": 16.2,
            "symbols": {"GTUBE": 15.0, "MIME_GOOD": -0.1},
        }
        configure_settings(outbound_scan_mode="Enforce", outbound_scan_reject_score=15)
        rows, symbol_rows, _problems = get_scan_rows([record])
        self.stage(OUTBOUND_SCANS, rows)
        self.stage(OUTBOUND_SCAN_SYMBOLS, symbol_rows)

        added = self.warehouse.load_pending()

        self.assertEqual(added, {"outbound_scans": 1, "outbound_scan_symbols": 2})
        self.assertEqual(
            self.warehouse.query(
                "SELECT account_domain, action, score, reject_score FROM outbound_scans", {}
            ),
            [("acme.test", "reject", 16.2, 15.0)],
        )

    def test_a_refresh_copies_the_outbound_scan_settings_now(self) -> None:
        configure_settings(outbound_scan_mode="Off", outbound_scan_reject_score=6)
        self.warehouse.refresh_tables()
        settings = "SELECT mode, reject_score FROM outbound_scan_settings"
        self.assertEqual(self.warehouse.query(settings, {}), [("Off", 6.0)])

        configure_settings(outbound_scan_mode="Observe", outbound_scan_reject_score=5)
        self.warehouse.refresh_tables()
        self.assertEqual(self.warehouse.query(settings, {}), [("Observe", 5.0)])

    def test_the_outbound_scans_query_compares_every_scan_with_the_reject_score_now(self) -> None:
        configure_settings(outbound_scan_mode="Enforce", outbound_scan_reject_score=15)
        records = [
            {
                "time": NOW.replace(tzinfo=UTC).timestamp(),
                "user": "ana@acme.test",
                "action": "no action",
                "score": score,
            }
            for score in (2.0, 6.0)
        ]
        self.stage(OUTBOUND_SCANS, get_scan_rows(records)[0])
        configure_settings(outbound_scan_mode="Observe", outbound_scan_reject_score=5)
        self.warehouse.load_pending()

        rows = self.run_shipped_query("stalwart-outbound-scans")

        self.assertEqual(
            sorted(
                (row["score"], row["reject_score"], row["outbound_scan_settings_reject_score"])
                for row in rows
            ),
            [(2.0, 15.0, 5.0), (6.0, 15.0, 5.0)],
        )

    def run_shipped_query(self, name: str) -> list[dict]:
        from insights.insights.doctype.insights_data_source_v3.insights_data_source_v3 import db_connections

        operations = json.dumps(shipped_workbook("stalwart")["queries"][name]["operations"])
        workbook = frappe.get_doc({"doctype": "Insights Workbook", "title": self.name}).insert()
        query = frappe.get_doc(
            {
                "doctype": "Insights Query v3",
                "title": name,
                "workbook": workbook.name,
                "is_builder_query": 1,
                "use_live_connection": 1,
                "operations": operations.replace(f'"{DATA_SOURCE}"', f'"{self.name}"'),
            }
        ).insert()
        with db_connections():
            return query.execute()["rows"]

    def test_a_table_from_before_the_extracted_columns_gets_them_filled_on_the_next_load(self) -> None:
        legacy = TelemetryTable(EVENTS.name, EVENTS.schema)
        batch = legacy.get_batch({**ENVELOPE, "batch_id": "old"}, [event(data=STALWART_DATA)])
        with self.warehouse.write_connection() as db:
            db.con.execute(f'DROP TABLE "{EVENTS.name}"')
            db.raw_sql(legacy.create_statement)
            db.con.register("batch", batch)
            db.con.execute(f'INSERT INTO "{EVENTS.name}" SELECT * FROM batch')

        self.warehouse.load_pending()

        self.assertEqual(self.event_data_columns(), [STALWART_COLUMNS])

    def event_data_columns(self) -> list[tuple]:
        names = ", ".join(f'"{column.name}"' for column in EVENT_DATA_COLUMNS)
        with self.warehouse.write_connection() as db:
            return db.con.execute(
                f'SELECT {names} FROM "{EVENTS.name}" ORDER BY "data" NULLS LAST'
            ).fetchall()

    def deltas(self, name: str, labels: str | None = None) -> list[tuple]:
        with self.warehouse.write_connection() as db:
            return db.con.execute(
                'SELECT increase, samples_added FROM "metrics" WHERE name = $name '
                "AND labels IS NOT DISTINCT FROM $labels ORDER BY timestamp, host_ip",
                {"name": name, "labels": labels},
            ).fetchall()

    def test_a_counter_gets_its_increase_per_point_and_its_own_total_after_a_restart(self) -> None:
        self.stage(METRICS, [counter(0, 4), counter(1, 6), counter(2, 6), counter(3, 2), counter(4, 5)])

        self.warehouse.load_pending()

        self.assertEqual(
            self.deltas("auth.success"), [(None, None), (2, None), (0, None), (2, None), (3, None)]
        )

    def test_a_histogram_gets_its_added_sum_and_samples_and_a_restart_its_own_totals(self) -> None:
        # The restart at minute 2 kept the count at 3, but the sum fell.
        points = [histogram(0, 2, 100), histogram(1, 3, 160), histogram(2, 3, 30), histogram(3, 1, 10)]
        self.stage(METRICS, points)

        self.warehouse.load_pending()

        self.assertEqual(self.deltas("delivery.total-time"), [(None, None), (60, 1), (30, 3), (10, 1)])

    def test_a_series_the_hosts_previous_push_lacked_counts_its_whole_total(self) -> None:
        """Stalwart pushes a counter or histogram only once it is above zero."""

        self.stage(METRICS, [counter(0, 4)])
        self.warehouse.load_pending()
        self.stage(METRICS, [counter(1, 4), histogram(1, 1, 30)])
        self.stage(METRICS, [counter(2, 4), histogram(2, 1, 30), counter(2, 2, name="queue.message-queued")])

        self.warehouse.load_pending()

        self.assertEqual(self.deltas("delivery.total-time"), [(30, 1), (0, 0)])
        self.assertEqual(self.deltas("queue.message-queued"), [(2, None)])

    def test_a_gauge_has_no_increase(self) -> None:
        self.stage(METRICS, [metric(timestamp=minutes(0), value=5), metric(timestamp=minutes(1), value=3)])

        self.warehouse.load_pending()

        self.assertEqual(self.deltas("server.memory"), [(None, None), (None, None)])

    def test_a_series_continues_from_its_stored_points_across_loads(self) -> None:
        self.stage(METRICS, [counter(0, 4), counter(5, 10)])
        self.warehouse.load_pending()
        self.stage(METRICS, [counter(6, 12), counter(7, 15)])
        self.stage(METRICS, [counter(2, 7)])  # a late file: against minute 0, not minute 7

        self.warehouse.load_pending()

        self.assertEqual([increase for increase, _ in self.deltas("auth.success")], [None, 3, 6, 2, 3])

    def test_series_are_told_apart_by_host_and_labels_even_when_none_are_set(self) -> None:
        labelled = '{"protocol": "smtp"}'
        self.stage(METRICS, [counter(0, 1), counter(0, 50, labels=labelled), counter(1, 3)])
        self.stage(METRICS, [counter(1, 52, labels=labelled), counter(2, 4)])
        self.spool.write(
            METRICS,
            METRICS.get_batch({**ENVELOPE, "host_ip": "203.0.113.6", "batch_id": "other"}, [counter(2, 100)]),
            "other",
        )

        self.warehouse.load_pending()

        self.assertEqual([increase for increase, _ in self.deltas("auth.success")], [None, 2, 1, None])
        self.assertEqual([increase for increase, _ in self.deltas("auth.success", labelled)], [None, 2])

    def test_a_table_from_before_the_delta_columns_gets_them_filled_on_the_next_load(self) -> None:
        legacy = TelemetryTable(METRICS.name, METRICS.schema)
        rows = [counter(0, 4), counter(1, 6), histogram(1, 3, 160), histogram(2, 4, 200)]
        batch = legacy.get_batch({**ENVELOPE, "batch_id": "old"}, rows)
        with self.warehouse.write_connection() as db:
            db.con.execute(f'DROP TABLE "{METRICS.name}"')
            db.raw_sql(legacy.create_statement)
            db.con.register("batch", batch)
            db.con.execute(f'INSERT INTO "{METRICS.name}" SELECT * FROM batch')
        self.stage(METRICS, [counter(2, 9)])

        self.warehouse.load_pending()

        self.assertEqual(self.deltas("auth.success"), [(None, None), (2, None), (3, None)])
        self.assertEqual(self.deltas("delivery.total-time"), [(160, 3), (40, 1)])

    def test_current_metrics_hold_the_newest_gauge_of_every_node_still_pushing(self) -> None:
        silent = {**ENVELOPE, "host_ip": "203.0.113.6", "hostname": "n2", "batch_id": "silent"}
        self.stage(METRICS, [metric(timestamp=minutes(50), value=5), metric(timestamp=minutes(58), value=7)])
        self.stage(METRICS, [counter(58, 3), metric(timestamp=minutes(58), name="queue.count", value=2)])
        self.spool.write(
            METRICS, METRICS.get_batch(silent, [metric(timestamp=minutes(45), value=9)]), "silent"
        )

        self.warehouse.load_pending()

        with self.warehouse.write_connection() as db:
            current = db.con.execute(
                f'SELECT host_ip, hostname, name, value FROM "{CURRENT_METRICS.name}" ORDER BY name'
            ).fetchall()
        self.assertEqual(
            current, [("203.0.113.5", "n1", "queue.count", 2), ("203.0.113.5", "n1", "server.memory", 7)]
        )

    def test_a_file_left_behind_after_its_commit_is_not_loaded_twice(self) -> None:
        self.stage(EVENTS, [event(), event()], batch_id="b1")
        self.warehouse.load_pending()
        self.stage(EVENTS, [event(), event()], batch_id="b1")  # as if the run died before the delete
        self.stage(EVENTS, [event()], batch_id="b2")

        added = self.warehouse.load_pending()

        self.assertEqual(added, {"events": 1})
        self.assertEqual(self.count(EVENTS), 3)
        self.assertEqual(self.spool.get_pending(EVENTS, 10), [])

    def test_a_backlog_drains_in_one_run_chunk_by_chunk(self) -> None:
        for _ in range(5):
            self.stage(EVENTS, [event()])

        with (
            patch("mailroom.mail_telemetry.warehouse.BATCH_FILES", 2),
            patch.object(Warehouse, "load", wraps=self.warehouse.load) as load,
        ):
            added = self.warehouse.load_pending()

        self.assertEqual((added, load.call_count), ({"events": 5}, 3))
        self.assertEqual(self.spool.get_pending(EVENTS, 10), [])

    def test_a_file_the_loader_cannot_read_is_moved_aside_and_the_rest_load(self) -> None:
        directory = self.spool.get_directory(EVENTS)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "0-garbage.parquet").write_bytes(b"not parquet")
        damaged = self.stage(EVENTS, [event(data='{"k": "%s"}' % ("x" * 2000))], batch_id="0-damaged")
        content = bytearray(damaged.read_bytes())
        content[8:40] = b"\xff" * 32  # inside the first data page; the footer and its schema stay intact
        damaged.write_bytes(content)
        self.spool.write(
            EVENTS, METRICS.get_batch({**ENVELOPE, "batch_id": "0-wrong"}, [metric()]), "0-wrong"
        )
        self.stage(EVENTS, [event()])
        errors = error_log_count()

        added = self.warehouse.load_pending()

        self.assertEqual(added, {"events": 1})
        rejected = self.spool.root / "rejected" / "events"
        self.assertEqual(
            sorted(p.name for p in rejected.iterdir()),
            ["0-damaged.parquet", "0-garbage.parquet", "0-wrong.parquet"],
        )
        self.assertEqual(error_log_count(), errors + 3)

    def test_a_lock_that_cannot_be_taken_keeps_the_files_for_the_next_run(self) -> None:
        path = self.stage(EVENTS, [event()])
        errors = error_log_count()

        with patch.object(Warehouse, "write_connection", side_effect=IOException("Could not set lock")):
            added = self.warehouse.load_pending()

        self.assertEqual(added, {})
        self.assertTrue(path.exists())
        self.assertEqual(error_log_count(), errors + 1)  # the table refresh fails, so no load is tried

    def test_the_prune_removes_only_rows_past_the_retention(self) -> None:
        self.stage(
            EVENTS, [event(timestamp=NOW - timedelta(days=31)), event(timestamp=NOW - timedelta(days=29))]
        )
        self.stage(METRICS, [metric(timestamp=NOW - timedelta(days=31))])
        self.warehouse.load_pending()

        self.warehouse.prune_expired()

        self.assertEqual((self.count(EVENTS), self.count(METRICS)), (1, 0))

    def stored_times(self, table: TelemetryTable) -> list[tuple]:
        with self.warehouse.write_connection() as db:
            return db.con.execute(f'SELECT "timestamp", received_at FROM "{table.name}"').fetchall()

    def run_utc_patch(self) -> None:
        with (
            patch("mailroom.patches.store_telemetry_times_in_utc.Warehouse", return_value=self.warehouse),
            patch("frappe.utils.get_system_timezone", return_value="Asia/Kolkata"),
        ):
            store_telemetry_times_in_utc.execute()

    def test_the_utc_patch_moves_the_stored_and_the_staged_times_out_of_the_system_timezone(self) -> None:
        local = datetime(2026, 7, 1, 12, 0)
        envelope = {**ENVELOPE, "received_at": local}
        self.spool.write(
            EVENTS, EVENTS.get_batch({**envelope, "batch_id": "stored"}, [event(timestamp=local)]), "stored"
        )
        self.warehouse.load_pending()
        self.spool.write(
            METRICS,
            METRICS.get_batch({**envelope, "batch_id": "staged"}, [metric(timestamp=local)]),
            "staged",
        )

        self.run_utc_patch()

        utc = datetime(2026, 7, 1, 6, 30)
        self.assertEqual(
            (self.stored_times(EVENTS), self.stored_times(METRICS)), ([(utc, utc)], [(utc, utc)])
        )

    def test_the_utc_patch_moves_nothing_while_a_staged_file_cannot_be_loaded(self) -> None:
        local = datetime(2026, 7, 1, 12, 0)
        self.stage(EVENTS, [event(timestamp=local)])
        self.warehouse.load_pending()
        self.stage(EVENTS, [event(timestamp=local)])

        with patch.object(self.warehouse, "load_pending"), self.assertRaises(frappe.ValidationError):
            self.run_utc_patch()

        self.assertEqual([row[0] for row in self.stored_times(EVENTS)], [local])

    def test_the_usage_patch_adds_the_failed_and_received_mail_the_events_name(self) -> None:
        cluster = make_cluster()
        make_node(cluster, ipv4=ENVELOPE["host_ip"])
        # Inserted as rows: the documents' hooks would need an active cluster to push to.
        for doctype, email, stalwart_id in (
            ("Mail Account", "ana@acme.test", "d"),
            ("Mail Group", "team@acme.test", "ba"),
        ):
            mailbox = {
                "doctype": doctype,
                "email": email,
                "cluster": cluster.name,
                "stalwart_id": stalwart_id,
            }
            frappe.get_doc(mailbox).db_insert()
            self.addCleanup(frappe.db.delete, "Mail Usage", {"account": email})
        yesterday = NOW - timedelta(days=1)

        def failed(queue_id: int, to: str, sender: str = "Ana@acme.test", **fields) -> dict:
            data = json.dumps({"queueId": queue_id, "from": sender, "to": to})
            return event(event="delivery.dsn-perm-fail", data=data, **fields)

        def stored(queue_id: int, account_id: int, kind: str = "ham", **fields) -> dict:
            data = json.dumps({"queueId": queue_id, "accountId": account_id, "to": ["ana@acme.test"]})
            return event(event=f"message-ingest.{kind}", data=data, **fields)

        self.stage(
            EVENTS,
            [
                failed(1, "gone@example.com"),
                failed(1, "gone@example.com"),  # the WebHook sent it again
                failed(1, "full@example.com"),
                failed(2, "gone@example.com", timestamp=yesterday),
                stored(3, 3),
                stored(4, 3, "spam"),
                stored(4, 32),  # the same message, stored for the group too
                # Left out: mail from outside, a mailbox the cluster does not have, a day the
                # retention has passed, and an event that counts nothing.
                failed(5, "ana@acme.test", sender="out@example.com"),
                stored(6, 99),
                stored(7, 3, timestamp=NOW - timedelta(days=40)),
                event(data=json.dumps({"queueId": 8, "from": "ana@acme.test", "to": "bo@example.com"})),
            ],
        )
        patched = patch(f"{fill_mail_usage_from_telemetry.__name__}.Warehouse", return_value=self.warehouse)
        with patched, patch(f"{fill_mail_usage_from_telemetry.__name__}.retention_days", return_value=30):
            fill_mail_usage_from_telemetry.execute()

        rows = frappe.get_all(
            "Mail Usage",
            {"cluster": cluster.name},
            ["account_type", "account", "date", "sent", "failed", "received", "spam"],
            order_by="account, date",
            as_list=True,
        )
        self.assertEqual(
            rows,
            (
                ("Mail Account", "ana@acme.test", yesterday.date(), 0, 1, 0, 0),
                ("Mail Account", "ana@acme.test", NOW.date(), 0, 2, 2, 1),
                ("Mail Group", "team@acme.test", NOW.date(), 0, 0, 1, 0),
            ),
        )

    def test_node_and_domain_records_are_copied_beside_the_telemetry(self) -> None:
        cluster = make_cluster()
        node = make_node(cluster, ipv4="203.0.113.77", ipv6_address="2001:db8::77")
        # Inserted as rows: the documents' hooks would need an active cluster to push to.
        tenant = frappe.get_doc(
            {
                "doctype": "Mail Tenant",
                "name": str(uuid7()),
                "title": "Acme",
                "user": "Administrator",
            }
        )
        tenant.db_insert()
        frappe.get_doc(
            {
                "doctype": "Mail Domain",
                "domain_name": "acme.frappe.test",
                "tenant": tenant.name,
                "cluster": cluster.name,
            }
        ).db_insert()
        frappe.get_doc(
            {
                "doctype": "Egress Gateway",
                "name": "g1.blr.frappe.test",
                "hostname": "g1.blr.frappe.test",
                "cluster": cluster.name,
                "ipv4_address": "203.0.113.88",
                "status": "Active",
            }
        ).db_insert()

        self.warehouse.load_pending()

        # Only what this test made: the site may hold clusters and tenants of its own.
        with self.warehouse.write_connection() as db:
            nodes = db.con.execute(
                'SELECT host_ip, hostname, cluster, role FROM "nodes" WHERE cluster = ? ORDER BY host_ip',
                [cluster.name],
            ).fetchall()
            domains = db.con.execute(
                'SELECT domain, tenant, tenant_title FROM "mail_domains" WHERE tenant = ?', [tenant.name]
            ).fetchall()
        self.assertEqual(
            nodes,
            [
                ("2001:db8::77", node.hostname, cluster.name, "full"),
                ("203.0.113.77", node.hostname, cluster.name, "full"),
                ("203.0.113.88", "g1.blr.frappe.test", cluster.name, "gateway"),
            ],
        )
        self.assertEqual(domains, [("acme.frappe.test", tenant.name, "Acme")])
        self.assertEqual(self.registered(), TABLE_NAMES)

    def test_a_retention_under_a_day_falls_back_to_the_default(self) -> None:
        with patch("mailroom.mail_telemetry.warehouse.get_config", return_value=-5):
            self.assertEqual(self.warehouse.retention_days, 90)
