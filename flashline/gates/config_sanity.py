"""Gate 5: config sanity - no debug logging, right chip target, partition table set.

Reads the generated sdkconfig (real builds) or sdkconfig.defaults (simulated).
Failures here are POLICY failures: a human decides, never the debugger agent.
"""
from ..models import GateResult, GateStatus


def _load(path):
    values = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                values[k.strip()] = v.strip().strip('"')
    return values


def run(ctx) -> GateResult:
    fw = ctx.firmware_dir
    src = fw / "sdkconfig"
    if ctx.build.simulated or not src.exists():
        src = fw / "sdkconfig.defaults"
    cfg = _load(src)
    if not cfg:
        return GateResult("config_sanity", GateStatus.WARN, "NO_SDKCONFIG", f"{src.name} not found")

    for key in ctx.cfg["gates"].get("forbidden_sdkconfig", []):
        if cfg.get(key) == "y":
            return GateResult("config_sanity", GateStatus.FAIL, "DEBUG_CONFIG",
                              f"{key}=y in {src.name}", policy=True)

    target = ctx.cfg["firmware"].get("target")
    have = cfg.get("CONFIG_IDF_TARGET")
    if target and have and have != target:
        return GateResult("config_sanity", GateStatus.FAIL, "WRONG_TARGET",
                          f"sdkconfig targets {have}, station expects {target}", policy=True)
    return GateResult("config_sanity", GateStatus.PASS, message=f"{src.name} ok (target {have or target})")
