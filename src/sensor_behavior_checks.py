"""Stuck-sensor / flatline detection for weather channels.

A flatline is a continuous run of exactly identical numeric readings that is
long enough to be implausible for the channel's natural behavior.  Runs are
broken whenever the timestamp gap is not the expected logging interval, so a
missing-data outage cannot make two separate stable periods look like one
long stuck period.

Rainfall and solar irradiance legitimately repeat zero for long periods, so
zero values are ignored for those channels.  The remaining thresholds are
deliberately conservative and are configured per channel below.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Sequence

from .flag_utils import Flag, format_timestamp, make_flag
from .loader import Record
from .measurement_checks import format_measurement, parse_measurement

CHANNEL_UNITS = {
    "temp_c": "C",
    "rh_pct": "%",
    "pressure_hpa": "hPa",
    "wind_kmh": "km/h",
    "wind_dir_deg": "degrees",
    "rain_mm": "mm",
    "ghi_wm2": "W/m2",
}


@dataclass(frozen=True)
class FlatlineRule:
    """Minimum evidence required before a repeated-value run is flagged."""

    min_duration_seconds: int
    ignore_zero: bool = False
    min_records: int = 6


# These thresholds are intentionally much longer than normal stable weather.
# Temperature/RH/irradiance get 6 h; pressure and wind can naturally persist a
# little longer, so they get 12 h.  Rain is accumulated in discrete bucket
# tips, so only a very long non-zero repeat is treated as suspicious.
FLATLINE_RULES: dict[str, FlatlineRule] = {
    "temp_c": FlatlineRule(min_duration_seconds=6 * 60 * 60),
    "rh_pct": FlatlineRule(min_duration_seconds=6 * 60 * 60),
    "pressure_hpa": FlatlineRule(min_duration_seconds=12 * 60 * 60),
    "wind_kmh": FlatlineRule(min_duration_seconds=12 * 60 * 60),
    "wind_dir_deg": FlatlineRule(min_duration_seconds=12 * 60 * 60),
    "rain_mm": FlatlineRule(
        min_duration_seconds=24 * 60 * 60,
        ignore_zero=True,
    ),
    "ghi_wm2": FlatlineRule(
        min_duration_seconds=6 * 60 * 60,
        ignore_zero=True,
    ),
}


def _required_records(rule: FlatlineRule, interval: int) -> int:
    """Number of readings needed to cover the configured duration."""

    duration_records = math.ceil(rule.min_duration_seconds / interval) + 1
    return max(rule.min_records, duration_records)


def _is_continuous(
    previous: Record, current: Record, interval: int
) -> bool:
    """True only when the next expected logging slot is present."""

    gap = (current.ts - previous.ts).total_seconds()
    return abs(gap - interval) <= 1.0


def _find_flatline_runs(
    records: Sequence[Record],
    channel: str,
    rule: FlatlineRule,
    interval: int,
) -> list[list[tuple[Record, float]]]:
    """Return continuous repeated-value runs for one channel."""

    runs: list[list[tuple[Record, float]]] = []
    current: list[tuple[Record, float]] = []

    for record in records:
        value = parse_measurement(record.row.get(channel))
        if value is None or (rule.ignore_zero and value == 0.0):
            if current:
                runs.append(current)
                current = []
            continue

        if not current:
            current = [(record, value)]
            continue

        previous_record, previous_value = current[-1]
        if value == previous_value and _is_continuous(
            previous_record, record, interval
        ):
            current.append((record, value))
        else:
            runs.append(current)
            current = [(record, value)]

    if current:
        runs.append(current)
    return runs


def _run_meets_threshold(
    run: Sequence[tuple[Record, float]],
    rule: FlatlineRule,
    interval: int,
) -> bool:
    if len(run) < _required_records(rule, interval):
        return False
    duration = (run[-1][0].ts - run[0][0].ts).total_seconds()
    return duration >= rule.min_duration_seconds


def _format_duration(seconds: float) -> str:
    total_minutes = int(round(seconds / 60.0))
    hours, minutes = divmod(total_minutes, 60)
    if hours and minutes:
        return f"{hours} h {minutes} min"
    if hours:
        return f"{hours} h"
    return f"{minutes} min"


def _format_interval(interval: int) -> str:
    if interval % 60 == 0:
        return f"{interval // 60}-minute"
    return f"{interval}-second"


def _changing_channels(
    records: Sequence[Record],
    start: datetime,
    end: datetime,
    excluded_channel: str,
) -> list[str]:
    """Other channels with more than one distinct value during the run."""

    changing: list[str] = []
    for channel in FLATLINE_RULES:
        if channel == excluded_channel:
            continue
        values = {
            value
            for record in records
            if start <= record.ts <= end
            for value in [parse_measurement(record.row.get(channel))]
            if value is not None
        }
        if len(values) > 1:
            changing.append(channel)
    return changing


def _next_value(
    records: Sequence[Record], end: datetime, channel: str
) -> tuple[float, datetime] | None:
    for record in records:
        if record.ts <= end:
            continue
        value = parse_measurement(record.row.get(channel))
        if value is not None:
            return value, record.ts
    return None


def _flatline_note(
    channel: str,
    run: Sequence[tuple[Record, float]],
    interval: int,
    records: Sequence[Record],
) -> str:
    value = run[0][1]
    start = run[0][0].ts
    end = run[-1][0].ts
    count = len(run)
    duration = (end - start).total_seconds()
    unit = CHANNEL_UNITS[channel]
    changing = _changing_channels(records, start, end, channel)

    if changing:
        evidence = (
            f"while every expected {_format_interval(interval)} interval was "
            f"present and {len(changing)} other weather channels continued to "
            f"change ({', '.join(changing)})"
        )
    else:
        evidence = (
            f"while every expected {_format_interval(interval)} interval was "
            "present and no other weather channel changed"
        )

    next_value = _next_value(records, end, channel)
    if next_value is not None:
        following_value, following_ts = next_value
        boundary = (
            f", and the reading changes to {format_measurement(following_value)} "
            f"{unit} at {format_timestamp(following_ts)}"
        )
    else:
        boundary = ""

    return (
        f"{channel} was exactly {format_measurement(value)} {unit} for "
        f"{count} consecutive readings over {_format_duration(duration)} "
        f"({format_timestamp(start)} to {format_timestamp(end)}), {evidence}"
        f"{boundary}, so the affected readings were excluded as a stuck sensor."
    )


def check_sensor_behavior(
    station_id: str,
    records: Sequence[Record],
    interval: int,
) -> list[Flag]:
    """Flag long, continuous repeated-value runs as stuck sensors."""

    if interval <= 0:
        return []

    ordered = sorted(records, key=lambda record: record.ts)
    flags: list[Flag] = []
    for channel, rule in FLATLINE_RULES.items():
        for run in _find_flatline_runs(ordered, channel, rule, interval):
            if not _run_meets_threshold(run, rule, interval):
                continue
            flags.append(
                make_flag(
                    station_id=station_id,
                    channel=channel,
                    start_utc=format_timestamp(run[0][0].ts),
                    end_utc=format_timestamp(run[-1][0].ts),
                    issue="stuck_sensor_flatline",
                    action="exclude",
                    note=_flatline_note(channel, run, interval, ordered),
                )
            )
    return flags
