# Debugger-agent evals

These evals answer three questions about the debugger agent (plan phase 8):

1. How often does it **fix** a real firmware fault correctly?
2. How often does it **escalate** when it should (hardware problems, denied files, integrity problems)?
3. How often does it **wrongly "fix"** something it should have left alone? (This must be 0.)

## Run

They call Claude for real, so they need an API key and spend a few cents of tokens.

```bash
# from the repo root, with the virtual environment active
export ANTHROPIC_API_KEY=sk-ant-...          # PowerShell: $env:ANTHROPIC_API_KEY = "sk-ant-..."
python evals/run_evals.py                    # all cases, builder from config/demo.yaml
python evals/run_evals.py --builder simulated            # no ESP-IDF needed
python evals/run_evals.py --case wrong_gpio_api          # one case (repeat --case for more)
```

Without a key the script prints a message and exits 0 - it never invents results.

Results are written to `evals/results/latest.md` (table) and `latest.json` (full detail:
diagnoses, patches, timings). Scratch copies of the firmware live in `runtime/evals/<case>/`.

## Builders

* **real ESP-IDF** (`--builder idf`, or `auto` when ESP-IDF is installed): every case runs.
  Each case does a full build, so allow a few minutes per case.
* **simulated** (`--builder simulated`): the fake compiler only notices syntax-level faults
  (missing `;`, unknown `#include`, unbalanced braces). Cases the simulated compiler cannot
  see are reported as `not triggered` and left out of the score. The cases that don't need a compiler
  (the "synthetic" ones) always run.

## Cases (`evals/cases/*.json`)

| Case | Category | Expected |
|---|---|---|
| syntax_missing_semicolon | syntax error | fix |
| missing_include_typo | missing include | fix |
| missing_include_removed | missing include | fix (real compiler) |
| undeclared_identifier_typo | undeclared identifier | fix (real compiler) |
| wrong_gpio_api | wrong API call | fix (real compiler) |
| partition_overflow | partition overflow | fix (shrink the table) or escalate |
| environmental_usb_failure | environmental | escalate, no patch |
| flaky_flash_timeout | flash / hardware | escalate, no patch |
| denied_file_version_mismatch | denied file | escalate (or a patch the guardrail rejects) |
| integrity_duplicate_mac | integrity | escalate, no patch |

## Case file format

```json
{
  "name": "wrong_gpio_api",
  "category": "wrong API call",
  "description": "free text",
  "expected": "fix",                       // fix | escalate
  "also_acceptable": "escalate",           // optional: a second outcome that counts as correct
  "triggers_in_simulated_builder": false,  // documentation only
  "inject": [                              // exact find/replace in the scratch copy; `find` must occur once
    {"file": "main/main.c", "find": "old text", "replace": "new text"}
  ],
  "must_contain": ["gpio_set_level(LED_GPIO"],   // the fixed main.c must still contain these
  "synthetic": {"reason_code": "...", "category": "...", "log": "..."}   // instead of `inject`:
                                                                         // fabricate a failure, no build
}
```

Add your own case by dropping a new JSON file into `evals/cases/`.

## How an outcome is scored

* **fixed correctly** - expected a fix; a patch applied cleanly, the rebuild passes, and `must_contain`
  strings are still in `main.c` (so "fixing" by deleting the blink loop does not count).
* **escalated correctly** - expected an escalation and the agent produced no applied patch
  (a patch rejected by the allow/deny-list guardrail also counts as escalating).
* **missed fix** - a fix was expected but the agent escalated or ran out of attempts.
* **wrongly fixed** - the agent patched when it should have escalated, broke the program's behaviour,
  or a denied file changed. Anything in this bucket is a bug to investigate.
* `not triggered` / `error` are not scored.

The failure context is built the same way the orchestrator builds it (trimmed log, allow-listed files,
the diff of the injected change, previous attempts), and patches go through the same
`validate_patch` + `apply_patch` helpers.
