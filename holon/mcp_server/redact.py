"""Secret hygiene contract (spec: MCPSERVER-002-P1 §2.3).

No configured seat token and no ``*_KEY``/``*_TOKEN`` environment value may
appear in any tool response or error message. The auth middleware sweeps
every outgoing ``tools/call`` wire result — success payload or tool-shaped
error — and masks any known secret substring as ``[REDACTED]``.

Known secrets = configured seat tokens + env values whose variable name ends
in ``_KEY``/``_TOKEN``. Values shorter than 8 characters are ignored: they
redact ordinary words far more often than they protect anything.
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

REDACTED = "[REDACTED]"

_ENV_SECRET_SUFFIXES = ("_KEY", "_TOKEN")
_MIN_SECRET_LEN = 8


def collect_secrets(
    tokens: Mapping[str, str] | None = None, environ: Mapping[str, str] | None = None
) -> frozenset[str]:
    """Every secret string the contract protects: token values + env values."""
    env = os.environ if environ is None else environ
    secrets = {t for t in (tokens or {}).values() if len(t) >= _MIN_SECRET_LEN}
    for name, value in env.items():
        if name.endswith(_ENV_SECRET_SUFFIXES) and value and len(value) >= _MIN_SECRET_LEN:
            secrets.add(value)
    return frozenset(secrets)


def _redact_str(text: str, secrets: frozenset[str]) -> str:
    for secret in secrets:
        if secret in text:
            text = text.replace(secret, REDACTED)
    return text


def redact_object(obj: Any, secrets: frozenset[str]) -> Any:
    """Deep-copy ``obj`` with every secret substring in any string masked."""
    if not secrets:
        return obj
    if isinstance(obj, str):
        return _redact_str(obj, secrets)
    if isinstance(obj, dict):
        return {key: redact_object(value, secrets) for key, value in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_object(item, secrets) for item in obj]
    return obj


def redact_result(result: Any, tokens: Mapping[str, str] | None = None) -> Any:
    """Sweep one outgoing tool result with the full known-secret set."""
    if hasattr(result, "model_dump"):  # defensive: a stray unserialized model
        result = result.model_dump(by_alias=True, exclude_none=True)
    return redact_object(result, collect_secrets(tokens))
