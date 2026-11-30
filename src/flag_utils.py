"""Shared flag model, output schema, formatting, and deduplication helpers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Iterable

OUTPUT_COLUMNS = [
    "station_id",
    "channel",
    "start_utc",
    "end_utc",
    "issue",
    "action",
    "note",
]
ALLOWED_ACTIONS = {"exclude", "correct", "keep"}


@dataclass(frozen=True)
class Flag:
    """One row of the required ``flags.csv`` output."""

    station_id: str
    channel: str
    start_utc: str
    end_utc: str
    issue: str
    action: str
    note: str

    def __post_init__(self) -> None:
        if self.action not in ALLOWED_ACTIONS:
            raise ValueError(
                f"invalid action {self.action!r}; "
                f"expected one of {sorted(ALLOWED_ACTIONS)}"
            )


def make_flag(
    *,
    station_id: str,
    channel: str,
    start_utc: str,
    end_utc: str,
    issue: str,
    action: str,
    note: str,
) -> Flag:
    """Create a validated flag using the required output fields."""

    return Flag(
        station_id=station_id,
        channel=channel,
        start_utc=start_utc,
        end_utc=end_utc,
        issue=issue,
        action=action,
        note=note,
    )


def format_timestamp(value: datetime) -> str:
    """Format a timestamp in the pack's minute-resolution UTC format."""

    return value.strftime("%Y-%m-%d %H:%M")


def format_shift(seconds: int) -> str:
    """Format a signed timestamp shift compactly for a flag note."""

    sign = "+" if seconds > 0 else "-"
    total_minutes = abs(seconds) // 60
    hours, minutes = divmod(total_minutes, 60)
    if minutes == 0:
        return f"{sign}{hours} h"
    if hours == 0:
        return f"{sign}{minutes} min"
    return f"{sign}{hours} h {minutes} min"


def deduplicate_flags(flags: Iterable[Flag]) -> list[Flag]:
    """Remove exact duplicate flags while preserving first-seen order."""

    unique: list[Flag] = []
    seen: set[tuple] = set()
    for flag in flags:
        key = (
            flag.station_id,
            flag.channel,
            flag.start_utc,
            flag.end_utc,
            flag.issue,
            flag.action,
            flag.note,
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(flag)
    return unique


def sort_flags(flags: Iterable[Flag]) -> list[Flag]:
    """Sort flags in the stable, readable output order."""

    return sorted(
        flags,
        key=lambda flag: (
            flag.station_id,
            flag.start_utc,
            flag.end_utc,
            flag.issue,
        ),
    )
