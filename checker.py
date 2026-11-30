#!/usr/bin/env python3
"""Timestamp, record-integrity, and basic measurement-validity checks.

Implemented checks:

  * appended exact replay blocks
  * logger clock resets / backward jumps (with GPS offset evidence)
  * unresolved duplicate timestamps
  * unresolved out-of-order timestamps
  * internal missing 10-minute records
  * basic measurement range validity for RH, nonnegative channels, wind
    direction, pressure, and temperature
  * stuck-sensor / flatline detection for long repeated-value runs
  * NMEA GPS checksum/fix validation and station metadata coordinate checks
  * maintenance-log parsing and evidence linking to existing flags
  * cautious keep flags for clear maintenance-linked pressure, wind and rain
    signatures

No general sudden-change, station-comparison, or final-report checks are done
here.  Maintenance notes alone never create a flag; the three maintenance
detectors require both a logged event and a local data signature.  The source
CSV, NMEA, and maintenance-log files are read-only.  ``flags.csv`` is written
to the current working directory.

Usage:
    python3 checker.py /path/to/data_pack [--max-metadata-distance-km KM]
"""

from __future__ import annotations

import argparse
import csv
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Iterable, Sequence

from src.flag_utils import (
    ALLOWED_ACTIONS,
    OUTPUT_COLUMNS,
    Flag,
    deduplicate_flags,
    format_timestamp,
    sort_flags,
)
from src.gps_checks import (
    DEFAULT_MAX_METADATA_DISTANCE_KM,
    GpsSummary,
    check_gps,
)
from src.loader import Record, load_station_csv, load_station_metadata
from src.maintenance_checks import (
    MaintenanceEvent,
    MaintenanceLink,
    MaintenanceReport,
    REPORT_CLEAR_SIGNATURE,
    REPORT_LINKED,
    REPORT_NO_CLEAR_EFFECT,
    link_maintenance_context,
    load_maintenance_events,
)
from src.maintenance_signature_checks import detect_maintenance_flags
from src.measurement_checks import check_measurement_validity
from src.sensor_behavior_checks import check_sensor_behavior
from src.timestamp_checks import (
    ClockCorrection,
    ReplayBlock,
    analyze_timestamps,
    find_backward_jumps,
    infer_interval_seconds,
    load_gps_offsets,
)


@dataclass
class StationResult:
    station_id: str
    original_records: list[Record]
    working_records: list[Record]
    interval_seconds: int
    replays: list[ReplayBlock]
    corrections: list[ClockCorrection]
    flags: list[Flag]
    gps: GpsSummary | None = None


@dataclass
class AnalysisResult:
    pack: Path
    stations: list[StationResult]
    flags: list[Flag]
    maintenance_events: list[MaintenanceEvent] = field(default_factory=list)
    maintenance_links: list[MaintenanceLink] = field(default_factory=list)
    maintenance_reports: list[MaintenanceReport] = field(default_factory=list)


def analyze_station(
    csv_path: Path,
    gps_path: Path,
    metadata: dict[str, str] | None = None,
    *,
    max_metadata_distance_km: float = DEFAULT_MAX_METADATA_DISTANCE_KM,
) -> StationResult:
    station_id = csv_path.stem
    original_records = load_station_csv(csv_path)
    working_records = [replace(record) for record in original_records]
    interval = infer_interval_seconds(working_records)
    gps_offsets = load_gps_offsets(gps_path)

    timestamp_result = analyze_timestamps(
        station_id, working_records, gps_offsets, interval
    )
    working_records = timestamp_result.records
    flags = list(timestamp_result.flags)

    # Measurement checks use the corrected, deduplicated, replay-free records
    # from the timestamp stage, never the raw file order.
    flags.extend(
        check_measurement_validity(station_id, working_records, interval)
    )
    flags.extend(
        check_sensor_behavior(station_id, working_records, interval)
    )

    gps_result = check_gps(
        station_id,
        gps_path,
        metadata,
        max_distance_km=max_metadata_distance_km,
    )
    flags.extend(gps_result.flags)

    return StationResult(
        station_id=station_id,
        original_records=original_records,
        working_records=working_records,
        interval_seconds=interval,
        replays=timestamp_result.replays,
        corrections=timestamp_result.corrections,
        gps=gps_result.summary,
        flags=flags,
    )


