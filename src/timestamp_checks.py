"""Timestamp ordering, duplicate, missing-interval, clock-reset, and replay checks.

This module owns the S06 clock-reset correction and the S08 appended-replay
handling.  It works on in-memory copies of the source records; the source CSV
files are never modified.
"""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Sequence

from .flag_utils import Flag, format_shift, format_timestamp, make_flag
from .loader import Record, parse_timestamp

DEFAULT_INTERVAL_SECONDS = 10 * 60

# A clock-reset segment must be a substantial, regular block.  These are
# deliberately conservative so a single out-of-order row is not "corrected".
MIN_RESET_SEGMENT_ROWS = 5
MIN_DUPLICATE_OVERLAP = 2
MIN_GPS_CLUSTER_RECORDS = 3
GPS_MATCH_TOLERANCE_SECONDS = 60
MAX_CORRECTION_SECONDS = 7 * 24 * 60 * 60


@dataclass(frozen=True)
class ReplayBlock:
    count: int
    replay_start: datetime
    replay_end: datetime
    original_start: datetime
    original_end: datetime


@dataclass(frozen=True)
class ClockCorrection:
    start_index: int
    end_index: int
    count: int
    correction_seconds: int
    gps_support: int
    gps_max_residual_seconds: float
    duplicate_overlap: int
    original_start: datetime
    original_end: datetime
    corrected_start: datetime
    corrected_end: datetime


@dataclass
class TimestampResult:
    records: list[Record]
    interval_seconds: int
    replays: list[ReplayBlock]
    corrections: list[ClockCorrection]
    flags: list[Flag]


# ---------------------------------------------------------------------------
# GPS evidence parsing
# ---------------------------------------------------------------------------


def nmea_checksum_ok(sentence: str) -> bool:
    """Validate the NMEA ``*HH`` XOR checksum."""

    if not sentence.startswith("$") or "*" not in sentence:
        return False
    body, checksum = sentence[1:].rsplit("*", 1)
    try:
        expected = int(checksum[:2], 16)
    except ValueError:
        return False
    actual = 0
    for character in body:
        actual ^= ord(character)
    return actual == expected


def parse_rmc_utc(sentence: str) -> datetime | None:
    """Return the UTC date/time from a checksum-valid, active RMC sentence."""

    sentence = sentence.strip()
    if not sentence.startswith("$GPRMC") or not nmea_checksum_ok(sentence):
        return None
    fields = sentence.split(",")
    if len(fields) < 10:
        return None
    if fields[2] != "A":
        return None
    time_part = fields[1].split(".", 1)[0]
    date_part = fields[9]
    if len(time_part) != 6 or len(date_part) != 6:
        return None
    try:
        return datetime.strptime(date_part + time_part, "%d%m%y%H%M%S")
    except ValueError:
        return None


def load_gps_offsets(path: Path) -> list[tuple[datetime, float]]:
    """Return ``(logger_timestamp, logger_minus_nmea_seconds)`` for valid RMC."""

    offsets: list[tuple[datetime, float]] = []
    if not path.exists():
        return offsets
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip() or "," not in line:
            continue
        logger_text, sentence = line.split(",", 1)
        logger_ts = parse_timestamp(logger_text)
        if logger_ts is None:
            continue
        nmea_ts = parse_rmc_utc(sentence)
        if nmea_ts is None:
            continue
        offset = (logger_ts - nmea_ts).total_seconds()
        if abs(offset) <= MAX_CORRECTION_SECONDS:
            offsets.append((logger_ts, offset))
    return offsets


# ---------------------------------------------------------------------------
# Basic sequence analysis
# ---------------------------------------------------------------------------


def find_backward_jumps(records: Sequence[Record]) -> list[int]:
    """Indices whose timestamp is earlier than the preceding row."""

    return [
        index
        for index in range(1, len(records))
        if records[index].ts < records[index - 1].ts
    ]


