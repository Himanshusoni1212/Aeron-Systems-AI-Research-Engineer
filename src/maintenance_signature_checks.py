"""Cautious keep flags for clear maintenance-linked data signatures.

Maintenance notes are context, not proof.  Each detector here requires both a
maintenance event and a well-localised data signature; a note alone never
produces a flag.  The resulting flags use action ``keep`` because none of
these cases has an independent calibration reference.  Values stay available,
but the note warns that comparability is limited.
"""

from __future__ import annotations

import statistics
from datetime import datetime, timedelta
from typing import Mapping, Sequence

from .flag_utils import Flag, format_timestamp
from .loader import Record
from .maintenance_checks import MaintenanceEvent
from .measurement_checks import parse_measurement

PRESSURE_STEP_HPA = 3.0
PRESSURE_PEER_STEP_HPA = 1.0
WIND_BASELINE_HOURS = 72
WIND_POST_HOURS = 72
WIND_MAX_RATIO = 0.60
WIND_PEER_MAX_RATIO = 0.50
WIND_LOW_FRACTION = 0.15
WIND_MIN_LOW_KMH = 1.0
WIND_LOW_RUN = 6
RAIN_MIN_TOTAL_MM = 5.0
RAIN_MIN_MAX_MM = 2.0
RAIN_PEER_MAX_FRACTION = 0.25
MAX_RUN_GAP = timedelta(minutes=20)


def _sorted(records: Sequence[Record]) -> list[Record]:
    return sorted(records, key=lambda record: record.ts)


def _values(
    records: Sequence[Record], channel: str, start: datetime, end: datetime
) -> list[float]:
    values: list[float] = []
    for record in records:
        if not (start <= record.ts <= end):
            continue
        value = parse_measurement(record.row.get(channel))
        if value is not None:
            values.append(value)
    return values


def _median(values: Sequence[float]) -> float | None:
    return statistics.median(values) if values else None


def _peer_value(
    records_by_station: Mapping[str, Sequence[Record]],
    station_id: str,
    channel: str,
    timestamp: datetime,
) -> float | None:
    for record in records_by_station.get(station_id, ()):
        if record.ts == timestamp:
            return parse_measurement(record.row.get(channel))
    return None


def _peer_median(
    records_by_station: Mapping[str, Sequence[Record]],
    station_id: str,
    channel: str,
    start: datetime,
    end: datetime,
) -> float | None:
    medians: list[float] = []
    for peer_id, records in records_by_station.items():
        if peer_id == station_id:
            continue
        values = _values(records, channel, start, end)
        median = _median(values)
        if median is not None:
            medians.append(median)
    return _median(medians)


def _pressure_flag(
    event: MaintenanceEvent,
    records: Sequence[Record],
    records_by_station: Mapping[str, Sequence[Record]],
) -> Flag | None:
    search_start = event.event_start_utc - timedelta(hours=2)
    search_end = event.event_end_utc + timedelta(hours=6)
    nearby = [
        record
        for record in _sorted(records)
        if search_start <= record.ts <= search_end
    ]
    best: tuple[float, Record, Record] | None = None
    for previous, current in zip(nearby, nearby[1:]):
        if current.ts - previous.ts > MAX_RUN_GAP:
            continue
        before = parse_measurement(previous.row.get("pressure_hpa"))
        after = parse_measurement(current.row.get("pressure_hpa"))
        if before is None or after is None:
            continue
        delta = after - before
        if best is None or abs(delta) > abs(best[0]):
            best = (delta, previous, current)

    if best is None or abs(best[0]) < PRESSURE_STEP_HPA:
        return None
    delta, previous, current = best

    peer_changes: list[float] = []
    for peer_id in records_by_station:
        if peer_id == event.station_id:
            continue
        before = _peer_value(
            records_by_station, peer_id, "pressure_hpa", previous.ts
        )
        after = _peer_value(
            records_by_station, peer_id, "pressure_hpa", current.ts
        )
        if before is not None and after is not None:
            peer_changes.append(after - before)
    peer_change = _median(peer_changes)
    if (
        peer_change is not None
        and abs(peer_change) >= max(PRESSURE_PEER_STEP_HPA, abs(delta) / 2)
    ):
        return None

    peer_text = (
        f"peer median {peer_change:+.1f} hPa"
        if peer_change is not None
        else "no peer comparison available"
    )
    return Flag(
        station_id=event.station_id,
        channel="pressure_hpa",
        start_utc=format_timestamp(current.ts),
        end_utc=format_timestamp(max(record.ts for record in records)),
        issue="maintenance_pressure_step",
        action="keep",
        note=(
            f"Pressure steps {delta:+.1f} hPa between "
            f"{format_timestamp(previous.ts)} and "
            f"{format_timestamp(current.ts)}; {peer_text}. The step is a "
            "comparability break, not a proven absolute offset; values are "
            "retained and no correction is applied."
        ),
    )


