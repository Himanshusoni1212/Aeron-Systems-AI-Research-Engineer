"""Tests for NMEA GPS validation and station metadata checks."""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, time, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from checker import analyze_pack
from src.flag_utils import ALLOWED_ACTIONS
from src.gps_checks import (
    check_gps,
    haversine_km,
    load_gps_records,
    parse_coordinate,
    parse_nmea_sentence,
    summarize_gps,
)

BASE = datetime(2025, 1, 1, 0, 0)


def nmea_sentence(body: str) -> str:
    checksum = 0
    for character in body:
        checksum ^= ord(character)
    return f"${body}*{checksum:02X}"


def break_checksum(sentence: str) -> str:
    body, checksum = sentence.rsplit("*", 1)
    value = (int(checksum, 16) + 1) % 256
    return f"{body}*{value:02X}"


def rmc_body(
    *,
    talker: str = "GPRMC",
    time_value: str = "000000.00",
    status: str = "A",
    lat: str = "3953.6752",
    north_south: str = "N",
    lon: str = "10533.8904",
    east_west: str = "W",
    date_value: str = "010325",
) -> str:
    return ",".join(
        [
            talker,
            time_value,
            status,
            lat,
            north_south,
            lon,
            east_west,
            "0.0",
            "0.0",
            date_value,
            "",
            "",
            "A",
        ]
    )


def rmc_sentence(**kwargs) -> str:
    return nmea_sentence(rmc_body(**kwargs))


def gga_body(
    *,
    talker: str = "GPGGA",
    time_value: str = "000000.00",
    lat: str = "3953.6752",
    north_south: str = "N",
    lon: str = "10533.8904",
    east_west: str = "W",
    quality: str = "1",
) -> str:
    return ",".join(
        [
            talker,
            time_value,
            lat,
            north_south,
            lon,
            east_west,
            quality,
            "5",
            "1.9",
            "2910.6",
            "M",
            "-17.0",
            "M",
            "",
            "",
        ]
    )


def gga_sentence(**kwargs) -> str:
    return nmea_sentence(gga_body(**kwargs))


def write_gps_file(path: Path, entries: list[tuple[datetime, str]]) -> None:
    lines = [
        f"{timestamp.strftime('%Y-%m-%d %H:%M:%S')},{sentence}"
        for timestamp, sentence in entries
    ]
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


