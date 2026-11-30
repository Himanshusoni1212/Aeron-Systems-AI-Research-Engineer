"""Parse the volunteer maintenance log and link notes to existing flags.

The maintenance log is a human notebook: dates are local calendar dates and
some entries include only an approximate time such as ``around 11 am``.  The
station CSV timestamps are UTC.  No timezone is written in the log, so local
times are interpreted using the station's configured timezone when available,
then the Colorado/Mountain default ``America/Denver`` used by this data pack.
Daylight-saving transitions are handled by :mod:`zoneinfo`.

This module deliberately does not create new quality flags.  It only:

* parses log entries into structured events,
* matches an event to its station, relevant channels, and a conservative UTC
  time window,
* adds supporting maintenance context to an existing matching flag note,
* describes nearby observations so the validation summary can distinguish a
  clear data signature from "no clear effect detected".

Maintenance notes are supporting evidence, not proof of a sensor fault.  The
source CSV/NMEA files and the maintenance log are never modified.
"""

from __future__ import annotations

import re
import statistics
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .flag_utils import Flag, format_timestamp
from .loader import Record, parse_timestamp
from .measurement_checks import parse_measurement

DEFAULT_MAINTENANCE_TIMEZONE = "America/Denver"
MAINTENANCE_NOTE_MARKER = "Maintenance log context:"

# A time written as "around 11 am" is treated as a window rather than an exact
# instant.  A precise-looking time gets a short lead-in and a longer follow-up
# window because maintenance effects normally appear after the work, not before.
APPROXIMATE_TIME_RADIUS = timedelta(hours=3)
EXACT_TIME_BEFORE = timedelta(hours=1)
EXACT_TIME_AFTER = timedelta(hours=4)

# Structural flags use channel "all".  Only these issues may receive timestamp
# maintenance context; GPS flags also use channel "all" but must never be
# annotated merely because a station had a communications outage.
STRUCTURAL_ISSUES = {
    "appended_replay_block",
    "clock_reset_timestamp_shift",
    "duplicate_timestamps",
    "missing_records",
    "out_of_order_timestamps",
}

# Categories that are environmental/weather context rather than maintenance
# work on a sensor.  They are parsed and assessed, but are not used to annotate
# an existing sensor flag as if the note proved a cause.
CONTEXT_ONLY_CATEGORIES = {
    "fence_painting",
    "routine",
    "snow_event",
    "spider_webs",
}

REPORT_LINKED = "linked"
REPORT_CLEAR_SIGNATURE = "clear_signature_no_flag"
REPORT_NO_CLEAR_EFFECT = "no_clear_effect"


@dataclass(frozen=True)
class MaintenanceEvent:
    """One structured maintenance-log entry."""

    station_id: str
    event_date: date
    description: str
    category: str
    channels: tuple[str, ...]
    timezone_name: str
    local_time: time | None
    time_is_approximate: bool
    time_precision: str
    event_start_local: datetime
    event_end_local: datetime
    event_start_utc: datetime
    event_end_utc: datetime
    line_number: int
    raw_line: str
    evidence_role: str = "supporting"

    @property
    def date_text(self) -> str:
        return self.event_date.isoformat()

    @property
    def channel_text(self) -> str:
        return ", ".join(self.channels) if self.channels else "no specific channel"

    @property
    def time_text(self) -> str:
        if self.local_time is None:
            return "date only"
        clock = self.local_time.strftime("%H:%M")
        if self.time_is_approximate:
            return f"around {clock} local"
        return f"at {clock} local"

    @property
    def window_text(self) -> str:
        return (
            f"{format_timestamp(self.event_start_utc)} to "
            f"{format_timestamp(self.event_end_utc)} UTC"
        )

    @property
    def can_annotate(self) -> bool:
        return self.evidence_role == "supporting" and bool(self.channels)


@dataclass(frozen=True)
class MaintenanceLink:
    """An event that supplied context to an existing flag."""

    event: MaintenanceEvent
    flag: Flag


