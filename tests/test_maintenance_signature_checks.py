"""Tests for cautious maintenance-linked keep flags."""

from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.flag_utils import format_timestamp
from src.loader import Record
from src.maintenance_checks import parse_maintenance_log_text
from src.maintenance_signature_checks import detect_maintenance_flags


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


def series(
    start: datetime,
    end: datetime,
    **values: float,
) -> list[Record]:
    records: list[Record] = []
    timestamp = start
    while timestamp <= end:
        records.append(make_record(timestamp, **values))
        timestamp += timedelta(minutes=10)
    return records


def pressure_event():
    return parse_maintenance_log_text(
        "2025-03-21  S02  Pressure board swapped around 11 am; not calibrated.\n"
    )[0]


def wind_event():
    return parse_maintenance_log_text(
        "2025-03-26  S07  Fitted a different-brand anemometer.\n"
    )[0]


def rain_event():
    return parse_maintenance_log_text(
        "2025-04-02  S04  Cleaned leaves out of the rain gauge around 10.\n"
    )[0]


class PressureSignatureTests(unittest.TestCase):
    def test_board_step_is_kept_with_warning(self) -> None:
        start = datetime(2025, 3, 21, 14, 0)
        records = []
        for index in range(49):
            timestamp = start + timedelta(minutes=10 * index)
            pressure = 836.0 if timestamp < datetime(2025, 3, 21, 17, 20) else 842.5
            records.append(make_record(timestamp, pressure_hpa=pressure))
        peers = {
            "S03": series(
                datetime(2025, 3, 21, 14, 0),
                datetime(2025, 3, 21, 22, 0),
                pressure_hpa=846.0,
            )
        }

        flags = detect_maintenance_flags(
            {"S02": records, **peers}, [pressure_event()]
        )

        self.assertEqual(len(flags), 1)
        flag = flags[0]
        self.assertEqual(flag.station_id, "S02")
        self.assertEqual(flag.channel, "pressure_hpa")
        self.assertEqual(flag.issue, "maintenance_pressure_step")
        self.assertEqual(flag.action, "keep")
        self.assertEqual(flag.start_utc, "2025-03-21 17:20")
        self.assertEqual(flag.end_utc, "2025-03-21 22:00")
        self.assertIn("+6.5 hPa", flag.note)
        self.assertIn("peer median +0.0 hPa", flag.note)

    def test_network_wide_step_is_not_flagged(self) -> None:
        start = datetime(2025, 3, 21, 14, 0)
        records = []
        peer_records = []
        for index in range(49):
            timestamp = start + timedelta(minutes=10 * index)
            pressure = 836.0 if timestamp < datetime(2025, 3, 21, 17, 20) else 842.5
            records.append(make_record(timestamp, pressure_hpa=pressure))
            peer_records.append(make_record(timestamp, pressure_hpa=pressure))

        flags = detect_maintenance_flags(
            {"S02": records, "S03": peer_records}, [pressure_event()]
        )

        self.assertEqual(flags, [])


class WindSignatureTests(unittest.TestCase):
    def test_persistent_drop_is_kept_with_warning(self) -> None:
        start = datetime(2025, 3, 23, 6, 0)
        records = []
        for index in range(864):
            timestamp = start + timedelta(minutes=10 * index)
            wind = 10.0 if timestamp < datetime(2025, 3, 26, 6, 0) else 0.6
            records.append(make_record(timestamp, wind_kmh=wind))
        peers = {
            "S01": series(
                start,
                start + timedelta(minutes=10 * 863),
                wind_kmh=8.0,
            )
        }

        flags = detect_maintenance_flags(
            {"S07": records, **peers}, [wind_event()]
        )

        self.assertEqual(len(flags), 1)
        flag = flags[0]
        self.assertEqual(flag.channel, "wind_kmh")
        self.assertEqual(flag.issue, "maintenance_anemometer_change")
        self.assertEqual(flag.action, "keep")
        self.assertEqual(flag.start_utc, "2025-03-26 06:00")
        self.assertIn("falls from 10.0 to 0.6 km/h", flag.note)

    def test_network_wide_lull_is_not_flagged(self) -> None:
        start = datetime(2025, 3, 23, 6, 0)
        records = []
        peer_records = []
        for index in range(864):
            timestamp = start + timedelta(minutes=10 * index)
            wind = 10.0 if timestamp < datetime(2025, 3, 26, 6, 0) else 0.6
            records.append(make_record(timestamp, wind_kmh=wind))
            peer_records.append(make_record(timestamp, wind_kmh=wind))

        flags = detect_maintenance_flags(
            {"S07": records, "S01": peer_records}, [wind_event()]
        )

        self.assertEqual(flags, [])


class RainSignatureTests(unittest.TestCase):
    def test_cleaning_spike_is_kept_with_warning(self) -> None:
        start = datetime(2025, 4, 2, 15, 50)
        records = series(start, start + timedelta(minutes=50))
        for record in records:
            if record.ts.hour == 16 and record.ts.minute in (10, 20, 30):
                record.row["rain_mm"] = "11.0" if record.ts.minute == 10 else "11.2"
        peers = {
            "S01": series(start, start + timedelta(minutes=50), rain_mm=0.0)
        }

        flags = detect_maintenance_flags(
            {"S04": records, **peers}, [rain_event()]
        )

        self.assertEqual(len(flags), 1)
        flag = flags[0]
        self.assertEqual(flag.channel, "rain_mm")
        self.assertEqual(flag.issue, "maintenance_rain_gauge_spike")
        self.assertEqual(flag.action, "keep")
        self.assertEqual(flag.start_utc, "2025-04-02 16:10")
        self.assertEqual(flag.end_utc, "2025-04-02 16:30")
        self.assertIn("33.4 mm", flag.note)
        self.assertIn("11.2 mm maximum", flag.note)

    def test_network_wide_rain_is_not_flagged(self) -> None:
        start = datetime(2025, 4, 2, 15, 50)
        records = series(start, start + timedelta(minutes=50))
        peer_records = series(start, start + timedelta(minutes=50))
        for target in (records, peer_records):
            for record in target:
                if record.ts.hour == 16 and record.ts.minute in (10, 20, 30):
                    record.row["rain_mm"] = "11.0" if record.ts.minute == 10 else "11.2"

        flags = detect_maintenance_flags(
            {"S04": records, "S01": peer_records}, [rain_event()]
        )

        self.assertEqual(flags, [])


if __name__ == "__main__":
    unittest.main()
