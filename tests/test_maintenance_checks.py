"""Tests for maintenance-log parsing, evidence matching, and flag enrichment."""

from __future__ import annotations

import csv
import sys
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from checker import analyze_pack
from src.flag_utils import Flag, format_timestamp
from src.loader import Record
from src.maintenance_checks import (
    REPORT_CLEAR_SIGNATURE,
    REPORT_LINKED,
    REPORT_NO_CLEAR_EFFECT,
    events_for_station,
    flag_overlaps_event,
    link_maintenance_context,
    parse_maintenance_log,
    parse_maintenance_log_text,
)

BASE = datetime(2025, 3, 1, 0, 0)
HEADER = [
    "timestamp_utc",
    "temp_c",
    "rh_pct",
    "pressure_hpa",
    "wind_kmh",
    "wind_dir_deg",
    "rain_mm",
    "ghi_wm2",
]


def make_flag(
    *,
    station_id: str = "S02",
    channel: str = "pressure_hpa",
    start_utc: str = "2025-03-21 18:00",
    end_utc: str | None = None,
    issue: str = "pressure_step",
    action: str = "keep",
    note: str = "Existing checker finding.",
) -> Flag:
    return Flag(
        station_id=station_id,
        channel=channel,
        start_utc=start_utc,
        end_utc=end_utc or start_utc,
        issue=issue,
        action=action,
        note=note,
    )


def make_record(timestamp: datetime, **values: float) -> Record:
    row = {
        "timestamp_utc": format_timestamp(timestamp),
        "temp_c": str(values.get("temp_c", 5.0)),
        "rh_pct": str(values.get("rh_pct", 50.0)),
        "pressure_hpa": str(values.get("pressure_hpa", 830.0)),
        "wind_kmh": str(values.get("wind_kmh", 5.0)),
        "wind_dir_deg": str(values.get("wind_dir_deg", 90.0)),
        "rain_mm": str(values.get("rain_mm", 0.0)),
        "ghi_wm2": str(values.get("ghi_wm2", 0.0)),
    }
    return Record(
        row=row,
        ts=timestamp,
        original_ts=timestamp,
        row_index=0,
        signature=(timestamp, tuple(row.values())),
    )


