# Flag review and consolidation

## Scope and method

This review covers the flags emitted by the checker for the eight-station
Ridgeline pack. I reran the checker against the extracted pack, compared every row
with the raw station CSVs, NMEA files, `stations.csv`, and the maintenance log,
and changed only presentation or range where the raw evidence required it. I then
added three cautious maintenance-signature flags after rechecking the raw records;
no existing evidence or range was changed.

Commands used:

```bash
python3 -m unittest discover -s tests
python3 checker.py /tmp/aeron_pack
```

The checker writes `flags.csv` to the current working directory. The source pack
was treated as read-only: its SHA-256 manifest was identical before and after the
final run.

## Before and after

| Item | Count |
|---|---:|
| Rows in the checked-in `flags.csv` before review | 26 |
| Exact duplicate rows removed | 0 |
| Same-event overlaps merged | 0 |
| Rows removed as invalid | 0 |
| Rows added for maintenance signatures | 3 |
| Final rows | 29 |

A fresh checker run reproduced the same station/channel/issue keys plus the three
new maintenance rows. The only range change to an older row is the S06 clock flag,
which now uses the corrected UTC range
`2025-03-24 16:10` to `2025-04-11 23:50` instead of the raw logger range
`2025-03-24 10:10` to `2025-04-11 17:50`; the note still records both ranges.

### Issue summary

| Issue | Rows | Underlying records |
|---|---:|---|
| `gps_checksum_invalid` | 8 | 55 RMC sentences with missing or invalid checksums |
| `gps_no_fix_or_invalid_position` | 8 | 160 RMC status-V records |
| `temperature_isolated_suspect` | 4 | 4 single readings (-40.0 C or 85.0 C) |
| `stuck_sensor_flatline` | 1 | 481 consecutive 6.5 C readings over 80 h |
| `relative_humidity_above_100` | 1 | 451 readings, 101-105% |
| `clock_reset_timestamp_shift` | 1 | 2,639 rows shifted +6 h; 36 duplicate timestamps resolved |
| `missing_records` | 1 | 214 missing 10-minute records |
| `appended_replay_block` | 1 | 144 exactly duplicated rows |
| `metadata_gps_coordinate_mismatch` | 1 | S05 metadata 20.455 km from the GPS median |
| `maintenance_pressure_step` | 1 | S02 +6.5 hPa step at 2025-03-21 17:20, after the uncalibrated board swap |
| `maintenance_rain_gauge_spike` | 1 | S04 33.4 mm in 3 readings, 2025-04-02 16:10-16:30, during gauge cleaning |
| `maintenance_anemometer_change` | 1 | S07 72-hour median 10.2 to 2.2 km/h after the 2025-03-26 replacement |

## Consolidation decisions

- **No exact duplicates.** The 26 pre-existing rows are unique on station,
  channel, start, end, issue, action, and note. The three maintenance rows are
  also distinct; each covers one station and one channel.
- **No same-event overlaps were merged.** No two rows describe the same sensor
  event. The only records counted twice are four GPS sentences that fail both
  checksum validation and RMC status (S02 one, S04 one, S08 two). They are kept
  separate because checksum corruption and no-fix status are distinct failure
  modes; the notes cross-reference the overlap.
- **S06 duplicate timestamps are not a separate row.** The 36 duplicate
  timestamps from 10:10 to 16:00 on 2025-03-24 are a symptom of the clock reset
  and are resolved by the +6 h correction. One `clock_reset_timestamp_shift` row
  describes the whole event.
- **S03 events are separate.** The four isolated -40.0/85.0 readings occur at
  four distinct times and are not part of the 481-reading flatline. Merging them
  would hide the individual timestamps and evidence.
- **S08 events are separate.** The 214-record gap and the 144-row appended replay
  are different failures: one is missing data, the other is duplicated data.
- **No valid flag was removed.** Every retained row was rechecked against the raw
  records; no row was dropped merely because another row covered a nearby range.
