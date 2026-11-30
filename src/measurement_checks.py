"""Basic measurement-validity checks for the weather-station channels.

These are broad physical plausibility guards, not local climatology limits.
Stuck-sensor/flatline detection lives in ``sensor_behavior_checks``; step,
station-comparison, calibration, and other advanced checks are out of scope.
"""

from __future__ import annotations

import math
from typing import Sequence

from .flag_utils import Flag, format_timestamp, make_flag
from .loader import Record

# ---------------------------------------------------------------------------
# Basic measurement-validity limits
# ---------------------------------------------------------------------------
# These are broad physical plausibility guards, not local climatology limits.
# They are intentionally wide so unusual but legitimate weather is not
# excluded.  Flatline detection is handled separately in
# sensor_behavior_checks; step, station-comparison, and calibration checks are
# out of scope for this step.

RH_MIN_PCT = 0.0
RH_MAX_PCT = 100.0

# These channels represent quantities that cannot be negative.  Relative
# humidity is handled separately so a negative RH is reported once, as an RH
# range violation, rather than twice.
NONNEGATIVE_CHANNELS = ("wind_kmh", "rain_mm", "ghi_wm2")

# 0 and 360 degrees are both valid representations of north.  Only values
# outside the closed interval are invalid.
WIND_DIR_MIN_DEG = 0.0
WIND_DIR_MAX_DEG = 360.0

# Broad station-pressure plausibility limits.  The highest surface stations
# are near 330 hPa and the strongest sea-level lows are below 900 hPa; 300 and
# 1100 hPa are deliberately outside the observed range of surface weather.
PRESSURE_MIN_HPA = 300.0
PRESSURE_MAX_HPA = 1100.0

# Broad surface-air-temperature plausibility limits.  -90 C is below the
# coldest recorded surface temperature and 60 C is above the hottest; these
# are validity guards, not a local climate envelope.
TEMP_MIN_C = -90.0
TEMP_MAX_C = 60.0

# The pack's four suspicious S03 readings are isolated exact -40.0 C and
# 85.0 C values surrounded by normal readings.  No sentinel codebook is
# provided, so they are not treated as documented fault codes.  Instead, a
# value at/beyond these extreme bounds is treated as a suspect isolated
# excursion only when both immediate neighbors are in a normal band, close to
# each other, and far from the suspect value.  This avoids flagging a
# sustained cold or warm spell, and it is not a general sudden-change check.
TEMP_SUSPECT_LOW_C = -40.0
TEMP_SUSPECT_HIGH_C = 85.0
TEMP_NORMAL_NEIGHBOR_MIN_C = -30.0
TEMP_NORMAL_NEIGHBOR_MAX_C = 40.0
TEMP_NEIGHBOR_MAX_DIFF_C = 10.0
TEMP_EXCURSION_MIN_DELTA_C = 20.0

# A prolonged RH event can briefly return to 99-100% between excursions.
# Group invalid readings separated by up to 12 missing 10-minute slots (two
# hours) so one sensor event is reported once, while genuinely isolated
# excursions elsewhere remain separate flags.  A gap is bridged only when the
# intervening RH values stay near saturation; a return to clearly unsaturated
# air separates the event.
RH_EVENT_MAX_MISSING_INTERVALS = 12
RH_EVENT_BRIDGE_MIN_PCT = 99.0


# ---------------------------------------------------------------------------
# Measurement helpers
# ---------------------------------------------------------------------------


def parse_measurement(value: str | None) -> float | None:
    """Parse a numeric measurement, ignoring blanks and non-finite values."""

    text = (value or "").strip()
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def format_measurement(value: float) -> str:
    """Format a measurement consistently for flag notes."""

    return f"{value:.1f}"


def reading_count(count: int) -> str:
    return f"{count} reading" if count == 1 else f"{count} readings"


def is_are(count: int) -> str:
    return "is" if count == 1 else "are"


def measurement_items(
    records: Sequence[Record], channel: str
) -> list[tuple[Record, float]]:
    """Return ``(record, value)`` pairs for a numeric channel."""

    items: list[tuple[Record, float]] = []
    for record in records:
        value = parse_measurement(record.row.get(channel))
        if value is not None:
            items.append((record, value))
    return items


