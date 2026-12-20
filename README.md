# FlashLine

**An ESP32 provisioning station.** Plug in a board and FlashLine reads its MAC, looks it up in the robot registry and stamps it with a robot number. It then builds the firmware, runs production checks, flashes the board, verifies that it boots, and records the result. The operator doesn't type anything.

When a build breaks, a **Claude debugger agent** diagnoses it and proposes a patch. The pipeline re-runs every check on the patched code before anything reaches a board. Agents propose. The pipeline decides.

```
 USB watcher ──► Station orchestrator (state machine) ──► Tracker (robots.csv)
                    │          │          │
                    │          │          └─► Flasher (esptool, or simulated board)
                    │          └─► Build + Gates (compile, static checks, tests, size, config, diff rules)
                    └─► Debugger agent (only on failure, sandboxed, max 3 attempts)

 Dashboard (browser) ◄── live WebSocket ── orchestrator
 MCP server (Claude)  ──► same tracker      "which robots are behind?"
```

Flow: `Detect → Identify (MAC) → Lookup → Prepare (stamp robot #) → Build → Gates → Flash → Verify → Record`

| Board plugged in | What happens |
| --- | --- |
| Unknown MAC | New robot: gets the next number |
| Known MAC, older firmware | Upgrade: keeps its number |
| Known MAC, same firmware | Skipped ("already current") |
| Known MAC, newer firmware | Blocked: a downgrade needs an operator override |
| Duplicate MAC / retired robot | Blocked: call a supervisor (never auto-fixed) |

The full design is in [plan.md](plan.md).

---

## 1. Prerequisites

| What | Needed for | Get it |
| --- | --- | --- |
| **Python 3.10+** | everything | <https://www.python.org/downloads/> (on Windows, tick "Add to PATH") |
| **Git** | everything | <https://git-scm.com/downloads> |
| ESP-IDF v5.x | *optional*: real firmware builds. Without it, builds are simulated | VS Code → Extensions → **"ESP-IDF"** (Espressif) → run its setup wizard |
| ESP32-C3 Super Mini + USB-C **data** cable | *optional*: real hardware run | any ESP32-C3 Super Mini board |
| Anthropic API key | *optional*: the debugger/reviewer agents | <https://console.anthropic.com/>. Without a key, build failures go straight to a human |

## 2. Install (about 2 minutes)

```bash
git clone https://github.com/Dzbotics/FlashLine.git
cd FlashLine
python -m venv .venv
```

Activate the virtual environment:

```bash
# Windows (PowerShell)
.venv\Scripts\Activate.ps1
# macOS / Linux
source .venv/bin/activate
```

> Windows: if PowerShell says running scripts is disabled, run
> `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once, or skip activation and use
> `.venv\Scripts\python` in place of `python` in every command below.

Then install and check:

```bash
pip install -e ".[dev]"
python -m flashline doctor      # shows what is installed and what is optional/missing
```

## 3. Run the demo (no hardware needed)

```bash
python -m flashline station --config config/demo.yaml
```

Your browser opens **http://127.0.0.1:8765**. The first time, create a supervisor account on the login screen (see section 4b). In the **Simulator** panel:

1. **Plug in NEW board**: a fake board with a random MAC becomes the next robot (#29). Watch every step turn green.
2. Click **Unplug**, then pick robot **#4** (v1.0.0) from the dropdown: it is **upgraded** and keeps number #4.
3. Pick robot **#1**: **skipped**, because it is already current.
4. Pick robot **#26** (v1.3.0, a beta build): **downgrade blocked**. You get an amber prompt to cancel or override, and an override is logged with your operator name.
5. Pick robot **#23**: **blocked**, because it shares its MAC with #24 (integrity conflict).
6. Tick **flaky connection** and plug a new board: the first flash fails, then the retry ladder recovers it.

The robots table updates live. Click a robot to see its flash history.

The first real build takes a few minutes if ESP-IDF is installed. After that, only the robot number changes, so builds take seconds. To start again from the original demo data:

```bash
python -m flashline reset-demo
```

## 4. Run with a real ESP32-C3 Super Mini

1. Install the VS Code **ESP-IDF** extension and finish its setup. FlashLine finds that install automatically; `python -m flashline doctor` should show `ESP-IDF found`.
2. Plug the board in with a USB-C *data* cable.
3. Start the station:

   ```bash
   python -m flashline station --config config/hardware.yaml
   ```

4. The station detects the board, reads its real MAC, builds `firmware_demo/`, flashes it and checks the boot output. The blue LED starts blinking and the dashboard shows **DONE: Robot #NN**.
5. Unplug the board. Plug it in again and it shows **Already current**.

> If the board isn't detected: hold **BOOT**, tap **RESET**, release **BOOT**, then plug it in again. On Linux, add yourself to the `dialout` group. To force a port, set `flasher.port: COM5` in `config/hardware.yaml`.

Developer mode runs the same pipeline once from the terminal, with no dashboard:

```bash
python -m flashline log-robot --config config/hardware.yaml --port COM5
```

## 4b. Operator app: icon, login, shifts

On a station laptop the operator never touches a terminal. Install the icon once:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_shortcut.ps1
```

