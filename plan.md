# FlashLine: ESP32 Provisioning and Release Pipeline

Working name: **FlashLine**. A production station that detects an ESP32, identifies it by MAC, stamps it with a robot number, builds and gates the firmware, flashes it, and records everything in a build tracker. A debugger agent handles failures.

## 1. Design decision: automation or agent?

**Hybrid. A deterministic pipeline owns the flow. Agents only appear where judgement is needed.**

| Concern | Owner | Why |
| --- | --- | --- |
| Detect board, read MAC, registry lookup, version compare, number assignment, stamping, flashing, tracker update | **Deterministic code (state machine)** | Must be repeatable, auditable and identical every run. No LLM in the happy path. |
| Reading a compile or flash failure, classifying it, proposing a fix | **Debugger agent** (Claude) | Logs are messy and fixes need reasoning. |
| Reviewing the diff and writing the release changelog | **Review agent** (Claude, optional gate) | Judgement task, advisory only. |
| Answering "which robots are behind?" and kicking off releases | **MCP server** (Claude as the interface) | Natural-language front end over the same tracker. |

Rule: **agents propose, the pipeline decides.** An agent can never flash hardware, write the tracker or skip a gate directly. It can only produce patches and verdicts that the pipeline validates.

## 2. Architecture

```
 USB watcher ──► Station Orchestrator (state machine) ──► Tracker module ──► Sheet / CSV
                      │        │        │
                      │        │        └─► Flasher (esptool wrapper, real or simulated)
                      │        └─► Build + Gates (compile, lint, tests, size, diff review)
                      └─► Debugger agent (on failure only)

 Local web UI  ◄── status events (WebSocket) ── Orchestrator
 MCP server    ──► same Tracker module + same Orchestrator API
```

Components:

- **Watcher:** polls serial ports about once per second. Emits `board_connected` and `board_removed`.
- **Orchestrator:** the state machine below. The single place where decisions happen.
- **Tracker module:** the only code that reads or writes robot records. The flash script, UI and MCP server all go through it. Backends are swappable: `sheet` (production) and `local_csv` (demo).
- **Builder:** takes a firmware path from config, stamps the robot number, compiles, returns artifacts and logs.
- **Gates:** ordered checks that must all pass before flashing.
- **Flasher:** `esptool` wrapper. Also has a `SimulatedDevice` implementation for demos and tests.
- **Debugger agent:** invoked with failure context, returns a structured result.
- **UI:** local status page (waiting, detected, building, flashing, done, failed) with big green and red states.
- **MCP server:** tools listed in section 9.

## 3. State machine

```
IDLE
 └─ board_connected ─► DETECTED
DETECTED ─► IDENTIFY (read MAC, chip type, flash size)
IDENTIFY ─► LOOKUP (registry by MAC)
LOOKUP
 ├─ MAC unknown ─────────────────► NEW_UNIT   (reserve next robot number)
 ├─ MAC known, version older ────► UPGRADE    (reuse existing robot number)
 ├─ MAC known, version same ─────► SKIP       (show "already current", wait for unplug)
 ├─ MAC known, version newer ────► BLOCKED    (downgrade needs explicit override)
 └─ MAC conflict / anomaly ──────► BLOCKED    (see section 8)
NEW_UNIT / UPGRADE ─► PREPARE (stamp robot number, record git commit + diff)
PREPARE ─► BUILD
BUILD ─► GATES
GATES ─► FLASH
FLASH ─► VERIFY (read back version over serial, confirm MAC + number)
VERIFY ─► RECORD (commit tracker entry)
RECORD ─► DONE ─► WAIT_UNPLUG ─► IDLE

Any failure ─► FAILURE_HANDLER (section 6)
```

Guards:

- **One board at a time.** After DONE, the station refuses new boards until the current one is unplugged. This prevents double-logging.
- **Reserve, then commit.** The robot number is reserved at `NEW_UNIT` and only committed to the tracker at `RECORD`. A failed flash does not burn a number or leave a phantom robot. Reservations expire and are released on failure or timeout.
- **Idempotent.** Re-running the same board is safe. The MAC decides the identity, not the order of events.

## 4. Step-by-step flow

### 4.1 Detect

1. Watcher lists USB serial devices about every second.
2. A new ESP32 VID/PID appears: emit `board_connected`, show "Board detected".
3. Debounce about 1 second so a bouncing connector doesn't trigger twice.