class NmeaParsingTests(unittest.TestCase):
    def test_valid_checksum_and_active_rmc(self) -> None:
        record = parse_nmea_sentence(
            rmc_sentence(), logger_ts=datetime(2025, 3, 1, 0, 0, 1)
        )

        self.assertTrue(record.checksum_present)
        self.assertTrue(record.checksum_valid)
        self.assertEqual(record.status, "A")
        self.assertAlmostEqual(record.latitude, 39.8945867, places=6)
        self.assertAlmostEqual(record.longitude, -105.56484, places=6)
        self.assertTrue(record.has_valid_position)

    def test_invalid_checksum_is_not_a_valid_position(self) -> None:
        record = parse_nmea_sentence(break_checksum(rmc_sentence()))

        self.assertTrue(record.checksum_present)
        self.assertFalse(record.checksum_valid)
        self.assertFalse(record.has_valid_position)

    def test_missing_checksum_is_not_automatically_valid(self) -> None:
        record = parse_nmea_sentence("$" + rmc_body())

        self.assertFalse(record.checksum_present)
        self.assertFalse(record.checksum_valid)
        self.assertFalse(record.has_valid_position)

    def test_rmc_status_v_is_a_no_fix_record(self) -> None:
        record = parse_nmea_sentence(
            rmc_sentence(
                status="V",
                lat="",
                north_south="",
                lon="",
                east_west="",
            )
        )
        summary = summarize_gps("S05", [record])

        self.assertFalse(record.has_valid_position)
        self.assertEqual(summary.rmc_status_counts, {"V": 1})
        self.assertEqual(summary.rmc_no_fix, 1)
        self.assertEqual(summary.rmc_no_fix_missing_coordinates, 1)
        self.assertEqual(summary.rmc_valid, 0)

    def test_rmc_active_missing_coordinates_is_invalid(self) -> None:
        record = parse_nmea_sentence(
            rmc_sentence(
                status="A",
                lat="",
                north_south="",
                lon="",
                east_west="",
            )
        )
        summary = summarize_gps("S01", [record])

        self.assertFalse(record.has_valid_position)
        self.assertEqual(summary.rmc_invalid_coordinates, 1)
        self.assertEqual(summary.rmc_valid, 0)

    def test_gga_fix_quality_controls_position_validity(self) -> None:
        valid = parse_nmea_sentence(gga_sentence(quality="1"))
        no_fix = parse_nmea_sentence(
            gga_sentence(
                quality="0",
                lat="",
                north_south="",
                lon="",
                east_west="",
            )
        )
        differential = parse_nmea_sentence(gga_sentence(quality="2"))
        summary = summarize_gps("S01", [valid, no_fix, differential])

        self.assertTrue(valid.has_valid_position)
        self.assertFalse(no_fix.has_valid_position)
        self.assertTrue(differential.has_valid_position)
        self.assertEqual(summary.gga_total, 3)
        self.assertEqual(
            summary.gga_fix_quality_counts, {"1": 1, "0": 1, "2": 1}
        )
        self.assertEqual(summary.gga_no_fix, 1)
        self.assertEqual(summary.gga_valid, 2)

    def test_logger_and_nmea_timestamps_are_distinct(self) -> None:
        logger_ts = datetime(2025, 3, 1, 0, 0, 1)
        rmc = parse_nmea_sentence(rmc_sentence(), logger_ts=logger_ts)
        gga = parse_nmea_sentence(gga_sentence(), logger_ts=logger_ts)

        self.assertEqual(rmc.logger_ts, logger_ts)
        self.assertEqual(rmc.nmea_ts, datetime(2025, 3, 1, 0, 0, 0))
        self.assertNotEqual(rmc.logger_ts, rmc.nmea_ts)
        self.assertEqual(gga.logger_ts, logger_ts)
        self.assertIsNone(gga.nmea_ts)
        self.assertEqual(gga.nmea_time, time(0, 0, 0))

    def test_gn_talkers_are_supported(self) -> None:
        for talker in ("GPRMC", "GNRMC"):
            record = parse_nmea_sentence(rmc_sentence(talker=talker))
            self.assertEqual(record.kind, "RMC")
            self.assertTrue(record.has_valid_position)

        for talker in ("GPGGA", "GNGGA"):
            record = parse_nmea_sentence(gga_sentence(talker=talker))
            self.assertEqual(record.kind, "GGA")
            self.assertTrue(record.has_valid_position)

    def test_coordinate_parsing(self) -> None:
        self.assertAlmostEqual(
            parse_coordinate("3953.6752", "N", is_latitude=True),
            39.8945867,
            places=6,
        )
        self.assertAlmostEqual(
            parse_coordinate("10533.8904", "W", is_latitude=False),
            -105.56484,
            places=6,
        )
        self.assertIsNone(
            parse_coordinate("3960.0000", "N", is_latitude=True)
        )
        self.assertIsNone(
            parse_coordinate("3953.6752", "E", is_latitude=True)
        )


class DistanceTests(unittest.TestCase):
    def test_haversine_distance(self) -> None:
        self.assertAlmostEqual(haversine_km(0.0, 0.0, 0.0, 1.0), 111.195, places=2)
        self.assertAlmostEqual(
            haversine_km(39.57, -104.8957, 39.753952, -104.895690),
            20.4545,
            places=3,
        )
        self.assertEqual(
            haversine_km(39.5, -105.0, 39.5, -105.0),
            0.0,
        )