def infer_interval_seconds(records: Sequence[Record]) -> int:
    """Infer the normal logging interval from positive timestamp differences."""

    unique = sorted({record.ts for record in records})
    differences = [
        (later - earlier).total_seconds()
        for earlier, later in zip(unique, unique[1:])
        if later > earlier
    ]
    if not differences:
        return DEFAULT_INTERVAL_SECONDS
    median = statistics.median(differences)
    interval = int(round(median / 60.0) * 60)
    return max(interval, 60)


def segment_is_regular(
    records: Sequence[Record], start: int, end: int, interval: int
) -> bool:
    """True if a candidate reset segment is a substantial regular grid."""

    segment = records[start:end]
    if len(segment) < MIN_RESET_SEGMENT_ROWS:
        return False
    for earlier, later in zip(segment, segment[1:]):
        if abs((later.ts - earlier.ts).total_seconds() - interval) > 1:
            return False
    return True


def validate_correction(
    records: Sequence[Record],
    start: int,
    end: int,
    correction_seconds: int,
    interval: int,
) -> bool:
    """Check that a candidate shift yields a unique, ordered sequence."""

    if correction_seconds == 0:
        return False
    if abs(correction_seconds) > MAX_CORRECTION_SECONDS:
        return False
    if interval <= 0 or correction_seconds % interval != 0:
        return False

    delta = timedelta(seconds=correction_seconds)
    timestamps = [record.ts for record in records[:start]]
    timestamps.extend(record.ts + delta for record in records[start:end])
    timestamps.extend(record.ts for record in records[end:])

    if not all(later > earlier for earlier, later in zip(timestamps, timestamps[1:])):
        return False
    if start > 0 and (timestamps[start] - timestamps[start - 1]).total_seconds() != interval:
        return False
    if end < len(records) and (
        timestamps[end] - timestamps[end - 1]
    ).total_seconds() < interval:
        return False
    return True


def correction_yields_complete_grid(
    records: Sequence[Record],
    start: int,
    end: int,
    correction_seconds: int,
    interval: int,
) -> bool:
    """True if the corrected sequence has no internal gaps."""

    delta = timedelta(seconds=correction_seconds)
    timestamps = [record.ts for record in records[:start]]
    timestamps.extend(record.ts + delta for record in records[start:end])
    timestamps.extend(record.ts for record in records[end:])
    if not all(later > earlier for earlier, later in zip(timestamps, timestamps[1:])):
        return False
    unique = sorted(set(timestamps))
    return all(
        (later - earlier).total_seconds() == interval
        for earlier, later in zip(unique, unique[1:])
    )


# ---------------------------------------------------------------------------
# Replay detection
# ---------------------------------------------------------------------------


def detect_replay_blocks(records: list[Record]) -> list[ReplayBlock]:
    """Detect and remove appended blocks that exactly replay earlier rows.

    A replay is recognised only when a backward jump starts a suffix whose
    timestamps *and* weather values exactly match an earlier contiguous block.
    The comparison is content-based, not row-number- or date-based.
    """

    blocks: list[ReplayBlock] = []
    while True:
        found: tuple[int, int, int] | None = None
        for replay_start in find_backward_jumps(records):
            replay_length = len(records) - replay_start
            if replay_length < 2:
                continue
            for original_start in range(replay_start - 1, -1, -1):
                if records[original_start].ts != records[replay_start].ts:
                    continue
                if original_start + replay_length > replay_start:
                    continue
                if all(
                    records[original_start + offset].signature
                    == records[replay_start + offset].signature
                    for offset in range(replay_length)
                ):
                    found = (replay_start, original_start, replay_length)
                    break
            if found is not None:
                break
        if found is None:
            break

        replay_start, original_start, replay_length = found
        block = ReplayBlock(
            count=replay_length,
            replay_start=records[replay_start].ts,
            replay_end=records[replay_start + replay_length - 1].ts,
            original_start=records[original_start].ts,
            original_end=records[original_start + replay_length - 1].ts,
        )
        blocks.append(block)
        del records[replay_start : replay_start + replay_length]
    return blocks


# ---------------------------------------------------------------------------
# Clock-reset detection
# ---------------------------------------------------------------------------


