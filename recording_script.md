# Three-Minute Recording Script

## Recording setup

- Record at 1920×1080. Use a terminal font of at least 18 pt and a clean prompt that shows only `$` (no username or home path).
- Start in the project root. Keep the desktop free of email, chat, README contact details, `stations.csv` contents and `maintenance_log.md` contents.
- Use the local pack at `/tmp/aeron_pack`. If it is elsewhere, substitute that path; never copy the pack into the repository.
- Run the checker in `/tmp/aeron_demo`, not in the project root, so the validated `flags.csv` is never overwritten.
- Do not edit any file while recording. The only writes are the temporary `flags.csv` and logs under `/tmp/aeron_demo`.

## Timed outline

| Time | Segment | What is on screen | Narration focus |
|---|---|---|---|
| 0:00–0:25 | Project and data overview | Project root listing; private pack tree; 8 CSV and 8 GPS files; CSV header | The repository contains the checker, modules, tests and final outputs, but not the private dataset. The checker validates timestamp integrity, measurement ranges, flatlines, GPS fixes, metadata positions and maintenance context. |
| 0:25–0:55 | Run the checker | Scratch directory; actual command; final summary; byte-for-byte comparison | The run produces 26 flags and the output matches the submitted `flags.csv`. |
| 0:55–1:35 | Strongest flag: S08 replay | `data/S08.csv` lines 5,835–5,836; comparison result | The last real record is 11 April 23:50; the file then jumps back to 5 April 00:00. The final 144 rows duplicate the earlier 5 April block on all eight columns, so removal is unambiguous. |
| 1:35–2:15 | Least certain flag: S05 metadata | 982 valid fixes; 20.455 km metadata-to-GPS distance; 0.010 km GPS scatter; S05 flag action | The disagreement is certain, but the data cannot prove whether metadata or GPS is the true site. The action excludes metadata only; weather data stay usable. |
| 2:15–2:50 | Report and decisions | `report.html` summary, strongest/least panels, action table; `DECISIONS.md` S06/S08 and closing rule | The report shows the network picture and actions. The decisions document explains the S06 clock correction, the S08 gap/replay split and the no-imputation rule. |
| 2:50–3:00 | Close | Project root or final flag count | The full evidence is in `flags.csv`, `report.html` and `DECISIONS.md`; the dataset remains private and external. |

**Target duration:** 3:00. If the run is slow, shorten the first `find` listing and the `cmp` explanation; keep the S08 and S05 evidence intact.

## 0:00–0:25 — Project and data overview

```bash
cd "$HOME/Aeron"
ls checker.py src tests flags.csv report.html DECISIONS.md flag_review.md requirements.txt
cd /tmp/aeron_pack
find . -maxdepth 2 -type f | sort
printf 'CSV files: '; ls data/*.csv | wc -l
printf 'GPS files: '; ls gps/*.nmea | wc -l
head -1 data/S08.csv
```

**Say:** “This is the Aeron weather-station data-quality checker. The repository has the checker, its modules, tests, and the final flag, report and decision files. The dataset itself is private and external, so it is not in the repository. The pack contains eight station CSVs, eight NMEA GPS logs, station metadata and a maintenance log. The checker evaluates timestamp integrity, physical measurement ranges, stuck-sensor flatlines, GPS checksums and fixes, metadata positions, and maintenance context. It writes one `flags.csv` to the current directory.”

## 0:25–0:55 — Run the checker

```bash
mkdir -p /tmp/aeron_demo
cd /tmp/aeron_demo
python3 "$HOME/Aeron/checker.py" /tmp/aeron_pack
cmp -s flags.csv "$HOME/Aeron/flags.csv" && echo "MATCH: submitted flags.csv"
```

**Say:** “I run it from a scratch directory so the submitted `flags.csv` is untouched. The checker reads the external pack and writes a fresh output here. It reports 26 flags and a per-station summary. The comparison confirms the fresh output is byte-for-byte identical to the submitted `flags.csv`, so the checked-in result is reproducible.”