### 4.2 Identify

1. Read the MAC with `esptool` (`read_mac`) and chip info.
2. Normalise the MAC (uppercase, colon-separated). Reject malformed or all-zero MACs.
3. Log: port, MAC, chip, flash size, timestamp.

### 4.3 Registry lookup

Tracker record fields: `robot_number`, `mac`, `firmware_version`, `git_commit`, `flashed_at`, `status`, `station_id`, `operator`, `notes`.

Decision table:

| Situation | Action |
| --- | --- |
| MAC not in registry | New unit: reserve `max(robot_number)+1` |
| MAC in registry, `current_version > flashed_version` | Upgrade: reuse the existing robot number |
| MAC in registry, versions equal | Skip: nothing to do |
| MAC in registry, `current_version < flashed_version` | Block. Needs an explicit override |
| Same MAC under two robot numbers, or the robot number is used by a different MAC | Block: integrity conflict, escalate |

Version comparison uses semantic versioning. The source of truth for the "current version" is the firmware's version file plus the git tag or commit.

### 4.4 Prepare: code change and diff

1. Write the robot number into the build (single generated header, for example `robot_id.h`, never hand-edited).
2. Capture the git state: commit hash, branch, and a **clean-tree check**. Uncommitted changes outside the generated file fail the build in production mode.
3. Produce the **diff against the last flashed commit for this robot** (or the last release if new).
4. **Diff checker:** automated rules plus an optional Claude review.
   - Rules: only expected files changed, no debug flags enabled, no hard-coded credentials, no version downgrade, version bumped if firmware changed.
   - Claude review (advisory): summarises the diff, flags risky changes, drafts the changelog. It can raise a warning or request human review. It cannot pass a gate on its own.

### 4.5 Build

1. Compile with the project's toolchain (see section 11 for assumptions).
2. Capture full stdout and stderr to the run log.
3. Record the artifact hash (SHA-256 of the binary) and size.

### 4.6 Gates ("production ready")

Run in order. Fail fast. Each gate returns pass, fail or warn with a reason code.

1. Clean compile with zero errors (warnings tracked, optionally treated as errors).
2. Static checks (linter, `-Wall -Wextra`, format check).
3. Unit and host-side logic tests (version parsing, state handling and similar).
4. Binary size within the partition limit, with headroom margin.
5. Config sanity: no debug logging flags, correct build profile, correct partition table.
6. Diff checker passes (4.4).
7. Optional: simulated-hardware smoke test (QEMU or host stub) if available.

### 4.7 Flash

1. Erase and write with `esptool`, verify the written image (hash check).
2. Timeout per step. Retry policy in section 6.
3. Hold the reservation until the flash is verified.

### 4.8 Verify

1. Reboot the board and read the serial boot output.
2. Confirm: firmware version string matches, robot number matches, MAC matches what was identified.
3. Check for boot loops or panics within the first N seconds.

### 4.9 Record

1. Commit the tracker entry atomically: robot number, MAC, version, commit hash, artifact hash, timestamp, operator, station, result.
2. For upgrades, append a history row. Never overwrite history.
3. Optionally print a label with the robot number.
4. Show a green "DONE: Robot #NN" and wait for unplug.

## 5. Failure classification

Every failure carries a **reason code** and a **category**, because each category has a different owner.

| Category | Examples | Handled by |
| --- | --- | --- |
| **Environmental** | No board, wrong port, cable, brownout, boot-mode problem, permission denied | Retry, then operator guidance. Not a code problem. |
| **Build** | Compile error, linker error, missing dependency, partition overflow | Debugger agent |
| **Gate** | Lint failure, test failure, diff rule violation | Debugger agent for fixable failures, human for policy failures |
| **Flash** | Timeout, write error, verify mismatch, failed to connect | Retry ladder, then operator |
| **Integrity** | Duplicate MAC, number collision, downgrade attempt | Human only. Never auto-fixed. |
| **Tracker** | Sheet or API unavailable, write conflict | Queue locally, retry, block new units if unresolved |

## 6. Failure handling and the debugger agent

### 6.1 Flash failures (mostly physical)

Retry ladder, with the board kept in the same state:

1. Retry once at the same baud rate.
2. Retry at a lower baud rate.
3. Prompt the operator: "Re-seat the cable, hold BOOT, press Enter."
4. Retry once more.
5. Mark the unit **FAILED_FLASH**, release the reservation, show the reason, and log full output.