def gps_offset_candidates(
    gps_offsets: Sequence[tuple[datetime, float]],
) -> dict[int, int]:
    """Map candidate corrections to the number of supporting GPS offsets.

    Offsets are rounded to whole minutes before clustering.  A candidate
    correction is the negation of the observed logger-minus-GPS offset.
    """

    clusters = Counter(
        int(round(offset / 60.0)) * 60
        for _, offset in gps_offsets
        if abs(offset) <= MAX_CORRECTION_SECONDS
    )
    candidates: dict[int, int] = {}
    for offset, count in clusters.items():
        if offset == 0 or count < MIN_GPS_CLUSTER_RECORDS:
            continue
        candidates[-offset] = count
    return candidates


def continuity_correction(
    records: Sequence[Record], start: int, interval: int
) -> int | None:
    """Smallest forward shift that makes the reset segment continue the grid."""

    if start <= 0:
        return None
    previous = records[start - 1].ts
    current = records[start].ts
    correction = int(
        round(
            (previous + timedelta(seconds=interval) - current).total_seconds()
        )
    )
    if correction > 0 and correction % interval == 0:
        return correction
    return None


def detect_clock_corrections(
    station_id: str,
    records: list[Record],
    gps_offsets: Sequence[tuple[datetime, float]],
    interval: int,
) -> tuple[list[ClockCorrection], list[Flag]]:
    """Detect supported logger clock resets and apply them in memory."""

    corrections: list[ClockCorrection] = []
    flags: list[Flag] = []
    jump_indices = find_backward_jumps(records)
    if not jump_indices:
        return corrections, flags

    gps_candidates = gps_offset_candidates(gps_offsets)

    for jump_number, start in enumerate(jump_indices):
        end = (
            jump_indices[jump_number + 1]
            if jump_number + 1 < len(jump_indices)
            else len(records)
        )
        if start >= end or start == 0:
            continue
        # A previous correction may already have repaired this boundary.
        if records[start].ts >= records[start - 1].ts:
            continue
        if not segment_is_regular(records, start, end, interval):
            continue

        earlier_timestamps = {record.ts for record in records[:start]}
        duplicate_overlap = sum(
            1 for record in records[start:end] if record.ts in earlier_timestamps
        )

        candidate_corrections = set(gps_candidates)
        continuity = continuity_correction(records, start, interval)
        if continuity is not None:
            candidate_corrections.add(continuity)

        valid: list[tuple[int, int, float]] = []
        for correction in candidate_corrections:
            correction = int(round(correction))
            if not validate_correction(records, start, end, correction, interval):
                continue
            supporting = [
                offset
                for _, offset in gps_offsets
                if abs(offset + correction) <= GPS_MATCH_TOLERANCE_SECONDS
            ]
            support_count = len(supporting)
            max_residual = (
                max(abs(offset + correction) for offset in supporting)
                if supporting
                else float("inf")
            )
            valid.append((support_count, correction, max_residual))

        if not valid:
            continue

        # Prefer the correction with the strongest GPS support.  If two
        # candidates are equally supported, do not guess.
        valid.sort(key=lambda item: (-item[0], abs(item[1])))
        if len(valid) > 1 and valid[0][0] == valid[1][0]:
            continue
        support_count, correction, max_residual = valid[0]

        if support_count >= MIN_GPS_CLUSTER_RECORDS:
            pass
        elif not gps_offsets and len(valid) == 1:
            # No GPS available: accept only an unambiguous shift that also
            # restores a complete 10-minute grid.
            if not correction_yields_complete_grid(
                records, start, end, correction, interval
            ):
                continue
        else:
            # GPS exists but does not support any candidate strongly enough.
            continue

        # Avoid "correcting" a segment that does not actually overlap an
        # earlier block unless GPS evidence is strong.
        if duplicate_overlap < MIN_DUPLICATE_OVERLAP and support_count < MIN_GPS_CLUSTER_RECORDS:
            continue

        delta = timedelta(seconds=correction)
        original_start = records[start].original_ts
        original_end = records[end - 1].original_ts
        for record in records[start:end]:
            record.ts += delta
            record.corrected = True

        correction_record = ClockCorrection(
            start_index=start,
            end_index=end,
            count=end - start,
            correction_seconds=correction,
            gps_support=support_count,
            gps_max_residual_seconds=max_residual,
            duplicate_overlap=duplicate_overlap,
            original_start=original_start,
            original_end=original_end,
            corrected_start=records[start].ts,
            corrected_end=records[end - 1].ts,
        )
        corrections.append(correction_record)

        if support_count:
            evidence = (
                f"supported by {support_count} checksum-valid active RMC "
                f"offsets with a maximum residual of {max_residual:g} s"
            )
        else:
            evidence = (
                "supported by timestamp ordering and the duplicate pattern "
                "because no usable GPS offset evidence exists"
            )
        note = (
            f"Logger clock reset detected from a backward jump and "
            f"{duplicate_overlap} duplicate timestamps, so "
            f"{format_shift(correction)} was applied to "
            f"{correction_record.count} rows, changing the raw logger range "
            f"{format_timestamp(original_start)} to "
            f"{format_timestamp(original_end)} into the corrected UTC range "
            f"{format_timestamp(correction_record.corrected_start)} to "
            f"{format_timestamp(correction_record.corrected_end)}, {evidence}."
        )
        flags.append(
            make_flag(
                station_id=station_id,
                channel="timestamp_utc",
                start_utc=format_timestamp(correction_record.corrected_start),
                end_utc=format_timestamp(correction_record.corrected_end),
                issue="clock_reset_timestamp_shift",
                action="correct",
                note=note,
            )
        )

    return corrections, flags


