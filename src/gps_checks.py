"""NMEA GPS validation and station metadata consistency checks.

The GPS files are read-only.  A usable position requires all of the following:

  * a complete NMEA sentence with a valid ``*HH`` checksum
  * an active fix (RMC status ``A`` or GGA fix quality greater than zero)
  * parseable latitude and longitude fields

Logger timestamps and NMEA timestamps are retained separately.  Repeated GPS
problems are grouped into one flag per station and issue category rather than
one flag per bad sentence.  GPS validity is kept separate from weather-sensor
validity: invalid GPS sentences do not invalidate the weather observations.

Station metadata is compared with the median of the valid RMC positions (or
valid GGA positions when no RMC fix is available) using the Haversine distance.
A metadata mismatch is reported but neither coordinate source is changed or
declared correct.
"""

from __future__ import annotations

import math
import statistics
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, time
from pathlib import Path
from typing import Mapping, Sequence

from .flag_utils import Flag, format_timestamp, make_flag
from .loader import parse_timestamp
from .timestamp_checks import nmea_checksum_ok

# Normal stationary GPS scatter is much smaller than this.  The threshold is
# deliberately wide so ordinary fix-to-fix variation is not flagged.
DEFAULT_MAX_METADATA_DISTANCE_KM = 1.0
MIN_VALID_FIXES_FOR_METADATA = 3
EARTH_RADIUS_KM = 6371.0088

# A confirmed location mismatch makes the metadata coordinate unsuitable for
# coordinate-dependent analysis, but the weather observations remain usable.
METADATA_MISMATCH_ACTION = "exclude"

RMC_TALKERS = {"$GPRMC", "$GNRMC"}
GGA_TALKERS = {"$GPGGA", "$GNGGA"}


@dataclass(frozen=True)
class GpsRecord:
    """One parsed GPS line, including its logger and NMEA timestamps."""

    line_number: int
    raw: str
    logger_ts: datetime | None
    nmea_ts: datetime | None
    nmea_time: time | None
    kind: str
    checksum_present: bool
    checksum_valid: bool
    status: str | None = None
    fix_quality: int | None = None
    latitude: float | None = None
    longitude: float | None = None
    error: str | None = None

    @property
    def is_rmc(self) -> bool:
        return self.kind == "RMC"

    @property
    def is_gga(self) -> bool:
        return self.kind == "GGA"

    @property
    def is_malformed(self) -> bool:
        return self.kind == "malformed" or self.error is not None

    @property
    def has_valid_position(self) -> bool:
        """True only for a checksum-valid active fix with usable coordinates."""

        if not self.checksum_valid:
            return False
        if self.latitude is None or self.longitude is None:
            return False
        if self.is_rmc:
            return self.status == "A"
        if self.is_gga:
            return self.fix_quality is not None and self.fix_quality > 0
        return False

    @property
    def timestamp_for_range(self) -> datetime | None:
        """Prefer the logger timestamp, falling back to the NMEA date/time."""

        return self.logger_ts or self.nmea_ts


@dataclass(frozen=True)
class GpsSummary:
    """Counts and representative position for one station's GPS file."""

    station_id: str
    rmc_total: int
    rmc_checksum_failures: int
    rmc_checksum_failures_with_status_v: int
    rmc_status_counts: dict[str, int]
    rmc_no_fix: int
    rmc_no_fix_missing_coordinates: int
    rmc_invalid_coordinates: int
    rmc_valid: int
    gga_total: int
    gga_checksum_failures: int
    gga_fix_quality_counts: dict[str, int]
    gga_no_fix: int
    gga_invalid_coordinates: int
    gga_valid: int
    malformed: int
    other: int
    valid_rmc_positions: tuple[tuple[datetime | None, float, float], ...]
    valid_gga_positions: tuple[tuple[datetime | None, float, float], ...]
    median_latitude: float | None
    median_longitude: float | None
    median_source: str | None
    representative_fix_count: int
    representative_max_deviation_km: float | None
    metadata_latitude: float | None
    metadata_longitude: float | None
    metadata_distance_km: float | None
    first_logger_ts: datetime | None
    last_logger_ts: datetime | None