class GpsFlagTests(unittest.TestCase):
    def test_repeated_checksum_failures_are_one_grouped_flag(self) -> None:
        entries = []
        for index in range(5):
            sentence = rmc_sentence()
            if index < 3:
                sentence = break_checksum(sentence)
            entries.append((BASE + timedelta(hours=index), sentence))

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "S01.nmea"
            write_gps_file(path, entries)
            result = check_gps("S01", path)

        checksum_flags = [
            flag
            for flag in result.flags
            if flag.issue == "gps_checksum_invalid"
        ]
        self.assertEqual(len(checksum_flags), 1)
        self.assertIn("Grouped 3", checksum_flags[0].note)
        self.assertEqual(checksum_flags[0].channel, "all")
        self.assertEqual(checksum_flags[0].action, "keep")
        self.assertEqual(result.summary.rmc_checksum_failures, 3)
        self.assertEqual(result.summary.rmc_valid, 2)

    def test_repeated_no_fix_records_are_one_grouped_flag(self) -> None:
        entries = [
            (
                BASE + timedelta(hours=index),
                rmc_sentence(
                    status="V",
                    lat="",
                    north_south="",
                    lon="",
                    east_west="",
                ),
            )
            for index in range(4)
        ]

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "S01.nmea"
            write_gps_file(path, entries)
            result = check_gps("S01", path)

        no_fix_flags = [
            flag
            for flag in result.flags
            if flag.issue == "gps_no_fix_or_invalid_position"
        ]
        self.assertEqual(len(no_fix_flags), 1)
        self.assertIn("4 RMC status V", no_fix_flags[0].note)
        self.assertEqual(no_fix_flags[0].channel, "all")
        self.assertEqual(no_fix_flags[0].action, "keep")

    def test_malformed_line_does_not_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "S01.nmea"
            path.write_text("not a gps line\n", encoding="utf-8")

            records = load_gps_records(path)
            result = check_gps("S01", path)

        self.assertEqual(len(records), 1)
        self.assertTrue(records[0].is_malformed)
        self.assertTrue(
            any(flag.issue == "gps_malformed_record" for flag in result.flags)
        )

    def test_matching_station_coordinates_have_no_metadata_flag(self) -> None:
        metadata = {"lat": "39.8946", "lon": "-105.5649"}
        entries = [
            (BASE + timedelta(hours=index), rmc_sentence())
            for index in range(5)
        ]

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "S01.nmea"
            write_gps_file(path, entries)
            result = check_gps("S01", path, metadata)

        self.assertIsNotNone(result.summary.metadata_distance_km)
        self.assertLess(result.summary.metadata_distance_km, 1.0)
        self.assertFalse(
            any(
                flag.issue == "metadata_gps_coordinate_mismatch"
                for flag in result.flags
            )
        )

    def test_s05_metadata_gps_discrepancy(self) -> None:
        metadata = {"lat": "39.57", "lon": "-104.8957"}
        entries = [
            (
                BASE + timedelta(hours=index),
                rmc_sentence(
                    lat="3945.2371",
                    north_south="N",
                    lon="10453.7414",
                    east_west="W",
                ),
            )
            for index in range(5)
        ]

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "S05.nmea"
            write_gps_file(path, entries)
            result = check_gps("S05", path, metadata)
            lenient = check_gps(
                "S05", path, metadata, max_distance_km=25.0
            )

        mismatch_flags = [
            flag
            for flag in result.flags
            if flag.issue == "metadata_gps_coordinate_mismatch"
        ]
        self.assertEqual(len(mismatch_flags), 1)
        flag = mismatch_flags[0]
        self.assertEqual(flag.channel, "metadata")
        self.assertEqual(flag.action, "exclude")
        self.assertIn("20.45", flag.note)
        self.assertIn("confirm", flag.note.lower())
        self.assertIn("does not determine", flag.note)
        self.assertAlmostEqual(
            result.summary.metadata_distance_km, 20.4545, places=3
        )
        self.assertFalse(
            any(
                candidate.issue == "metadata_gps_coordinate_mismatch"
                for candidate in lenient.flags
            )
        )


class CheckerIntegrationTests(unittest.TestCase):
    def test_analyze_pack_combines_gps_and_weather_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            gps_dir = root / "gps"
            data_dir.mkdir()
            gps_dir.mkdir()
            (data_dir / "S05.csv").write_text(
                "timestamp_utc,temp_c,rh_pct,pressure_hpa,wind_kmh,"
                "wind_dir_deg,rain_mm,ghi_wm2\n"
                "2025-01-01 00:00,10.0,50.0,700.0,1.0,90,0.0,0\n",
                encoding="utf-8",
            )
            (root / "stations.csv").write_text(
                "station_id,name,lat,lon,elevation_m,installed,"
                "logger_interval_min\n"
                "S05,Test Station,39.57,-104.8957,1644,2024-02-20,10\n",
                encoding="utf-8",
            )
            write_gps_file(
                gps_dir / "S05.nmea",
                [
                    (
                        BASE + timedelta(hours=index),
                        rmc_sentence(
                            lat="3945.2371",
                            north_south="N",
                            lon="10453.7414",
                            east_west="W",
                        ),
                    )
                    for index in range(5)
                ],
            )
            result = analyze_pack(root)

        issues = {flag.issue for flag in result.flags}
        self.assertIn("metadata_gps_coordinate_mismatch", issues)
        self.assertTrue(
            all(flag.action in ALLOWED_ACTIONS for flag in result.flags)
        )


if __name__ == "__main__":
    unittest.main()