# ---------------------------------------------------------------------------
# Missing records and unresolved structural issues
# ---------------------------------------------------------------------------


def detect_missing_intervals(
    station_id: str,
    records: Sequence[Record],
    interval: int,
    gps_offsets: Sequence[tuple[datetime, float]],
) -> list[Flag]:
    """Create one keep flag per internal gap of expected 10-minute records."""

    flags: list[Flag] = []
    unique = sorted({record.ts for record in records})
    for earlier, later in zip(unique, unique[1:]):
        difference = (later - earlier).total_seconds()
        if difference <= interval:
            continue
        steps = int(round(difference / interval))
        missing = max(0, steps - 1)
        if missing == 0:
            continue
        gap_start = earlier + timedelta(seconds=interval)
        gap_end = later - timedelta(seconds=interval)
        if gap_end < gap_start:
            gap_end = gap_start

        gps_inside = any(
            earlier < logger_ts < later for logger_ts, _ in gps_offsets
        )
        if gps_offsets and not gps_inside:
            gps_note = (
                ", with no valid RMC fixes across the interval, supporting a "
                "communications outage"
            )
        elif gps_inside:
            gps_note = (
                ", with valid RMC fixes inside the interval, so the gap may be "
                "a logging or export issue"
            )
        else:
            gps_note = ""

        note = (
            f"{missing} expected {interval // 60}-minute records missing between "
            f"last valid {format_timestamp(earlier)} and next valid "
            f"{format_timestamp(later)}{gps_note}; no records were fabricated or "
            "imputed."
        )
        flags.append(
            make_flag(
                station_id=station_id,
                channel="all",
                start_utc=format_timestamp(gap_start),
                end_utc=format_timestamp(gap_end),
                issue="missing_records",
                action="keep",
                note=note,
            )
        )
    return flags