def group_invalid_readings(
    items: Sequence[tuple[Record, float]],
    interval: int,
    max_missing_intervals: int = 0,
) -> list[list[tuple[Record, float]]]:
    """Group invalid readings into runs.

    ``max_missing_intervals`` controls how many expected records may be absent
    between two invalid readings while still treating them as one run.  The
    default (0) groups only adjacent invalid readings; isolated values remain
    separate flags.  A larger value is used for the prolonged RH event, where
    the sensor briefly returned to 99-100% between excursions.
    """

    ordered = sorted(items, key=lambda item: item[0].ts)
    runs: list[list[tuple[Record, float]]] = []
    current: list[tuple[Record, float]] = []
    for item in ordered:
        if not current:
            current = [item]
            continue
        gap_seconds = (item[0].ts - current[-1][0].ts).total_seconds()
        missing = (
            max(0, int(round(gap_seconds / interval)) - 1) if interval > 0 else 0
        )
        if missing <= max_missing_intervals:
            current.append(item)
        else:
            runs.append(current)
            current = [item]
    if current:
        runs.append(current)
    return runs


def rh_gap_remains_saturated(
    records: Sequence[Record], event: Sequence[tuple[Record, float]]
) -> bool:
    """True if the valid RH readings inside an event stay near saturation.

    This prevents two separate humidity faults from being merged merely
    because they are less than the gap limit apart.
    """

    start = event[0][0].ts
    end = event[-1][0].ts
    saw_intervening_value = False
    for record in records:
        if not start < record.ts < end:
            continue
        value = parse_measurement(record.row.get("rh_pct"))
        if value is None:
            continue
        saw_intervening_value = True
        if value < RH_EVENT_BRIDGE_MIN_PCT:
            return False
    return saw_intervening_value


# ---------------------------------------------------------------------------
# Individual measurement checks
# ---------------------------------------------------------------------------


def check_relative_humidity(
    station_id: str, records: Sequence[Record], interval: int
) -> list[Flag]:
    """Flag RH values outside the physical 0-100% range."""

    invalid = [
        (record, value)
        for record, value in measurement_items(records, "rh_pct")
        if value < RH_MIN_PCT or value > RH_MAX_PCT
    ]
    flags: list[Flag] = []
    for event in group_invalid_readings(
        invalid, interval, RH_EVENT_MAX_MISSING_INTERVALS
    ):
        contiguous = group_invalid_readings(event, interval)
        isolated_only = len(contiguous) > 1 and all(
            len(run) == 1 for run in contiguous
        )
        # Gap-tolerant merging is only used for a genuine multi-reading event
        # whose intervening values remain near saturation.  Isolated spikes or
        # a return to clearly unsaturated air are reported separately.
        if isolated_only or not rh_gap_remains_saturated(records, event):
            report_runs = contiguous
        else:
            report_runs = [event]

        for run in report_runs:
            values = [value for _, value in run]
            above = [value for value in values if value > RH_MAX_PCT]
            below = [value for value in values if value < RH_MIN_PCT]

            pieces: list[str] = []
            if above:
                pieces.append(
                    f"{reading_count(len(above))} above {RH_MAX_PCT:g}% "
                    f"(maximum {format_measurement(max(above))}%)"
                )
            if below:
                pieces.append(
                    f"{reading_count(len(below))} below {RH_MIN_PCT:g}% "
                    f"(minimum {format_measurement(min(below))}%)"
                )

            gaps = [
                (later[0].ts - earlier[0].ts).total_seconds() / 60.0
                for earlier, later in zip(run, run[1:])
            ]
            span_slots = (
                int(
                    round(
                        (run[-1][0].ts - run[0][0].ts).total_seconds()
                        / interval
                    )
                )
                + 1
                if interval > 0
                else len(run)
            )
            if gaps and len(run) < span_slots:
                gap_note = (
                    f", with the largest gap between invalid readings being "
                    f"{max(gaps):g} minutes, so brief returns to 99-100% were "
                    "treated as one prolonged event"
                )
            else:
                gap_note = ""

            if above and not below:
                issue = "relative_humidity_above_100"
            elif below and not above:
                issue = "relative_humidity_below_0"
            else:
                issue = "relative_humidity_out_of_range"

            note = (
                f"The event from {format_timestamp(run[0][0].ts)} to "
                f"{format_timestamp(run[-1][0].ts)} contained "
                f"{'; '.join(pieces)}, and these readings were excluded because "
                f"relative humidity must be within 0-100%{gap_note}; no values "
                "were capped or replaced."
            )
            flags.append(
                make_flag(
                    station_id=station_id,
                    channel="rh_pct",
                    start_utc=format_timestamp(run[0][0].ts),
                    end_utc=format_timestamp(run[-1][0].ts),
                    issue=issue,
                    action="exclude",
                    note=note,
                )
            )
    return flags