def analyze_pack(
    pack: Path,
    *,
    max_metadata_distance_km: float = DEFAULT_MAX_METADATA_DISTANCE_KM,
) -> AnalysisResult:
    data_dir = pack / "data"
    if not data_dir.is_dir():
        raise FileNotFoundError(f"{data_dir} is not a directory")
    csv_paths = sorted(data_dir.glob("S*.csv"))
    if not csv_paths:
        raise FileNotFoundError(f"no S*.csv station files found in {data_dir}")

    metadata = load_station_metadata(pack / "stations.csv")
    maintenance_events = load_maintenance_events(pack, metadata=metadata)
    stations: list[StationResult] = []
    flags: list[Flag] = []
    for csv_path in csv_paths:
        station_id = csv_path.stem
        gps_path = pack / "gps" / f"{station_id}.nmea"
        result = analyze_station(
            csv_path,
            gps_path,
            metadata.get(station_id),
            max_metadata_distance_km=max_metadata_distance_km,
        )
        stations.append(result)
        flags.extend(result.flags)

    # Maintenance-linked signatures are emitted as keep warnings before the
    # log is attached as context.  A note alone cannot create a flag; each
    # detector also needs a measurable local step, drop or spike.
    flags.extend(
        detect_maintenance_flags(
            {station.station_id: station.working_records for station in stations},
            maintenance_events,
        )
    )
    flags, maintenance_links, maintenance_reports = link_maintenance_context(
        flags,
        maintenance_events,
        {station.station_id: station.working_records for station in stations},
    )

    # Remove exact duplicate flags, then use a stable, readable order.
    unique = deduplicate_flags(flags)
    unique = sort_flags(unique)

    return AnalysisResult(
        pack=pack,
        stations=stations,
        flags=unique,
        maintenance_events=maintenance_events,
        maintenance_links=maintenance_links,
        maintenance_reports=maintenance_reports,
    )


def write_flags(flags: Iterable[Flag], path: Path) -> None:
    flags = list(flags)
    invalid = sorted({flag.action for flag in flags} - ALLOWED_ACTIONS)
    if invalid:
        raise ValueError(f"invalid action(s): {invalid}")
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=OUTPUT_COLUMNS, lineterminator="\n"
        )
        writer.writeheader()
        for flag in flags:
            writer.writerow(
                {
                    "station_id": flag.station_id,
                    "channel": flag.channel,
                    "start_utc": flag.start_utc,
                    "end_utc": flag.end_utc,
                    "issue": flag.issue,
                    "action": flag.action,
                    "note": flag.note,
                }
            )