This puts **FlashLine** on the Desktop (add `-Config config\demo.yaml` for a demo laptop). Double-clicking it opens FlashLine in its own window (Edge or Chrome in app mode, no tabs, no console) with the login screen. It is the same as running `python -m flashline app --config config/hardware.yaml`.

| Who | What they do |
| --- | --- |
| **First start** | The login screen asks for a **supervisor** account (name + PIN). Only possible on the station itself. |
| **Supervisor** | **Shifts** button: add operators (name, PIN, role), reset PINs, disable people, see everyone's hours and output, download a CSV. |
| **Operator** | Picks their name, enters the PIN, plugs in boards. The header shows their name, time on shift, boards done and boards per hour. Their name is written on every flash event. They can see their own shifts under **Shifts**. |

How the tracking works:

* A **shift** is one login. It ends on **Log out**, when the window is closed, or after `auth.idle_timeout_minutes` (default 30) with no clicks and no boards. An idle shift is ended at the time of the last activity, so a forgotten logout does not inflate anyone's hours. If the laptop loses power, the shift is closed at its last heartbeat (written every minute).
* **Output per hour** is boards flashed OK divided by hours on shift. Failed boards and boards that were already current are counted separately and do not count as output. No rate is shown for the first 5 minutes.
* A shift counts for the day it started.
* Logging out is refused while a board is being flashed. If someone closes the window mid-flash, the window comes back instead of killing the flash.
* A board plugged in while nobody is logged in waits ("Log in to start") and starts as soon as someone logs in.
* Wrong PIN 5 times locks that name for a minute.

Accounts and shifts live in `runtime/auth/` (`operators.json` has PIN hashes only, `shifts.jsonl` is append-only). Change the folder with `auth.data_dir` and back it up. Set `auth.required: false` to turn login off (one fixed operator name, no shift tracking).

Accounts can also be managed from a terminal: `python -m flashline operators list|add|pin|disable|enable NAME`.

## 5. Debugger agent (optional)

Store your key once in the operating system's credential store (Windows Credential Manager, macOS Keychain, Linux Secret Service). It is encrypted per user and never written to a file:

```bash
python -m flashline key set       # prompts for the key; the input is hidden
python -m flashline key status    # shows where it comes from (masked), never the key
python -m flashline key delete
```

The `ANTHROPIC_API_KEY` environment variable also works and takes priority (handy for CI or a one-off shell). `python -m flashline doctor` reports which one is in use.

To see the agent work, break the firmware on purpose. For example, delete a `;` in `firmware_demo/main/main.c`, then plug in a board. The build fails and the agent reads the compiler log. It proposes a patch, which is applied to a **sandbox copy** (`runtime/sandbox/`) and never to your files. The pipeline then re-runs every gate. In demo mode the patch is auto-approved. In production an operator must approve it on the dashboard. Every attempt is logged in `agent_attempts.csv`.

To measure the agent on injected failures, see [evals/README.md](evals/README.md):

```bash
python evals/run_evals.py
```

## 6. Use your own robot data

Settings live in the config file you run with: **`config/demo.yaml`** (simulated) or **`config/hardware.yaml`** (real board). Every line is commented, so make the same change in whichever file you use.

