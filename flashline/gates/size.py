"""Gate 4: binary must fit the app partition with headroom to spare."""
from ..models import GateResult, GateStatus

DEFAULT_APP_PARTITION = 0x100000  # 1 MB factory app (ESP-IDF default single-app layout)


def run(ctx) -> GateResult:
    b = ctx.build
    limit = b.partition_size_bytes or DEFAULT_APP_PARTITION
    headroom = float(ctx.cfg["gates"].get("size_headroom_percent", 10))
    budget = int(limit * (1 - headroom / 100))
    used_pct = 100.0 * b.size_bytes / limit
    msg = f"{b.size_bytes / 1024:.0f} KB of {limit / 1024:.0f} KB ({used_pct:.0f}% used)"
    if b.size_bytes > limit:
        return GateResult("size", GateStatus.FAIL, "PARTITION_OVERFLOW", "Image larger than partition: " + msg)
    if b.size_bytes > budget:
        return GateResult("size", GateStatus.FAIL, "SIZE_HEADROOM",
                          f"Less than {headroom:.0f}% headroom: " + msg)
    return GateResult("size", GateStatus.PASS, message=msg)
