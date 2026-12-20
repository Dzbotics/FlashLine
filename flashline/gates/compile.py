"""Gate 1: clean compile. Errors fail; warnings are counted (fail if warnings_as_errors)."""
import re

from ..models import GateResult, GateStatus

_WARN = re.compile(r"^[^\s].*:\d+:\d+: warning:", re.M)


def run(ctx) -> GateResult:
    b = ctx.build
    if not b.ok:
        return GateResult("compile", GateStatus.FAIL, b.reason_code or "COMPILE_ERROR",
                          "Build failed", log=b.log)
    warnings = _WARN.findall(b.log or "")
    if warnings:
        if ctx.cfg["gates"].get("warnings_as_errors"):
            return GateResult("compile", GateStatus.FAIL, "COMPILE_WARNINGS",
                              f"{len(warnings)} compiler warning(s) (warnings_as_errors is on)", log=b.log)
        return GateResult("compile", GateStatus.WARN, "COMPILE_WARNINGS", f"{len(warnings)} warning(s)")
    return GateResult("compile", GateStatus.PASS, message="0 errors, 0 warnings"
                      + (" (simulated build)" if b.simulated else ""))