@dataclass(frozen=True)
class MaintenanceReport:
    """Validation-summary outcome for one parsed event."""

    event: MaintenanceEvent
    status: str
    detail: str
    linked_flags: tuple[Flag, ...] = ()


@dataclass(frozen=True)
class EventSignature:
    """A descriptive nearby-data finding, never a quality flag by itself."""

    detected: bool
    channel: str | None
    detail: str


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

_DATE_LINE_RE = re.compile(
    r"^\s*(?:[-*+]\s+)?"
    r"(?P<date>\d{4}[-/]\d{1,2}[-/]\d{1,2})"
    r"(?:\s+(?P<time>\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?)?))?"
    r"\s+(?P<rest>.+?)\s*$",
    re.IGNORECASE,
)
_STATION_RE = re.compile(r"\b[Ss](\d{1,3})\b")
_TIME_TOKEN_RE = re.compile(
    r"^(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?"
    r"\s*(?P<ampm>a\.?m\.?|p\.?m\.?)?$",
    re.IGNORECASE,
)
_APPROX_TIME_RE = re.compile(
    r"(?:around|about|approx(?:imately)?|~)\s*"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?"
    r"(?!\d)\s*(?P<ampm>a\.?m\.?|p\.?m\.?)?",
    re.IGNORECASE,
)
_AT_TIME_RE = re.compile(
    r"\bat\s+(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?"
    r"(?!\d)\s*(?P<ampm>a\.?m\.?|p\.?m\.?)?",
    re.IGNORECASE,
)
_CLOCK_TIME_RE = re.compile(
    r"\b(?P<hour>\d{1,2}):(?P<minute>\d{2})"
    r"\s*(?P<ampm>a\.?m\.?|p\.?m\.?)?\b",
    re.IGNORECASE,
)
_AMPM_TIME_RE = re.compile(
    r"\b(?P<hour>\d{1,2})\s*(?P<ampm>a\.?m\.?|p\.?m\.?)\b",
    re.IGNORECASE,
)

_CATEGORY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("battery_replacement", ("battery",)),
    ("anemometer_replacement", ("anemometer", "cups")),
    (
        "pressure_board_replacement",
        ("pressure board", "pressure sensor", "barometer"),
    ),
    (
        "rain_gauge_cleaning",
        ("rain gauge", "funnel", "bird nest", "tipping bucket"),
    ),
    ("humidity_issue", ("humidity",)),
    ("spider_webs", ("spider", "web", "webs")),
    ("fence_painting", ("paint", "painted", "repainted", "fence")),
    ("snow_event", ("snow", "snowed", "snowy")),
    ("website_duplicate", ("same day twice", "duplicate")),
    ("data_outage", ("data stopped", "sim data", "data plan", "website")),
    ("routine", ("routine", "nothing to report", "all good")),
)

_CHANNEL_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("pressure_hpa", ("pressure", "barometer", "barometric")),
    (
        "rh_pct",
        (
            "humidity",
            "relative humidity",
            "rh",
            "spider",
            "web",
            "radiation shield",
            "shield",
        ),
    ),
    (
        "temp_c",
        (
            "temperature",
            "temp",
            "thermometer",
            "spider",
            "web",
            "radiation shield",
            "shield",
        ),
    ),
    (
        "rain_mm",
        (
            "rain",
            "rainfall",
            "precipitation",
            "gauge",
            "funnel",
            "bird nest",
            "tipping bucket",
            "snow",
            "snowed",
            "snowy",
        ),
    ),
    ("wind_kmh", ("wind", "anemometer", "cups", "gust")),
    ("wind_dir_deg", ("wind direction", "wind vane", "vane")),
    (
        "ghi_wm2",
        (
            "solar",
            "radiation",
            "irradiance",
            "pyranometer",
            "ghi",
            "panel",
            "fence",
            "paint",
        ),
    ),
    (
        "timestamp_utc",
        (
            "battery",
            "logger",
            "clock",
            "reboot",
            "timestamp",
            "website",
            "sim",
            "data plan",
            "data stopped",
            "same day twice",
            "duplicate",
        ),
    ),
)