def check_nonnegative_channels(
    station_id: str, records: Sequence[Record], interval: int
) -> list[Flag]:
    """Flag negative values in channels that cannot be negative."""

    flags: list[Flag] = []
    for channel in NONNEGATIVE_CHANNELS:
        invalid = [
            (record, value)
            for record, value in measurement_items(records, channel)
            if value < 0
        ]
        for run in group_invalid_readings(invalid, interval):
            values = [value for _, value in run]
            note = (
                f"{reading_count(len(values))} of {channel} "
                f"{is_are(len(values))} negative "
                f"(minimum {format_measurement(min(values))}). {channel} cannot "
                "be negative, so these values are outside the valid measurement "
                "domain. They are excluded from analysis; no replacement values "
                "were invented."
            )
            flags.append(
                make_flag(
                    station_id=station_id,
                    channel=channel,
                    start_utc=format_timestamp(run[0][0].ts),
                    end_utc=format_timestamp(run[-1][0].ts),
                    issue="negative_value",
                    action="exclude",
                    note=note,
                )
            )
    return flags


def check_wind_direction(
    station_id: str, records: Sequence[Record], interval: int
) -> list[Flag]:
    """Flag wind directions outside the closed 0-360 degree interval."""

    invalid = [
        (record, value)
        for record, value in measurement_items(records, "wind_dir_deg")
        if value < WIND_DIR_MIN_DEG or value > WIND_DIR_MAX_DEG
    ]
    flags: list[Flag] = []
    for run in group_invalid_readings(invalid, interval):
        values = [value for _, value in run]
        note = (
            f"{reading_count(len(values))} of wind_dir_deg "
            f"{is_are(len(values))} outside 0-360 degrees (range "
            f"{format_measurement(min(values))} to "
            f"{format_measurement(max(values))}). 0 and 360 degrees are both "
            "accepted as valid north representations; only values outside the "
            "closed interval are flagged. The invalid values are excluded from "
            "analysis."
        )
        flags.append(
            make_flag(
                station_id=station_id,
                channel="wind_dir_deg",
                start_utc=format_timestamp(run[0][0].ts),
                end_utc=format_timestamp(run[-1][0].ts),
                issue="wind_direction_out_of_range",
                action="exclude",
                note=note,
            )
        )
    return flags


def check_pressure(
    station_id: str, records: Sequence[Record], interval: int
) -> list[Flag]:
    """Flag station pressure outside broad physical plausibility limits."""

    invalid = [
        (record, value)
        for record, value in measurement_items(records, "pressure_hpa")
        if value < PRESSURE_MIN_HPA or value > PRESSURE_MAX_HPA
    ]
    flags: list[Flag] = []
    for run in group_invalid_readings(invalid, interval):
        values = [value for _, value in run]
        note = (
            f"{reading_count(len(values))} of pressure_hpa "
            f"{is_are(len(values))} outside the broad physical plausibility "
            f"limits {PRESSURE_MIN_HPA:g}-"
            f"{PRESSURE_MAX_HPA:g} hPa (range "
            f"{format_measurement(min(values))} to "
            f"{format_measurement(max(values))} hPa). These limits are "
            "intentionally broad and are not local climate limits. The invalid "
            "values are excluded from analysis; no replacement values were "
            "invented."
        )
        flags.append(
            make_flag(
                station_id=station_id,
                channel="pressure_hpa",
                start_utc=format_timestamp(run[0][0].ts),
                end_utc=format_timestamp(run[-1][0].ts),
                issue="pressure_out_of_range",
                action="exclude",
                note=note,
            )
        )
    return flags