def _wind_flag(
    event: MaintenanceEvent,
    records: Sequence[Record],
    records_by_station: Mapping[str, Sequence[Record]],
) -> Flag | None:
    ordered = _sorted(records)
    baseline_start = event.event_start_utc - timedelta(hours=WIND_BASELINE_HOURS)
    baseline = _median(
        _values(ordered, "wind_kmh", baseline_start, event.event_start_utc)
    )
    post_end = event.event_start_utc + timedelta(hours=WIND_POST_HOURS)
    post = _median(
        _values(ordered, "wind_kmh", event.event_start_utc, post_end)
    )
    if baseline is None or post is None or baseline < 5.0:
        return None
    if post > WIND_MAX_RATIO * baseline:
        return None

    peer_post = _peer_median(
        records_by_station,
        event.station_id,
        "wind_kmh",
        event.event_start_utc,
        post_end,
    )
    if (
        peer_post is not None
        and peer_post > 0
        and post > WIND_PEER_MAX_RATIO * peer_post
    ):
        return None

    low_threshold = max(WIND_MIN_LOW_KMH, WIND_LOW_FRACTION * baseline)
    after_start = [
        record for record in ordered if record.ts >= event.event_start_utc
    ]
    start: datetime | None = None
    run: list[Record] = []
    for record in after_start:
        value = parse_measurement(record.row.get("wind_kmh"))
        low = value is not None and value <= low_threshold
        if low and run and record.ts - run[-1].ts <= MAX_RUN_GAP:
            run.append(record)
        elif low:
            run = [record]
        else:
            run = []
        if len(run) >= WIND_LOW_RUN:
            start = run[0].ts
            break
    if start is None:
        return None

    peer_text = (
        f"peer median {peer_post:.1f} km/h"
        if peer_post is not None
        else "no peer comparison available"
    )
    return Flag(
        station_id=event.station_id,
        channel="wind_kmh",
        start_utc=format_timestamp(start),
        end_utc=format_timestamp(max(record.ts for record in records)),
        issue="maintenance_anemometer_change",
        action="keep",
        note=(
            f"First sustained low wind is {format_timestamp(start)}; the "
            f"maintenance entry is date-only, so the exact swap time is unknown. "
            f"72-hour median falls from {baseline:.1f} to {post:.1f} km/h; "
            f"{peer_text}. Readings are retained; no scaling or calibration is "
            "applied."
        ),
    )


def _rain_runs(
    records: Sequence[Record], start: datetime, end: datetime
) -> list[list[Record]]:
    runs: list[list[Record]] = []
    current: list[Record] = []
    for record in _sorted(records):
        if not (start <= record.ts <= end):
            continue
        value = parse_measurement(record.row.get("rain_mm"))
        if value is not None and value > 0:
            if current and record.ts - current[-1].ts > MAX_RUN_GAP:
                runs.append(current)
                current = []
            current.append(record)
        elif current:
            runs.append(current)
            current = []
    if current:
        runs.append(current)
    return runs


def _rain_flag(
    event: MaintenanceEvent,
    records: Sequence[Record],
    records_by_station: Mapping[str, Sequence[Record]],
) -> Flag | None:
    runs = _rain_runs(records, event.event_start_utc, event.event_end_utc)
    if not runs:
        return None
    run = max(
        runs,
        key=lambda candidate: sum(
            parse_measurement(record.row.get("rain_mm")) or 0.0
            for record in candidate
        ),
    )
    values = [
        parse_measurement(record.row.get("rain_mm")) or 0.0 for record in run
    ]
    total = sum(values)
    peak = max(values)
    if total < RAIN_MIN_TOTAL_MM and peak < RAIN_MIN_MAX_MM:
        return None

    peer_total = _peer_median(
        records_by_station,
        event.station_id,
        "rain_mm",
        run[0].ts,
        run[-1].ts,
    )
    if peer_total is not None and peer_total >= max(
        1.0, total * RAIN_PEER_MAX_FRACTION
    ):
        return None

    peer_text = (
        f"peer median {peer_total:.1f} mm in the same interval"
        if peer_total is not None
        else "no peer comparison available"
    )
    return Flag(
        station_id=event.station_id,
        channel="rain_mm",
        start_utc=format_timestamp(run[0].ts),
        end_utc=format_timestamp(run[-1].ts),
        issue="maintenance_rain_gauge_spike",
        action="keep",
        note=(
            f"Rain totals {total:.1f} mm over {len(run)} readings, with an "
            f"{peak:.1f} mm maximum; {peer_text}. Cleaning is the likely cause, "
            "but a real isolated burst cannot be ruled out; values are retained "
            "and no correction is applied."
        ),
    )


def detect_maintenance_flags(
    records_by_station: Mapping[str, Sequence[Record]],
    events: Sequence[MaintenanceEvent],
) -> list[Flag]:
    """Return cautious keep flags for clear maintenance-linked signatures."""

    flags: list[Flag] = []
    for event in events:
        records = records_by_station.get(event.station_id)
        if not records:
            continue
        if event.category == "pressure_board_replacement":
            flag = _pressure_flag(event, records, records_by_station)
        elif event.category == "anemometer_replacement":
            flag = _wind_flag(event, records, records_by_station)
        elif event.category == "rain_gauge_cleaning":
            flag = _rain_flag(event, records, records_by_station)
        else:
            flag = None
        if flag is not None:
            flags.append(flag)
    return flags