def write_station(path: Path, rows: list[tuple[datetime, list[float]]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(HEADER)
        for timestamp, values in rows:
            writer.writerow(
                [format_timestamp(timestamp)] + [str(value) for value in values]
            )


class MaintenanceParsingTests(unittest.TestCase):
    def test_parses_actual_style_event_with_approximate_time(self) -> None:
        text = (
            "# Volunteer maintenance log\n\n"
            "2025-03-21  S02  Pressure reading looked a bit off. Swapped the "
            "pressure board with the spare from the cupboard (around 11 am). "
            "Didnt calibrate, didnt have the kit.\n"
        )
        events = parse_maintenance_log_text(text)

        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.station_id, "S02")
        self.assertEqual(event.event_date, date(2025, 3, 21))
        self.assertEqual(event.category, "pressure_board_replacement")
        self.assertIn("pressure_hpa", event.channels)
        self.assertEqual(event.local_time, time(11, 0))
        self.assertTrue(event.time_is_approximate)
        self.assertEqual(event.timezone_name, "America/Denver")
        # 21 March is after the US DST change: MDT is UTC-6.
        self.assertEqual(
            event.event_start_utc, datetime(2025, 3, 21, 14, 0)
        )
        self.assertEqual(event.event_end_utc, datetime(2025, 3, 21, 20, 0))
        self.assertIn("pressure board", event.description)

    def test_parses_date_only_event_and_uses_local_day_window(self) -> None:
        text = (
            "2025-03-06  S03  Routine check. Spider webs on the radiation "
            "shield, brushed off.\n"
        )
        events = parse_maintenance_log_text(text)

        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertIsNone(event.local_time)
        self.assertEqual(event.time_precision, "date")
        self.assertEqual(event.category, "spider_webs")
        self.assertIn("temp_c", event.channels)
        # 6 March is still MST (UTC-7), so the local day starts at 07:00 UTC.
        self.assertEqual(
            event.event_start_utc, datetime(2025, 3, 6, 7, 0)
        )
        self.assertEqual(
            event.event_end_utc, datetime(2025, 3, 7, 7, 0)
        )

    def test_parses_approximate_time_without_am_pm(self) -> None:
        text = (
            "2025-04-02  S04  Rain gauge funnel was full of leaves. Cleaned "
            "it out around 10.\n"
        )
        event = parse_maintenance_log_text(text)[0]

        self.assertEqual(event.local_time, time(10, 0))
        self.assertTrue(event.time_is_approximate)
        self.assertEqual(event.category, "rain_gauge_cleaning")
        self.assertIn("rain_mm", event.channels)
        self.assertEqual(
            event.event_start_utc, datetime(2025, 4, 2, 13, 0)
        )
        self.assertEqual(
            event.event_end_utc, datetime(2025, 4, 2, 19, 0)
        )

    def test_explicit_time_and_metadata_timezone_override(self) -> None:
        text = "2025-03-21 11:00 S02 Pressure board replaced.\n"
        metadata = {"S02": {"timezone": "UTC"}}
        event = parse_maintenance_log_text(text, metadata=metadata)[0]

        self.assertEqual(event.local_time, time(11, 0))
        self.assertFalse(event.time_is_approximate)
        self.assertEqual(event.time_precision, "minute")
        self.assertEqual(event.timezone_name, "UTC")
        self.assertEqual(
            event.event_start_utc, datetime(2025, 3, 21, 10, 0)
        )
        self.assertEqual(
            event.event_end_utc, datetime(2025, 3, 21, 15, 0)
        )

    def test_headings_and_unparseable_lines_are_ignored(self) -> None:
        text = (
            "# heading\n"
            "\n"
            "Not a dated entry.\n"
            "2025-03-09  No station id here.\n"
            "2025-03-10  S05  Humidity says 100 all week.\n"
        )
        events = parse_maintenance_log_text(text)

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].station_id, "S05")
        self.assertEqual(events[0].line_number, 5)

    def test_missing_log_file_returns_no_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            events = parse_maintenance_log(Path(tmp) / "missing.md")
        self.assertEqual(events, [])


class MaintenanceMatchingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.events = parse_maintenance_log_text(
            "2025-03-21  S02  Pressure board swapped (around 11 am).\n"
            "2025-03-26  S07  New anemometer fitted.\n"
            "2025-03-06  S03  Spider webs on the radiation shield.\n"
        )

    def test_events_match_exact_station_only(self) -> None:
        s02 = events_for_station(self.events, "S02")
        self.assertEqual(len(s02), 1)
        self.assertEqual(s02[0].station_id, "S02")
        self.assertEqual(events_for_station(self.events, "S04"), [])

    def test_event_matches_relevant_time_range(self) -> None:
        event = events_for_station(self.events, "S02")[0]
        inside = make_flag(
            station_id="S02",
            start_utc="2025-03-21 18:00",
            end_utc="2025-03-21 18:10",
        )
        outside = make_flag(
            station_id="S02",
            start_utc="2025-03-21 23:00",
            end_utc="2025-03-21 23:10",
        )

        self.assertTrue(flag_overlaps_event(inside, event))
        self.assertFalse(flag_overlaps_event(outside, event))

        annotated, links, _ = link_maintenance_context(
            [inside, outside], self.events
        )
        self.assertEqual(len(links), 1)
        self.assertIn("Maintenance log context", annotated[0].note)
        self.assertNotIn("Maintenance log context", annotated[1].note)

    def test_no_false_match_across_stations(self) -> None:
        flag = make_flag(
            station_id="S03",
            start_utc="2025-03-21 18:00",
            end_utc="2025-03-21 18:10",
        )
        annotated, links, _ = link_maintenance_context([flag], self.events)

        self.assertEqual(links, [])
        self.assertEqual(annotated, [flag])

    def test_wrong_channel_is_not_annotated(self) -> None:
        flag = make_flag(
            station_id="S02",
            channel="temp_c",
            issue="temperature_isolated_suspect",
            start_utc="2025-03-21 18:00",
            end_utc="2025-03-21 18:00",
        )
        annotated, links, _ = link_maintenance_context([flag], self.events)

        self.assertEqual(links, [])
        self.assertEqual(annotated[0].note, flag.note)

    def test_context_only_spider_note_does_not_annotate_temperature_flag(self) -> None:
        event = events_for_station(self.events, "S03")[0]
        flag = make_flag(
            station_id="S03",
            channel="temp_c",
            issue="stuck_sensor_flatline",
            start_utc="2025-03-18 06:00",
            end_utc="2025-03-21 14:00",
        )
        annotated, links, reports = link_maintenance_context([flag], [event])

        self.assertEqual(links, [])
        self.assertEqual(annotated[0].note, flag.note)
        self.assertEqual(reports[0].status, REPORT_NO_CLEAR_EFFECT)
        self.assertIn("No clear effect detected", reports[0].detail)
        self.assertIn("not attributed", reports[0].detail)

    def test_unspecified_time_uses_the_whole_local_day(self) -> None:
        event = parse_maintenance_log_text(
            "2025-03-10  S05  Humidity says 100 all week.\n"
        )[0]
        inside = make_flag(
            station_id="S05",
            channel="rh_pct",
            issue="relative_humidity_above_100",
            start_utc="2025-03-10 20:00",
            end_utc="2025-03-10 20:10",
        )
        next_day = make_flag(
            station_id="S05",
            channel="rh_pct",
            issue="relative_humidity_above_100",
            start_utc="2025-03-12 20:00",
            end_utc="2025-03-12 20:10",
        )
        _, links, _ = link_maintenance_context([inside, next_day], [event])

        self.assertEqual(len(links), 1)
        self.assertEqual(links[0].flag, inside)

    def test_structural_event_links_missing_records_but_not_gps(self) -> None:
        event = parse_maintenance_log_text(
            "2025-03-17  S08  Data stopped showing up; topped up the SIM.\n"
        )[0]
        missing = make_flag(
            station_id="S08",
            channel="all",
            issue="missing_records",
            start_utc="2025-03-16 14:00",
            end_utc="2025-03-18 01:30",
        )
        gps = make_flag(
            station_id="S08",
            channel="all",
            issue="gps_no_fix_or_invalid_position",
            start_utc="2025-03-02 03:00",
            end_utc="2025-04-10 03:00",
        )
        annotated, links, _ = link_maintenance_context([missing, gps], [event])

        self.assertEqual(len(links), 1)
        self.assertEqual(links[0].flag, missing)
        self.assertIn("Maintenance log context", annotated[0].note)
        self.assertNotIn("Maintenance log context", annotated[1].note)

    def test_flag_count_is_preserved_and_note_is_not_duplicated(self) -> None:
        event = events_for_station(self.events, "S02")[0]
        flag = make_flag(station_id="S02")
        first, first_links, _ = link_maintenance_context([flag], [event])
        second, second_links, _ = link_maintenance_context(first, [event])

        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        self.assertEqual(len(first_links), 1)
        self.assertEqual(len(second_links), 1)
        self.assertEqual(
            second[0].note.count("Maintenance log context"), 1
        )

    def test_clear_signature_without_existing_flag_is_reported_not_flagged(self) -> None:
        event = events_for_station(self.events, "S02")[0]
        records = []
        start = datetime(2025, 3, 21, 8, 0)
        for index in range(120):
            timestamp = start + timedelta(minutes=10 * index)
            pressure = 830.0 if timestamp < datetime(2025, 3, 21, 18, 0) else 840.0
            records.append(make_record(timestamp, pressure_hpa=pressure))

        annotated, links, reports = link_maintenance_context(
            [], [event], {"S02": records}
        )

        self.assertEqual(annotated, [])
        self.assertEqual(links, [])
        self.assertEqual(reports[0].status, REPORT_CLEAR_SIGNATURE)
        self.assertIn("pressure_hpa", reports[0].detail)
        self.assertIn("no new quality flag", reports[0].detail)

    def test_no_signature_event_does_not_create_flag(self) -> None:
        event = parse_maintenance_log_text(
            "2025-03-02  S01  Hiked up after the snow; cleared the solar panel.\n"
        )[0]
        annotated, links, reports = link_maintenance_context([], [event])

        self.assertEqual(annotated, [])
        self.assertEqual(links, [])
        self.assertEqual(reports[0].status, REPORT_NO_CLEAR_EFFECT)
        self.assertIn("No clear effect detected", reports[0].detail)