- **Note cleanup.** Notes were normalized to one sentence, singular/plural
  agreement was fixed, and maintenance context is appended as a semicolon clause
  rather than a second sentence. Evidence and counts were not changed.

## Known-area verification

| Area | Verdict | Row(s) |
|---|---|---|
| S06 clock shift and duplicates | Flagged; correction verified | 23 |
| S08 missing interval and replay | Flagged as two distinct events | 29, 30 |
| S03 flatline and isolated extremes | Flagged; five distinct rows | 8, 10, 11, 12, 13 |
| S05 RH saturation and abrupt drop | Flagged | 19 |
| S02 pressure step | Flagged `keep`; warning only | 6 |
| S04 rain spike | Flagged `keep`; warning only | 16 |
| S07 wind shift | Flagged `keep`; warning only | 26 |
| S05 metadata/GPS mismatch | Flagged | 17 |
| GPS checksum and invalid RMC | Flagged as grouped rows | 2-5, 7, 9, 14, 15, 18, 20-22, 24, 25, 27, 28 |
| Wind direction 0/360 | Verified; no flag warranted | - |

### S06 clock shift and duplicates

The raw CSV jumps backward at row 3,409 from `2025-03-24 16:00` to
`2025-03-24 10:10`, producing 36 duplicate timestamps between 10:10 and 16:00.
A +6 h correction was applied to 2,639 rows. The correction is supported by 435
checksum-valid active RMC offsets at about -21,600 s, with a maximum residual of
2 s. Corrected coverage extends to `2025-04-11 23:50`, while the raw last row is
`2025-04-11 17:50`. The maintenance log's 2025-03-24 battery/reboot note is
consistent with the reset.

### S08 missing interval and replay

The gap runs from the last valid `2025-03-16 13:50` to the next valid
`2025-03-18 01:40`: 214 expected 10-minute records are missing, and there are no
GPS lines anywhere inside the gap. The maintenance log's 2025-03-17 SIM/data
outage note is consistent with a communications outage.

The appended block consists of 144 rows that exactly duplicate the earlier
`2025-04-05 00:00` to `2025-04-05 23:50` block, including timestamps and values.
It was appended after `2025-04-11 23:50`; after removal, coverage remains
`2025-04-11 23:50`, not the raw final row `2025-04-05 23:50`.

### S03 temperature flatline and isolated extremes

`temp_c` is exactly `6.5 C` for 481 consecutive readings from
`2025-03-18 06:00` to `2025-03-21 14:00` (80 h). Every expected 10-minute
interval is present, six other weather channels continue to change, and the next
reading is `0.9 C` at `2025-03-21 14:10`. This is a stuck sensor, not weather.

The four isolated readings are:

| Time | Value | Previous | Next |
|---|---:|---:|---:|
| `2025-03-05 14:20` | -40.0 C | -3.5 C | -3.1 C |
| `2025-03-12 03:40` | 85.0 C | 7.3 C | 6.0 C |
| `2025-04-02 22:10` | -40.0 C | 8.6 C | 8.6 C |
| `2025-04-08 09:50` | 85.0 C | 0.7 C | 0.7 C |

Each exact value appears twice in the season. No sentinel-code book is provided,
so they are treated as isolated suspect measurements rather than documented
missing-data codes.

### S05 RH saturation and abrupt drop

451 readings exceed 100% between `2025-03-07 12:10` and `2025-03-11 00:00`,
ranging from 101% to 105%. Brief returns to 99-100% are separated by at most 80
minutes, so they are treated as one prolonged event. The last invalid reading is
104.0% at `2025-03-11 00:00`; the next reading is 7.0% at `00:10`. The
2025-03-10 volunteer note reports the same humidity symptom.

### S02 pressure step - `keep`