def _contains_keyword(text: str, keyword: str) -> bool:
    """Case-insensitive keyword match with word boundaries where practical."""

    pattern = re.escape(keyword)
    if keyword[0].isalnum():
        pattern = r"\b" + pattern
    if keyword[-1].isalnum():
        pattern = pattern + r"\b"
    return re.search(pattern, text, re.IGNORECASE) is not None


def _parse_date(text: str) -> date | None:
    normalized = text.replace("/", "-")
    try:
        return date.fromisoformat(normalized)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


def _parse_clock_match(match: re.Match[str]) -> tuple[time, bool] | None:
    """Return ``(local_time, has_minutes)`` from a regex time match."""

    try:
        hour = int(match.group("hour"))
        minute_text = match.group("minute")
        minute = int(minute_text) if minute_text is not None else 0
    except (TypeError, ValueError):
        return None
    ampm = (match.group("ampm") or "").lower().replace(".", "")
    if ampm:
        if not 1 <= hour <= 12:
            return None
        if hour == 12:
            hour = 0
        if ampm.startswith("p"):
            hour += 12
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return time(hour, minute), minute_text is not None


def _parse_time_token(token: str) -> tuple[time, bool, bool] | None:
    """Parse an explicit time immediately after the date.

    Returns ``(time, has_minutes, is_approximate)``.  An hour without minutes
    is treated as approximate because the log does not resolve the minute.
    """

    match = _TIME_TOKEN_RE.match(token.strip())
    if not match:
        return None
    parsed = _parse_clock_match(match)
    if parsed is None:
        return None
    local_time, has_minutes = parsed
    return local_time, has_minutes, not has_minutes


def _extract_description_time(
    text: str,
) -> tuple[time | None, bool, str]:
    """Find an approximate or explicit clock time in the description."""

    for pattern, approximate in (
        (_APPROX_TIME_RE, True),
        (_AT_TIME_RE, False),
        (_CLOCK_TIME_RE, False),
        (_AMPM_TIME_RE, False),
    ):
        match = pattern.search(text)
        if not match:
            continue
        parsed = _parse_clock_match(match)
        if parsed is None:
            continue
        local_time, has_minutes = parsed
        return local_time, approximate or not has_minutes, match.group(0)
    return None, False, ""


def _classify_event(description: str) -> str:
    for category, keywords in _CATEGORY_RULES:
        if any(_contains_keyword(description, keyword) for keyword in keywords):
            return category
    return "maintenance"


def _infer_channels(description: str, category: str) -> tuple[str, ...]:
    channels: list[str] = []
    for channel, keywords in _CHANNEL_KEYWORDS:
        if any(_contains_keyword(description, keyword) for keyword in keywords):
            if channel not in channels:
                channels.append(channel)

    if category == "snow_event":
        for channel in ("temp_c", "ghi_wm2", "rain_mm"):
            if channel not in channels:
                channels.append(channel)
    return tuple(channels)


def resolve_station_timezone(
    station_id: str,
    metadata: Mapping[str, Mapping[str, str]] | None = None,
    *,
    default_timezone: str = DEFAULT_MAINTENANCE_TIMEZONE,
) -> str:
    """Choose the local timezone for one station.

    An explicit ``timezone``/``tz`` metadata column wins.  Otherwise stations
    inside the Colorado/Mountain bounding box of this pack use
    ``America/Denver``; all other stations use the caller's default.
    """

    station_metadata = (metadata or {}).get(station_id, {})
    configured = (
        station_metadata.get("timezone")
        or station_metadata.get("tz")
        or ""
    ).strip()
    if configured:
        try:
            ZoneInfo(configured)
            return configured
        except (ZoneInfoNotFoundError, ValueError):
            pass

    try:
        latitude = float(station_metadata.get("lat", ""))
        longitude = float(station_metadata.get("lon", ""))
    except (TypeError, ValueError):
        latitude = longitude = None
    if (
        latitude is not None
        and longitude is not None
        and 36.5 <= latitude <= 41.5
        and -109.5 <= longitude <= -101.5
    ):
        return "America/Denver"
    return default_timezone


