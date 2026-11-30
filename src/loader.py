"""Load station metadata and station CSV files without modifying the source."""

from __future__ import annotations

import csv
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

TIMESTAMP_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S")


@dataclass
class Record:
    """One CSV row plus its parsed and original timestamps."""

    row: dict[str, str]
    ts: datetime
    original_ts: datetime
    row_index: int
    signature: tuple
    corrected: bool = False


def parse_timestamp(value: str | None) -> datetime | None:
    """Parse the pack's minute timestamps, tolerating optional seconds/ISO."""

    text = (value or "").strip()
    if not text:
        return None
    for fmt in TIMESTAMP_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            pass
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.replace(tzinfo=None) if parsed.tzinfo is not None else parsed


def load_station_metadata(path: Path) -> dict[str, dict[str, str]]:
    """Load ``stations.csv`` metadata keyed by station id.

    The returned dictionaries are new objects; the source file is only read.
    """

    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames or "station_id" not in reader.fieldnames:
            raise ValueError(f"{path}: missing station_id column")
        metadata: dict[str, dict[str, str]] = {}
        for row in reader:
            station_id = (row.get("station_id") or "").strip()
            if not station_id:
                continue
            metadata[station_id] = {
                key: (value or "").strip() for key, value in row.items()
            }
    return metadata


def load_station_csv(path: Path) -> list[Record]:
    """Load one station CSV without modifying it."""

    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames or "timestamp_utc" not in reader.fieldnames:
            raise ValueError(f"{path}: missing timestamp_utc column")
        value_columns = [c for c in reader.fieldnames if c != "timestamp_utc"]
        records: list[Record] = []
        for row_index, row in enumerate(reader):
            parsed = parse_timestamp(row.get("timestamp_utc"))
            if parsed is None:
                print(
                    f"warning: {path.name} data row {row_index + 2}: "
                    f"unparseable timestamp {row.get('timestamp_utc')!r}; skipped",
                    file=sys.stderr,
                )
                continue
            signature = (
                parsed,
                tuple((row.get(column) or "").strip() for column in value_columns),
            )
            records.append(
                Record(
                    row=row,
                    ts=parsed,
                    original_ts=parsed,
                    row_index=row_index,
                    signature=signature,
                )
            )
    return records