`pressure_hpa` jumps from `836.0` at `2025-03-21 17:10` to `842.5` at `17:20`,
a +6.5 hPa step 20 minutes after the logged ~11:00 local pressure-board swap.
The S02-minus-S03 pressure difference changes from about -9.9 hPa to -3.4 hPa at
the same step and stays there. At those two timestamps the seven peer stations
change by a median of -0.1 hPa, so this is not a network-wide weather step. The
maintenance summary's +10.2 hPa is a before/after window-median difference, not
the instantaneous step.

The final row flags `2025-03-21 17:20` to `2025-04-11 23:50` as `keep`. A
constant -6.5 hPa correction would restore the pre-swap relationship, but it
would assume the old board was closer to truth; neither board has an independent
calibration reference. The warning records the comparability break without
inventing a calibration value or discarding the post-swap readings.

### S04 rain spike - `keep`

At `2025-04-02 16:10`, `16:20`, and `16:30`, S04 reports `11.0`, `11.2`, and
`11.2 mm` (33.4 mm total, maximum 11.2 mm per 10 minutes). The intervals before
16:00 and after 16:40 are zero, and all seven other stations are zero throughout
16:00-16:40. The gauge was cleaned around 10:00 local (16:00 UTC), about ten
minutes before the first spike.

The final row flags only those three readings, `2025-04-02 16:10` to `16:30`,
as `keep`. Cleaning is the likely cause, but 33.4 mm in 30 minutes is not
physically impossible and no independent rain reference exists. Excluding the
readings would decide the cause; a warning preserves the measurements while
marking them as suspect.

### S07 wind shift - `keep`

The 72-hour median `wind_kmh` is 10.2 km/h before the 2025-03-26 anemometer
replacement and 2.2 km/h after it; the other seven stations are 7.2-10.6 km/h in
the post window, with a median of 7.9 km/h. The maintenance log records a
different-brand anemometer that plugs into the same port. A single changepoint
is at about `2025-03-26 12:30`, and the low regime is unambiguous by `15:40`;
the log gives only the date.

The final row flags `2025-03-26 15:40` to `2025-04-11 23:50` as `keep`, using
the first sustained low reading as the start. That start is observed evidence,
not a logged maintenance time. The post-replacement values are real measurements
from a different instrument, so the row warns about comparability but applies no
scaling or calibration.

### S05 metadata/GPS mismatch

`stations.csv` gives `39.570000, -104.895700`; the median of 982 valid RMC fixes
is `39.753952, -104.895690`, a distance of 20.455 km. The S05 fixes stay within
0.010 km of their median, and every other station's metadata is within 0.007 km
of its GPS median. The row excludes the metadata coordinates from
coordinate-dependent analysis until the installation position is confirmed; it
does not decide which source is correct.

### GPS checksum and invalid RMC

Across the pack there are 55 checksum failures (S01 4, S02 30, S03 3, S04 4,
S05 1, S06 3, S07 2, S08 8) and 160 RMC status-V records (S01 14, S02 18,
S03 13, S04 26, S05 25, S06 18, S07 24, S08 22). There are no GGA no-fix records
and no missing checksums. These are grouped into one checksum row and one no-fix
row per station, action `keep`, because they affect GPS positions but not the
weather observations.

### Wind direction 0/360

Wind direction contains 67 exact zeros and 56 exact 360s; the minimum is 0 and
the maximum is 360, with no values below 0 or above 360. Zero and 360 are the
same compass direction and are not out of range, so no flag is warranted.

## Maintenance flags added

Three signatures are now emitted by `maintenance_signature_checks`. Each
requires a maintenance event and a measurable local signature, and each uses
`keep`: the readings stay available, but their comparability is warned. None
of the three has an independent calibration reference, so none is corrected or
excluded.

