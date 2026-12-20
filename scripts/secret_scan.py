"""Pre-push secret scan (plan section 13). Fails if tracked files look like they
contain secrets. Run manually:  python scripts/secret_scan.py
Enable as a git hook once:      git config core.hooksPath .githooks
"""
import re
import subprocess
import sys

PATTERNS = {
    "Anthropic key": re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),
    "AWS key": re.compile(r"AKIA[0-9A-Z]{16}"),
    "GitHub token": re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"),
    "Google API key": re.compile(r"AIza[0-9A-Za-z_-]{35}"),
    "Private key": re.compile(r"-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "Service account": re.compile(r'"type"\s*:\s*"service_account"'),
    "OpenAI-style key": re.compile(r"sk-[A-Za-z0-9]{32,}"),
    "Slack token": re.compile(r"xox[abprs]-[A-Za-z0-9-]{10,}"),
    "Hard-coded secret": re.compile(r"""(?i)\b(api[_-]?key|secret|token|passw(or)?d)\b\s*[=:]\s*["'][A-Za-z0-9_\-/+=]{20,}["']"""),
}
SKIP = ("scripts/secret_scan.py", "flashline/diffcheck.py")

files = subprocess.run(["git", "ls-files"], capture_output=True, text=True).stdout.splitlines()
hits = []
for f in files:
    if f in SKIP or f.endswith((".woff2", ".png", ".bin")):
        continue
    try:
        text = open(f, encoding="utf-8", errors="ignore").read()
    except OSError:
        continue
    for name, rx in PATTERNS.items():
        if rx.search(text):
            hits.append(f"{f}: {name}")
if hits:
    print("Secret scan FAILED:\n  " + "\n  ".join(hits))
    sys.exit(1)
print(f"Secret scan ok ({len(files)} files).")
