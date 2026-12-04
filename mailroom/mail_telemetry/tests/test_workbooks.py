import json
import re
import unittest
from pathlib import Path

from mailroom.mail_telemetry import EVENT_DATA_COLUMNS, METRIC_NAMES, OUTBOUND_SCAN_SYMBOLS, OUTBOUND_SCANS

WORKBOOKS = Path(__file__).resolve().parents[1] / "insights_workbook"
MAIL_DOCTYPES = Path(__file__).resolve().parents[2] / "mail_service" / "doctype"
FRAME_COLUMNS = {"name", "creation", "modified", "owner", "modified_by"}


def shipped_workbook(name: str) -> dict:
    return json.loads((WORKBOOKS / name / f"{name}.json").read_text())


def joined_columns(operations: list[dict]) -> set[str]:
    """Insights prefixes a joined column the source also has with the joined table's name."""

    return {
        f"{join['table']['table_name']}_{name}" if name in OUTBOUND_SCANS.columns else name
        for join in operations
        if join["type"] == "join"
        for name in (column["column_name"] for column in join["select_columns"])
    }


class TestShippedWorkbooks(unittest.TestCase):
    def test_metric_charts_are_plotted_per_hour(self) -> None:
        """A gauge sampled every minute shows one point per day when bucketed by day; the host
        and Stalwart metric lines bucket by hour, with room for a week of points per host."""

        for workbook in ("stalwart",):
            for name, chart in shipped_workbook(workbook)["charts"].items():
                x_axis = chart["config"].get("x_axis", {}).get("dimension", {})
                if x_axis.get("column_name") != "timestamp" or "metrics" not in chart["query"]:
                    continue
                with self.subTest(chart=name):
                    self.assertEqual(x_axis.get("granularity"), "hour")
                    self.assertGreaterEqual(chart["config"].get("limit", 0), 1000)
                    self.assertNotIn("per day", chart.get("info") or "")

    def test_no_chart_shares_a_name_with_a_query(self) -> None:
        """A chart runs as a query named after itself, so a source query of the same name reads as circular."""

        workbook = shipped_workbook("stalwart")
        self.assertFalse(set(workbook["charts"]) & set(workbook["queries"]))

    def test_filters_sit_side_by_side_from_the_left(self) -> None:
        for name, dashboard in shipped_workbook("stalwart")["dashboards"].items():
            layouts = [item["layout"] for item in dashboard["items"] if item["type"] == "filter"]
            with self.subTest(dashboard=name):
                self.assertEqual(
                    sorted(layout["x"] for layout in layouts), [index * 4 for index in range(len(layouts))]
                )

    def test_line_charts_draw_plain_lines(self) -> None:
        for name, chart in shipped_workbook("stalwart")["charts"].items():
            if chart["chart_type"] == "Line":
                with self.subTest(chart=name):
                    self.assertFalse(chart["config"]["y_axis"].get("show_area"))
                    self.assertFalse(chart["config"]["y_axis"].get("stack"))

    def test_every_metric_the_workbook_reads_is_one_stalwart_exports(self) -> None:
        workbook = shipped_workbook("stalwart")
        names = set(re.findall(r"metric == '([^']+)'", json.dumps(workbook)))
        for chart in workbook["charts"].values():
            for rule in chart["config"].get("filters", {}).get("filters", []):
                if rule["column"]["column_name"] == "metric" and rule["operator"] == "in":
                    names.update(rule["value"])

        self.assertEqual(names, set(METRIC_NAMES))

    def test_current_readings_take_the_host_filter_and_leave_the_date_filter_off(self) -> None:
        """A current value is the newest reading, so a period would only hide it."""

        workbook = shipped_workbook("stalwart")
        current = {name for name, chart in workbook["charts"].items() if "current" in chart["query"]}
        for name, dashboard in workbook["dashboards"].items():
            shown = {item["chart"] for item in dashboard["items"] if item["type"] == "chart"} & current
            links = {
                item["filter_name"]: set(item["links"])
                for item in dashboard["items"]
                if item["type"] == "filter"
            }
            if shown:
                with self.subTest(dashboard=name):
                    self.assertFalse(shown & links["Date Range"])
                    self.assertLessEqual(shown, links["Host"])

    def test_every_dashboard_opens_on_a_bounded_date_range(self) -> None:
        """Without a default every chart reads the whole retention on the first load."""

        for workbook in ("stalwart",):
            for name, dashboard in shipped_workbook(workbook)["dashboards"].items():
                for item in dashboard["items"]:
                    if item["type"] == "filter" and item["filter_type"] == "Date":
                        with self.subTest(dashboard=name):
                            self.assertEqual(item["default_operator"], "within")
                            self.assertTrue(item.get("default_value"))

    def test_the_events_query_reads_the_extracted_columns_instead_of_parsing_data(self) -> None:
        query = shipped_workbook("stalwart")["queries"]["stalwart-events"]
        mutates = [operation for operation in query["operations"] if operation["type"] == "mutate"]
        selected = next(operation for operation in query["operations"] if operation["type"] == "select")

        for mutate in mutates:
            self.assertNotIn("data", mutate["expression"]["expression"])
        self.assertLessEqual({column.name for column in EVENT_DATA_COLUMNS}, set(selected["column_names"]))

    def test_the_usage_queries_read_fields_the_doctypes_have(self) -> None:
        """The queries name Mail Usage columns; a renamed field fails here,
        not on an operator's dashboard."""

        def fields(doctype: str) -> set[str]:
            path = MAIL_DOCTYPES / doctype / f"{doctype}.json"
            return {field["fieldname"] for field in json.loads(path.read_text())["fields"]} | FRAME_COLUMNS

        queries = shipped_workbook("stalwart")["queries"]
        computed = {"tenant_label", "limit_used", "is_current"}
        for name in ("stalwart-sending-usage", "stalwart-usage-by-tenant"):
            operations = queries[name]["operations"]
            selected = next(op for op in operations if op["type"] == "select")["column_names"]
            with self.subTest(query=name):
                self.assertEqual(operations[0]["table"]["table_name"], "tabMail Usage")
                self.assertLessEqual(set(selected) - computed, fields("mail_usage"))

        operations = queries["stalwart-sending-usage"]["operations"]
        # A day on which an account or group only received mail stays out of the sending charts.
        kept = operations[1]["filters"][0]
        self.assertEqual((kept["column"]["column_name"], kept["operator"], kept["value"]), ("sent", ">", 0))
        # A row outlives its account and keeps its own tenant and cluster, so nothing joins the account.
        tables = {op["table"]["table_name"] for op in operations if op["type"] == "join"}
        self.assertNotIn("tabMail Account", tables)

    def test_sending_usage_marks_the_utc_day_as_current(self) -> None:
        """Rows are UTC days; the site's today, and the latest day with rows, are both wrong ones."""

        operations = shipped_workbook("stalwart")["queries"]["stalwart-sending-usage"]["operations"]
        current = next(op for op in operations if op.get("new_name") == "is_current")
        self.assertEqual(current["type"], "sql_column")
        self.assertIn("utc_timestamp()", current["raw_sql"])

    def test_the_sending_usage_filters_reach_every_chart(self) -> None:
        """The date range picks the days of the history charts; the others show today."""

        workbook = shipped_workbook("stalwart")
        dashboard = workbook["dashboards"]["stalwart-sending-usage"]
        charts = {item["chart"] for item in dashboard["items"] if item["type"] == "chart"}
        self.assertTrue(charts <= set(workbook["charts"]))
        history = {
            "stalwart-sending-by-day",
            "stalwart-account-sending-history",
            "stalwart-send-limit-refusals",
        }
        for item in dashboard["items"]:
            if item["type"] == "filter":
                with self.subTest(filter=item["filter_name"]):
                    expected = history if item["filter_name"] == "Date Range" else charts
                    self.assertEqual(set(item["links"]), expected)
                    if item["filter_name"] == "Date Range":
                        # A week always holds the UTC day, which "today" in the site's zone may not.
                        self.assertEqual(item["default_value"], "Last 7 Day (include current)")

    def test_the_outbound_scan_queries_read_columns_the_tables_have(self) -> None:
        queries = shipped_workbook("stalwart")["queries"]
        for name, table in (
            ("stalwart-outbound-scans", OUTBOUND_SCANS),
            ("stalwart-outbound-scan-symbols", OUTBOUND_SCAN_SYMBOLS),
        ):
            operations = queries[name]["operations"]
            mutated = {operation["new_name"] for operation in operations if operation["type"] == "mutate"}
            selected = next(operation for operation in operations if operation["type"] == "select")
            with self.subTest(query=name):
                self.assertEqual(operations[0]["table"]["table_name"], table.name)
                self.assertLessEqual(
                    set(selected["column_names"]),
                    {
                        *table.columns,
                        *(column.name for column in table.derived),
                        *mutated,
                        *joined_columns(operations),
                    },
                )

    def test_the_outbound_scan_charts_count_against_the_reject_score_now(self) -> None:
        """The reject score a scan stored is the one it arrived under; a new score must count every day shown."""

        workbook = shipped_workbook("stalwart")
        operations = workbook["queries"]["stalwart-outbound-scans"]["operations"]
        self.assertIn("outbound_scan_settings_reject_score", joined_columns(operations))
        for name, chart in workbook["charts"].items():
            if chart["query"] == "stalwart-outbound-scans":
                with self.subTest(chart=name):
                    self.assertNotRegex(json.dumps(chart["config"]), r"[^_]reject_score")

    def test_the_account_scores_show_each_count_as_a_share_of_the_messages(self) -> None:
        values = shipped_workbook("stalwart")["charts"]["stalwart-outbound-accounts"]["config"]["values"]
        self.assert_shares_follow_counts(values, ("Over Reject Score", "Refused"))

    def test_the_scan_readings_show_each_count_as_a_share_of_the_scanned_messages(self) -> None:
        workbook = shipped_workbook("stalwart")
        config = workbook["charts"]["stalwart-outbound-scan-readings"]["config"]
        self.assert_shares_follow_counts(
            config["number_columns"], ("Refused", "Over Reject Score, Not Refused")
        )
        self.assertEqual(len(config["number_column_options"]), len(config["number_columns"]))

        cards = [
            item
            for item in workbook["dashboards"]["stalwart-outbound-scan"]["items"]
            if item.get("chart") == "stalwart-outbound-scan-readings"
        ]
        self.assertEqual(
            [card["reading"] for card in cards], [column["id"] for column in config["number_columns"]]
        )
        self.assertEqual({card["layout"]["y"] for card in cards}, {2})
        self.assertEqual(sum(card["layout"]["w"] for card in cards), 20)

    def assert_shares_follow_counts(self, measures: list[dict], counts: tuple[str, ...]) -> None:
        by_name = {measure["measure_name"]: measure for measure in measures}
        names = list(by_name)
        for count in counts:
            with self.subTest(count):
                share = by_name[f"{count} (%)"]
                self.assertEqual(names.index(f"{count} (%)"), names.index(count) + 1)
                self.assertEqual(share["format"], "percent")
                self.assertEqual(
                    share["expression"]["expression"],
                    f"{by_name[count]['expression']['expression']} / count()",
                )

    def test_the_outbound_scan_filters_reach_every_chart(self) -> None:
        workbook = shipped_workbook("stalwart")
        dashboard = workbook["dashboards"]["stalwart-outbound-scan"]
        charts = {item["chart"] for item in dashboard["items"] if item["type"] == "chart"}
        self.assertTrue(charts <= set(workbook["charts"]))
        for item in dashboard["items"]:
            if item["type"] == "filter":
                with self.subTest(filter=item["filter_name"]):
                    self.assertEqual(set(item["links"]), charts)
