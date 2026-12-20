"""Where FlashLine gets its API key, and how it keeps secrets from leaking.

Key lookup order (first hit wins):
  1. ANTHROPIC_API_KEY in the environment (CI, containers, a one-off shell)
  2. the Windows Credential Manager / macOS Keychain / Linux Secret Service,
     through the `keyring` package (stored encrypted, per OS user)

Nothing here ever writes the key to a file. Use `python -m flashline key set` to store it.

Also here:
  * redact(text)       masks anything that looks like a secret (logs, text sent to the model)
  * scrubbed_env()     a copy of os.environ without secrets, for every child process
                       (build tools, host tests and esptool run code that FlashLine does not
                       control and must never inherit the key)
"""
from __future__ import annotations

import os
import re
from typing import Optional

SERVICE = "FlashLine"
KEY_NAME = "ANTHROPIC_API_KEY"
ENV_VAR = "ANTHROPIC_API_KEY"

# Environment variable names that must never reach a child process.
_SECRET_NAME_RE = re.compile(r"(API[_-]?KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|PRIVATE[_-]?KEY)", re.I)

# Text patterns that look like secrets. (name, regex)
_SECRET_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{10,}"),
    re.compile(r"sk-[A-Za-z0-9]{32,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"AIza[0-9A-Za-z_\-]{35}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S),
    # quoted value after =, : or whitespace ("wifi_password = "x"", '#define API_KEY "x"')
    re.compile(r"""(?i)(?P<k>[A-Za-z0-9_]*(?:api[_-]?key|secret|token|passw(?:or)?d|psk)[A-Za-z0-9_]*\s*(?:[=:]\s*|\s+))(?P<v>"[^"\n]{6,}"|'[^'\n]{6,}')"""),
    # unquoted value after = or : (logs, headers): long opaque strings only, so `token_count = 3` is untouched
    re.compile(r"(?i)(?P<k>[A-Za-z0-9_]*(?:api[_-]?key|secret|token|passw(?:or)?d)\b\s*[=:]\s*)(?P<v>[A-Za-z0-9_\-/+=]{16,})"),
]
_MASK = "[REDACTED]"


def _keyring():
    try:
        import keyring  # type: ignore
        return keyring
    except Exception:
        return None


def keyring_available() -> bool:
    return _keyring() is not None


def get_api_key() -> Optional[str]:
    """The API key, or None. Environment first, then the OS credential store."""
    env = os.environ.get(ENV_VAR, "").strip()
    if env:
        return env
    kr = _keyring()
    if kr is None:
        return None
    try:
        val = kr.get_password(SERVICE, KEY_NAME)
    except Exception:            # locked / no backend: behave as "no key", never crash the station
        return None
    return val.strip() if val and val.strip() else None


def key_source() -> str:
    """Where the key comes from, for `doctor` ('environment', 'credential store' or 'none'). Never the key."""
    if os.environ.get(ENV_VAR, "").strip():
        return "environment"
    return "credential store" if get_api_key() else "none"


def set_api_key(value: str) -> None:
    kr = _keyring()
    if kr is None:
        raise RuntimeError("The 'keyring' package is not installed (pip install keyring)")
    value = (value or "").strip()
    if not value:
        raise ValueError("The key is empty")
    kr.set_password(SERVICE, KEY_NAME, value)


def delete_api_key() -> bool:
    kr = _keyring()
    if kr is None:
        return False
    try:
        kr.delete_password(SERVICE, KEY_NAME)
        return True
    except Exception:
        return False


def mask(value: str) -> str:
    """'sk-ant-api03-abcd...wxyz' -> 'sk-ant-a...wxyz' (enough to recognise it, not to use it)."""
    return f"{value[:8]}...{value[-4:]}" if len(value) > 16 else "***"


def redact(text: str) -> str:
    """Mask anything that looks like a secret, plus the live API key itself."""
    if not text:
        return text
    out = str(text)
    key = get_api_key()
    if key and key in out:
        out = out.replace(key, _MASK)
    for rx in _SECRET_PATTERNS:
        if "k" in rx.groupindex:
            out = rx.sub(lambda m: m.group("k") + _MASK, out)
        else:
            out = rx.sub(_MASK, out)
    return out


def scrubbed_env(extra_drop: Optional[set] = None, base: Optional[dict] = None) -> dict:
    """os.environ minus every variable whose name looks like a secret."""
    drop = {d.upper() for d in (extra_drop or set())}
    return {k: v for k, v in (base if base is not None else os.environ).items()
            if k.upper() not in drop and not _SECRET_NAME_RE.search(k)}
