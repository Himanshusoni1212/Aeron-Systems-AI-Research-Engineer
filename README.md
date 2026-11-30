Himanshu Soni
himanshusoni1921@gmail.com
(https://drive.google.com/file/d/1ByD0bzu9j_kWwerrYcGVaY_nId-qlMud/view?usp=sharing)
python3 checker.py /path/to/data_pack

# Aeron Weather-Station Data-Quality Checker

Assignment submission for the Aeron Systems AI Research Engineer Intern role. The project validates a private eight-station weather data pack, produces a reviewed flag list, and documents the network health and the judgment calls behind the flags.

## What the checker does

The checker reads station CSVs, NMEA GPS logs, station metadata and the maintenance log. It checks:

- timestamp order, duplicate timestamps, clock resets, replay blocks and missing 10-minute records;
- broad measurement validity and physically impossible values;
- stuck-sensor flatlines that persist while other channels continue to change;
- GPS checksums, RMC/GGA fix status and metadata-versus-GPS coordinate mismatches; and
- maintenance notes as supporting context for existing flags, without creating new flags.

The source data is read-only. The checker writes one output file, `flags.csv`, to the current working directory.

## Requirements

- Python 3.10 or newer (tested with Python 3.14.4)
- No third-party packages; the checker and tests use only the Python standard library

## Setup

No installation is required. Optionally create and activate a virtual environment, then install the empty requirements file:

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt
```

## Run

The dataset argument is an external pack folder containing `data/`, `gps/`, `stations.csv` and `maintenance_log.md`:

```text
data_pack/
├── data/
│   ├── S01.csv
│   └── ...
├── gps/
│   ├── S01.nmea
│   └── ...
├── stations.csv
└── maintenance_log.md
```

Run from the project root:

```bash
python3 checker.py /path/to/data_pack
```

This writes `flags.csv` in the current directory and prints a per-station summary. Use `--max-metadata-distance-km` to change the default 1.0 km GPS/metadata mismatch threshold.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

The test suite covers output schema, timestamp repair, duplicate and replay handling, measurement validity, flatlines, GPS parsing and metadata checks, and maintenance-context linking.

## Outputs

| File | Description |
|---|---|
| `flags.csv` | Final reviewed flags for the assignment pack: 26 data-quality issues across the eight stations. Columns: `station_id,channel,start_utc,end_utc,issue,action,note`; actions are `exclude`, `correct` or `keep`. |
| `report.html` | Static A4 network health report with station summary, key findings, actions and limitations. Open it in a browser or print to PDF. |
| `flag_review.md` | Before/after review, merged/removed-flag record, evidence and confidence notes. |
| `DECISIONS.md` | Concise record of the major correction, exclusion and retention decisions. |

## Project structure

| Path | Responsibility |
|---|---|
| `checker.py` | CLI entry point; combines module results, links maintenance context and writes `flags.csv` |
| `src/loader.py` | Loads station metadata and CSV rows without modifying the source |
| `src/timestamp_checks.py` | Ordering, duplicates, replay blocks, clock corrections and missing intervals |
| `src/measurement_checks.py` | Physical range checks, RH validity and isolated temperature extremes |
| `src/sensor_behavior_checks.py` | Stuck-sensor / flatline detection with channel-specific thresholds |
| `src/gps_checks.py` | NMEA checksum/fix validation and metadata coordinate comparison |
| `src/maintenance_checks.py` | Maintenance-log parsing and supporting context for existing flags |
| `src/flag_utils.py` | Flag model, output schema, timestamp formatting and deduplication |
| `tests/` | Standard-library unit tests for the checker, GPS and maintenance modules |
| `requirements.txt` | Documents that no third-party dependencies are required |

## Data and submission notes

The original dataset pack is private and is **not included** in this repository. The checker expects an external pack path. Do not commit the dataset ZIP or the extracted `data/` and `gps/` files.

The required `ai_logs/` directory of full AI chat exports is not present in this copy. Export the conversation logs and add them before submission.
