"""Span builder — event envelope → OTel span records (OTEL-001 §2.1).

Pure functions only: no I/O, no env reads, import side-effect free. One span per
event; span name = event kind; trace identity from the envelope ``trace`` anchor
(``event.meta["trace"]``, SUBSTRATE-001 §2) with deterministic derivation
from the causal-chain root when the anchor is missing (no randomness — re-export
of the same event always yields byte-identical span ids).

Attribute naming aligns to GenAI semantic conventions (Q3): ``gen_ai.*``
equivalents are emitted alongside the ``holon.*`` names where a convention
exists; the ``holon.*`` prefix is reserved for genuinely Holon-specific fields.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime
from typing import Any

from holon.substrate.events import Event

# -- attribute names (spec §5 table) ------------------------------------------

ATTR_EVENT_ID = "holon.event.id"
ATTR_KIND = "holon.event.kind"
ATTR_SEAT = "holon.seat"
ATTR_TO = "holon.to"
ATTR_FABRIC_SHA = "holon.fabric_sha"
ATTR_CAUSE = "holon.cause"
ATTR_PREV = "holon.prev"
ATTR_TASK_ID = "holon.task_id"

# GenAI semconv equivalents (Q3: loongsuite/OTel GenAI conventions)
ATTR_GENAI_OPERATION = "gen_ai.operation.name"
ATTR_GENAI_AGENT = "gen_ai.agent.name"

_HEX32 = re.compile(r"^[0-9a-f]{32}$")
_HEX16 = re.compile(r"^[0-9a-f]{16}$")


# -- deterministic id derivation ----------------------------------------------


def derive_trace_id(seed: str) -> str:
    """Deterministic 128-bit trace id (32 lowercase hex) from a seed string."""
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]


def derive_span_id(seed: str) -> str:
    """Deterministic 64-bit span id (16 lowercase hex) from a seed string."""
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


# -- envelope accessors -------------------------------------------------------


def trace_anchor(event: Event) -> dict[str, Any]:
    """The OTel anchor on an event envelope: ``meta["trace"]`` if a dict, else {}."""
    anchor = event.meta.get("trace")
    return anchor if isinstance(anchor, dict) else {}


def cause_ref(event: Event) -> str | None:
    """Causal ref: cross-stream link (``trace.links[0]``) or ``meta["cause"]``."""
    links = trace_anchor(event).get("links")
    if isinstance(links, list) and links and isinstance(links[0], str):
        return links[0]
    cause = event.meta.get("cause")
    if isinstance(cause, str) and cause:
        return cause
    return None


def prev_ref(event: Event) -> str | None:
    """Stream predecessor: first entry of ``refs`` (same-stream chain)."""
    return event.refs[0] if event.refs else None


def to_address(event: Event) -> str | None:
    """The ``to:`` addressing of the event, if present (payload or meta)."""
    for holder in (event.payload, event.meta):
        to = holder.get("to")
        if isinstance(to, str) and to:
            return to
    return None


def task_ref(event: Event) -> str | None:
    """Task id the event belongs to, if present (payload or meta)."""
    for holder in (event.payload, event.meta):
        for key in ("task", "task_id"):
            task = holder.get(key)
            if isinstance(task, str) and task:
                return task
    return None


# -- trace / parent resolution ------------------------------------------------


def _chain_root(event: Event, by_id: dict[str, Event]) -> Event:
    """Walk the causal chain (prev-first) upward to its root event."""
    seen = {event.id}
    cur = event
    while True:
        ref = prev_ref(cur)
        if ref is None or ref not in by_id or ref in seen:
            return cur
        seen.add(ref)
        cur = by_id[ref]


def resolve_trace_id(event: Event, by_id: dict[str, Event]) -> str:
    """Trace id for one event.

    Envelope anchor wins (normalized: non-32-hex values are hashed to a stable
    id); missing anchor ⇒ derive deterministically from the causal-chain root
    (the root's anchor if it has one, else ``derive_trace_id(root.id)``), so a
    whole chain shares one trace per logical task.
    """
    anchored = trace_anchor(event).get("trace_id")
    if isinstance(anchored, str) and anchored:
        return anchored.lower() if _HEX32.match(anchored.lower()) else derive_trace_id(anchored)
    root = _chain_root(event, by_id)
    root_anchored = trace_anchor(root).get("trace_id")
    if isinstance(root_anchored, str) and root_anchored:
        rid = root_anchored.lower()
        return rid if _HEX32.match(rid) else derive_trace_id(root_anchored)
    return derive_trace_id(root.id)


def resolve_span_id(event: Event) -> str:
    """Span id for one event: envelope anchor span_id if valid hex, else derived."""
    anchored = trace_anchor(event).get("span_id")
    if isinstance(anchored, str) and anchored:
        sid = anchored.lower()
        if _HEX16.match(sid):
            return sid
    return derive_span_id(event.id)


def parent_event(event: Event, by_id: dict[str, Event]) -> Event | None:
    """Parent for span nesting: the cause ref if resolvable, else the prev ref."""
    for ref in (cause_ref(event), prev_ref(event)):
        if ref is not None and ref in by_id:
            return by_id[ref]
    return None


# -- span construction --------------------------------------------------------


def _unix_nano(ts: str) -> str:
    return str(int(datetime.fromisoformat(ts).timestamp() * 1_000_000_000))


def _attr(key: str, value: str) -> dict[str, Any]:
    return {"key": key, "value": {"stringValue": value}}


def event_to_span(
    event: Event, by_id: dict[str, Event], fabric_sha: str
) -> dict[str, Any]:
    """Build one OTLP/JSON span record from an event envelope (spec §2.1)."""
    attrs: list[dict[str, Any]] = [
        _attr(ATTR_EVENT_ID, event.id),
        _attr(ATTR_KIND, event.kind),
        _attr(ATTR_SEAT, event.actor),
        _attr(ATTR_GENAI_AGENT, event.actor),
        _attr(ATTR_GENAI_OPERATION, event.kind),
    ]
    if fabric_sha:
        attrs.append(_attr(ATTR_FABRIC_SHA, fabric_sha))
    to = to_address(event)
    if to:
        attrs.append(_attr(ATTR_TO, to))
    cause = cause_ref(event)
    if cause:
        attrs.append(_attr(ATTR_CAUSE, cause))
    prev = prev_ref(event)
    if prev:
        attrs.append(_attr(ATTR_PREV, prev))
    task = task_ref(event)
    if task:
        attrs.append(_attr(ATTR_TASK_ID, task))

    nano = _unix_nano(event.ts)
    span: dict[str, Any] = {
        "traceId": resolve_trace_id(event, by_id),
        "spanId": resolve_span_id(event),
        "name": event.kind,
        "kind": "SPAN_KIND_INTERNAL",
        "startTimeUnixNano": nano,
        "endTimeUnixNano": nano,  # one span per event: instant at envelope ts
        "attributes": attrs,
    }
    parent = parent_event(event, by_id)
    if parent is not None:
        span["parentSpanId"] = resolve_span_id(parent)
    return span


def build_spans(
    selected: list[Event],
    all_events: list[Event],
    fabric_shas: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Spans for ``selected`` events; ``all_events`` (the full fabric replay)
    supplies causal context for trace propagation and parent resolution."""
    by_id = {ev.id: ev for ev in all_events}
    shas = fabric_shas or {}
    return [event_to_span(ev, by_id, shas.get(ev.id, "")) for ev in selected]
