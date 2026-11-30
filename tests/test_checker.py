"""Basic tests for the refactored weather-station checker."""

from __future__ import annotations

import csv
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from checker import analyze_pack, write_flags
from src.flag_utils import (
    ALLOWED_ACTIONS,
    OUTPUT_COLUMNS,
    Flag,
    deduplicate_flags,
    format_timestamp,
)
from src.loader import load_station_csv, load_station_metadata, parse_timestamp
from src.measurement_checks import check_measurement_validity
from src.sensor_behavior_checks import check_sensor_behavior
from src.timestamp_checks import detect_clock_corrections

BASE = datetime(2025, 1, 1, 0, 0)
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


def make_row(
    timestamp: datetime,
    *,
    temp: float = 10.0,
    rh: float = 50.0,
    pressure: float = 700.0,
    wind: float = 1.0,
    wind_dir: float = 90.0,
    rain: float = 0.0,
    ghi: float = 0.0,
) -> tuple[datetime, list[float]]:
    return timestamp, [temp, rh, pressure, wind, wind_dir, rain, ghi]


def write_station(path: Path, rows: list[tuple[datetime, list[float]]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(HEADER)
        for timestamp, values in rows:
            writer.writerow([format_timestamp(timestamp)] + [str(value) for value in values])


def write_pack(
    root: Path, stations: dict[str, list[tuple[datetime, list[float]]]]
) -> Path:
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    for station_id, rows in stations.items():
        write_station(data_dir / f"{station_id}.csv", rows)
    gps_dir = root / "gps"
    gps_dir.mkdir(parents=True, exist_ok=True)
    for station_id in stations:
        (gps_dir / f"{station_id}.nmea").write_text("", encoding="utf-8")
    return root


def load_records_from_rows(
    rows: list[tuple[datetime, list[float]]], station_id: str = "S01"
):
    with tempfile.TemporaryDirectory() as tmp:
        csv_path = Path(tmp) / f"{station_id}.csv"
        write_station(csv_path, rows)
        return load_station_csv(csv_path)


class OutputSchemaTests(unittest.TestCase):
    def test_required_columns_and_valid_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "flags.csv"
            flag = Flag(
                station_id="S01",
                channel="rh_pct",
                start_utc="2025-01-01 00:00",
                end_utc="2025-01-01 00:00",
                issue="relative_humidity_above_100",
                action="exclude",
                note="test note",
            )
            write_flags([flag], output)

            with output.open(newline="", encoding="utf-8") as handle:
                reader = csv.DictReader(handle)
                self.assertEqual(reader.fieldnames, OUTPUT_COLUMNS)
                rows = list(reader)

            self.assertEqual(len(rows), 1)
            self.assertIn(rows[0]["action"], ALLOWED_ACTIONS)
            self.assertEqual(rows[0]["station_id"], "S01")

    def test_invalid_action_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            Flag(
                station_id="S01",
                channel="all",
                start_utc="2025-01-01 00:00",
                end_utc="2025-01-01 00:00",
                issue="test",
                action="ignore",
                note="test note",
            )

    def test_duplicate_flags_are_removed(self) -> None:
        flag = Flag(
            station_id="S01",
            channel="all",
            start_utc="2025-01-01 00:00",
            end_utc="2025-01-01 00:00",
            issue="test",
            action="keep",
            note="test note",
        )
        self.assertEqual(deduplicate_flags([flag, flag]), [flag])


class TimestampTests(unittest.TestCase):
    def test_parse_and_format_timestamp(self) -> None:
        parsed = parse_timestamp("2025-01-01 00:10")
        self.assertEqual(parsed, datetime(2025, 1, 1, 0, 10))
        self.assertEqual(format_timestamp(parsed), "2025-01-01 00:10")
        self.assertIsNone(parse_timestamp("not-a-timestamp"))

    def test_missing_interval_is_flagged_keep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack = write_pack(
                Path(tmp),
                {
                    "S01": [
                        make_row(BASE),
                        make_row(BASE + timedelta(minutes=10)),
                        make_row(BASE + timedelta(minutes=20)),
                        make_row(BASE + timedelta(minutes=50)),
                        make_row(BASE + timedelta(minutes=60)),
                    ]
                },
            )
            result = analyze_pack(pack)

        gaps = [flag for flag in result.flags if flag.issue == "missing_records"]
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0].channel, "all")
        self.assertEqual(gaps[0].action, "keep")
        self.assertEqual(gaps[0].start_utc, "2025-01-01 00:30")
        self.assertEqual(gaps[0].end_utc, "2025-01-01 00:40")
        self.assertIn("2 expected 10-minute records missing", gaps[0].note)

    def test_duplicate_timestamps_are_corrected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack = write_pack(
                Path(tmp),
                {
                    "S01": [
                        make_row(BASE),
                        make_row(BASE + timedelta(minutes=10)),
                        make_row(BASE + timedelta(minutes=10)),
                    ]
                },
            )
            result = analyze_pack(pack)

        duplicates = [
            flag for flag in result.flags if flag.issue == "duplicate_timestamps"
        ]
        self.assertEqual(len(duplicates), 1)
        self.assertEqual(duplicates[0].action, "correct")
        self.assertEqual(len(result.stations[0].working_records), 2)

    def test_appended_replay_block_is_removed(self) -> None:
        block = [
            make_row(BASE),
            make_row(BASE + timedelta(minutes=10)),
            make_row(BASE + timedelta(minutes=20)),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            pack = write_pack(Path(tmp), {"S08": block + block})
            result = analyze_pack(pack)

        replays = [
            flag for flag in result.flags if flag.issue == "appended_replay_block"
        ]
        self.assertEqual(len(replays), 1)
        self.assertEqual(replays[0].action, "correct")
        self.assertEqual(replays[0].start_utc, "2025-01-01 00:00")
        self.assertEqual(replays[0].end_utc, "2025-01-01 00:20")
        self.assertEqual(len(result.stations[0].working_records), 3)

    def test_clock_reset_is_corrected_with_gps(self) -> None:
        rows = [
            make_row(
                BASE + timedelta(minutes=10 * index),
                temp=1.0 + index * 0.1,
                rh=40.0 + index,
            )
            for index in range(10)
        ]
        rows.extend(
            make_row(
                BASE + timedelta(minutes=10 * index),
                temp=5.0 + index * 0.1,
                rh=50.0 + index,
                pressure=701.0,
                wind=2.0,
                wind_dir=100.0,
            )
            for index in range(6)
        )

        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "S06.csv"
            write_station(csv_path, rows)
            records = load_station_csv(csv_path)

        offsets = [
            (BASE + timedelta(minutes=10 * index), -6000.0)
            for index in range(4)
        ]
        corrections, flags = detect_clock_corrections(
            "S06", records, offsets, 600
        )

        self.assertEqual(len(corrections), 1)
        self.assertEqual(corrections[0].correction_seconds, 6000)
        self.assertEqual(len(flags), 1)
        self.assertEqual(flags[0].issue, "clock_reset_timestamp_shift")
        self.assertEqual(flags[0].action, "correct")
        self.assertEqual(
            flags[0].start_utc,
            format_timestamp(BASE + timedelta(minutes=100)),
        )
        self.assertEqual(
            flags[0].end_utc,
            format_timestamp(BASE + timedelta(minutes=150)),
        )
        self.assertEqual(records[10].ts, BASE + timedelta(minutes=100))
        self.assertEqual(records[-1].ts, BASE + timedelta(minutes=150))
        self.assertTrue(all(record.corrected for record in records[10:]))


class MeasurementTests(unittest.TestCase):
    def load_records(self, rows: list[tuple[datetime, list[float]]]):
        return load_records_from_rows(rows)

    def test_valid_measurements_have_no_flags(self) -> None:
        records = self.load_records([make_row(BASE)])
        self.assertEqual(check_measurement_validity("S01", records, 600), [])

    def test_invalid_measurements_are_excluded(self) -> None:
        records = self.load_records(
            [
                make_row(
                    BASE,
                    rh=105.0,
                    wind=-1.0,
                    wind_dir=361.0,
                    rain=-0.1,
                ),
                make_row(
                    BASE + timedelta(minutes=10),
                    pressure=1200.0,
                ),
                make_row(
                    BASE + timedelta(minutes=20),
                    temp=100.0,
                ),
            ]
        )
        flags = check_measurement_validity("S01", records, 600)

        expected = {
            ("rh_pct", "relative_humidity_above_100"),
            ("wind_kmh", "negative_value"),
            ("rain_mm", "negative_value"),
            ("wind_dir_deg", "wind_direction_out_of_range"),
            ("pressure_hpa", "pressure_out_of_range"),
            ("temp_c", "temperature_out_of_range"),
        }
        self.assertEqual({(flag.channel, flag.issue) for flag in flags}, expected)
        self.assertTrue(all(flag.action == "exclude" for flag in flags))

    def test_isolated_temperature_excursion_is_excluded(self) -> None:
        records = self.load_records(
            [
                make_row(BASE, temp=5.0),
                make_row(BASE + timedelta(minutes=10), temp=-40.0),
                make_row(BASE + timedelta(minutes=20), temp=5.0),
            ]
        )
        flags = check_measurement_validity("S01", records, 600)

        self.assertEqual(len(flags), 1)
        self.assertEqual(flags[0].channel, "temp_c")
        self.assertEqual(flags[0].issue, "temperature_isolated_suspect")
        self.assertEqual(flags[0].action, "exclude")


class SensorBehaviorTests(unittest.TestCase):
    def varying_row(self, index: int, **overrides) -> tuple[datetime, list[float]]:
        values = {
            "temp": 10.0 + (index % 7) * 0.1,
            "rh": 40.0 + (index % 20),
            "pressure": 700.0 + (index % 10) * 0.1,
            "wind": 1.0 + (index % 5) * 0.1,
            "wind_dir": (90 + index * 7) % 360,
            "rain": 0.0,
            "ghi": (index * 13) % 500,
        }
        values.update(overrides)
        return make_row(
            BASE + timedelta(minutes=10 * index),
            **values,
        )

    def test_long_temperature_flatline_is_one_exclude_flag(self) -> None:
        rows = [
            self.varying_row(index, temp=6.5)
            for index in range(481)
        ]
        rows.append(self.varying_row(481, temp=0.9))
        records = load_records_from_rows(rows, station_id="S03")

        flags = check_sensor_behavior("S03", records, 600)

        self.assertEqual(len(flags), 1)
        flag = flags[0]
        self.assertEqual(flag.channel, "temp_c")
        self.assertEqual(flag.issue, "stuck_sensor_flatline")
        self.assertEqual(flag.action, "exclude")
        self.assertEqual(flag.start_utc, "2025-01-01 00:00")
        self.assertEqual(
            flag.end_utc,
            format_timestamp(BASE + timedelta(minutes=4800)),
        )
        self.assertIn("481 consecutive readings", flag.note)
        self.assertIn("6.5 C", flag.note)
        self.assertIn("80 h", flag.note)
        self.assertIn("other weather channels", flag.note)
        self.assertIn("changes to 0.9 C", flag.note)

    def test_short_repeated_run_is_not_flagged(self) -> None:
        rows = [
            self.varying_row(index, temp=6.5)
            for index in range(10)
        ]
        records = load_records_from_rows(rows, station_id="S03")

        flags = check_sensor_behavior("S03", records, 600)

        self.assertEqual(flags, [])

    def test_zero_rainfall_is_not_flagged(self) -> None:
        rows = [
            self.varying_row(index, rain=0.0)
            for index in range(200)
        ]
        records = load_records_from_rows(rows)

        flags = check_sensor_behavior("S01", records, 600)

        self.assertFalse(any(flag.channel == "rain_mm" for flag in flags))

    def test_nighttime_zero_ghi_is_not_flagged(self) -> None:
        rows = [
            self.varying_row(index, ghi=0.0)
            for index in range(200)
        ]
        records = load_records_from_rows(rows)

        flags = check_sensor_behavior("S01", records, 600)

        self.assertFalse(any(flag.channel == "ghi_wm2" for flag in flags))

    def test_timestamp_gap_breaks_flatline_run(self) -> None:
        rows = [
            self.varying_row(index, temp=6.5)
            for index in range(20)
        ]
        after_gap = BASE + timedelta(minutes=200) + timedelta(hours=2)
        rows.extend(
            make_row(
                after_gap + timedelta(minutes=10 * index),
                temp=6.5,
                rh=40.0 + index,
                pressure=700.0 + index * 0.1,
                wind=1.0 + index * 0.1,
                wind_dir=(90 + index * 7) % 360,
                rain=0.0,
                ghi=(index * 13) % 500,
            )
            for index in range(20)
        )
        records = load_records_from_rows(rows, station_id="S03")

        flags = check_sensor_behavior("S03", records, 600)

        self.assertFalse(any(flag.channel == "temp_c" for flag in flags))

    def test_flatline_and_measurement_flags_are_combined(self) -> None:
        rows = []
        for index in range(40):
            overrides = {"temp": 6.5}
            if index == 10:
                overrides["rh"] = 105.0
            rows.append(self.varying_row(index, **overrides))

        with tempfile.TemporaryDirectory() as tmp:
            pack = write_pack(Path(tmp), {"S03": rows})
            result = analyze_pack(pack)

        issues = {flag.issue for flag in result.flags}
        self.assertIn("stuck_sensor_flatline", issues)
        self.assertIn("relative_humidity_above_100", issues)
        self.assertTrue(
            all(flag.action in ALLOWED_ACTIONS for flag in result.flags)
        )


class LoaderTests(unittest.TestCase):
    def test_station_metadata_is_loaded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "stations.csv"
            path.write_text(
                "station_id,name,logger_interval_min\nS01,Test Station,10\n",
                encoding="utf-8",
            )
            metadata = load_station_metadata(path)

        self.assertEqual(metadata["S01"]["name"], "Test Station")
        self.assertEqual(metadata["S01"]["logger_interval_min"], "10")


if __name__ == "__main__":
    unittest.main()
