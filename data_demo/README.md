# Demo dataset

All values are fake. MACs use the `DE:AD:BE:EF:` prefix and hashes/commits are placeholders.
The station target firmware is **1.2.0** (`firmware_demo/version.txt`).

## Files

| File | What it is |
| --- | --- |
| `robots.csv` | One row per robot (the registry). Seeded into `runtime/data/` on first run. |
| `flash_events.csv` | Append-only flash history (38 events). Each robot's latest successful event matches its `firmware_version`. |

## Columns

**robots.csv**

| Column | Meaning |
| --- | --- |
| `robot_number` | Unique robot number (integer). |
| `mac` | Board MAC address, unique per robot. |
| `firmware_version` | Version currently on the robot. |
| `git_commit` | Commit the firmware was built from. |
| `artifact_sha256` | Hash of the flashed binary. |
| `status` | `active`, `failed_flash`, `retired`. |
| `first_flashed_at` / `last_flashed_at` | ISO-8601 UTC. `last_flashed_at` = last **successful** flash. |
| `notes` | Free text. |
| `batch` | Example of a user-added extra column (`DEMO-A/B/C`). |

**flash_events.csv**: `run_id`, `robot_number`, `mac`, `from_version` (empty = first flash), `to_version`, `result` (`success`/`failed`), `reason_code`, `git_commit`, `artifact_sha256`, `operator`, `station_id`, `timestamp`.

## Awkward cases

| Case | Robot(s) | What FlashLine should do with target 1.2.0 |
| --- | --- | --- |
| Failed previous flash (`FLASH_TIMEOUT`) | #19 | Re-flash (upgrade) |
| Newer than station (beta 1.3.0) | #26 | Block: downgrade needs an override |
| Duplicate (cloned) MAC | #23, #24 | Block: integrity conflict |
| Outdated firmware | #4, #11 (1.0.0), #7, #15 (1.1.0) | Upgrade, same robot number |
| Retired | #28 | Kept for history. Plugging it in is BLOCKED (retired robots are never re-flashed) |

## Point FlashLine at your own data

In `config/demo.yaml` (or your own config), set:

```yaml
tracker:
  csv:
    data_dir: runtime/data   # where FlashLine reads/writes
    seed_dir: data_demo      # copied into data_dir on first run; "" to disable
```

Put your own `robots.csv` in a folder and point `seed_dir` at it (or `data_dir` straight at it).

## Add or remove columns

* **Add:** add a column name to the `robots.csv` header and values to each row, or list it under `tracker.csv.extra_columns` with a default.
* **Remove:** delete any column that is **not** a required column. Required columns are listed in `ROBOT_COLUMNS` in `flashline/tracker/base.py`: `robot_number, mac, firmware_version, git_commit, artifact_sha256, status, first_flashed_at, last_flashed_at, notes`.
