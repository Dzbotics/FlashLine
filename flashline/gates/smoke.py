"""Gate 7 (optional): simulated-hardware smoke test.

ESP-IDF ships QEMU for the ESP32-C3; wiring it up is left as an extension.
This gate reports SKIP so it never blocks a flash.
"""
from ..models import GateResult, GateStatus


def run(ctx) -> GateResult:
    return GateResult("smoke_test", GateStatus.SKIP, message="QEMU smoke test not configured")
