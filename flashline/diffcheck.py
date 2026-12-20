"""Git state + diff checker (plan 4.4).

collect_git_state()  -> commit, branch, dirty files under the firmware folder
collect_diff()       -> the diff against the last commit flashed to this robot
check_diff_rules()   -> automated rules (no LLM). The optional Claude review is
                        advisory and lives in agents/reviewer.py.
"""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .config import REPO_ROOT


def _git(*args: str, cwd: Path = REPO_ROOT, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=check)


@dataclass
class GitState:
    available: bool = False
    commit: str = "nogit"
    branch: str = ""
    dirty_files: list = field(default_factory=list)  # changed files under the firmware folder


@dataclass
class DiffInfo:
    baseline: Optional[str] = None     # commit we diffed against (None = unknown)
    baseline_reason: str = ""
    diff: str = ""                     # unified diff text (firmware folder only)
    changed_files: list = field(default_factory=list)
    patch_diff: str = ""               # debugger-agent patch (sandbox vs original), if any


# Files that are generated per unit and never count as "uncommitted changes".
GENERATED = ("main/robot_id.h",)


def _rel_fw(firmware_dir: Path) -> str:
    try:
        return Path(firmware_dir).resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return ""


def collect_git_state(firmware_dir: Path) -> GitState:
    if _git("rev-parse", "--is-inside-work-tree").returncode != 0:
        return GitState()
    commit = _git("rev-parse", "--short=12", "HEAD").stdout.strip() or "nocommit"
    branch = _git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    rel = _rel_fw(firmware_dir)
    dirty = []
    if rel:
        out = _git("status", "--porcelain", "--untracked-files=all", "--", rel).stdout
        for line in out.splitlines():
            path = line[3:].strip().strip('"')
            inner = path[len(rel) + 1:] if path.startswith(rel + "/") else path
            if inner not in GENERATED and not inner.startswith("build/"):
                dirty.append(path)
    return GitState(True, commit, branch, dirty)


def collect_diff(firmware_dir: Path, last_commit: Optional[str]) -> DiffInfo:
    """Diff the firmware folder against the commit last flashed to this robot.
    Falls back to the latest git tag, else no baseline."""
    rel = _rel_fw(firmware_dir)
    info = DiffInfo()
    if not rel or _git("rev-parse", "--is-inside-work-tree").returncode != 0:
        info.baseline_reason = "not a git checkout"
        return info
    if last_commit and _git("cat-file", "-e", f"{last_commit}^{{commit}}").returncode == 0:
        info.baseline, info.baseline_reason = last_commit, "last commit flashed to this robot"
    else:
        tag = _git("describe", "--tags", "--abbrev=0").stdout.strip()
        if tag:
            info.baseline, info.baseline_reason = tag, f"last release tag {tag}"
            if last_commit:
                info.baseline_reason += f" (robot's commit {last_commit} not in this repo)"
        else:
            info.baseline_reason = "no baseline commit or tag found"
            return info
    # Committed + uncommitted changes since the baseline, firmware folder only.
    exclude = [f":(exclude){rel}/{g}" for g in GENERATED]
    d = _git("diff", info.baseline, "--", rel, *exclude)
    info.diff = d.stdout
    names = _git("diff", "--name-only", info.baseline, "--", rel, *exclude).stdout
    info.changed_files = [n[len(rel) + 1:] for n in names.splitlines() if n.startswith(rel + "/")]
    return info


def sandbox_diff(original: Path, sandbox: Path) -> str:
    """Diff between the real firmware folder and the debugger agent's sandbox."""
    out = subprocess.run(["git", "diff", "--no-index", "--", str(Path(original) / "main"),
                          str(Path(sandbox) / "main")], capture_output=True, text=True,
                         encoding="utf-8", errors="replace")
    return out.stdout


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------
# Files inside the firmware folder that a firmware change may touch.
EXPECTED_FILES = re.compile(r"^(main/.*|CMakeLists\.txt|version\.txt|sdkconfig\.defaults|"
                            r"partitions.*\.csv|README\.md|\.gitignore)$")

CREDENTIAL_PATTERNS = [
    re.compile(r"(password|passwd|pwd|secret|api[_-]?key|token|wifi_pass)\s*[=:]\s*\"[^\"]{4,}\"", re.I),
    re.compile(r"#define\s+\w*(PASS|SECRET|TOKEN|API_KEY)\w*\s+\"[^\"]{4,}\"", re.I),
    re.compile(r"sk-ant-[A-Za-z0-9_-]{10,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN (RSA |EC )?PRIVATE KEY-----"),
]

DEBUG_PATTERNS = [
    re.compile(r"CONFIG_LOG_DEFAULT_LEVEL_(DEBUG|VERBOSE)=y"),
    re.compile(r"#define\s+(DEBUG|FLASHLINE_DEBUG)\s+1\b"),
]


def _added_lines(diff: str) -> list[str]:
    return [l[1:] for l in diff.splitlines() if l.startswith("+") and not l.startswith("+++")]


def check_diff_rules(info: DiffInfo, version_changed_to: Optional[str],
                     from_version: Optional[str],
                     require_version_bump: bool = True) -> list[tuple[str, str, str, bool]]:
    """Return a list of findings: (status, reason_code, message, policy).
    status is "fail" or "warn". Empty list = all rules passed."""
    from .versioning import Version
    findings: list[tuple[str, str, str, bool]] = []
    all_diff = info.diff + "\n" + info.patch_diff
    added = _added_lines(all_diff)

    for line in added:
        if any(p.search(line) for p in CREDENTIAL_PATTERNS):
            findings.append(("fail", "DIFF_CREDENTIALS", f"Possible hard-coded credential: {line.strip()[:80]}", True))
            break
    for line in added:
        if any(p.search(line) for p in DEBUG_PATTERNS):
            findings.append(("fail", "DIFF_DEBUG_FLAG", f"Debug flag enabled: {line.strip()[:80]}", False))
            break

    unexpected = [f for f in info.changed_files if not EXPECTED_FILES.match(f)]
    if unexpected:
        findings.append(("warn", "DIFF_UNEXPECTED_FILES", "Unexpected files changed: " + ", ".join(unexpected[:5]), False))

    # Version rules
    if from_version and version_changed_to:
        try:
            if Version(version_changed_to) < Version(from_version):
                findings.append(("fail", "DIFF_VERSION_DOWNGRADE",
                                 f"Version goes down {from_version} -> {version_changed_to}", True))
        except ValueError:
            pass
    if info.baseline is None:
        findings.append(("warn", "DIFF_NO_BASELINE", f"Version-bump rule skipped: {info.baseline_reason}", False))
    else:
        code_changed = [f for f in info.changed_files if f not in ("version.txt", "README.md")]
        if code_changed and "version.txt" not in info.changed_files:
            findings.append(("fail" if require_version_bump else "warn", "DIFF_VERSION_NOT_BUMPED",
                             f"Firmware changed since {info.baseline} ({', '.join(code_changed[:3])}) "
                             "but version.txt was not bumped", True))
    return findings