@dataclass
class GpsResult:
    """Flags and summary produced for one station's GPS file."""

    flags: list[Flag]
    summary: GpsSummary


# ---------------------------------------------------------------------------
# NMEA parsing
# ---------------------------------------------------------------------------


def _checksum_state(sentence: str) -> tuple[bool, bool]:
    """Return ``(checksum_present, checksum_valid)`` for one sentence.

    A missing checksum is explicitly not treated as valid.  A checksum field
    must contain exactly two hexadecimal digits.
    """

    text = sentence.strip()
    if not text.startswith("$"):
        return False, False
    star = text.rfind("*")
    if star < 0:
        return False, False
    checksum_text = text[star + 1 :].strip()
    if len(checksum_text) != 2:
        return True, False
    try:
        int(checksum_text, 16)
    except ValueError:
        return True, False
    return True, nmea_checksum_ok(text)


def parse_nmea_time(value: str | None) -> time | None:
    """Parse an NMEA ``hhmmss.ss`` time-of-day field."""

    text = (value or "").strip().split(".", 1)[0]
    if len(text) != 6 or not text.isdigit():
        return None
    hour, minute, second = int(text[0:2]), int(text[2:4]), int(text[4:6])
    if hour > 23 or minute > 59 or second > 59:
        return None
    return time(hour, minute, second)


def parse_rmc_datetime(
    time_value: str | None, date_value: str | None
) -> datetime | None:
    """Combine RMC time and date fields into a UTC datetime."""

    nmea_time = parse_nmea_time(time_value)
    date_text = (date_value or "").strip()
    if nmea_time is None or len(date_text) != 6 or not date_text.isdigit():
        return None
    day, month, year = int(date_text[0:2]), int(date_text[2:4]), int(date_text[4:6])
    full_year = 2000 + year if year < 80 else 1900 + year
    try:
        return datetime(
            full_year,
            month,
            day,
            nmea_time.hour,
            nmea_time.minute,
            nmea_time.second,
        )
    except ValueError:
        return None


