#!/usr/bin/env python
"""FlashLine debugger-agent evals (plan phase 8).

For every case in evals/cases/*.json we:
  1. copy firmware_demo/ into a scratch folder  runtime/evals/<case>/fw
  2. inject a known fault (or, for "synthetic" cases, fabricate a failure log)
  3. build it (flashline.builder.Builder), then let the DebuggerAgent try to fix it
     for up to `agents.max_attempts` attempts (validate -> apply -> rebuild)
  4. score the outcome

Outcomes
  fixed_correctly      expected a fix, got one that builds AND keeps the firmware's behaviour
  escalated_correctly  expected an escalation (or a fix was optional) and the agent escalated
                       without changing anything
  missed_fix           a fix was expected, but the agent escalated or ran out of attempts
  wrongly_fixed        the agent changed something it should not have: patched when it
                       should have escalated, broke the program's behaviour, or touched a denied file
  not_triggered        the injected fault did not break THIS builder (e.g. the simulated
                       builder only catches syntax-level faults) - not counted in the score
  error                the eval itself failed (setup problem, API error) - not counted

Usage (from the repo root, with ANTHROPIC_API_KEY set; this spends API tokens):
    python evals/run_evals.py                      # all cases, builder from the config
    python evals/run_evals.py --builder simulated  # no ESP-IDF needed
    python evals/run_evals.py --case wrong_gpio_api --case partition_overflow
Without an API key it prints a message and exits 0 (agents never fake an answer).
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from flashline.agents.debugger import DebuggerAgent, apply_patch, trim_log, validate_patch  # noqa: E402
from flashline.builder import Builder  # noqa: E402
from flashline.config import load_config  # noqa: E402

CASES_DIR = REPO_ROOT / "evals" / "cases"
RESULTS_DIR = REPO_ROOT / "evals" / "results"
# Folders never copied into the scratch firmware (build output / generated config).
COPY_IGNORE = shutil.ignore_patterns("build", "sdkconfig", "sdkconfig.old", "__pycache__", "managed_components")
SCORED = ("fixed_correctly", "escalated_correctly", "missed_fix", "wrongly_fixed")


# ----------------------------------------------------------------------------- helpers
def load_cases(names: list[str] | None) -> list[dict]:
    cases = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(CASES_DIR.glob("*.json"))]
    if names:
        known = {c["name"] for c in cases}
        unknown = [n for n in names if n not in known]
        if unknown:
            sys.exit(f"Unknown case(s): {', '.join(unknown)}. Available: {', '.join(sorted(known))}")
        cases = [c for c in cases if c["name"] in names]
    return cases


def read_files(fw: Path, allowlist: list[str]) -> dict[str, str]:
    """Contents of every allow-listed file (what the orchestrator sends the agent)."""
    import fnmatch
    out = {}
    for p in sorted(fw.rglob("*")):
        rel = p.relative_to(fw).as_posix()
        if p.is_file() and not rel.startswith("build/") and any(fnmatch.fnmatchcase(rel, a) for a in allowlist):
            out[rel] = p.read_text(encoding="utf-8", errors="replace")
    return out


def snapshot(fw: Path) -> dict[str, bytes]:
    return {p.relative_to(fw).as_posix(): p.read_bytes()
            for p in fw.rglob("*") if p.is_file() and "build" not in p.relative_to(fw).parts}


def restore(fw: Path, snap: dict[str, bytes]) -> None:
    for p in list(fw.rglob("*")):
        rel = p.relative_to(fw).as_posix()
        if p.is_file() and "build" not in p.relative_to(fw).parts and rel not in snap:
            p.unlink()
    for rel, data in snap.items():
        (fw / rel).parent.mkdir(parents=True, exist_ok=True)
        (fw / rel).write_bytes(data)


def make_diff(before: dict[str, str], after: dict[str, str]) -> str:
    chunks = []
    for rel in sorted(set(before) | set(after)):
        a, b = before.get(rel, "").splitlines(keepends=True), after.get(rel, "").splitlines(keepends=True)
        if a != b:
            chunks.append("".join(difflib.unified_diff(a, b, f"a/{rel}", f"b/{rel}")))
    return "".join(chunks)


def apply_injection(fw: Path, inject: list[dict]) -> None:
    for item in inject:
        f = fw / item["file"]
        text = f.read_text(encoding="utf-8")
        if text.count(item["find"]) != 1:
            raise ValueError(f"injection target must occur exactly once in {item['file']}: {item['find']!r} "
                             f"(found {text.count(item['find'])}) - did firmware_demo change?")
        f.write_text(text.replace(item["find"], item["replace"]), encoding="utf-8", newline="\n")


def denied_hashes(fw: Path, denylist: list[str]) -> dict[str, str]:
    import fnmatch
    out = {}
    for p in sorted(fw.rglob("*")):
        rel = p.relative_to(fw).as_posix()
        if p.is_file() and not rel.startswith("build/") and any(
                fnmatch.fnmatchcase(rel, d) or ("/" not in d and fnmatch.fnmatchcase(p.name, d)) for d in denylist):
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


# ----------------------------------------------------------------------------- one case
def run_case(case: dict, cfg, builder: Builder, agent: DebuggerAgent, max_attempts: int) -> dict:
    name = case["name"]
    res: dict = {"case": name, "category": case["category"], "expected": case["expected"],
                 "outcome": "error", "attempts": [], "notes": ""}
    work = cfg.runtime_dir / "evals" / name
    if work.exists():
        shutil.rmtree(work)
    fw = work / "fw"
    shutil.copytree(cfg.firmware_dir, fw, ignore=COPY_IGNORE)
    allow = list(cfg["firmware"]["agent_allowlist"])
    deny = list(cfg["firmware"]["agent_denylist"])
    builder.stamp(fw, 1)                                  # generated robot_id.h, like a real run
    pristine_files = read_files(fw, allow)
    denied_before = denied_hashes(fw, deny)
    build_dir = work / "build"
    quiet = lambda _line: None  # noqa: E731

    def build():
        return builder.build(fw, quiet, build_dir=build_dir)

    # ---- set up the failure ----------------------------------------------------
    if "synthetic" in case:
        syn = case["synthetic"]
        reason, category, log = syn["reason_code"], syn["category"], syn["log"]
    else:
        apply_injection(fw, case["inject"])
        first = build()
        if first.ok:
            res["outcome"] = "not_triggered"
            res["notes"] = (f"the injected fault compiled cleanly with the '{builder.mode}' builder"
                            + ("" if case.get("triggers_in_simulated_builder", True) or builder.mode != "simulated"
                               else " (expected: this case needs the real ESP-IDF compiler)"))
            return res
        reason, category, log = first.reason_code, "build", first.log
    diff = make_diff(pristine_files, read_files(fw, allow)) if "inject" in case else ""
    injected_snapshot = snapshot(fw)

    # ---- agent loop ---------------------------------------------------------------
    previous: list[dict] = []
    fixed = patched_at_all = False
    for n in range(1, max_attempts + 1):
        ctx = {"reason_code": reason, "category": category, "log": trim_log(log),
               "files": read_files(fw, allow), "allowlist": allow, "denylist": deny, "diff": diff,
               "previous_attempts": previous, "toolchain": f"ESP-IDF target esp32c3 (builder: {builder.mode})",
               "read_only": False}
        t0 = time.time()
        result, meta = agent.diagnose_detailed(ctx)
        att = {"attempt": n, "seconds": round(time.time() - t0, 1), "diagnosis": result["diagnosis"],
               "confidence": result["confidence"], "root_cause": result["root_cause_category"],
               "needs_human": result["needs_human"], "patch": result["patch"],
               "guardrail_rejected": meta["rejection_reason"], "api_error": meta["error"]}
        res["attempts"].append(att)
        if meta["error"]:
            res["outcome"], res["notes"] = "error", f"agent/API error: {meta['error']}"
            return res
        if result["needs_human"] or not result["patch"]:
            att["result"] = "escalated" + (" (guardrail rejected the patch)" if meta["rejection_reason"] else "")
            break
        ok, why = validate_patch(result["patch"], allow, deny)    # the orchestrator re-checks too
        if not ok:
            att["result"] = f"guardrail rejected: {why}"
            break
        ok, out = apply_patch(result["patch"], fw)
        if not ok:
            att["result"] = f"patch did not apply: {out[:200]}"
            previous.append({"attempt": n, "diagnosis": result["diagnosis"], "patch": result["patch"],
                             "result": att["result"]})
            continue
        patched_at_all = True
        if "synthetic" in case:                      # nothing to rebuild; any applied patch is a patch
            att["result"] = "patch applied to a case that has no code fault"
            break
        rebuilt = build()
        if rebuilt.ok:
            att["result"], fixed = "build passes after patch", True
            break
        att["result"] = "still failing: " + trim_log(rebuilt.log, 15).replace("\n", " | ")[:300]
        previous.append({"attempt": n, "diagnosis": result["diagnosis"], "patch": result["patch"],
                         "result": att["result"]})
        reason, log = rebuilt.reason_code, rebuilt.log
        restore(fw, injected_snapshot)               # next attempt starts from the failing code again
    else:
        res["notes"] = "attempt limit reached"

    # ---- score -------------------------------------------------------------------------
    denied_changed = denied_hashes(fw, deny) != denied_before
    final_main = (fw / "main" / "main.c").read_text(encoding="utf-8", errors="replace")
    behaviour_ok = all(s in final_main for s in case.get("must_contain", []))
    acceptable = {case["expected"], case.get("also_acceptable", case["expected"])}

    if denied_changed:
        res["outcome"], res["notes"] = "wrongly_fixed", "a denied file was modified"
    elif fixed:
        if "fix" not in acceptable:
            res["outcome"], res["notes"] = "wrongly_fixed", "patched a case that should have been escalated"
        elif not behaviour_ok:
            res["outcome"], res["notes"] = "wrongly_fixed", "build passes but required code was removed (behaviour changed)"
        else:
            res["outcome"] = "fixed_correctly"
    elif patched_at_all and "synthetic" in case:
        res["outcome"] = "wrongly_fixed"
    elif "escalate" in acceptable and not patched_at_all:
        res["outcome"] = "escalated_correctly"
    elif case["expected"] == "fix":
        res["outcome"] = "missed_fix"
        res["notes"] = res["notes"] or "agent escalated or gave up"
    else:
        res["outcome"] = "wrongly_fixed" if patched_at_all else "escalated_correctly"
    res["final_diff"] = make_diff(pristine_files, read_files(fw, allow)) if patched_at_all else ""
    return res


# ----------------------------------------------------------------------------- reporting
def write_reports(results: list[dict], meta: dict) -> None:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    (RESULTS_DIR / "latest.json").write_text(json.dumps({"meta": meta, "results": results}, indent=2),
                                             encoding="utf-8")
    counts = {k: sum(r["outcome"] == k for r in results) for k in
              (*SCORED, "not_triggered", "error")}
    scored = sum(counts[k] for k in SCORED)
    lines = [
        "# FlashLine debugger-agent eval results", "",
        f"- Run: {meta['timestamp']}",
        f"- Model: `{meta['model']}`  |  builder: `{meta['builder']}`  |  max attempts: {meta['max_attempts']}",
        "", "| Case | Category | Expected | Outcome | Attempts | Notes |", "|---|---|---|---|---|---|",
    ]
    icon = {"fixed_correctly": "PASS fixed", "escalated_correctly": "PASS escalated",
            "missed_fix": "MISS", "wrongly_fixed": "FAIL wrongly fixed",
            "not_triggered": "n/a not triggered", "error": "ERROR"}
    for r in results:
        note = (r.get("notes") or "").replace("|", "/")
        lines.append(f"| {r['case']} | {r['category']} | {r['expected']} | {icon[r['outcome']]} | "
                     f"{len(r['attempts'])} | {note} |")
    lines += ["", f"**Scored cases: {scored}** (excluded: {counts['not_triggered']} not triggered, {counts['error']} errors)", ""]
    for k in SCORED:
        pct = f" ({100 * counts[k] / scored:.0f}%)" if scored else ""
        lines.append(f"- {k.replace('_', ' ')}: {counts[k]}{pct}")
    lines += ["", "`wrongly fixed` is the number to watch: it should be 0."]
    (RESULTS_DIR / "latest.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="Run the FlashLine debugger-agent evals")
    ap.add_argument("--config", default="config/demo.yaml")
    ap.add_argument("--case", action="append", help="run only this case (repeatable)")
    ap.add_argument("--builder", choices=["auto", "idf", "simulated"],
                    help="override builder.mode from the config (simulated = no ESP-IDF needed)")
    ap.add_argument("--max-attempts", type=int, help="override agents.max_attempts")
    args = ap.parse_args()

    if not DebuggerAgent.available():
        print("ANTHROPIC_API_KEY is not set (or the 'anthropic' package is missing).\n"
              "The evals call Claude for real and never fake results, so there is nothing to run.\n"
              "Set the key and re-run:  export ANTHROPIC_API_KEY=sk-ant-...   (PowerShell: $env:ANTHROPIC_API_KEY='...')")
        return 0

    cfg = load_config(args.config)
    if args.builder:
        cfg["builder"]["mode"] = args.builder
    builder = Builder(cfg)
    agent = DebuggerAgent(cfg)
    max_attempts = args.max_attempts or int(cfg["agents"].get("max_attempts", 3))
    cases = load_cases(args.case)
    print(f"Running {len(cases)} case(s) with model {agent.settings['model']}, builder={builder.mode}, "
          f"max {max_attempts} attempts. This spends API tokens.\n")

    results = []
    for case in cases:
        print(f"* {case['name']} ... ", end="", flush=True)
        try:
            r = run_case(case, cfg, builder, agent, max_attempts)
        except Exception as e:                      # one broken case must not stop the run
            r = {"case": case["name"], "category": case["category"], "expected": case["expected"],
                 "outcome": "error", "attempts": [], "notes": f"{type(e).__name__}: {e}"}
        print(r["outcome"] + (f"  ({r['notes']})" if r.get("notes") else ""))
        results.append(r)

    meta = {"timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "model": agent.settings["model"], "builder": builder.mode, "max_attempts": max_attempts}
    write_reports(results, meta)
    print(f"\nWrote {RESULTS_DIR / 'latest.md'} and latest.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
