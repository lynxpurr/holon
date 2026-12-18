"""Seat identity → telemetry span bridge (spec: MCPSERVER-002-P1 §2.2).

Rides the OTEL-001 machinery instead of growing a parallel one: same enable
gate (``HOLON_OTEL_ENABLED``, via ``holon.telemetry.exporter.enabled()``),
same OTLP/JSON envelope (``exporter.otlp_request``), same runtime-state
exports dir (``<repo>/registry/telemetry/exports/`` — runtime state, never
repo content). One span per **authenticated** tool call, carrying the
authenticated seat as ``gen_ai.agent.name`` (GenAI semconv, as OTEL-001
does for fabric events). When either auth or telemetry is disabled, this
module writes nothing.

P1 limitation (deliberate): tool-call spans land in the exports dir only;
shipping them to ``HOLON_OTEL_ENDPOINT`` rides the P2 gateway work.
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from holon.telemetry import exporter
from holon.telemetry.spans import (
    ATTR_GENAI_AGENT,
    ATTR_GENAI_OPERATION,
    derive_span_id,
    derive_trace_id,
)

logger = logging.getLogger("holon.mcp_server.telemetry")

ATTR_TOOL = "holon.tool.name"
ATTR_AUTH = "holon.mcp.auth"


def _attr(key: str, value: str) -> dict[str, Any]:
    return {"key": key, "value": {"stringValue": value}}


def tool_call_span(*, tool: str, seat: str, ok: bool, ts_ns: int | None = None) -> dict[str, Any]:
    """One OTLP/JSON span record for an authenticated tool call.

    Ids derive deterministically from a call-unique seed (same derivation
    style as OTEL-001 spans: no randomness, byte-stable per seed).
    """
    ts_ns = time.time_ns() if ts_ns is None else ts_ns
    seed = f"holon-mcp:{tool}:{seat}:{ts_ns}"
    span: dict[str, Any] = {
        "traceId": derive_trace_id(seed),
        "spanId": derive_span_id(seed),
        "name": f"mcp.tool.{tool}",
        "kind": "SPAN_KIND_INTERNAL",
        "startTimeUnixNano": str(ts_ns),
        "endTimeUnixNano": str(ts_ns),  # one span per call: instant at completion
        "attributes": [
            _attr(ATTR_GENAI_OPERATION, "mcp.tool"),
            _attr(ATTR_GENAI_AGENT, seat),
            _attr(ATTR_TOOL, tool),
            _attr(ATTR_AUTH, "bearer"),
        ],
    }
    if not ok:
        span["status"] = {"code": "STATUS_CODE_ERROR"}
    return span


def record_tool_call_span(
    repo_path: Path, *, tool: str, seat: str, ok: bool = True
) -> Path | None:
    """Persist one tool-call span; no-op unless telemetry is enabled.

    Never raises: telemetry failure must not sink a tool call (fleet
    lesson — non-fatal, warn, move on). Returns the written path or None.
    """
    if not exporter.enabled():
        return None
    try:
        span = tool_call_span(tool=tool, seat=seat, ok=ok)
        payload = exporter.otlp_request([span])
        exports_dir = repo_path / exporter.STATE_DIR / exporter.EXPORTS_SUBDIR
        path = exports_dir / f"mcp-{int(time.time() * 1_000_000)}-1spans.json"
        exports_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n")
        os.replace(tmp, path)
        return path
    except Exception:  # telemetry is best-effort by contract
        logger.warning("tool-call span write failed (tool=%s seat=%s)", tool, seat, exc_info=True)
        return None