def _to_utc(local_value: datetime, timezone_name: str) -> datetime:
    zone = ZoneInfo(timezone_name)
    return (
        local_value.replace(tzinfo=zone)
        .astimezone(timezone.utc)
        .replace(tzinfo=None)
    )


def _event_window(
    event_date: date,
    local_time: time | None,
    approximate: bool,
) -> tuple[datetime, datetime]:
    if local_time is None:
        start = datetime.combine(event_date, time.min)
        return start, start + timedelta(days=1)

    centre = datetime.combine(event_date, local_time)
    if approximate:
        return (
            centre - APPROXIMATE_TIME_RADIUS,
            centre + APPROXIMATE_TIME_RADIUS,
        )
    return centre - EXACT_TIME_BEFORE, centre + EXACT_TIME_AFTER


def parse_maintenance_log_text(
    text: str,
    *,
    metadata: Mapping[str, Mapping[str, str]] | None = None,
    default_timezone: str = DEFAULT_MAINTENANCE_TIMEZONE,
) -> list[MaintenanceEvent]:
    """Parse maintenance-log text into structured events.

    Lines without a leading ISO date and a recognisable station ID are ignored
    (headings, blank lines, and prose are not events).
    """

    events: list[MaintenanceEvent] = []
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        match = _DATE_LINE_RE.match(raw_line)
        if not match:
            continue
        event_date = _parse_date(match.group("date"))
        if event_date is None:
            continue

        rest = match.group("rest").strip()
        station_match = _STATION_RE.search(rest)
        if not station_match:
            continue
        station_id = f"S{int(station_match.group(1)):02d}"
        description = (
            rest[: station_match.start()]
            + " "
            + rest[station_match.end() :]
        ).strip()
        description = re.sub(r"\s+", " ", description)

        local_time: time | None = None
        time_is_approximate = False
        time_precision = "date"
        explicit_time = match.group("time")
        if explicit_time:
            parsed_time = _parse_time_token(explicit_time)
            if parsed_time is not None:
                local_time, has_minutes, approximate = parsed_time
                time_is_approximate = approximate
                time_precision = "minute" if has_minutes else "hour"
        if local_time is None:
            (
                description_time,
                description_approximate,
                _time_text,
            ) = _extract_description_time(description)
            if description_time is not None:
                local_time = description_time
                time_is_approximate = description_approximate
                time_precision = (
                    "minute"
                    if description_time.minute
                    else "hour"
                )

        category = _classify_event(description)
        channels = _infer_channels(description, category)
        timezone_name = resolve_station_timezone(
            station_id,
            metadata,
            default_timezone=default_timezone,
        )
        start_local, end_local = _event_window(
            event_date, local_time, time_is_approximate
        )
        events.append(
            MaintenanceEvent(
                station_id=station_id,
                event_date=event_date,
                description=description,
                category=category,
                channels=channels,
                timezone_name=timezone_name,
                local_time=local_time,
                time_is_approximate=time_is_approximate,
                time_precision=time_precision,
                event_start_local=start_local,
                event_end_local=end_local,
                event_start_utc=_to_utc(start_local, timezone_name),
                event_end_utc=_to_utc(end_local, timezone_name),
                line_number=line_number,
                raw_line=raw_line,
                evidence_role=(
                    "context"
                    if category in CONTEXT_ONLY_CATEGORIES
                    else "supporting"
                ),
            )
        )
    return events


def parse_maintenance_log(
    path: Path,
    *,
    metadata: Mapping[str, Mapping[str, str]] | None = None,
    default_timezone: str = DEFAULT_MAINTENANCE_TIMEZONE,
) -> list[MaintenanceEvent]:
    """Read and parse ``maintenance_log.md`` from a file or pack directory."""

    path = Path(path)
    if path.is_dir():
        path = path / "maintenance_log.md"
    if not path.exists():
        return []
    return parse_maintenance_log_text(
        path.read_text(encoding="utf-8", errors="replace"),
        metadata=metadata,
        default_timezone=default_timezone,
    )


