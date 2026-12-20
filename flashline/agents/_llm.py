"""Shared plumbing for the Claude-backed agents (debugger, reviewer).

Design rules (plan section 6.3):
  * Agents REQUIRE a real API key (environment variable or OS credential store, see credentials.py). Without one `available()` is False
    and the pipeline escalates to a human. There is deliberately no offline
    "heuristic" fallback: we never fake a diagnosis.
  * The model must answer in JSON that matches a schema (structured outputs).
    We *also* validate the result ourselves - never trust model output.
  * Nothing here raises into the pipeline: callers get an `LLMError` and turn
    it into a "needs a human" result.
"""
from __future__ import annotations

import json
from typing import Any

from .. import credentials

DEFAULT_MODEL = "claude-sonnet-5-5"
DEFAULT_MAX_TOKENS = 8000
DEFAULT_TIMEOUT_S = 120.0


class LLMError(Exception):
    """Any problem talking to the model or parsing its answer."""


def api_key_present() -> bool:
    return bool(credentials.get_api_key())


def sdk_importable() -> bool:
    try:
        import anthropic  # noqa: F401
        return True
    except Exception:  # pragma: no cover - depends on the environment
        return False


def available() -> bool:
    """True only if we can really call Claude (key set + SDK installed)."""
    return api_key_present() and sdk_importable()


def agent_settings(cfg: dict) -> dict:
    """Model / token budget / timeout from `cfg["agents"]` with safe defaults."""
    a = (cfg or {}).get("agents") or {}
    return {
        "model": a.get("model") or DEFAULT_MODEL,
        "max_tokens": int(a.get("max_tokens") or DEFAULT_MAX_TOKENS),
        "timeout": float(a.get("timeout_seconds") or DEFAULT_TIMEOUT_S),
        "effort": a.get("effort") or "medium",
    }


def call_json(settings: dict, system: str, user: str, schema: dict) -> dict:
    """One Messages API call that must return a JSON object matching `schema`.

    Uses structured outputs (`output_config.format`). Thinking is left at the
    model default (always adaptive on the Claude 5 family); `effort` bounds how
    much it thinks. Raises LLMError on any failure (network, refusal, truncation,
    bad JSON).
    """
    if not available():
        raise LLMError("ANTHROPIC_API_KEY is not set (or the 'anthropic' package is missing)")
    import anthropic

    # max_retries=2 is the SDK default and covers 429/5xx; timeout is per request.
    client = anthropic.Anthropic(api_key=credentials.get_api_key(), timeout=settings["timeout"])
    try:
        resp = client.messages.create(
            model=settings["model"],
            max_tokens=settings["max_tokens"],
            system=system,
            messages=[{"role": "user", "content": user}],
            output_config={
                "effort": settings["effort"],
                "format": {"type": "json_schema", "schema": schema},
            },
        )
    except anthropic.APIStatusError as e:
        raise LLMError(credentials.redact(f"Claude API error {e.status_code}: {getattr(e, 'message', e)}")) from e
    except anthropic.APIConnectionError as e:
        raise LLMError(credentials.redact(f"Could not reach the Claude API: {e}")) from e
    except Exception as e:  # never let an SDK surprise crash the station
        raise LLMError(credentials.redact(f"Unexpected error calling Claude: {type(e).__name__}: {e}")) from e

    if resp.stop_reason == "refusal":
        raise LLMError("The model declined to answer (safety refusal)")
    if resp.stop_reason == "max_tokens":
        raise LLMError("The answer was cut off (token budget exhausted)")
    text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
    if not text:
        raise LLMError("The model returned no text")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise LLMError(f"The model's answer was not valid JSON: {e}") from e
    if not isinstance(data, dict):
        raise LLMError("The model's answer was not a JSON object")
    return data


def check_enum(value: Any, allowed: tuple, name: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise LLMError(f"Invalid {name}: {value!r} (allowed: {', '.join(allowed)})")
    return value
