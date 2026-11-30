# Data-Quality Decisions — Ridgeline Schools Weather Network

The final `flags.csv` has 29 rows: 7 `exclude`, 2 `correct`, 20 `keep`. Each decision applied one test: was the instrument or logger explanation stronger than the weather explanation?

## What counted as a real problem

A fault needed more than an unusual value. RH outside 0–100% is physically impossible. An isolated temperature extreme was flagged only when both neighbours were normal (−30 to 40 °C), within 10 °C of each other, and more than 20 °C from the suspect value. A flatline had to be continuous, with every 10-minute slot present, and last 6 h for temperature/RH or 12 h for pressure/wind, while other channels kept varying. GPS offsets, metadata and maintenance notes supplied independent context. Maintenance-linked changes became `keep` warnings only when a local step, drop or spike was measurable and was not shared across the peer stations. This avoided false positives: 0°/360° wind, zero rain, nighttime zero irradiance and short stable runs are valid. A lone spike or shift needed corroboration.

## What was corrected or excluded

**S06 clock reset — `correct`.** The raw file jumps backward at 2025-03-24 16:00 to 10:10, creating 36 duplicate timestamps and making the file appear to end at 17:50 instead of 23:50. The +6 h shift on 2,639 rows is supported by 435 checksum-valid active RMC offsets (maximum residual 2 s), restores the 6,048-slot grid and removes all duplicates. The duplicates are a symptom of the reset, not a separate fault; one correction flag is enough. Values were not changed; the raw end time is the same six-hour offset, not a real gap.

**S08 missing interval and replay — `keep` / `correct`.** The 214-record gap from 2025-03-16 13:50 to 2025-03-18 01:40 is a genuine absence: no GPS records lie inside it, and the 17 March SIM/data-outage note fits. It is `keep` because there are no records to exclude and imputing would invent data. The 144-row replay is separate: it exactly duplicates 2025-04-05 and was appended after 11 April. Removing it is `correct`; it restores 5,834 working records and coverage to 2025-04-11 23:50.

**S03 temperature — `exclude`.** The 481 consecutive 6.5 °C readings over 80 h are not plausible weather: every slot is present, six other channels change, and the next value is 0.9 °C. They were excluded as a stuck sensor. The four −40.0/85.0 °C values are isolated between normal, consistent neighbours more than 20 °C away, and each exact value occurs only twice in the season. They may be undocumented sentinels but are unusable either way. Only the 485 temperature readings were excluded; the rest of S03 remains usable.

**S05 humidity and metadata — `exclude`.** RH above 100% is impossible. The 451 readings from 2025-03-07 12:10 to 2025-03-11 00:00 reached 101–105%; the largest gap was 80 minutes, intervening values stayed at 99–100%, and the 10 March note reports the same symptom. They were grouped as one sensor event and excluded, not capped. The metadata differ from the 982-fix GPS median by 20.455 km; the fixes stay within 0.010 km and every other station within 0.007 km of its metadata. Metadata were excluded from coordinate-dependent use. This is the least certain exclusion: the mismatch is certain, but the data cannot prove which coordinate source is true. Weather data are retained.

## What was retained with caution

Most `keep` rows are GPS faults: checksum failures and RMC status-V records. Affected positions are excluded from the valid GPS set, but the weather observations are not invalid, so the station rows are retained. The S08 gap is also `keep` because a gap flag documents absence without fabricating records.

Three maintenance-linked signatures are `keep` warnings, not exclusions or corrections. **S02 pressure:** `pressure_hpa` steps +6.5 hPa between 2025-03-21 17:10 and 17:20, 20 minutes after the uncalibrated board swap; peer stations change by a median of −0.1 hPa at those timestamps. The flag covers 2025-03-21 17:20 to 2025-04-11 23:50. **S04 rain:** 33.4 mm falls in three readings from 2025-04-02 16:10 to 16:30, with an 11.2 mm maximum, while all seven peer gauges read zero. **S07 wind:** the 72-hour median falls from 10.2 to 2.2 km/h after the different-brand anemometer replacement, versus a 7.9 km/h peer median; the flag starts at the first sustained low reading, 2025-03-26 15:40, because the log gives only a date.

All three are retained because the values remain usable with a warning, and none has an independent calibration reference. S02 could be shifted by −6.5 hPa to restore the pre-swap relationship, but that assumes the old board was closer to truth. S04 cleaning is the likely cause, but a real isolated burst cannot be ruled out. S07 readings come from a different instrument, so scaling would invent a calibration. No values were changed.

## Limitations and uncertainty

The S02/S04/S07 rows are comparability warnings, not proof that the measurements are wrong. S05 coordinate truth is unresolved. S03 −40/85 °C may be undocumented sentinels; no codebook is provided. GPS flags are grouped, so NMEA files are needed for record-level filtering. S04 cleaning time is approximate, the S07 entry is date-only, and the S02 board was uncalibrated, so exact times and offsets are uncertain; no independent pressure, rain or wind reference exists.

The checker therefore follows a conservative rule: no imputation, capping or replacement, and no correction or exclusion without independent support; ambiguous cases are retained and documented.