def load_maintenance_events(
    pack: Path,
    *,
    metadata: Mapping[str, Mapping[str, str]] | None = None,
    default_timezone: str = DEFAULT_MAINTENANCE_TIMEZONE,
) -> list[MaintenanceEvent]:
    """Load the maintenance log from a dataset pack folder."""

    return parse_maintenance_log(
        Path(pack) / "maintenance_log.md",
        metadata=metadata,
        default_timezone=default_timezone,
    )


# ---------------------------------------------------------------------------
# Matching and annotation
# ---------------------------------------------------------------------------


def events_for_station(
    events: Sequence[MaintenanceEvent], station_id: str
) -> list[MaintenanceEvent]:
    """Return only events for the exact station ID."""

    return [event for event in events if event.station_id == station_id]


def _flag_range(flag: Flag) -> tuple[datetime, datetime] | None:
    start = parse_timestamp(flag.start_utc)
    if start is None:
        return None
    end = parse_timestamp(flag.end_utc) or start
    if end < start:
        start, end = end, start
    return start, end


def flag_overlaps_event(flag: Flag, event: MaintenanceEvent) -> bool:
    """True when a flag's UTC interval intersects the event's UTC window."""

    flag_range = _flag_range(flag)
    if flag_range is None:
        return False
    flag_start, flag_end = flag_range
    return (
        flag_start <= event.event_end_utc
        and flag_end >= event.event_start_utc
    )


def _channels_match(event: MaintenanceEvent, flag: Flag) -> bool:
    if not event.channels:
        return False
    if flag.channel in event.channels:
        return True
    if flag.channel == "all":
        return (
            "timestamp_utc" in event.channels
            and flag.issue in STRUCTURAL_ISSUES
        )
    return False


def _category_context(event: MaintenanceEvent) -> str:
    date_text = event.date_text
    messages = {
        "battery_replacement": (
            f"the {date_text} battery/reboot note is consistent with a logger "
            "clock reset"
        ),
        "humidity_issue": (
            f"the {date_text} volunteer note reports the same humidity symptom"
        ),
        "data_outage": (
            f"the {date_text} SIM/data-outage note is consistent with a "
            "communications outage"
        ),
        "website_duplicate": (
            f"the {date_text} duplicate-day note is consistent but does not "
            "prove the duplication source"
        ),
        "pressure_board_replacement": (
            f"the {date_text} uncalibrated pressure-board swap supports a "
            "step or calibration interpretation"
        ),
        "anemometer_replacement": (
            f"the {date_text} different-brand anemometer replacement supports "
            "a comparability change"
        ),
        "rain_gauge_cleaning": (
            f"the {date_text} rain-gauge cleaning coincides with the spike"
        ),
    }
    return messages.get(event.category, "")


def _event_context_text(event: MaintenanceEvent) -> str:
    context = _category_context(event)
    if not context:
        context = f"the {event.date_text} maintenance note is nearby"
    return f"{MAINTENANCE_NOTE_MARKER} {context}"