| Station | Channel | Final range | Issue | Action |
|---|---|---|---|---|
| S02 | `pressure_hpa` | `2025-03-21 17:20` to `2025-04-11 23:50` | `maintenance_pressure_step` | `keep` |
| S04 | `rain_mm` | `2025-04-02 16:10` to `2025-04-02 16:30` | `maintenance_rain_gauge_spike` | `keep` |
| S07 | `wind_kmh` | `2025-03-26 15:40` to `2025-04-11 23:50` | `maintenance_anemometer_change` | `keep` |

The detectors also suppress a signature when the same step, low-wind regime or
rain total appears across the peer stations. That guards against flagging
ordinary weather. The S04 spike remains the least certain of the three: the
cleaning is a strong explanation, but a short isolated burst is still possible.

## Confidence

Strongest flags, with evidence:

1. **S08 `appended_replay_block`** - 144 rows match the earlier 2025-04-05 block
   exactly on timestamps and all values.
2. **S03 `stuck_sensor_flatline`** - 481 consecutive 6.5 C readings over 80 h
   while six other channels change, ending at 0.9 C.
3. **S05 `relative_humidity_above_100`** - 451 values from 101% to 105%, which is
   physically impossible for relative humidity.
4. **S06 `clock_reset_timestamp_shift`** - a backward jump, 36 duplicates, and
   435 GPS offsets at about +6 h with a 2 s maximum residual.
5. **S08 `missing_records`** - exactly 214 expected records absent, with no GPS
   lines inside the gap.

Least certain flags:

1. **S05 `metadata_gps_coordinate_mismatch`** - the mismatch is certain, but the
   checker cannot tell whether the metadata or the GPS median is the true site.
   The action excludes metadata, not the weather data.
2. **S03 `temperature_isolated_suspect` rows** - the readings are isolated and
   implausible, but -40.0 and 85.0 could be undocumented sentinel values. No
   codebook is provided; exclusion is still the safer action.
3. **Grouped GPS rows** - the counts are exact, but each row spans a broad range
   and does not list every affected timestamp.
4. **S02/S04/S07 maintenance warnings** - each records a clear change, but not
   proof that the values are wrong. They are `keep` warnings; the S04 spike and
   the S07 start retain the most ambiguity.

## Validation performed

- `python3 -m unittest discover -s tests`: 58 tests passed.
- `python3 checker.py /tmp/aeron_pack`: exit 0; wrote 29 flags.
- CSV schema is exactly `station_id,channel,start_utc,end_utc,issue,action,note`.
- 29 rows are unique on station, channel, start, end, issue, and action; all
  actions are `exclude`, `correct`, or `keep`; all timestamps parse and satisfy
  start <= end.
- Raw-data checks passed for GPS counts per station, the 481-reading S03
  flatline, the 451-reading S05 RH event, the S06 backward jump and 36
  duplicates, the 144-row S08 replay, and the 214-record S08 gap.
- Source pack SHA-256 manifest was unchanged before and after the run.

## Unresolved uncertainty

- **S02/S04/S07 are warnings, not corrections.** The flags preserve the values
  but do not establish an absolute pressure offset, a rain-artifact amount or a
  wind calibration. Treat their ranges as comparability caveats.
- **S05 metadata vs GPS.** The two coordinate sources disagree by 20.455 km and
  the data cannot say which is the installation site. Confirm with the site
  operator before using either for coordinate-dependent analysis.
- **S07 exact start.** The log is date-only. The `15:40` start is the first
  sustained low reading, not a logged maintenance time.
- **S02 pressure offset.** +6.5 hPa is the observed step, but the absolute
  calibration of either board is unknown; no correction is applied.
- **S04 spike cause.** Cleaning is the likely cause, but a real isolated burst
  cannot be ruled out from one gauge and its peers.
- **S03 sentinel values.** No documentation explains -40.0/85.0; they are
  excluded as isolated extremes, not as confirmed sentinel codes.
- **Grouped GPS ranges.** The flags identify counts and envelopes, not every
  individual bad timestamp. Use the NMEA files for record-level filtering.