def check_unresolved_structure(
    station_id: str,
    records: list[Record],
    interval: int,
) -> tuple[list[Flag], list[Record]]:
    """Flag duplicate/out-of-order rows that remain after supported repairs."""

    flags: list[Flag] = []
    grouped: dict[datetime, list[Record]] = defaultdict(list)
    for record in records:
        grouped[record.ts].append(record)

    duplicate_timestamps = sorted(
        timestamp for timestamp, rows in grouped.items() if len(rows) > 1
    )
    if duplicate_timestamps:
        runs: list[list[datetime]] = []
        current = [duplicate_timestamps[0]]
        for timestamp in duplicate_timestamps[1:]:
            if (timestamp - current[-1]).total_seconds() == interval:
                current.append(timestamp)
            else:
                runs.append(current)
                current = [timestamp]
        runs.append(current)

        all_identical = True
        for run in runs:
            rows = [record for timestamp in run for record in grouped[timestamp]]
            identical = all(
                len({record.signature for record in grouped[timestamp]}) == 1
                for timestamp in run
            )
            all_identical = all_identical and identical
            flags.append(
                make_flag(
                    station_id=station_id,
                    channel="timestamp_utc",
                    start_utc=format_timestamp(run[0]),
                    end_utc=format_timestamp(run[-1]),
                    issue="duplicate_timestamps",
                    action="correct" if identical else "keep",
                    note=(
                        f"{len(rows)} rows share {len(run)} timestamp(s) from "
                        f"{format_timestamp(run[0])} to {format_timestamp(run[-1])}; "
                        + (
                            "identical duplicate rows were removed from the "
                            "working data."
                            if identical
                            else "values differ, so the valid row cannot be "
                            "determined automatically; kept for review."
                        )
                    ),
                )
            )

        if all_identical:
            seen: set[datetime] = set()
            deduplicated: list[Record] = []
            for record in records:
                if record.ts in seen:
                    continue
                seen.add(record.ts)
                deduplicated.append(record)
            records = deduplicated

    backward_jumps = find_backward_jumps(records)
    if backward_jumps:
        affected = [
            records[backward_jumps[0] - 1].ts,
            records[backward_jumps[-1]].ts,
        ]
        flags.append(
            make_flag(
                station_id=station_id,
                channel="timestamp_utc",
                start_utc=format_timestamp(min(affected)),
                end_utc=format_timestamp(max(affected)),
                issue="out_of_order_timestamps",
                action="keep",
                note=(
                    "Timestamp decreases in file order. No correction was "
                    "sufficiently supported by GPS offsets or an unambiguous "
                    "duplicate/ordering pattern, so the affected rows were kept "
                    "for manual review."
                ),
            )
        )

    return flags, records


# ---------------------------------------------------------------------------
# Per-station timestamp analysis
# ---------------------------------------------------------------------------


def analyze_timestamps(
    station_id: str,
    records: list[Record],
    gps_offsets: Sequence[tuple[datetime, float]],
    interval: int,
) -> TimestampResult:
    """Run replay, clock-reset, unresolved-structure, and missing-gap checks."""

    flags: list[Flag] = []

    # Record the pre-replay last row and maximum timestamp for the note.  The
    # maximum is the coverage end; the last row is not trusted for coverage.
    pre_replay_max = max((record.ts for record in records), default=None)
    pre_replay_last = records[-1].ts if records else None

    replays = detect_replay_blocks(records)
    for block in replays:
        note = (
            f"Appended replay block of {block.count} rows exactly duplicates "
            f"the earlier {format_timestamp(block.original_start)} to "
            f"{format_timestamp(block.original_end)} block (identical timestamps "
            f"and values), so the replay was excluded from the working data and "
            f"coverage uses the maximum timestamp "
            f"{format_timestamp(pre_replay_max) if pre_replay_max else 'n/a'}, "
            f"not the final row "
            f"{format_timestamp(pre_replay_last) if pre_replay_last else 'n/a'}."
        )
        flags.append(
            make_flag(
                station_id=station_id,
                channel="timestamp_utc",
                start_utc=format_timestamp(block.replay_start),
                end_utc=format_timestamp(block.replay_end),
                issue="appended_replay_block",
                action="correct",
                note=note,
            )
        )

    corrections, correction_flags = detect_clock_corrections(
        station_id, records, gps_offsets, interval
    )
    flags.extend(correction_flags)

    unresolved_flags, records = check_unresolved_structure(
        station_id, records, interval
    )
    flags.extend(unresolved_flags)

    flags.extend(
        detect_missing_intervals(
            station_id, records, interval, gps_offsets
        )
    )

    return TimestampResult(
        records=records,
        interval_seconds=interval,
        replays=replays,
        corrections=corrections,
        flags=flags,
    )