def print_summary(result: AnalysisResult) -> None:
    print(f"Pack: {result.pack}")
    for station in result.stations:
        working = station.working_records
        original = station.original_records
        if not working:
            print(f"{station.station_id}: no usable records")
        else:
            coverage_start = min(record.ts for record in working)
            coverage_end = max(record.ts for record in working)
            last_row = working[-1].ts
            original_last = original[-1].original_ts if original else None
            unique_count = len({record.ts for record in working})
            duplicate_count = len(working) - unique_count
            backward_count = len(find_backward_jumps(working))
            unique = sorted({record.ts for record in working})
            gap_count = sum(
                1
                for earlier, later in zip(unique, unique[1:])
                if (later - earlier).total_seconds() > station.interval_seconds
            )
            print(
                f"{station.station_id}: rows={len(original)} working={len(working)} "
                f"coverage={format_timestamp(coverage_start)}..{format_timestamp(coverage_end)} "
                f"last_row={format_timestamp(last_row)} "
                f"original_last_row={format_timestamp(original_last) if original_last else 'n/a'} "
                f"unique={unique_count} interval={station.interval_seconds // 60}m "
                f"duplicates={duplicate_count} backward={backward_count} gaps={gap_count}"
            )
        gps = station.gps
        if gps is not None and (gps.rmc_total or gps.gga_total):
            distance = (
                f"{gps.metadata_distance_km:.4f}"
                if gps.metadata_distance_km is not None
                else "n/a"
            )
            print(
                f"{station.station_id}: gps_rmc={gps.rmc_total} "
                f"gps_rmc_valid={gps.rmc_valid} "
                f"gps_rmc_checksum_fail={gps.rmc_checksum_failures} "
                f"gps_rmc_status_V={gps.rmc_no_fix} "
                f"gps_gga={gps.gga_total} gps_gga_valid={gps.gga_valid} "
                f"gps_metadata_distance_km={distance}"
            )

    if result.maintenance_events:
        print(f"Maintenance events parsed: {len(result.maintenance_events)}")
        for event in result.maintenance_events:
            print(
                f"  {event.date_text} {event.station_id}: "
                f"{event.category} [{event.channel_text}] "
                f"{event.time_text} ({event.timezone_name}); "
                f"UTC window {event.window_text}; {event.description}"
            )

        linked_flags = {
            (
                link.flag.station_id,
                link.flag.channel,
                link.flag.start_utc,
                link.flag.end_utc,
                link.flag.issue,
            )
            for link in result.maintenance_links
        }
        print(
            f"Maintenance-linked existing flags: {len(linked_flags)} "
            f"from {len(result.maintenance_links)} event/flag link(s)"
        )
        for link in result.maintenance_links:
            flag = link.flag
            print(
                f"  {link.event.date_text} {link.event.station_id} -> "
                f"{flag.channel}/{flag.issue} "
                f"{flag.start_utc}..{flag.end_utc}"
            )

        print("Maintenance evidence summary:")
        for report in result.maintenance_reports:
            event = report.event
            if report.status == REPORT_LINKED:
                label = "linked to existing flag"
            elif report.status == REPORT_CLEAR_SIGNATURE:
                label = "clear data signature, no existing flag"
            elif report.status == REPORT_NO_CLEAR_EFFECT:
                # The detail already starts with "No clear effect detected."
                label = ""
            else:
                label = report.status
            prefix = f"{label}: " if label else ""
            print(
                f"  {event.date_text} {event.station_id}: {prefix}"
                f"{report.detail}"
            )

    gps_summaries = [
        station.gps for station in result.stations if station.gps is not None
    ]
    total_rmc = sum(gps.rmc_total for gps in gps_summaries)
    total_rmc_valid = sum(gps.rmc_valid for gps in gps_summaries)
    total_rmc_checksum_fail = sum(
        gps.rmc_checksum_failures for gps in gps_summaries
    )
    total_rmc_status_v = sum(gps.rmc_no_fix for gps in gps_summaries)
    total_gga = sum(gps.gga_total for gps in gps_summaries)
    total_gga_valid = sum(gps.gga_valid for gps in gps_summaries)
    print(
        f"GPS totals: rmc={total_rmc} rmc_valid={total_rmc_valid} "
        f"rmc_checksum_fail={total_rmc_checksum_fail} "
        f"rmc_status_V={total_rmc_status_v} gga={total_gga} "
        f"gga_valid={total_gga_valid}"
    )
    print(f"Wrote {len(result.flags)} flag(s) to {Path.cwd() / 'flags.csv'}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Run timestamp and record-integrity checks on a weather data pack. "
            "Writes flags.csv to the current working directory."
        )
    )
    parser.add_argument(
        "pack",
        nargs="?",
        default=".",
        help="dataset pack folder containing data/ and gps/ (default: .)",
    )
    parser.add_argument(
        "--max-metadata-distance-km",
        type=float,
        default=DEFAULT_MAX_METADATA_DISTANCE_KM,
        help=(
            "distance above which a GPS/metadata position mismatch is flagged "
            f"(default: {DEFAULT_MAX_METADATA_DISTANCE_KM:g} km)"
        ),
    )
    args = parser.parse_args(argv)

    pack = Path(args.pack).expanduser().resolve()
    try:
        result = analyze_pack(
            pack,
            max_metadata_distance_km=args.max_metadata_distance_km,
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    write_flags(result.flags, Path.cwd() / "flags.csv")
    print_summary(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