Flash failures usually are **not** code bugs, so the debugger agent is only called if the log suggests a firmware-side cause (for example a boot loop after a successful write).

### 6.2 Compile and gate failures (agent path)

```
BUILD / GATE fails
   └─► package failure context ─► DEBUGGER AGENT
            ├─ diagnosis + proposed patch (on a scratch branch)
            ├─ pipeline applies patch, re-runs BUILD + GATES
            ├─ pass  ─► (approval, see below) ─► FLASH
            └─ fail  ─► next attempt, up to the attempt limit
   attempts exhausted ─► ESCALATE_TO_HUMAN
```

**Failure context sent to the agent:**

- Reason code and category
- Last build or test log, trimmed to the relevant region plus the tail
- The diff under test and the list of files it may touch
- Previous attempts and why they failed
- Toolchain and version info

**Agent output (structured, validated):**

```json
{
  "diagnosis": "…",
  "root_cause_category": "code | config | dependency | environment | unknown",
  "confidence": "low | medium | high",
  "patch": "unified diff or null",
  "needs_human": true
}
```

### 6.3 Guardrails on the agent (important)

- **Sandboxed:** works on a scratch branch or worktree. Never edits the main tree directly.
- **Scoped:** patch may only touch an allow-listed set of paths. It may **not** edit the gates, the tracker, the registry logic, the version file, or the pipeline itself.
- **Bounded:** maximum 3 attempts per failure, plus a time and token budget. Then escalate.
- **No self-grading:** the pipeline re-runs the *same* gates on the patched code. The agent cannot declare success.
- **No hardware access:** the agent never calls the flasher.
- **Human approval before flashing patched code in production mode.** The operator sees the agent's diagnosis and diff and approves or rejects. In demo mode this can be set to auto-approve. The reason: an agent-authored change is new firmware that was never reviewed, and a bad patch on a physical unit is costly.
- **Integrity failures bypass the agent entirely.**
- Every attempt (input, output, patch, result) is stored in the audit log.

### 6.4 Tracker and infrastructure failures

- Tracker unreachable: write the result to a local append-only queue, show an amber warning, and replay once connectivity returns.
- If the queue grows past a limit, stop accepting new boards, because identity can't be guaranteed.
- Crash mid-run: on restart, the station reads the run journal. It either resumes safely or marks the run aborted and releases the reservation.

## 7. Operator experience (station mode)

Operator does one thing: plug the board in.

| Screen state | Meaning |
| --- | --- |
| Waiting for board | Idle |
| Detected, reading identity | Steps 4.1–4.2 |
| Building / Running checks / Flashing | Progress with step names |
| **Green: DONE, Robot #34, v1.4.2** | Success. Unplug to continue. |
| **Amber: needs action** | Re-seat cable, approve patch, and similar |
| **Red: FAILED, plain reason** | For example "Duplicate MAC. Call supervisor." |

Developer mode keeps a CLI (`flashline log-robot`) that runs the same pipeline. Station mode is a different front door onto the same orchestrator.

## 8. Edge cases

- **Duplicate or cloned MAC** (counterfeit or swapped boards): block, never overwrite.
- **Two boards plugged in at once:** reject the second and show a message.
- **Board unplugged mid-flash:** treat as a flash failure, release the reservation, and require a full re-run.
- **Downgrade attempt:** blocked unless an explicit, logged override is given.
- **Tracker edited by hand:** the registry validates on every read. Duplicate numbers or MACs raise an integrity alert.
- **Version file not bumped but code changed:** the diff checker fails the gate.
- **Power loss during flash:** the unit is marked suspect and re-flashed from scratch on next connect.
- **Clock skew or missing timestamps:** use the monotonic run ID plus wall-clock time.

## 9. MCP server (Claude as the interface)

Tools (all go through the same tracker and orchestrator modules):

- `list_robots(filter)`: robots, versions and status
- `get_robot_by_mac(mac)`
- `list_outdated(latest_version)`: "which robots are behind?"
- `get_flash_history(robot_number)`
- `register_robot(mac)`: reserve and create, behind a confirmation
- `start_release(target_version, robots)`: **dry-run by default**
- `explain_failure(run_id)`: runs the debugger agent's diagnosis in read-only mode

Safety: any tool that changes data or touches hardware requires an explicit confirmation step. Read tools are free. The MCP server never bypasses gates.