def check_temperature(
    station_id: str, records: Sequence[Record], interval: int
) -> list[Flag]:
    """Flag out-of-range temperatures and isolated extreme excursions.

    The four S03 values at exactly -40.0 C and 85.0 C are not claimed to be
    documented sentinel codes.  They are flagged only because each is an
    isolated single-record excursion surrounded by normal, mutually consistent
    neighbors, which is strong evidence of a bad measurement.
    """

    flags: list[Flag] = []
    flagged_indices: set[int] = set()
    ordered_records = sorted(records, key=lambda record: record.ts)
    values = [
        parse_measurement(record.row.get("temp_c"))
        for record in ordered_records
    ]
    for index, record in enumerate(ordered_records):
        value = values[index]
        if value is None:
            continue
        if not (
            value <= TEMP_SUSPECT_LOW_C or value >= TEMP_SUSPECT_HIGH_C
        ):
            continue
        if index == 0 or index + 1 >= len(ordered_records):
            continue
        previous = values[index - 1]
        following = values[index + 1]
        if previous is None or following is None:
            continue
        if not (
            TEMP_NORMAL_NEIGHBOR_MIN_C
            <= previous
            <= TEMP_NORMAL_NEIGHBOR_MAX_C
        ):
            continue
        if not (
            TEMP_NORMAL_NEIGHBOR_MIN_C
            <= following
            <= TEMP_NORMAL_NEIGHBOR_MAX_C
        ):
            continue
        if abs(previous - following) > TEMP_NEIGHBOR_MAX_DIFF_C:
            continue
        if abs(value - previous) < TEMP_EXCURSION_MIN_DELTA_C:
            continue
        if abs(value - following) < TEMP_EXCURSION_MIN_DELTA_C:
            continue

        flagged_indices.add(index)
        previous_record = ordered_records[index - 1]
        following_record = ordered_records[index + 1]
        note = (
            f"Isolated temperature reading of {format_measurement(value)} C at "
            f"{format_timestamp(record.ts)} differs by at least "
            f"{TEMP_EXCURSION_MIN_DELTA_C:g} C from both adjacent readings "
            f"({format_measurement(previous)} C at "
            f"{format_timestamp(previous_record.ts)} and "
            f"{format_measurement(following)} C at "
            f"{format_timestamp(following_record.ts)}), which are within "
            f"{TEMP_NEIGHBOR_MAX_DIFF_C:g} C of each other, so it was excluded "
            "as a suspect measurement."
        )
        flags.append(
            make_flag(
                station_id=station_id,
                channel="temp_c",
                start_utc=format_timestamp(record.ts),
                end_utc=format_timestamp(record.ts),
                issue="temperature_isolated_suspect",
                action="exclude",
                note=note,
            )
        )

    out_of_range: list[tuple[Record, float]] = []
    for index, record in enumerate(ordered_records):
        if index in flagged_indices:
            continue
        value = values[index]
        if value is None:
            continue
        if value < TEMP_MIN_C or value > TEMP_MAX_C:
            out_of_range.append((record, value))

    for run in group_invalid_readings(out_of_range, interval):
        run_values = [value for _, value in run]
        note = (
            f"{reading_count(len(run_values))} of temp_c "
            f"{is_are(len(run_values))} outside the broad physical "
            f"plausibility limits {TEMP_MIN_C:g} to {TEMP_MAX_C:g} C "
            f"(range {format_measurement(min(run_values))} to "
            f"{format_measurement(max(run_values))} C). These limits are "
            "intentionally broad and are not local climate limits. The invalid "
            "values are excluded from analysis; no replacement values were "
            "invented."
        )
        flags.append(
            make_flag(
                station_id=station_id,
                channel="temp_c",
                start_utc=format_timestamp(run[0][0].ts),
                end_utc=format_timestamp(run[-1][0].ts),
                issue="temperature_out_of_range",
                action="exclude",
                note=note,
            )
        )
    return flags


def check_measurement_validity(
    station_id: str, records: Sequence[Record], interval: int
) -> list[Flag]:
    """Run all basic measurement-validity checks on cleaned records."""

    flags: list[Flag] = []
    flags.extend(check_relative_humidity(station_id, records, interval))
    flags.extend(check_nonnegative_channels(station_id, records, interval))
    flags.extend(check_wind_direction(station_id, records, interval))
    flags.extend(check_pressure(station_id, records, interval))
    flags.extend(check_temperature(station_id, records, interval))
    return flags