class MaintenanceIntegrationTests(unittest.TestCase):
    def test_analyze_pack_preserves_existing_checks_and_adds_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_station(
                root / "data" / "S05.csv",
                [
                    (datetime(2025, 3, 10, 5, 50), [5.0, 99.0, 700.0, 1.0, 90.0, 0.0, 0.0]),
                    (datetime(2025, 3, 10, 6, 0), [5.0, 105.0, 700.0, 1.0, 90.0, 0.0, 0.0]),
                    (datetime(2025, 3, 10, 6, 10), [5.0, 99.0, 700.0, 1.0, 90.0, 0.0, 0.0]),
                ],
            )
            (root / "gps").mkdir()
            (root / "gps" / "S05.nmea").write_text("", encoding="utf-8")
            (root / "stations.csv").write_text(
                "station_id,name,lat,lon,elevation_m,installed,"
                "logger_interval_min\n"
                "S05,Test Station,39.57,-104.8957,1644,2024-02-20,10\n",
                encoding="utf-8",
            )
            (root / "maintenance_log.md").write_text(
                "2025-03-10  S05  Kids asked why the humidity says 100 all "
                "week when it's sunny.\n",
                encoding="utf-8",
            )

            result = analyze_pack(root)

        issues = {flag.issue for flag in result.flags}
        self.assertIn("relative_humidity_above_100", issues)
        rh_flags = [
            flag
            for flag in result.flags
            if flag.issue == "relative_humidity_above_100"
        ]
        self.assertEqual(len(rh_flags), 1)
        self.assertIn("Maintenance log context", rh_flags[0].note)
        self.assertEqual(len(result.maintenance_events), 1)
        self.assertEqual(len(result.maintenance_links), 1)
        self.assertEqual(result.maintenance_links[0].flag.issue, "relative_humidity_above_100")
        self.assertEqual(result.maintenance_reports[0].status, REPORT_LINKED)

    def test_existing_gap_check_still_runs_with_maintenance_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = [
                (BASE, [5.0, 50.0, 700.0, 1.0, 90.0, 0.0, 0.0]),
                (BASE + timedelta(minutes=10), [5.0, 50.0, 700.0, 1.0, 90.0, 0.0, 0.0]),
                (BASE + timedelta(minutes=50), [5.0, 50.0, 700.0, 1.0, 90.0, 0.0, 0.0]),
            ]
            write_station(root / "data" / "S01.csv", rows)
            (root / "gps").mkdir()
            (root / "gps" / "S01.nmea").write_text("", encoding="utf-8")
            (root / "maintenance_log.md").write_text(
                "2025-01-01  S01  Snowed in; data still coming in.\n",
                encoding="utf-8",
            )

            result = analyze_pack(root)

        gaps = [flag for flag in result.flags if flag.issue == "missing_records"]
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0].action, "keep")
        self.assertNotIn("Maintenance log context", gaps[0].note)
        self.assertEqual(len(result.maintenance_events), 1)
        self.assertEqual(result.maintenance_reports[0].status, REPORT_NO_CLEAR_EFFECT)


if __name__ == "__main__":
    unittest.main()