def parse_coordinate(
    value: str | None, hemisphere: str | None, *, is_latitude: bool
) -> float | None:
    """Parse an NMEA ``ddmm.mmmm`` / ``dddmm.mmmm`` coordinate."""

    raw_text = (value or "").strip()
    hemisphere = (hemisphere or "").strip().upper()
    if not raw_text or not hemisphere:
        return None
    try:
        raw = float(raw_text)
    except ValueError:
        return None
    if not math.isfinite(raw) or raw < 0:
        return None

    degrees = int(raw // 100)
    minutes = raw - degrees * 100
    if not 0 <= minutes < 60:
        return None
    decimal = degrees + minutes / 60.0

    if is_latitude:
        if hemisphere not in ("N", "S") or not 0 <= decimal <= 90:
            return None
    else:
        if hemisphere not in ("E", "W") or not 0 <= decimal <= 180:
            return None

    if hemisphere in ("S", "W"):
        decimal = -decimal
    return decimal


def parse_nmea_sentence(
    sentence: str,
    *,
    logger_ts: datetime | None = None,
    line_number: int = 0,
    raw: str | None = None,
) -> GpsRecord:
    """Parse one NMEA sentence without raising on malformed input."""

    text = sentence.strip()
    raw = raw if raw is not None else text
    checksum_present, checksum_valid = _checksum_state(text)

    if not text.startswith("$"):
        return GpsRecord(
            line_number=line_number,
            raw=raw,
            logger_ts=logger_ts,
            nmea_ts=None,
            nmea_time=None,
            kind="malformed",
            checksum_present=checksum_present,
            checksum_valid=False,
            error="NMEA sentence does not start with '$'",
        )

    body = text.split("*", 1)[0]
    fields = body.split(",")
    identifier = fields[0].strip()
    if identifier in RMC_TALKERS:
        kind = "RMC"
    elif identifier in GGA_TALKERS:
        kind = "GGA"
    else:
        kind = "other"

    if kind == "other":
        return GpsRecord(
            line_number=line_number,
            raw=raw,
            logger_ts=logger_ts,
            nmea_ts=None,
            nmea_time=parse_nmea_time(fields[1] if len(fields) > 1 else None),
            kind=kind,
            checksum_present=checksum_present,
            checksum_valid=checksum_valid,
            error=None,
        )

    if kind == "RMC":
        status = fields[2].strip().upper() if len(fields) > 2 else None
        latitude = parse_coordinate(
            fields[3] if len(fields) > 3 else None,
            fields[4] if len(fields) > 4 else None,
            is_latitude=True,
        )
        longitude = parse_coordinate(
            fields[5] if len(fields) > 5 else None,
            fields[6] if len(fields) > 6 else None,
            is_latitude=False,
        )
        nmea_time = parse_nmea_time(fields[1] if len(fields) > 1 else None)
        nmea_ts = parse_rmc_datetime(
            fields[1] if len(fields) > 1 else None,
            fields[9] if len(fields) > 9 else None,
        )
        error = None
        if len(fields) < 10:
            error = "RMC sentence has too few fields"
        elif status not in ("A", "V"):
            error = f"invalid RMC status {status!r}"
        return GpsRecord(
            line_number=line_number,
            raw=raw,
            logger_ts=logger_ts,
            nmea_ts=nmea_ts,
            nmea_time=nmea_time,
            kind=kind,
            checksum_present=checksum_present,
            checksum_valid=checksum_valid,
            status=status,
            latitude=latitude,
            longitude=longitude,
            error=error,
        )

    # GGA
    quality_text = fields[6].strip() if len(fields) > 6 else ""
    fix_quality: int | None = None
    quality_error: str | None = None
    if quality_text:
        try:
            fix_quality = int(quality_text)
        except ValueError:
            quality_error = f"invalid GGA fix quality {quality_text!r}"
        else:
            if fix_quality < 0:
                quality_error = f"invalid GGA fix quality {quality_text!r}"
    latitude = parse_coordinate(
        fields[2] if len(fields) > 2 else None,
        fields[3] if len(fields) > 3 else None,
        is_latitude=True,
    )
    longitude = parse_coordinate(
        fields[4] if len(fields) > 4 else None,
        fields[5] if len(fields) > 5 else None,
        is_latitude=False,
    )
    error = None
    if len(fields) < 7:
        error = "GGA sentence has too few fields"
    elif quality_error is not None:
        error = quality_error
    return GpsRecord(
        line_number=line_number,
        raw=raw,
        logger_ts=logger_ts,
        nmea_ts=None,
        nmea_time=parse_nmea_time(fields[1] if len(fields) > 1 else None),
        kind=kind,
        checksum_present=checksum_present,
        checksum_valid=checksum_valid,
        fix_quality=fix_quality,
        latitude=latitude,
        longitude=longitude,
        error=error,
    )


def load_gps_records(path: Path) -> list[GpsRecord]:
    """Read ``logger timestamp,NMEA sentence`` lines without modifying them."""

    if not path.exists():
        return []
    records: list[GpsRecord] = []
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    for line_number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped:
            continue
        if "," in stripped:
            logger_text, sentence = stripped.split(",", 1)
            logger_ts = parse_timestamp(logger_text)
        else:
            sentence = stripped
            logger_ts = None
        sentence = sentence.strip()
        if not sentence:
            records.append(
                GpsRecord(
                    line_number=line_number,
                    raw=stripped,
                    logger_ts=logger_ts,
                    nmea_ts=None,
                    nmea_time=None,
                    kind="malformed",
                    checksum_present=False,
                    checksum_valid=False,
                    error="missing NMEA sentence",
                )
            )
            continue
        record = parse_nmea_sentence(
            sentence,
            logger_ts=logger_ts,
            line_number=line_number,
            raw=stripped,
        )
        if logger_ts is None:
            record = replace(
                record,
                error=record.error or "unparseable logger timestamp",
            )
        records.append(record)
    return records


# ---------------------------------------------------------------------------
# Position comparison
# ---------------------------------------------------------------------------


def haversine_km(
    latitude_a: float, longitude_a: float, latitude_b: float, longitude_b: float
) -> float:
    """Great-circle distance between two decimal-degree positions."""

    lat_a = math.radians(latitude_a)
    lat_b = math.radians(latitude_b)
    delta_lat = math.radians(latitude_b - latitude_a)
    delta_lon = math.radians(longitude_b - longitude_a)
    haversine = (
        math.sin(delta_lat / 2.0) ** 2
        + math.cos(lat_a) * math.cos(lat_b) * math.sin(delta_lon / 2.0) ** 2
    )
    haversine = min(1.0, max(0.0, haversine))
    return 2.0 * EARTH_RADIUS_KM * math.asin(math.sqrt(haversine))


def _parse_decimal_coordinate(
    value: str | None, *, is_latitude: bool
) -> float | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        decimal = float(text)
    except ValueError:
        return None
    if not math.isfinite(decimal):
        return None
    if is_latitude:
        return decimal if -90 <= decimal <= 90 else None
    return decimal if -180 <= decimal <= 180 else None


def _median_position(
    positions: Sequence[tuple[datetime | None, float, float]],
) -> tuple[float | None, float | None]:
    if not positions:
        return None, None
    latitudes = [latitude for _, latitude, _ in positions]
    longitudes = [longitude for _, _, longitude in positions]
    return statistics.median(latitudes), statistics.median(longitudes)


def summarize_gps(
    station_id: str,
    records: Sequence[GpsRecord],
    metadata: Mapping[str, str] | None = None,
) -> GpsSummary:
    """Count RMC/GGA outcomes and compare the median position with metadata."""

    rmc_records = [record for record in records if record.is_rmc]
    gga_records = [record for record in records if record.is_gga]

    rmc_status_counts = Counter(
        record.status if record.status else "missing" for record in rmc_records
    )
    rmc_checksum_failures = sum(
        1 for record in rmc_records if not record.checksum_valid
    )
    rmc_checksum_failures_with_status_v = sum(
        1
        for record in rmc_records
        if not record.checksum_valid and record.status == "V"
    )
    rmc_no_fix = sum(1 for record in rmc_records if record.status == "V")
    rmc_no_fix_missing_coordinates = sum(
        1
        for record in rmc_records
        if record.status == "V"
        and record.latitude is None
        and record.longitude is None
    )
    rmc_invalid_coordinates = sum(
        1
        for record in rmc_records
        if record.checksum_valid
        and record.status == "A"
        and (record.latitude is None or record.longitude is None)
    )
    valid_rmc_positions = tuple(
        (record.logger_ts, record.latitude, record.longitude)
        for record in rmc_records
        if record.has_valid_position
    )

    gga_fix_quality_counts = Counter(
        str(record.fix_quality) if record.fix_quality is not None else "missing"
        for record in gga_records
    )
    gga_checksum_failures = sum(
        1 for record in gga_records if not record.checksum_valid
    )
    gga_no_fix = sum(1 for record in gga_records if record.fix_quality == 0)
    gga_invalid_coordinates = sum(
        1
        for record in gga_records
        if record.checksum_valid
        and record.fix_quality != 0
        and (
            record.fix_quality is None
            or record.latitude is None
            or record.longitude is None
        )
    )
    valid_gga_positions = tuple(
        (record.logger_ts, record.latitude, record.longitude)
        for record in gga_records
        if record.has_valid_position
    )

    if valid_rmc_positions:
        representative_positions = valid_rmc_positions
        median_source = "RMC"
    elif valid_gga_positions:
        representative_positions = valid_gga_positions
        median_source = "GGA"
    else:
        representative_positions = ()
        median_source = None

    median_latitude, median_longitude = _median_position(representative_positions)
    representative_max_deviation_km = None
    if median_latitude is not None and median_longitude is not None:
        representative_max_deviation_km = max(
            haversine_km(
                median_latitude,
                median_longitude,
                latitude,
                longitude,
            )
            for _, latitude, longitude in representative_positions
        )

    metadata_latitude = _parse_decimal_coordinate(
        metadata.get("lat") if metadata else None, is_latitude=True
    )
    metadata_longitude = _parse_decimal_coordinate(
        metadata.get("lon") if metadata else None, is_latitude=False
    )
    metadata_distance_km = None
    if (
        median_latitude is not None
        and median_longitude is not None
        and metadata_latitude is not None
        and metadata_longitude is not None
    ):
        metadata_distance_km = haversine_km(
            metadata_latitude,
            metadata_longitude,
            median_latitude,
            median_longitude,
        )

    logger_timestamps = [
        record.logger_ts for record in records if record.logger_ts is not None
    ]
    first_logger_ts = min(logger_timestamps) if logger_timestamps else None
    last_logger_ts = max(logger_timestamps) if logger_timestamps else None

    return GpsSummary(
        station_id=station_id,
        rmc_total=len(rmc_records),
        rmc_checksum_failures=rmc_checksum_failures,
        rmc_checksum_failures_with_status_v=rmc_checksum_failures_with_status_v,
        rmc_status_counts=dict(rmc_status_counts),
        rmc_no_fix=rmc_no_fix,
        rmc_no_fix_missing_coordinates=rmc_no_fix_missing_coordinates,
        rmc_invalid_coordinates=rmc_invalid_coordinates,
        rmc_valid=len(valid_rmc_positions),
        gga_total=len(gga_records),
        gga_checksum_failures=gga_checksum_failures,
        gga_fix_quality_counts=dict(gga_fix_quality_counts),
        gga_no_fix=gga_no_fix,
        gga_invalid_coordinates=gga_invalid_coordinates,
        gga_valid=len(valid_gga_positions),
        malformed=sum(1 for record in records if record.is_malformed),
        other=sum(1 for record in records if record.kind == "other"),
        valid_rmc_positions=valid_rmc_positions,
        valid_gga_positions=valid_gga_positions,
        median_latitude=median_latitude,
        median_longitude=median_longitude,
        median_source=median_source,
        representative_fix_count=len(representative_positions),
        representative_max_deviation_km=representative_max_deviation_km,
        metadata_latitude=metadata_latitude,
        metadata_longitude=metadata_longitude,
        metadata_distance_km=metadata_distance_km,
        first_logger_ts=first_logger_ts,
        last_logger_ts=last_logger_ts,
    )


# ---------------------------------------------------------------------------
# Flag creation
# ---------------------------------------------------------------------------


def _range_for_records(
    records: Sequence[GpsRecord],
    fallback_start: datetime | None = None,
    fallback_end: datetime | None = None,
) -> tuple[str, str]:
    timestamps = [
        record.timestamp_for_range
        for record in records
        if record.timestamp_for_range is not None
    ]
    if timestamps:
        return format_timestamp(min(timestamps)), format_timestamp(max(timestamps))
    if fallback_start is not None and fallback_end is not None:
        return format_timestamp(fallback_start), format_timestamp(fallback_end)
    return "unknown", "unknown"


def _format_distance(value: float) -> str:
    return f"{value:.3f} km"


def _format_coordinates(latitude: float, longitude: float) -> str:
    return f"{latitude:.6f}, {longitude:.6f}"


def _checksum_flag(
    station_id: str,
    records: Sequence[GpsRecord],
    summary: GpsSummary,
) -> list[Flag]:
    affected = [
        record
        for record in records
        if record.kind in ("RMC", "GGA") and not record.checksum_valid
    ]
    if not affected:
        return []
    rmc_count = sum(1 for record in affected if record.is_rmc)
    gga_count = sum(1 for record in affected if record.is_gga)
    missing = sum(1 for record in affected if not record.checksum_present)
    mismatched = len(affected) - missing
    start, end = _range_for_records(
        affected, summary.first_logger_ts, summary.last_logger_ts
    )
    overlap = summary.rmc_checksum_failures_with_status_v
    sentence_word = "sentence" if len(affected) == 1 else "sentences"
    mismatch_word = "mismatch" if mismatched == 1 else "mismatches"
    note = (
        f"Grouped {len(affected)} GPS {sentence_word} with missing or invalid "
        f"checksums ({rmc_count} RMC, {gga_count} GGA; {mismatched} checksum "
        f"{mismatch_word}, {missing} missing) and excluded them from the "
        "valid-position set; weather observations are unaffected."
    )
    if overlap:
        verb = "has" if overlap == 1 else "have"
        be = "is" if overlap == 1 else "are"
        note = note[:-1] + (
            f"; {overlap} of these RMC sentences also {verb} status V and "
            f"{be} counted in the no-fix flag."
        )
    return [
        make_flag(
            station_id=station_id,
            channel="all",
            start_utc=start,
            end_utc=end,
            issue="gps_checksum_invalid",
            action="keep",
            note=note,
        )
    ]


def _malformed_flag(
    station_id: str,
    records: Sequence[GpsRecord],
    summary: GpsSummary,
) -> list[Flag]:
    affected = [record for record in records if record.is_malformed]
    if not affected:
        return []
    errors = Counter(record.error or "malformed record" for record in affected)
    error_text = ", ".join(
        f"{count} {message}" for message, count in sorted(errors.items())
    )
    start, end = _range_for_records(
        affected, summary.first_logger_ts, summary.last_logger_ts
    )
    note = (
        f"Grouped {len(affected)} malformed GPS line(s): {error_text}. "
        "Malformed records were ignored rather than crashing the checker and "
        "were excluded from the valid-position set; weather observations are "
        "unaffected."
    )
    return [
        make_flag(
            station_id=station_id,
            channel="all",
            start_utc=start,
            end_utc=end,
            issue="gps_malformed_record",
            action="keep",
            note=note,
        )
    ]


def _no_fix_flag(
    station_id: str,
    records: Sequence[GpsRecord],
    summary: GpsSummary,
) -> list[Flag]:
    no_fix = [
        record
        for record in records
        if (record.is_rmc and record.status == "V")
        or (record.is_gga and record.fix_quality == 0)
    ]
    invalid_positions = [
        record
        for record in records
        if (
            record.is_rmc
            and record.checksum_valid
            and record.status == "A"
            and (record.latitude is None or record.longitude is None)
        )
        or (
            record.is_gga
            and record.checksum_valid
            and record.fix_quality != 0
            and (
                record.fix_quality is None
                or record.latitude is None
                or record.longitude is None
            )
        )
    ]
    affected = no_fix + invalid_positions
    if not affected:
        return []
    rmc_no_fix = sum(1 for record in no_fix if record.is_rmc)
    gga_no_fix = sum(1 for record in no_fix if record.is_gga)
    checksum_overlap = sum(1 for record in affected if not record.checksum_valid)
    record_word = "record" if len(affected) == 1 else "records"
    invalid_word = "record" if len(invalid_positions) == 1 else "records"
    start, end = _range_for_records(
        affected, summary.first_logger_ts, summary.last_logger_ts
    )
    note = (
        f"Grouped {len(affected)} GPS {record_word} without a usable position "
        f"({rmc_no_fix} RMC status V, {gga_no_fix} GGA fix quality 0, "
        f"{len(invalid_positions)} active/fixed {invalid_word} with missing or "
        f"invalid coordinates) and excluded them from the valid-position set; "
        "weather observations are unaffected."
    )
    if checksum_overlap:
        verb = "fails" if checksum_overlap == 1 else "fail"
        be = "is" if checksum_overlap == 1 else "are"
        note = note[:-1] + (
            f"; {checksum_overlap} of these records also {verb} checksum "
            f"validation and {be} counted in the checksum flag."
        )
    return [
        make_flag(
            station_id=station_id,
            channel="all",
            start_utc=start,
            end_utc=end,
            issue="gps_no_fix_or_invalid_position",
            action="keep",
            note=note,
        )
    ]


def _metadata_flag(
    station_id: str,
    summary: GpsSummary,
    max_distance_km: float,
) -> list[Flag]:
    distance = summary.metadata_distance_km
    if (
        distance is None
        or distance <= max_distance_km
        or summary.representative_fix_count < MIN_VALID_FIXES_FOR_METADATA
        or summary.median_latitude is None
        or summary.median_longitude is None
        or summary.metadata_latitude is None
        or summary.metadata_longitude is None
    ):
        return []

    timestamps = [
        timestamp
        for timestamp, _, _ in (
            summary.valid_rmc_positions
            if summary.median_source == "RMC"
            else summary.valid_gga_positions
        )
        if timestamp is not None
    ]
    if timestamps:
        start = format_timestamp(min(timestamps))
        end = format_timestamp(max(timestamps))
    elif summary.first_logger_ts and summary.last_logger_ts:
        start = format_timestamp(summary.first_logger_ts)
        end = format_timestamp(summary.last_logger_ts)
    else:
        start = end = "unknown"

    source = summary.median_source or "GPS"
    spread = summary.representative_max_deviation_km
    spread_text = (
        f", and the valid {source} fixes stay within {_format_distance(spread)} "
        "of their median"
        if spread is not None
        else ""
    )
    note = (
        f"Station metadata coordinates "
        f"({_format_coordinates(summary.metadata_latitude, summary.metadata_longitude)}) "
        f"differ from the median of {summary.representative_fix_count} valid "
        f"{source} fixes "
        f"({_format_coordinates(summary.median_latitude, summary.median_longitude)}) "
        f"by {_format_distance(distance)}, above the configured "
        f"{_format_distance(max_distance_km)} threshold{spread_text}, so metadata "
        "coordinates are excluded from coordinate-dependent analysis until the "
        "installation coordinates are confirmed; this check does not determine "
        "which coordinate source is correct."
    )
    return [
        make_flag(
            station_id=station_id,
            channel="metadata",
            start_utc=start,
            end_utc=end,
            issue="metadata_gps_coordinate_mismatch",
            action=METADATA_MISMATCH_ACTION,
            note=note,
        )
    ]


def check_gps(
    station_id: str,
    gps_path: Path,
    metadata: Mapping[str, str] | None = None,
    *,
    max_distance_km: float = DEFAULT_MAX_METADATA_DISTANCE_KM,
) -> GpsResult:
    """Validate one station's GPS file and compare its position with metadata."""

    if max_distance_km < 0:
        raise ValueError("max_distance_km must be non-negative")

    records = load_gps_records(gps_path)
    summary = summarize_gps(station_id, records, metadata)
    flags: list[Flag] = []
    flags.extend(_checksum_flag(station_id, records, summary))
    flags.extend(_malformed_flag(station_id, records, summary))
    flags.extend(_no_fix_flag(station_id, records, summary))
    flags.extend(_metadata_flag(station_id, summary, max_distance_km))
    return GpsResult(flags=flags, summary=summary)