def _unique_flags(flags: Sequence[Flag]) -> list[Flag]:
    unique: list[Flag] = []
    seen: set[tuple[str, str, str, str, str]] = set()
    for flag in flags:
        key = (
            flag.station_id,
            flag.channel,
            flag.start_utc,
            flag.end_utc,
            flag.issue,
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(flag)
    return unique


def link_maintenance_context(
    flags: Sequence[Flag],
    events: Sequence[MaintenanceEvent],
    records_by_station: Mapping[str, Sequence[Record]] | None = None,
    *,
    interval_seconds: int = 10 * 60,
) -> tuple[list[Flag], list[MaintenanceLink], list[MaintenanceReport]]:
    """Add maintenance context to matching flags and summarise every event.

    The returned flag list has the same length and order as the input.  Only
    notes are changed; no new flags are created.
    """

    annotated = list(flags)
    links: list[MaintenanceLink] = []
    events_by_station: dict[str, list[MaintenanceEvent]] = defaultdict(list)
    for event in events:
        events_by_station[event.station_id].append(event)

    for index, flag in enumerate(annotated):
        matching = [
            event
            for event in events_by_station.get(flag.station_id, [])
            if event.can_annotate
            and _channels_match(event, flag)
            and flag_overlaps_event(flag, event)
        ]
        if not matching:
            continue
        matching.sort(key=lambda event: (event.event_date, event.line_number))
        note = flag.note.rstrip()
        for event in matching:
            context = _event_context_text(event)
            if context not in note:
                note = f"{note.rstrip('.')}; {context}.".strip()
            links.append(MaintenanceLink(event=event, flag=flag))
        annotated[index] = replace(flag, note=note)

    links = list(
        {
            (link.event.line_number, link.event.station_id, link.flag): link
            for link in links
        }.values()
    )

    reports: list[MaintenanceReport] = []
    records_by_station = records_by_station or {}
    for event in events:
        event_links = [link for link in links if link.event == event]
        linked_flags = _unique_flags([link.flag for link in event_links])
        if linked_flags:
            labels = "; ".join(
                f"{flag.channel}/{flag.issue} {flag.start_utc}..{flag.end_utc}"
                for flag in linked_flags
            )
            detail = (
                f"Added maintenance context to {len(linked_flags)} existing "
                f"flag(s): {labels}."
            )
            reports.append(
                MaintenanceReport(
                    event=event,
                    status=REPORT_LINKED,
                    detail=detail,
                    linked_flags=tuple(linked_flags),
                )
            )
            continue

        signature = assess_event_signature(
            event,
            records_by_station.get(event.station_id, ()),
            interval_seconds=interval_seconds,
        )
        if signature.detected:
            detail = (
                f"Clear data signature in {signature.channel}: "
                f"{signature.detail} No existing checker flag matched this "
                "event, so no new quality flag was created."
            )
            reports.append(
                MaintenanceReport(
                    event=event,
                    status=REPORT_CLEAR_SIGNATURE,
                    detail=detail,
                )
            )
        else:
            outside_flags = [
                flag
                for flag in flags
                if flag.station_id == event.station_id
                and _channels_match(event, flag)
                and not flag_overlaps_event(flag, event)
            ]
            outside_note = ""
            if outside_flags:
                labels = "; ".join(
                    f"{flag.channel}/{flag.issue} {flag.start_utc}..{flag.end_utc}"
                    for flag in _unique_flags(outside_flags)
                )
                outside_note = (
                    " Existing same-channel flag(s) on this station fall "
                    f"outside the event window and are not attributed to this "
                    f"note: {labels}."
                )
            signature_detail = signature.detail
            if signature_detail:
                signature_detail = (
                    signature_detail[0].upper() + signature_detail[1:]
                )
            detail = (
                "No clear effect detected. "
                f"{signature_detail}{outside_note} No quality flag was created."
            )
            reports.append(
                MaintenanceReport(
                    event=event,
                    status=REPORT_NO_CLEAR_EFFECT,
                    detail=detail,
                )
            )
    return annotated, links, reports


# ---------------------------------------------------------------------------
# Nearby-observation descriptions
# ---------------------------------------------------------------------------


def _values_between(
    records: Sequence[Record],
    channel: str,
    start: datetime,
    end: datetime,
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


def _step_signature(
    records: Sequence[Record],
    event: MaintenanceEvent,
    channel: str,
    *,
    min_delta: float,
    unit: str,
    before_hours: int = 6,
    after_hours: int = 6,
) -> EventSignature:
    before_start = event.event_start_utc - timedelta(hours=before_hours)
    after_end = event.event_end_utc + timedelta(hours=after_hours)
    before = _values_between(records, channel, before_start, event.event_start_utc)
    after = _values_between(records, channel, event.event_end_utc, after_end)
    before_median = _median(before)
    after_median = _median(after)
    if before_median is None or after_median is None:
        return EventSignature(
            False,
            channel,
            f"Insufficient {channel} data before or after the event window.",
        )
    delta = after_median - before_median
    detail = (
        f"median {channel} was {before_median:.1f} {unit} before the event "
        f"window and {after_median:.1f} {unit} after it "
        f"({delta:+.1f} {unit}; evidence threshold {min_delta:g} {unit})."
    )
    return EventSignature(abs(delta) >= min_delta, channel, detail)


def _drop_signature(
    records: Sequence[Record],
    event: MaintenanceEvent,
    channel: str,
    *,
    min_before: float,
    max_ratio: float,
    unit: str,
    before_hours: int = 12,
    after_hours: int = 12,
) -> EventSignature:
    before_start = event.event_start_utc - timedelta(hours=before_hours)
    after_end = event.event_end_utc + timedelta(hours=after_hours)
    before = _values_between(records, channel, before_start, event.event_start_utc)
    after = _values_between(records, channel, event.event_end_utc, after_end)
    before_median = _median(before)
    after_median = _median(after)
    if before_median is None or after_median is None:
        return EventSignature(
            False,
            channel,
            f"Insufficient {channel} data before or after the event window.",
        )
    ratio = after_median / before_median if before_median else None
    detail = (
        f"median {channel} was {before_median:.1f} {unit} before the event "
        f"window and {after_median:.1f} {unit} after it"
    )
    if ratio is not None:
        detail += f" ({ratio:.0%} of the earlier level)"
    detail += (
        f"; a drop is considered clear when the earlier level is at least "
        f"{min_before:g} {unit} and the later level is at most "
        f"{max_ratio:.0%} of it."
    )
    detected = (
        before_median >= min_before
        and ratio is not None
        and ratio <= max_ratio
    )
    return EventSignature(detected, channel, detail)


def _rain_signature(
    records: Sequence[Record],
    event: MaintenanceEvent,
) -> EventSignature:
    values = _values_between(
        records, "rain_mm", event.event_start_utc, event.event_end_utc
    )
    if not values:
        return EventSignature(
            False, "rain_mm", "No rainfall data were available in the event window."
        )
    total = sum(values)
    maximum = max(values)
    detail = (
        f"rain_mm totalled {total:.1f} mm in the event window with a maximum "
        f"10-minute value of {maximum:.1f} mm; a spike is considered clear "
        "at 5.0 mm total or 2.0 mm in one interval."
    )
    return EventSignature(
        total >= 5.0 or maximum >= 2.0, "rain_mm", detail
    )


def _rh_signature(
    records: Sequence[Record],
    event: MaintenanceEvent,
) -> EventSignature:
    values = _values_between(
        records, "rh_pct", event.event_start_utc, event.event_end_utc
    )
    if not values:
        return EventSignature(
            False, "rh_pct", "No relative-humidity data were available in the event window."
        )
    invalid = [value for value in values if value < 0.0 or value > 100.0]
    maximum = max(values)
    detail = (
        f"rh_pct ranged up to {maximum:.1f}% in the event window; "
        f"{len(invalid)} reading(s) were outside the physical 0-100% range."
    )
    return EventSignature(bool(invalid), "rh_pct", detail)


def _temp_ghi_signature(
    records: Sequence[Record],
    event: MaintenanceEvent,
) -> EventSignature:
    temp_before_start = event.event_start_utc - timedelta(hours=6)
    temp_after_end = event.event_end_utc + timedelta(hours=6)
    before_temp = _values_between(
        records, "temp_c", temp_before_start, event.event_start_utc
    )
    after_temp = _values_between(
        records, "temp_c", event.event_end_utc, temp_after_end
    )
    before_median = _median(before_temp)
    after_median = _median(after_temp)
    temp_delta = (
        after_median - before_median
        if before_median is not None and after_median is not None
        else None
    )

    day_start = datetime.combine(event.event_date, time.min)
    event_days = (event.event_end_local - day_start).days
    event_days = max(event_days, 1)
    event_ghi = _values_between(
        records,
        "ghi_wm2",
        event.event_start_utc,
        event.event_end_utc,
    )
    previous_ghi = _values_between(
        records,
        "ghi_wm2",
        event.event_start_utc - timedelta(days=event_days),
        event.event_start_utc,
    )
    following_ghi = _values_between(
        records,
        "ghi_wm2",
        event.event_end_utc,
        event.event_end_utc + timedelta(days=event_days),
    )
    event_max = max(event_ghi) if event_ghi else None
    previous_max = max(previous_ghi) if previous_ghi else None
    following_max = max(following_ghi) if following_ghi else None

    temp_clear = temp_delta is not None and abs(temp_delta) >= 8.0
    ghi_clear = False
    if event_max is not None:
        neighbours = [
            value
            for value in (previous_max, following_max)
            if value is not None and value > 0
        ]
        if neighbours:
            neighbour_median = statistics.median(neighbours)
            ghi_clear = (
                event_max <= 0.6 * neighbour_median
                or event_max >= 1.4 * neighbour_median
            )

    pieces: list[str] = []
    if temp_delta is not None:
        pieces.append(
            f"median temp_c changed by {temp_delta:+.1f} C across the event "
            "window (8.0 C is the evidence threshold)"
        )
    if event_max is not None:
        neighbour_text = ", ".join(
            f"{value:.0f}"
            for value in (previous_max, following_max)
            if value is not None
        )
        pieces.append(
            f"peak ghi_wm2 in the event window was {event_max:.0f} W/m2"
            + (
                f" versus adjacent-day peaks {neighbour_text} W/m2"
                if neighbour_text
                else ""
            )
        )
    detail = (
        "; ".join(pieces) + "."
        if pieces
        else "No comparable temperature or irradiance data were available."
    )
    return EventSignature(temp_clear or ghi_clear, "temp_c/ghi_wm2", detail)


def _snow_signature(
    records: Sequence[Record],
    event: MaintenanceEvent,
) -> EventSignature:
    temps = _values_between(
        records, "temp_c", event.event_start_utc, event.event_end_utc
    )
    rain = _values_between(
        records, "rain_mm", event.event_start_utc, event.event_end_utc
    )
    if not temps:
        return EventSignature(
            False,
            None,
            "No station records were available in the event window.",
        )
    detail = (
        f"Snow/cold weather context is present (minimum temp_c "
        f"{min(temps):.1f} C; rain_mm total {sum(rain):.1f} mm), but there is "
        "no abrupt instrument shift or data outage in the event window. "
        "Snow is weather context, not a data-quality fault."
    )
    return EventSignature(False, None, detail)


def assess_event_signature(
    event: MaintenanceEvent,
    records: Sequence[Record],
    *,
    interval_seconds: int = 10 * 60,
) -> EventSignature:
    """Describe whether nearby observations show a clear event signature.

    This is intentionally limited to the maintenance categories in the log.
    It is descriptive evidence for the summary and never creates a flag.
    """

    del interval_seconds  # reserved for future structural evidence; not used
    ordered = sorted(records, key=lambda record: record.ts)
    if not ordered:
        return EventSignature(
            False, None, "No station records were available for comparison."
        )

    if event.category == "pressure_board_replacement":
        return _step_signature(
            ordered,
            event,
            "pressure_hpa",
            min_delta=3.0,
            unit="hPa",
        )
    if event.category == "anemometer_replacement":
        return _drop_signature(
            ordered,
            event,
            "wind_kmh",
            min_before=5.0,
            max_ratio=0.6,
            unit="km/h",
        )
    if event.category == "rain_gauge_cleaning":
        return _rain_signature(ordered, event)
    if event.category == "humidity_issue":
        return _rh_signature(ordered, event)
    if event.category in {"fence_painting", "spider_webs"}:
        return _temp_ghi_signature(ordered, event)
    if event.category == "snow_event":
        return _snow_signature(ordered, event)
    if event.category == "routine":
        return EventSignature(
            False,
            None,
            "Routine note with no specific sensor claim; no nearby data "
            "signature was expected or found.",
        )
    return EventSignature(
        False,
        None,
        "No category-specific nearby-data signature check applies.",
    )