## 0:55–1:35 — Strongest flag: S08 appended replay

```bash
cd /tmp/aeron_pack
sed -n '5835,5836p' data/S08.csv | cut -d, -f1
python3 - <<'PY'
import csv
data = list(csv.reader(open('data/S08.csv')))[1:]
start = next(i for i, row in enumerate(data) if row[0] == '2025-04-05 00:00')
block = data[start:start + 144]
print('data rows:', len(data))
print('earlier block: lines', start + 2, 'to', start + 145)
print('last 144 rows:', data[-144][0], 'to', data[-1][0])
print('identical on all columns:', block == data[-144:])
PY
```

**Expected output:** line 5,835 is `2025-04-11 23:50`; line 5,836 is `2025-04-05 00:00`; the earlier block is lines 4,828–4,971; the final 144 rows are 5 April 00:00–23:50; the comparison prints `True`.

**Say:** “This is the strongest flag. Line 5,835 is the last real record, 11 April 23:50. The next line jumps backward to 5 April 00:00. The last 144 rows are an appended replay of the earlier 5 April block, lines 4,828 to 4,971. The comparison checks every timestamp and every value, across all eight columns, and returns true. Removing those 144 rows loses no genuine observations, so this is a `correct` action with no uncertainty about whether the duplication is real.”

## 1:35–2:15 — Least certain flag: S05 metadata mismatch

```bash
cd "$HOME/Aeron"
python3 - <<'PY'
from pathlib import Path
from src.loader import load_station_metadata
from src.gps_checks import load_gps_records, summarize_gps
pack = Path('/tmp/aeron_pack')
meta = load_station_metadata(pack / 'stations.csv')['S05']
gps = summarize_gps('S05', load_gps_records(pack / 'gps/S05.nmea'), meta)
print(f'valid S05 fixes: {gps.representative_fix_count}')
print(f'metadata-to-GPS-median: {gps.metadata_distance_km:.3f} km')
print(f'GPS scatter around median: {gps.representative_max_deviation_km:.3f} km')
PY
grep '^S05,metadata' flags.csv | cut -d, -f1-6
```

**Expected output:** 982 valid fixes; 20.455 km metadata-to-GPS median distance; 0.010 km maximum GPS scatter; the flag action is `exclude`.

**Say:** “This is the least certain flag. The 982 valid fixes cluster within 0.010 km of their median, but the station metadata is 20.455 km away. The mismatch itself is certain. What the data cannot tell us is which source is the true installation site: the metadata could be wrong, or the GPS median could be wrong. So the action is deliberately narrow: `exclude` the metadata from coordinate-dependent analysis, but keep the weather observations. This is a real flag, but its interpretation needs site confirmation.”

## 2:15–2:50 — Report and decisions

**On screen:** Open `report.html`. Show the header and summary, then scroll to the **Strongest flag** and **Least certain flag** panels and the action table. Then open `DECISIONS.md` at lines 11–13 (S06 and S08) and line 29 (the closing conservative rule).

**Say:** “The report turns the flags into a network view: eight stations, 26 flags, the strongest and least certain cases, and the recommended actions. The decision record explains the two main corrections: S06 receives a six-hour shift because the values are usable and only the timestamps are wrong; S08 keeps the genuine 214-record gap but removes the 144-row replay. It also states the conservative rule: no imputation, capping or replacement, and no correction or exclusion without independent support. That is why ambiguous cases are documented rather than silently repaired.”

## 2:50–3:00 — Close

**Say:** “That is the walkthrough. The evidence is in `flags.csv`, the reviewed `report.html`, and `DECISIONS.md`; the private dataset stays external to the repository.”

## Do not show

- The README contact block, email address or video placeholder.
- `stations.csv` contents, site names or exact coordinates.
- `maintenance_log.md` contents.
- The dataset pack README or any raw ZIP/extracted data.
- Any shell history, credentials or unrelated parent-directory files.