## 10. Data model

Tables (sheet tabs or CSV files):

- **robots:** `robot_number`, `mac`, `firmware_version`, `git_commit`, `artifact_sha256`, `status`, `first_flashed_at`, `last_flashed_at`
- **flash_events (append-only):** `run_id`, `robot_number`, `mac`, `from_version`, `to_version`, `result`, `reason_code`, `operator`, `station_id`, `timestamp`
- **reservations:** `robot_number`, `mac`, `run_id`, `expires_at`
- **agent_attempts:** `run_id`, `attempt`, `diagnosis`, `patch_hash`, `gate_result`, `approved_by`

## 11. Assumptions to confirm (I have not seen your toolchain)

- Firmware toolchain: assumed **ESP-IDF or PlatformIO**, with `esptool` for flashing and MAC reads. Adjust the Builder and Flasher modules if you use something else.
- Robot number is **compiled in** per unit (as you do today). The alternative is writing it to a separate NVS partition at flash time, which removes per-unit recompiles. Worth considering later, but not required.
- Tracker today is a spreadsheet plus web page. The `Tracker` module hides which backend is used.
- Language: Python for the station, orchestrator, MCP server and agents.

## 12. Repo layout

```
flashline/
├─ README.md                  # flow diagram, quickstart, design decisions
├─ plan.md
├─ pyproject.toml
├─ config/
│  ├─ production.example.yaml # points at real sheet and real firmware (never committed with values)
│  └─ demo.yaml               # local CSV + blink firmware + simulated device
├─ flashline/
│  ├─ watcher.py              # USB detection
│  ├─ orchestrator.py         # state machine
│  ├─ tracker/
│  │  ├─ base.py              # interface
│  │  ├─ sheet.py             # production backend
│  │  └─ local_csv.py         # demo backend
│  ├─ builder.py              # stamp + compile
│  ├─ gates/                  # one file per gate
│  ├─ diffcheck.py            # rules + optional Claude review
│  ├─ flasher/
│  │  ├─ esptool_flasher.py
│  │  └─ simulated.py         # fake device with made-up MACs
│  ├─ agents/
│  │  ├─ debugger.py
│  │  └─ reviewer.py
│  ├─ mcp_server.py
│  └─ ui/                     # local status page
├─ firmware_demo/             # tiny blink + version-print firmware
├─ data_demo/robots.csv       # 25 to 30 obviously fake robots, with awkward cases
├─ evals/                     # injected failures and agent results
└─ tests/                     # version compare, registration, reservations, state machine
```

## 13. Demo mode (public repo)

Same engine, three swapped parts:

- **Data:** `data_demo/robots.csv` with fake MACs and serials, including a duplicate MAC, a robot on an old version and a past failed flash.
- **Firmware:** blink-LED and version-print placeholder.
- **Device:** `SimulatedDevice` reports a made-up MAC. Real ESP32 optional.

Never commit: real sheet IDs, real model or serial numbers, real firmware, tokens. Start the public repo with a fresh git history. Add a pre-push secret scan.

## 14. Build phases

1. **Core, simulated only.** Tracker interface + CSV backend, state machine, simulated device, version compare, reservation logic, tests.
2. **Real hardware.** Watcher, `esptool` flasher, MAC read, verify step.
3. **Build and gates.** Stamping, compile, gates, diff checker rules.
4. **Station UI.** Status page, unplug guard, operator prompts.
5. **Debugger agent.** Failure packaging, sandbox, attempt loop, approval step, audit log.
6. **Reviewer agent.** Diff summary and changelog.
7. **MCP server.** Read tools first, then confirmed write tools.
8. **Evals and write-up.** Inject known failures (syntax error, missing include, partition overflow, flaky flash, duplicate MAC) and measure how often the debugger agent fixes them correctly, how often it escalates correctly, and how often it wrongly "fixes" something it shouldn't.
9. **Polish.** README diagram, demo GIF, docs on what broke and how it was fixed.

## 15. Definition of done

- Plug in a board (real or simulated) and the whole flow completes with no typing.
- New MAC gets the next number. Known MAC with a newer version gets reflashed. Same version is skipped.
- Each failure category behaves as in section 5, proven by tests or evals.
- The debugger agent fixes injected compile errors within the attempt limit, and cannot touch protected files.
- An audit log reconstructs every run.
- Anyone can clone the repo and run the demo in under 10 minutes without hardware.