- **Point at your dataset.** Change `tracker.csv.data_dir` to the folder that holds your `robots.csv`. Set `seed_dir: ""` so FlashLine never overwrites it.
- **Add a column.** Add it to the header row of `robots.csv`, for example `colour`. It is kept on every write and appears on the dashboard automatically. To give new rows a default value, list it under `tracker.csv.extra_columns`.
- **Remove a column.** Delete any column that is *not* in the required list in [`flashline/tracker/base.py`](flashline/tracker/base.py) (`ROBOT_COLUMNS`).
- **Use another backend** (Google Sheets, a database, and so on). Subclass `Tracker` in `flashline/tracker/` and register it in `flashline/tracker/__init__.py`.
- **Use your own firmware.** Set `firmware.path` and `firmware.version_file`. The firmware must print `FLASHLINE version=<v> robot=<n> mac=<MAC>` on its serial console so the verify step can confirm the flash. See [firmware_demo/main/main.c](firmware_demo/main/main.c).

The dataset format is described in [data_demo/README.md](data_demo/README.md).

## 7. Claude as the interface (MCP)

Ask Claude "which robots are behind?" and it answers from the same tracker. Setup is in [docs/mcp.md](docs/mcp.md).

## 8. Tests

```bash
python -m pytest
```

## Repo layout

```
config/          demo.yaml (simulated), hardware.yaml (real board), production.example.yaml
data_demo/       fake robot registry (28 robots with awkward cases) - seed data
firmware_demo/   ESP-IDF blink + identity firmware for the ESP32-C3 Super Mini
flashline/
  orchestrator.py  the state machine (the only place decisions happen)
  registry.py      new / upgrade / skip / blocked decision table
  tracker/         robot registry backends (CSV today)
  builder.py       stamps the robot number and runs ESP-IDF (or a simulated build)
  gates/           production checks, one file per gate
  diffcheck.py     git diff rules (credentials, debug flags, version bump)
  flasher/         esptool (real) and simulated boards
  watcher.py       USB plug/unplug detection
  shifts.py        operator accounts (PIN), login sessions, shift log + reports
  appwindow.py     the desktop-app launcher (`python -m flashline app`)
  agents/          Claude debugger + reviewer
  mcp_server.py    MCP tools for Claude
  ui/              dashboard (FastAPI + vanilla JS)
evals/           injected failures to score the debugger agent
tests/           pytest suite
scripts/         install_shortcut.ps1 (desktop icon), make_icon.py, secret_scan.py
runtime/         created at run time: tracker copy, run journals, sandboxes, auth/ (accounts + shifts), station.log (gitignored)
```

Runtime files: the working tracker is `runtime/data/*.csv`. There is one audit journal per run at `runtime/journal/<run_id>.jsonl`.

## Safety rules built in

- **One board at a time.** After DONE, the station waits for an unplug.
- **Robot numbers are reserved, then committed.** A failed flash never burns a number.
- **The agent works only in a sandbox,** only on allow-listed files, for at most 3 attempts. It never touches the flasher or the tracker.
- **Integrity problems** (duplicate MAC, retired robot, downgrade) always go to a human.
- **Secret scan before push:** `git config core.hooksPath .githooks` (enable once per clone)

## Security

- **API key.** Kept in the OS credential store, or the environment. Never in a config file or the repo. Passed to the Claude API only. Build tools, host tests and esptool run **without** it (all secret-looking environment variables are removed from child processes).
- **Redaction.** Anything that looks like a key, token, password or private key is masked in the dashboard log and in the firmware/log text sent to the model, so a Wi-Fi password in `main.c` is not uploaded.
- **What leaves the station.** Only when agents are enabled and a build fails: the trimmed build log, the allow-listed firmware source files and the diff go to the Claude API. Set `agents.enabled: false` for fully offline operation.
- **Dashboard.** Binds to `127.0.0.1`. With login on, every data endpoint and the live socket require a session (httpOnly, same-site cookie). Wrong-Host and cross-site requests are refused (DNS-rebinding and cross-site protection), responses carry a strict Content-Security-Policy, and error details stay in the station log. Binding to any other address is refused unless operator login is on; add extra host names under `ui.allowed_hosts`.
- **Accounts.** PINs are stored as salted scrypt hashes, with a lock-out after repeated wrong PINs. Operator names starting with `= + - @` are refused so exported CSVs cannot run as spreadsheet formulas.
- **Agent sandbox.** The agent edits a scratch copy, only allow-listed files, validated twice, and a human approves in production.

The dashboard fonts (Space Grotesk, DM Sans, JetBrains Mono) are bundled under the SIL Open Font License 1.1: see `flashline/ui/static/fonts/OFL.txt`.

## License

MIT
