"""Gate 3: host-side unit tests (configured by gates.host_test_command)."""
import subprocess
import sys

from .. import credentials
from ..config import REPO_ROOT
from ..models import GateResult, GateStatus


def run(ctx) -> GateResult:
    cmd = ctx.cfg["gates"].get("host_test_command") or []
    if not cmd:
        return GateResult("host_tests", GateStatus.SKIP, message="no host_test_command configured")
    cmd = [c.replace("{python}", sys.executable) for c in cmd]
    try:
        proc = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=300,
                              env=credentials.scrubbed_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return GateResult("host_tests", GateStatus.FAIL, "TESTS_NOT_RUN", str(exc))
    out = (proc.stdout + proc.stderr).strip()
    last = out.splitlines()[-1] if out else ""
    if proc.returncode != 0:
        return GateResult("host_tests", GateStatus.FAIL, "TEST_FAILURE", last, log=out)
    return GateResult("host_tests", GateStatus.PASS, message=last)
