"""Tests for holon.telemetry (OTEL-001, v0.2 slice A) — fabric I/O via tmp_path only."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from holon.substrate.events import Event
from holon.substrate.fabric import Fabric
from holon.telemetry.exporter import export
from holon.telemetry.spans import derive_trace_id

ANCHOR_TRACE = "abcdef0123456789abcdef0123456789"  # 32 hex
ANCHOR_SPAN = "0123456789abcdef"  # 16 hex


def _event(**kw) -> Event:
    defaults = {"actor": "seat_d", "kind": "task", "payload": {"title": "do a thing"}}
    return Event(**{**defaults, **kw})


def _fabric(tmp_path, events: list[Event]) -> Fabric:
    fab = Fabric(tmp_path / "repo")
    fab.init()
    for ev in events:
        fab.append(ev)
    return fab


def _chain(tmp_path) -> tuple[Fabric, list[Event]]:
    """task -> claim -> receipt call chain; anchor only on the root event."""
    e1 = _event(
        payload={"title": "call chain", "task": "tsk-1", "to": "principal"},
        meta={"trace": {"trace_id": ANCHOR_TRACE, "span_id": ANCHOR_SPAN}},
    )
    e2 = _event(actor="principal", kind="claim", payload={"task": "tsk-1"}, refs=[e1.id])
    e3 = _event(
        actor="principal", kind="receipt", payload={"evidence": ["done"], "task": "tsk-1"},
        refs=[e2.id],
    )
    return _fabric(tmp_path, [e1, e2, e3]), [e1, e2, e3]


@pytest.fixture(autouse=True)
def _telemetry_env(monkeypatch):
    """Default-off everywhere: every enabling test must opt in explicitly."""
    monkeypatch.delenv("HOLON_OTEL_ENABLED", raising=False)
    monkeypatch.delenv("HOLON_OTEL_ENDPOINT", raising=False)


# -- acceptance 1: envelope→span mapping + trace propagation --------------------


def test_span_mapping_and_trace_propagation_across_chain(tmp_path) -> None:
    fab, events = _chain(tmp_path)
    monkey = pytest.MonkeyPatch()
    monkey.setenv("HOLON_OTEL_ENABLED", "1")
    try:
        result = export(fab, state_dir=tmp_path / "state")
    finally:
        monkey.undo()
    assert result.spans == 3

    payload = json.loads(Path(result.destination).read_text())
    spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    by_name = {s["name"]: s for s in spans}

    # same trace_id across the whole call chain (anchor on root propagates)
    assert {s["traceId"] for s in spans} == {ANCHOR_TRACE}
    # parent/child order: receipt -> claim -> task (nested under the anchor span)
    assert by_name["receipt"]["parentSpanId"] == by_name["claim"]["spanId"]
    assert by_name["claim"]["parentSpanId"] == by_name["task"]["spanId"]
    assert by_name["task"]["spanId"] == ANCHOR_SPAN  # envelope anchor span_id wins
    ts_order = [int(by_name[k]["startTimeUnixNano"]) for k in ("task", "claim", "receipt")]
    assert ts_order == sorted(ts_order)

    def attrs(span):
        return {a["key"]: a["value"]["stringValue"] for a in span["attributes"]}

    task_attrs = attrs(by_name["task"])
    assert task_attrs["holon.event.kind"] == "task"
    assert task_attrs["holon.seat"] == "seat_d"
    assert task_attrs["holon.to"] == "principal"
    assert task_attrs["holon.task_id"] == "tsk-1"
    assert task_attrs["holon.event.id"] == events[0].id
    assert task_attrs["holon.fabric_sha"] and task_attrs["holon.fabric_sha"] != "unknown"
    # Q3: GenAI semconv equivalents alongside holon.* names
    assert task_attrs["gen_ai.agent.name"] == "seat_d"
    assert task_attrs["gen_ai.operation.name"] == "task"
    assert attrs(by_name["claim"])["holon.prev"] == events[0].id
    assert attrs(by_name["receipt"])["holon.prev"] == events[1].id


def test_missing_anchor_derives_deterministic_trace_from_chain_root(tmp_path) -> None:
    e1 = _event()
    e2 = _event(kind="claim", refs=[e1.id])
    e3 = _event(kind="receipt", payload={"evidence": ["ok"]}, refs=[e2.id])
    fab = _fabric(tmp_path, [e1, e2, e3])

    monkey = pytest.MonkeyPatch()
    monkey.setenv("HOLON_OTEL_ENABLED", "1")
    try:
        first = export(fab, state_dir=tmp_path / "state")
        second = export(fab, state_dir=tmp_path / "state")  # idempotacy covered below
    finally:
        monkey.undo()

    file = json.loads(Path(first.destination).read_text())
    spans = file["resourceSpans"][0]["scopeSpans"][0]["spans"]
    expected = derive_trace_id(e1.id)  # causal-chain root, deterministic
    assert {s["traceId"] for s in spans} == {expected}
    # determinism: same root ⇒ same id on every derivation path
    assert derive_trace_id(e1.id) == expected and second.spans == 0


# -- acceptance 2: idempotent re-export -----------------------------------------


def test_idempotent_reexport_same_range_zero_new_records(tmp_path) -> None:
    fab, events = _chain(tmp_path)
    state = tmp_path / "state"
    monkey = pytest.MonkeyPatch()
    monkey.setenv("HOLON_OTEL_ENABLED", "1")
    try:
        first = export(fab, since=events[0].id, state_dir=state)
        exports_after_first = sorted((state / "exports").glob("*.json"))
        second = export(fab, since=events[0].id, state_dir=state)
        # same range twice ⇒ zero new records, nothing rewritten
        assert sorted((state / "exports").glob("*.json")) == exports_after_first
        third = export(fab, since="", state_dir=state)  # overlapping wider range
    finally:
        monkey.undo()

    assert first.spans == 2  # claim + receipt after the task event
    assert second.spans == 0 and second.traces == 0  # watermark + dedup
    assert third.spans == 1  # only the task event (not in first range) is new

    # no duplicate span ids across all written batches
    all_spans = [
        s
        for p in (state / "exports").glob("*.json")
        for s in json.loads(p.read_text())["resourceSpans"][0]["scopeSpans"][0]["spans"]
    ]
    span_ids = [s["spanId"] for s in all_spans]
    assert len(span_ids) == len(set(span_ids))
    wm = json.loads((state / "watermark.json").read_text())
    assert set(wm["exported_event_ids"]) == {ev.id for ev in events}


# -- acceptance 3: default-off ⇒ no-op; import side-effect free ------------------


def test_disabled_toggle_exporter_noops(tmp_path) -> None:
    fab, _ = _chain(tmp_path)
    result = export(fab, state_dir=tmp_path / "state")  # HOLON_OTEL_ENABLED unset
    assert result.spans == 0
    assert result.skipped_reason and "HOLON_OTEL_ENABLED" in result.skipped_reason
    assert not (tmp_path / "state").exists()  # zero telemetry code paths executed


def test_module_import_has_zero_side_effects(tmp_path) -> None:
    # fresh interpreter, no HOLON_* env, cwd inside tmp: importing must touch nothing
    code = (
        "import os, sys;"
        "os.chdir(sys.argv[1]);"
        "import holon.telemetry, holon.telemetry.spans, holon.telemetry.exporter;"
        "assert not (os.path.exists('registry') or os.path.exists('watermark.json'))"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("HOLON_")}
    # The child runs in tmp_path, so it can only import holon from a source
    # checkout when the repo root is on its path (no install required).
    repo_root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (repo_root, env.get("PYTHONPATH", "")) if p
    )
    proc = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True, env=env,
        cwd=str(tmp_path), check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert list(tmp_path.iterdir()) == []


# -- acceptance 4: dry-run writes nothing -----------------------------------------


def test_dry_run_prints_counts_writes_nothing(tmp_path) -> None:
    fab, _ = _chain(tmp_path)
    result = export(fab, since="", dry_run=True, state_dir=tmp_path / "state")
    assert "spans=3" in result.summary() and "traces=1" in result.summary()
    assert "nothing written" in result.summary()
    assert not (tmp_path / "state").exists()  # no watermark, no exports — nothing


def test_cli_dry_run_and_repo_flags(tmp_path) -> None:
    from typer.testing import CliRunner

    from holon.console.cli import app as cli_app

    fab, _ = _chain(tmp_path)
    runner = CliRunner()
    res = runner.invoke(
        cli_app, ["telemetry", "export", "--dry-run", "--repo", str(fab.repo_path)]
    )
    assert res.exit_code == 0, res.output
    assert "spans=3" in res.output and "traces=1" in res.output

    res_missing = runner.invoke(cli_app, ["telemetry", "export", "--repo", str(tmp_path / "nope")])
    assert res_missing.exit_code == 2


# -- acceptance 5: real-run file output validates against OTLP (dev-extra validator)


def test_export_file_validates_against_otlp_schema(tmp_path) -> None:
    pytest.importorskip("opentelemetry.proto.collector.trace.v1.trace_service_pb2")
    from google.protobuf.json_format import ParseDict
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    fab, _ = _chain(tmp_path)
    monkey = pytest.MonkeyPatch()
    monkey.setenv("HOLON_OTEL_ENABLED", "1")
    try:
        result = export(fab, state_dir=tmp_path / "state")
    finally:
        monkey.undo()

    payload = json.loads(Path(result.destination).read_text())
    req = ParseDict(payload, ExportTraceServiceRequest())  # raises on schema violation
    rs = req.resource_spans[0]
    assert rs.resource.attributes[0].key == "service.name"
    spans = rs.scope_spans[0].spans
    assert len(spans) == 3
    # OTLP/JSON encodes trace/span ids as hex (its documented deviation from
    # proto3-JSON base64 bytes) — validate that form at the JSON level
    json_spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert all(re.fullmatch(r"[0-9a-f]{32}", s["traceId"]) for s in json_spans)
    assert all(re.fullmatch(r"[0-9a-f]{16}", s["spanId"]) for s in json_spans)
    assert all(s["startTimeUnixNano"].isdigit() for s in json_spans)
    assert all(s["kind"] == "SPAN_KIND_INTERNAL" for s in json_spans)


# -- acceptance 6: offline path — endpoint unreachable ⇒ buffer, exit 0, warn -----


def test_offline_endpoint_buffers_and_retries_next_run(tmp_path, caplog) -> None:
    fab, _ = _chain(tmp_path)
    state = tmp_path / "state"
    dead_endpoint = "http://127.0.0.1:1/v1/traces"  # TCP port 1: refused, fast
    monkey = pytest.MonkeyPatch()
    monkey.setenv("HOLON_OTEL_ENABLED", "1")
    try:
        with caplog.at_level("WARNING", logger="holon.telemetry.exporter"):
            result = export(fab, endpoint=dead_endpoint, state_dir=state)
        # buffered, non-fatal
        assert result.buffered is True
        assert result.spans == 3
        assert any("unreachable" in r.message for r in caplog.records)
        buffer_files = list((state / "buffer").glob("*.json"))
        assert len(buffer_files) == 1
        batch = json.loads(buffer_files[0].read_text())
        assert len(batch["resourceSpans"][0]["scopeSpans"][0]["spans"]) == 3

        # retry next run: endpoint back up (monkeypatch the POST), same range ⇒
        # flush succeeds, zero duplicate spans
        deliveries: list[dict] = []

        def fake_post(endpoint, payload, timeout=5.0):
            deliveries.append(payload)

        monkey.setattr("holon.telemetry.exporter._post", fake_post)
        retried = export(fab, endpoint=dead_endpoint, state_dir=state)
        assert retried.flushed_buffers == 1
        assert retried.spans == 0  # dedup: no duplicates on re-export
        assert list((state / "buffer").glob("*.json")) == []
        flushed_spans = deliveries[0]["resourceSpans"][0]["scopeSpans"][0]["spans"]
        assert len(flushed_spans) == 3  # exactly the buffered batch, replayed once
    finally:
        monkey.undo()


def test_watermark_survives_corrupt_state(tmp_path) -> None:
    fab, _ = _chain(tmp_path)
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "watermark.json").write_text("{ not json")
    monkey = pytest.MonkeyPatch()
    monkey.setenv("HOLON_OTEL_ENABLED", "1")
    try:
        result = export(fab, state_dir=state)
    finally:
        monkey.undo()
    assert result.spans == 3  # rebuilt from empty ⇒ full re-export (safe default)
