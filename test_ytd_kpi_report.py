"""YTD report regressions; no database connection or email delivery required."""
import argparse
import unittest
from datetime import date, datetime, timezone
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock, patch

from openpyxl import load_workbook

from scripts import send_daily_kpi_report as reporting


def window(start="2026-09-10", end="2026-09-10", tz="Asia/Kolkata"):
    return reporting.build_window(argparse.Namespace(
        from_date=start, to_date=end, date=None, yesterday=False,
        days=None, timezone=tz,
    ))


def report_data():
    return {key: [] for key in (
        "daily_rows", "new_user_rows", "mobile_message_rows", "api_rows",
        "feature_usage_rows", "mobile_feature_usage_rows",
    )}


def ytd_data():
    return {
        "activity_rows": [], "new_user_rows": [],
        "engagement": {}, "mobile_user_rows": [],
    }


class YtdKpiReportTests(unittest.IsolatedAsyncioTestCase):
    def test_calendar_year_and_inclusive_timezone_boundaries(self):
        for start, end in (
            ("2026-09-10", "2026-09-10"),
            ("2025-12-20", "2026-01-01"),
            ("2024-02-01", "2024-02-29"),
        ):
            with self.subTest(end=end):
                selected = window(start, end)
                ytd = reporting.build_ytd_window(selected)
                self.assertEqual(ytd.start_day, date(selected.end_day.year, 1, 1))
                self.assertEqual(ytd.end_day, selected.end_day)
                self.assertEqual(ytd.end_utc, selected.end_utc)
                self.assertEqual(ytd.start_utc, datetime(
                    selected.end_day.year - 1, 12, 31, 18, 30, tzinfo=timezone.utc,
                ))

    async def test_ytd_loader_uses_only_historical_tables(self):
        engine = MagicMock()
        engine.connect.return_value.__aenter__ = AsyncMock(return_value=AsyncMock())
        engine.connect.return_value.__aexit__ = AsyncMock(return_value=False)
        engine.dispose = AsyncMock()
        ytd = reporting.build_ytd_window(window())
        with patch.object(reporting, "create_async_engine", return_value=engine), \
             patch.object(reporting, "table_exists", AsyncMock(return_value=True)) as exists, \
             patch.object(reporting, "table_columns", AsyncMock(return_value=set())), \
             patch.object(reporting, "fetch_all", AsyncMock(return_value=[])) as fetch:
            data = await reporting.load_ytd_report_data("postgresql+asyncpg://test", ytd)
        self.assertEqual(data, ytd_data())
        exists.assert_not_awaited()
        self.assertEqual(fetch.await_count, 4)
        for call in fetch.call_args_list:
            sql, params = call.args[1:]
            self.assertNotIn("chatbot_feature_usage_events", sql)
            self.assertNotIn("external_api_daily_counts", sql)
            for snapshot_field in ("is_registered", "stage", "status", "language"):
                self.assertNotIn(snapshot_field, sql)
            self.assertEqual(params["start_utc"], ytd.start_utc)
            self.assertEqual(params["end_utc"], ytd.end_utc)
            self.assertEqual(params["tz"], ytd.timezone_name)
            self.assertIn("created_at >= :start_utc", sql)
            self.assertIn("created_at < :end_utc", sql)
            if "FROM messages" in sql:
                self.assertIn("c.user_id", sql)
                self.assertNotIn("m.user_id", sql)
                self.assertIn("JOIN conversations c ON c.id = m.conversation_id", sql)
        mobile_sql = fetch.call_args_list[-1].args[1]
        self.assertIn("GROUP BY u.id, u.mobile_number, u.created_at", mobile_sql)
        self.assertIn("JOIN users u ON u.id = c.user_id", mobile_sql)
        self.assertIn("m.sender = 'user'", mobile_sql)
        self.assertIn("ORDER BY u.mobile_number", mobile_sql)
        self.assertIn("HAVING COUNT(*) FILTER (WHERE m.sender = 'user') > 0", mobile_sql)
        self.assertIn("COUNT(*) FILTER (WHERE m.sender = 'assistant')", mobile_sql)
        self.assertNotIn("WHERE m.sender = 'user'\n", mobile_sql)
        engine.dispose.assert_awaited_once()

    def test_workbook_uses_historical_ytd_totals_and_monthly_trends(self):
        selected = window()
        daily, ytd = report_data(), ytd_data()
        daily["daily_rows"] = [{"day": selected.end_day, "user_messages": 2}]
        ytd["activity_rows"] = [
            {"month": None, "unique_users": 2, "user_messages": 9, "assistant_messages": 11,
             "tool_messages": 1, "total_messages": 21, "active_conversations": 3, "active_days": 4},
            {"month": date(2026, 1, 1), "unique_users": 2, "user_messages": 7, "assistant_messages": 8,
             "tool_messages": 1, "total_messages": 16, "active_conversations": 2, "active_days": 3},
            {"month": date(2026, 9, 1), "unique_users": 2, "user_messages": 2, "assistant_messages": 3,
             "total_messages": 5, "active_conversations": 2, "active_days": 1},
        ]
        ytd["new_user_rows"] = [
            {"month": None, "new_users": 2}, {"month": date(2026, 1, 1), "new_users": 2},
        ]
        ytd["conversation_rows"] = [
            {"month": None, "new_conversations": 1},
            {"month": date(2026, 1, 1), "new_conversations": 1},
        ]
        ytd["engagement"] = {
            "existing_active_users": 1, "repeat_day_users": 2,
            "single_message_users": 0, "user_days": 6,
        }
        ytd["mobile_user_rows"] = [
            {"mobile_number": "+919999999999", "user_created_day": date(2025, 12, 1),
             "first_user_message_day": date(2026, 1, 1), "last_user_message_day": date(2026, 9, 10),
             "user_messages": 6, "assistant_messages": 8, "total_messages": 15,
             "active_days": 4, "active_months": 2},
            {"mobile_number": "001234567890", "user_created_day": date(2026, 1, 2),
             "first_user_message_day": date(2026, 1, 2), "last_user_message_day": date(2026, 9, 10),
             "user_messages": 3, "assistant_messages": 3, "total_messages": 6,
             "active_days": 2, "active_months": 2},
        ]
        # Extra API/feature data must never leak into the historical YTD sheet.
        ytd["api_rows"] = [{
            "day": date(2026, 1, 1), "api_name": "evolve.register",
            "total_calls": 3, "success_calls": 2, "failure_calls": 1,
        }]
        ytd["feature_usage_rows"] = [{"event_name": "RECENT FEATURE SENTINEL"}]
        filename, content = reporting.build_excel_report(daily, selected, ytd)
        workbook = load_workbook(BytesIO(content))
        self.assertEqual(workbook.sheetnames,
                         ["Mobile Feature Usage", "Report Summary", "YTD KPI Report", "Monthly Feature Usage"])
        self.assertIn("2026-09-10", filename)
        ws = workbook["YTD KPI Report"]
        self.assertEqual(ws["C1"].value, "Period: 2026-01-01 to 2026-09-10")
        rows = list(ws.values)
        values = {row[0]: row[1] for row in rows if row[0]}
        self.assertEqual(values["Total Unique Users"], 2)
        self.assertEqual(values["New Users Came"], 2)
        self.assertEqual(values["Total User Messages"], 9)
        self.assertEqual(values["Total Agent Messages"], 11)
        self.assertNotIn("New Users Who Messaged", values)
        self.assertEqual(values["Existing Users Who Messaged"], 1)
        self.assertEqual(values["Users Active on Multiple Days"], 2)
        self.assertEqual(values["Total Messages"], 21)
        self.assertEqual(values["User Messages per Active User"], 4.5)
        self.assertEqual(values["Average Daily Active Users"], round(6 / 253, 2))
        self.assertNotIn("Flow Completion KPIs", values)
        self.assertNotIn("Evolve API Health", values)
        cells = [cell for row in rows for cell in row]
        self.assertNotIn("Feature Usage", cells)
        self.assertNotIn("RECENT FEATURE SENTINEL", cells)
        self.assertNotIn("evolve.register", cells)
        for removed_label in (
            "Total Tool Messages", "Tool Messages", "New Conversations",
            "Conversations with User Activity", "User Messages per Active Conversation",
        ):
            self.assertNotIn(removed_label, cells)
        monthly = [row for row in rows if isinstance(row[0], datetime)]
        self.assertEqual(len(monthly), 9)
        self.assertEqual(monthly[0][1:3], (2, 2))
        self.assertEqual(monthly[1][1:7], (0,) * 6)
        self.assertEqual(monthly[-1][1], 2)
        # Users recur across months; don't add monthly distinct counts.
        self.assertEqual(sum(row[1] for row in monthly), 4)
        self.assertEqual(values["Total Unique Users"], 2)
        daily_values = {row[0]: row[1] for row in workbook["Report Summary"].values if row[0]}
        self.assertEqual(daily_values["Total User Messages"], 2)
        self.assertIn("Feature Usage", daily_values)
        mobile_header = next(cell.row for cell in ws["A"] if cell.value == "Mobile Number")
        mobile_cells = [ws.cell(row=mobile_header + offset, column=1) for offset in (1, 2)]
        self.assertEqual([cell.value for cell in mobile_cells], ["+919999999999", "001234567890"])
        self.assertTrue(all(cell.data_type == "s" and cell.number_format == "@" for cell in mobile_cells))
        analytics = [list(row) for row in ws.iter_rows(
            min_row=mobile_header + 1, max_row=mobile_header + 2, values_only=True,
        )]
        self.assertEqual(analytics[0][1:4], [datetime(2025, 12, 1), datetime(2026, 1, 1), datetime(2026, 9, 10)])
        self.assertEqual(analytics[0][4:], [6, 8, 15, 4, 2, 1.5, 0])
        self.assertEqual(analytics[1][4:], [3, 3, 6, 2, 2, 1.5, 0])
        self.assertEqual(sum(row[4] for row in analytics), values["Total User Messages"])
        self.assertEqual(sum(row[5] for row in analytics), values["Total Agent Messages"])
        self.assertEqual(sum(row[6] for row in analytics), values["Total Messages"])

    def test_empty_year_and_undefined_ratios(self):
        ytd_window = reporting.build_ytd_window(window("2024-02-29", "2024-02-29"))
        tables = reporting.build_ytd_summary_tables(ytd_data(), ytd_window)
        summary = {row[0]: row[1] for row in tables[0][2]}
        self.assertEqual(summary["Total Unique Users"], 0)
        self.assertEqual(summary["User Messages per Active User"], "N/A")
        self.assertEqual(summary["Average Daily Active Users"], 0)
        self.assertEqual([row[0] for row in tables[1][2]], [date(2024, 1, 1), date(2024, 2, 1)])
        self.assertTrue(all(row[1:] == [0] * 6 for row in tables[1][2]))
        self.assertEqual(tables[2][0], "YTD Mobile Analytics")
        self.assertEqual(tables[2][2], [])

    def test_mobile_recency_uses_report_end_date_and_handles_single_day(self):
        data = ytd_data()
        data["mobile_user_rows"] = [{
            "mobile_number": "001234567890", "user_created_day": date(2023, 12, 31),
            "first_user_message_day": date(2024, 2, 28), "last_user_message_day": date(2024, 2, 28),
            "user_messages": 1, "assistant_messages": 0, "total_messages": 1,
            "active_days": 1, "active_months": 1,
        }]
        ytd_window = reporting.build_ytd_window(window("2024-02-29", "2024-02-29"))
        mobile_table = reporting.build_ytd_summary_tables(data, ytd_window)[2]
        self.assertEqual(mobile_table[2][0][4:], [1, 0, 1, 1, 1, 1.0, 1])

    def test_monthly_feature_usage_sheet_format(self):
        monthly_data = [
            {"event_date": date(2026, 9, 25), "mobile_number": "916395691735", "event_key": "rewards.balance", "usage_count": 2},
            {"event_date": date(2026, 9, 25), "mobile_number": "916395691735", "event_key": "rewards.tier", "usage_count": 1},
            {"event_date": date(2026, 10, 1), "mobile_number": "919876543210", "event_key": "upload.scan_qr", "usage_count": 3},
        ]
        headers, rows = reporting.build_monthly_feature_usage_sheet(monthly_data)
        self.assertEqual(headers[:3], ["Month", "Date", "Contractor Mob No"])
        self.assertEqual(len(rows), 2)
        # Row 1: Sep-26, 25-09-2026, 916395691735, rewards.balance + rewards.tier = 3, ...
        self.assertEqual(rows[0][:3], ["Sep-26", "25-09-2026", "916395691735"])
        self.assertEqual(rows[0][3], 3)
        # Row 2: Oct-26, 01-10-2026, 919876543210
        self.assertEqual(rows[1][:3], ["Oct-26", "01-10-2026", "919876543210"])
        self.assertEqual(rows[1][4], 3)

    def test_feature_usage_period_keeps_exact_inception_and_advances_through_today(self):
        first = date(2025, 9, 25)
        for today in (date(2025, 9, 25), date(2026, 1, 1), date(2026, 11, 25)):
            with self.subTest(today=today):
                period = reporting.build_feature_usage_window(first, "Asia/Kolkata", current_day=today)
                self.assertEqual(period.start_day, first)
                self.assertEqual(period.start_utc, datetime(2025, 9, 24, 18, 30, tzinfo=timezone.utc))
                self.assertEqual(period.end_day, today)
                self.assertEqual(period.end_utc, window(today.isoformat(), today.isoformat()).end_utc)
        with self.assertRaises(ValueError):
            reporting.build_feature_usage_window(date(2026, 11, 26), "Asia/Kolkata", current_day=date(2026, 11, 25))

    async def test_feature_loader_discovers_inception_and_uses_current_local_date(self):
        conn = AsyncMock()
        conn.scalar.return_value = date(2025, 9, 25)
        engine = MagicMock()
        engine.connect.return_value.__aenter__ = AsyncMock(return_value=conn)
        engine.connect.return_value.__aexit__ = AsyncMock(return_value=False)
        engine.dispose = AsyncMock()
        rows = [{"event_date": date(2025, 9, 25), "event_key": "rewards.balance", "usage_count": 1}]
        actual_datetime = datetime
        with patch.object(reporting, "create_async_engine", return_value=engine), \
             patch.object(reporting, "table_exists", AsyncMock(return_value=True)), \
             patch.object(reporting, "fetch_all", AsyncMock(return_value=rows)) as fetch, \
             patch.object(reporting, "datetime", wraps=actual_datetime) as clock:
            clock.now.side_effect = lambda tz: actual_datetime(2026, 11, 24, 20, tzinfo=timezone.utc).astimezone(tz)
            period, data = await reporting.load_monthly_feature_data("postgresql+asyncpg://test", "Asia/Kolkata")
        self.assertIs(data, rows)
        self.assertEqual(period.start_day, date(2025, 9, 25))
        self.assertEqual(period.end_day, date(2026, 11, 25))
        first_query, first_params = conn.scalar.call_args.args
        self.assertIn("MIN(event_date)", str(first_query))
        self.assertIn("event_date <= :end_day", str(first_query))
        self.assertEqual(first_params["end_day"], date(2026, 11, 25))
        self.assertEqual(first_params["feature_keys"], list(reporting.FEATURE_EVENTS))
        self.assertEqual(first_params["result_methods"], list(reporting.FEATURE_RESULT_METHODS))
        count_query, count_params = fetch.call_args.args[1:]
        self.assertIn("event_date >= :start_day", count_query)
        self.assertIn("event_date <= :end_day", count_query)
        self.assertEqual(count_params["start_day"], date(2025, 9, 25))
        self.assertEqual(count_params["end_day"], date(2026, 11, 25))
        self.assertEqual(count_params["feature_keys"], reporting.MONTHLY_FEATURE_KEYS)
        engine.dispose.assert_awaited_once()

    async def test_feature_loader_handles_missing_table_and_no_recorded_counts(self):
        for exists in (False, True):
            with self.subTest(table_exists=exists):
                conn = AsyncMock()
                conn.scalar.return_value = None
                engine = MagicMock()
                engine.connect.return_value.__aenter__ = AsyncMock(return_value=conn)
                engine.connect.return_value.__aexit__ = AsyncMock(return_value=False)
                engine.dispose = AsyncMock()
                with patch.object(reporting, "create_async_engine", return_value=engine), \
                     patch.object(reporting, "table_exists", AsyncMock(return_value=exists)), \
                     patch.object(reporting, "fetch_all", AsyncMock()) as fetch:
                    result = await reporting.load_monthly_feature_data("postgresql+asyncpg://test", "Asia/Kolkata")
                self.assertEqual(result, (None, []))
                fetch.assert_not_awaited()
                self.assertEqual(conn.scalar.await_count, int(exists))
                engine.dispose.assert_awaited_once()

    def test_feature_workbook_shows_tracking_period_independently_of_daily_period(self):
        selected = window("2026-11-25", "2026-11-25")
        monthly = [
            {"event_date": date(2025, 9, 25), "mobile_number": "001234567890", "event_key": "rewards.balance", "usage_count": 2},
            {"event_date": date(2026, 11, 25), "mobile_number": "001234567890", "event_key": "rewards.tier", "usage_count": 1},
        ]
        feature_period = reporting.build_feature_usage_window(date(2025, 9, 25), "Asia/Kolkata", current_day=date(2026, 11, 25))
        _, content = reporting.build_excel_report(report_data(), selected, ytd_data(), monthly, monthly_window=feature_period)
        workbook = load_workbook(BytesIO(content))
        ws = workbook["Monthly Feature Usage"]
        self.assertEqual(ws["A1"].value, "Monthly Feature Usage (Since Tracking Began)")
        self.assertEqual(ws["A2"].value, "Period: 2025-09-25 to 2026-11-25")
        self.assertEqual([ws.cell(row=row, column=1).value for row in (7, 8)], ["Sep-25", "Nov-26"])
        self.assertEqual([ws.cell(row=row, column=4).value for row in (7, 8)], [2, 1])
        self.assertEqual(workbook["Report Summary"]["A2"].value, "Period: 2026-11-25")
        self.assertEqual(workbook["YTD KPI Report"]["C1"].value, "Period: 2026-01-01 to 2026-11-25")

    def test_feature_workbook_does_not_invent_a_start_date_when_no_counts_exist(self):
        _, content = reporting.build_excel_report(report_data(), window(), ytd_data())
        ws = load_workbook(BytesIO(content))["Monthly Feature Usage"]
        self.assertIn("No feature usage recorded through", ws["A2"].value)

    async def test_main_loads_ytd_data_for_excel_without_sending_in_dry_run(self):
        args = argparse.Namespace(
            from_date=None, to_date=None, date="2026-09-10", yesterday=False,
            days=None, timezone="Asia/Kolkata", log_file=None, dry_run=True,
            to=None, excel_output=None, subject_prefix="Test",
        )
        daily, ytd = report_data(), ytd_data()
        feature_period = reporting.build_feature_usage_window(date(2025, 9, 25), "Asia/Kolkata", current_day=date(2026, 11, 25))
        with patch.object(reporting, "parse_args", return_value=args), \
             patch.object(reporting, "setup_logging"), \
             patch.dict(reporting.os.environ, {"DATABASE_URL": "postgresql+asyncpg://test"}), \
             patch.object(reporting, "load_report_data", AsyncMock(return_value=daily)) as load, \
             patch.object(reporting, "load_ytd_report_data", AsyncMock(return_value=ytd)) as load_ytd, \
             patch.object(reporting, "load_monthly_feature_data", AsyncMock(return_value=(feature_period, []))) as load_monthly, \
             patch.object(reporting, "build_excel_report", return_value=("test.xlsx", b"test")) as build, \
             patch.object(reporting, "send_email") as send, patch("builtins.print"):
            await reporting.async_main()
        load.assert_awaited_once()
        load_ytd.assert_awaited_once()
        self.assertEqual(load.call_args.args[1].start_day, date(2026, 9, 10))
        self.assertEqual(load_ytd.call_args.args[1].start_day, date(2026, 1, 1))
        self.assertEqual(load_ytd.call_args.args[1].end_day, date(2026, 9, 10))
        self.assertIs(build.call_args.args[2], ytd)
        load_monthly.assert_awaited_once()
        self.assertEqual(load_monthly.call_args.args[1], "Asia/Kolkata")
        self.assertIs(build.call_args.kwargs["monthly_window"], feature_period)
        send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
