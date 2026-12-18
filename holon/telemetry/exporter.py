"""OTLP/JSON batch exporter — a read-only projection over the fabric (OTEL-001 §2.2).

Hand-rolled OTLP/JSON (Q1: dep-light, Python never a runtime dependency for
members; ``opentelemetry-proto`` lives in dev extras only, as a conformance
validator in tests). No new write path into the fabric: single-writer
discipline untouched — the exporter only reads events and writes its own state.

State (runtime ≠ repo content) lives under
``<repo>/registry/telemetry/``:

- ``watermark.json`` — exported event ids (idempotency: re-export of the same
  range yields zero new records)
- ``buffer/``        — offline-safe spool when the endpoint is unreachable
  (fleet lesson: buffer to file, non-fatal, retry next run)
- ``exports/``       — OTLP/JSON files when no endpoint is configured

Toggles (§2.4): ``HOLON_OTEL_ENABLED`` (default **off** — disabled means zero
telemetry code paths execute) and ``HOLON_OTEL_ENDPOINT``. Every env read is
lazy: importing this module has zero side effects.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from holon.substrate.events import Event
from holon.substrate.fabric import Fabric

from .spans import build_spans

logger = logging.getLogger("holon.telemetry.exporter")

ENV_ENABLED = "HOLON_OTEL_ENABLED"
ENV_ENDPOINT = "HOLON_OTEL_ENDPOINT"

_TRUTHY = {"1", "true", "yes", "on"}
# read_since("") would be treated as an ISO ts and match everything; be explicit:
SINCE_BEGINNING = "1970-01-01T00:00:00+00:00"

STATE_DIR = "registry/telemetry"
WATERMARK_NAME = "watermark.json"
BUFFER_SUBDIR = "buffer"
EXPORTS_SUBDIR = "exports"


class TelemetryExportError(RuntimeError):
    """Raised for exporter misuse (never for an unreachable endpoint)."""


@dataclass
class ExportResult:
    """Outcome of one export run (counts are NEW spans, post-dedup)."""

    spans: int = 0
    traces: int = 0
    dry_run: bool = False
    skipped_reason: str | None = None
    buffered: bool = False
    destination: str | None = None
    flushed_buffers: int = 0
    events_seen: int = 0

    def summary(self) -> str:
        if self.skipped_reason:
            return f"skipped: {self.skipped_reason}"
        if self.dry_run:
            return f"dry-run: spans={self.spans} traces={self.traces} (nothing written)"
        verb = "buffered" if self.buffered else "exported"
        extra = f" (flushed {self.flushed_buffers} buffered batch(es))" if self.flushed_buffers else ""
        dest = f" -> {self.destination}" if self.destination else ""
        return f"{verb}: spans={self.spans} traces={self.traces}{extra}{dest}"


# -- toggles (lazy env reads) -------------------------------------------------


def enabled() -> bool:
    return os.environ.get(ENV_ENABLED, "").strip().lower() in _TRUTHY


def configured_endpoint() -> str | None:
    return os.environ.get(ENV_ENDPOINT) or None


# -- watermark ----------------------------------------------------------------


@dataclass
class Watermark:
    """Exported-event-id set + cursor. Runtime state, never repo content."""

    path: Path
    exported_ids: set[str] = field(default_factory=set)

    @classmethod
    def load(cls, state_dir: Path) -> Watermark:
        path = state_dir / WATERMARK_NAME
        ids: set[str] = set()
        if path.is_file():
            try:
                data = json.loads(path.read_text())
                ids = set(data.get("exported_event_ids", []))
            except (json.JSONDecodeError, OSError) as exc:  # corrupt state: rebuild
                logger.warning("watermark unreadable, rebuilding from empty: %s", exc)
        return cls(path=path, exported_ids=ids)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "exported_event_ids": sorted(self.exported_ids),
            "count": len(self.exported_ids),
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, self.path)


# -- fabric sha (per-event commit) ---------------------------------------------


def fabric_shas(repo_path: Path, events: list[Event]) -> dict[str, str]:
    """Map event id → the fabric commit sha that appended it (one event = one commit)."""
    shas: dict[str, str] = {}
    for ev in events:
        rel = f"events/{ev.ts[:7].replace('-', '')}/{ev.id}.json"
        result = subprocess.run(
            ["git", "-C", str(repo_path), "log", "-1", "--format=%H", "--", rel],
            capture_output=True,
            text=True,
            check=False,
        )
        shas[ev.id] = result.stdout.strip() if result.returncode == 0 else ""
    return shas


# -- OTLP/JSON payload ---------------------------------------------------------


def otlp_request(spans: list[dict[str, Any]]) -> dict[str, Any]:
    """Wrap spans into an ExportTraceServiceRequest (OTLP/JSON, proto3 JSON mapping)."""
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": "holon"}},
                    ]
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "holon.telemetry"},
                        "spans": spans,
                    }
                ],
            }
        ]
    }


# -- endpoint I/O --------------------------------------------------------------


def _post(endpoint: str, payload: dict[str, Any], timeout: float = 5.0) -> None:
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        endpoint, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        response.read()  # drain; a 2xx means accepted


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


# -- export --------------------------------------------------------------------


def export(
    fabric: Fabric,
    *,
    since: str | None = None,
    dry_run: bool = False,
    endpoint: str | None = None,
    state_dir: Path | None = None,
    retry_buffers: bool = True,
) -> ExportResult:
    """Batch-export fabric events since ``since`` (event id or ISO8601 ts) as OTLP/JSON.

    - Idempotent: watermark + dedup — re-export of an already-exported range
      produces zero new records.
    - Offline-safe: endpoint unreachable ⇒ buffer to file, advance the watermark
      (delivered-to-spool), exit cleanly; buffered batches retry next run.
    - Toggle-gated: ``HOLON_OTEL_ENABLED`` unset ⇒ no-op (dry-run stays available:
      it is a read-only count and writes nothing).
    """
    endpoint = endpoint or configured_endpoint()
    state_dir = state_dir or fabric.repo_path / STATE_DIR
    result = ExportResult(dry_run=dry_run)

    selected = fabric.read_since(since or SINCE_BEGINNING)
    all_events = fabric.read_since(SINCE_BEGINNING)
    watermark = Watermark.load(state_dir)
    result.events_seen = len(selected)

    new_events = [ev for ev in selected if ev.id not in watermark.exported_ids]
    shas = fabric_shas(fabric.repo_path, new_events) if new_events else {}
    spans = build_spans(new_events, all_events, shas)
    result.spans = len(spans)
    result.traces = len({s["traceId"] for s in spans})

    if dry_run:
        return result  # counts only — nothing written, watermark untouched

    if not enabled():
        result.skipped_reason = f"{ENV_ENABLED} not set (telemetry disabled)"
        result.spans = 0
        result.traces = 0
        return result

    buffer_dir = state_dir / BUFFER_SUBDIR

    if endpoint and retry_buffers:
        for batch in sorted(buffer_dir.glob("*.json")) if buffer_dir.is_dir() else []:
            try:
                _post(endpoint, json.loads(batch.read_text()))
            except (urllib.error.URLError, OSError, TimeoutError):
                logger.warning("buffered batch still undeliverable: %s", batch.name)
                break
            batch.unlink()
            result.flushed_buffers += 1

    if not spans:
        return result

    payload = otlp_request(spans)

    if endpoint:
        try:
            _post(endpoint, payload)
            result.destination = endpoint
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            path = buffer_dir / f"{int(time.time() * 1_000_000)}-{len(spans)}spans.json"
            _write_atomic(path, json.dumps(payload, indent=2))
            result.buffered = True
            result.destination = str(path)
            logger.warning(
                "endpoint %s unreachable (%s); buffered %d span(s) to %s "
                "(non-fatal, will retry next run)",
                endpoint,
                exc.__class__.__name__,
                len(spans),
                path,
            )
    else:
        path = state_dir / EXPORTS_SUBDIR / f"{int(time.time() * 1_000_000)}-{len(spans)}spans.json"
        _write_atomic(path, json.dumps(payload, indent=2))
        result.destination = str(path)

    watermark.exported_ids.update(ev.id for ev in new_events)
    watermark.save()
    return result
