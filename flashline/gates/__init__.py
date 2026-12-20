"""Gates: ordered "production ready" checks (plan 4.6). Fail fast.

Each gate is a function  gate(ctx: GateContext) -> GateResult  in its own file.
To add a gate: write flashline/gates/<name>.py with a `run(ctx)` function and
add it to GATE_ORDER below.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from ..models import BuildResult, GateResult, GateStatus
from . import compile as compile_gate
from . import config_sanity, diff_rules, host_tests, size, smoke, static_checks


@dataclass
class GateContext:
    cfg: dict
    firmware_dir: Path          # real firmware folder, or the debugger agent's sandbox
    build: BuildResult
    diff_info: object = None    # diffcheck.DiffInfo
    from_version: Optional[str] = None
    target_version: str = ""
    log: Callable[[str], None] = print
    extra: dict = field(default_factory=dict)


# Order matters: cheap and decisive first.
GATE_ORDER = [
    ("compile", compile_gate.run),
    ("static_checks", static_checks.run),
    ("host_tests", host_tests.run),
    ("size", size.run),
    ("config_sanity", config_sanity.run),
    ("diff_rules", diff_rules.run),
    ("smoke_test", smoke.run),
]


def run_gates(ctx: GateContext, on_result: Callable[[GateResult], None] | None = None) -> list[GateResult]:
    """Run gates in order and stop at the first failure.
    on_result is called after each gate (the UI uses it for live progress)."""
    results: list[GateResult] = []
    for name, fn in GATE_ORDER:
        try:
            res = fn(ctx)
        except Exception as exc:  # a crashing gate is a failed gate, never a pass
            res = GateResult(name, GateStatus.FAIL, "GATE_CRASHED", f"{type(exc).__name__}: {exc}")
        res.name = name
        results.append(res)
        ctx.log(f"gate {name}: {res.status.value.upper()} {res.reason_code} {res.message}".rstrip())
        if on_result:
            on_result(res)
        if res.status == GateStatus.FAIL:
            break
    return results


def first_failure(results: list[GateResult]) -> Optional[GateResult]:
    return next((r for r in results if r.status == GateStatus.FAIL), None)
