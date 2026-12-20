"""Gate 6: diff checker rules (plan 4.4). The Claude review is advisory only."""
from ..diffcheck import check_diff_rules
from ..models import GateResult, GateStatus


def run(ctx) -> GateResult:
    info = ctx.diff_info
    if info is None:
        return GateResult("diff_rules", GateStatus.SKIP, message="no diff collected")
    # An operator-approved (and logged) downgrade override disables the downgrade rule.
    from_version = None if ctx.extra.get("downgrade_override") else ctx.from_version
    findings = check_diff_rules(info, ctx.target_version, from_version,
                                require_version_bump=ctx.cfg["gates"].get("require_version_bump", True))
    fails = [f for f in findings if f[0] == "fail"]
    if fails:
        status, code, msg, policy = fails[0]
        return GateResult("diff_rules", GateStatus.FAIL, code, msg, policy=policy,
                          log="\n".join(f"{s.upper()} {c}: {m}" for s, c, m, _ in findings))
    files = len(info.changed_files)
    base = f"vs {info.baseline}" if info.baseline else "no baseline"
    if findings:
        return GateResult("diff_rules", GateStatus.WARN, findings[0][1],
                          f"{files} file(s) changed {base}; " + "; ".join(m for _, _, m, _ in findings))
    return GateResult("diff_rules", GateStatus.PASS, message=f"{files} file(s) changed {base}")
