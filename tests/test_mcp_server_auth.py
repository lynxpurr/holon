"""MCPSERVER-002-P1 tests — seat token auth + secret hygiene + telemetry seat
propagation, round-tripped over the same in-memory ClientSession harness as
test_mcp_server.py.

Header injection: memory streams carry no HTTP headers, so the middleware's
header accessor (``auth._request_headers``) is monkeypatched to simulate the
transport layer. Real header plumbing is covered by the streamable-http smoke
run (dispatcher notes).
"""
from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import anyio
import pytest
from mcp import ClientSession
from mcp.shared.memory import create_client_server_memory_streams

from holon.mcp_server import auth as auth_mod
from holon.mcp_server.config import ConfigError, parse_tokens
from holon.mcp_server.server import create_server

# fakes, never real credentials
TOK_seat_d = "seat_d-bearer-7f3a9c2e1d"
TOK_principal = "principal-bearer-5b81e0d4a7"
ENV_SECRET_NAME = "FAKE_API_KEY"
ENV_SECRET_VALUE = "supersecret-env-key-4f2b"


@dataclass(frozen=True)
class Env:
    repo: object
    bridge: object


@pytest.fixture
def env(tmp_path):
    repo = tmp_path / "fabric"
    bridge = tmp_path / "bridge"
    repo.mkdir()
    bridge.mkdir()
    return Env(repo, bridge)


def _card_json(seat: str, **kw) -> dict:
    card = {
        "name": seat,
        "coupler": "mailbox",
        "capabilities": ["post", "poll"],
        "parent_holon": "fleet",
        "holons": [],
    }
    card.update(kw)
    return card


def _init_registry(repo, seats=("seat_d", "principal")):
    reg_dir = repo / "registry"
    reg_dir.mkdir(exist_ok=True)
    for seat in seats:
        (reg_dir / f"{seat}.json").write_text(json.dumps(_card_json(seat)))


@asynccontextmanager
async def _open_session(server) -> AsyncIterator[ClientSession]:
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        client_read, client_write = client_streams
        server_read, server_write = server_streams
        lowlevel = server._lowlevel_server
        init_options = lowlevel.create_initialization_options()

        async def run_server():
            await lowlevel.run(server_read, server_write, init_options, raise_exceptions=True)

        async with anyio.create_task_group() as tg:
            tg.start_soon(run_server)
            async with ClientSession(client_read, client_write) as session:
                await session.initialize()
                yield session
            tg.cancel_scope.cancel()


def _call(session_result):
    assert not session_result.is_error, session_result
    sc = session_result.structured_content
    if sc is not None:
        if isinstance(sc, dict) and set(sc) == {"result"}:
            return sc["result"]
        return sc
    return json.loads(session_result.content[0].text)


def _dump(result) -> str:
    """Full observable payload of a CallToolResult: text + structured + flag."""
    return json.dumps(
        {
            "is_error": result.is_error,
            "content": [c.model_dump(by_alias=True, exclude_none=True) for c in result.content],
            "structured": result.structured_content,
        },
        default=str,
    )


def _use_bearer(monkeypatch, token: str | None) -> None:
    """Simulate the transport's Authorization header for subsequent calls."""
    if token is None:
        monkeypatch.setattr(auth_mod, "_request_headers", lambda ctx: None)
    else:
        monkeypatch.setattr(
            auth_mod, "_request_headers", lambda ctx: {"Authorization": f"Bearer {token}"}
        )


# -- config parsing ------------------------------------------------------------


def test_parse_tokens_accepts_and_normalizes():
    assert parse_tokens(None) == {}
    assert parse_tokens("") == {}
    assert parse_tokens("   ") == {}
    assert parse_tokens(f" seat_d = {TOK_seat_d} , principal={TOK_principal} ") == {
        "seat_d": TOK_seat_d,
        "principal": TOK_principal,
    }
    assert parse_tokens(f"seat_d={TOK_seat_d},") == {"seat_d": TOK_seat_d}  # trailing comma ok


def test_parse_tokens_rejects_malformed():
    with pytest.raises(ConfigError):
        parse_tokens("no-equals-here")
    with pytest.raises(ConfigError):
        parse_tokens(f"bad seat={TOK_seat_d}")  # space in seat name
    with pytest.raises(ConfigError):
        parse_tokens(f"={TOK_seat_d}")  # empty seat name
    with pytest.raises(ConfigError):
        parse_tokens("seat_d=short")  # < MIN_TOKEN_LEN
    with pytest.raises(ConfigError):
        parse_tokens(f"seat_d={TOK_seat_d},seat_d={TOK_principal}")  # duplicate seat
    with pytest.raises(ConfigError):
        parse_tokens(f"seat_d={TOK_seat_d},principal={TOK_seat_d}")  # token value reused
    # error messages name seats, never token values
    with pytest.raises(ConfigError) as exc:
        parse_tokens(f"seat_d={TOK_seat_d},principal={TOK_seat_d}")
    assert TOK_seat_d not in str(exc.value)


def test_seat_for_token_resolution():
    from holon.mcp_server.auth import seat_for_token
    from holon.mcp_server.config import Settings

    settings = Settings(
        repo_path="/r", bridge_root="/b", tokens={"seat_d": TOK_seat_d, "principal": TOK_principal}
    )
    assert seat_for_token(settings, TOK_seat_d) == "seat_d"
    assert seat_for_token(settings, TOK_principal) == "principal"
    assert seat_for_token(settings, "wrong-bearer-token-9z") is None
    assert seat_for_token(settings, None) is None
    assert seat_for_token(settings, "") is None


# -- acceptance: bearer gating --------------------------------------------------


def test_valid_bearer_resolves_seat_and_wrong_missing_rejected(env, monkeypatch):
    _init_registry(env.repo)
    monkeypatch.setenv("HOLON_MCP_TOKENS", f"seat_d={TOK_seat_d}")

    async def go():
        server = create_server(repo=env.repo, bridge_root=env.bridge)
        async with _open_session(server) as session:
            # valid bearer → tool runs
            _use_bearer(monkeypatch, TOK_seat_d)
            seats = _call(await session.call_tool("registry_list", {}))
            assert [c["name"] for c in seats] == ["principal", "seat_d"]

            # wrong token → 401-shaped tool error, token never echoed
            _use_bearer(monkeypatch, "wrong-bearer-token-9z")
            res = await session.call_tool("registry_list", {})
            assert res.is_error
            assert res.content[0].text.startswith("401")
            assert TOK_seat_d not in _dump(res)

            # missing header (stdio-style) → 401
            _use_bearer(monkeypatch, None)
            res = await session.call_tool("status", {})
            assert res.is_error and res.content[0].text.startswith("401")

            # wrong scheme → 401
            monkeypatch.setattr(
                auth_mod,
                "_request_headers",
                lambda ctx: {"Authorization": f"Basic {TOK_seat_d}"},
            )
            res = await session.call_tool("status", {})
            assert res.is_error and res.content[0].text.startswith("401")

            # non-tools/call methods stay open (tools/list needs no bearer)
            monkeypatch.setattr(auth_mod, "_request_headers", lambda ctx: None)
            tools = await session.list_tools()
            assert len(tools.tools) == 6

    anyio.run(go)


# -- acceptance: unset ⇒ warning + open -----------------------------------------


def test_unset_tokens_server_starts_warns_tools_open(env, monkeypatch, caplog):
    _init_registry(env.repo)
    monkeypatch.delenv("HOLON_MCP_TOKENS", raising=False)

    with caplog.at_level(logging.WARNING, logger="holon.mcp_server"):
        server = create_server(repo=env.repo, bridge_root=env.bridge)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("HOLON_MCP_TOKENS" in r.message and "DISABLED" in r.message for r in warnings)

    async def go():
        async with _open_session(server) as session:
            _use_bearer(monkeypatch, None)  # no auth material at all
            seats = _call(await session.call_tool("registry_list", {}))
            assert [c["name"] for c in seats] == ["principal", "seat_d"]

    anyio.run(go)


def test_enabled_tokens_log_seat_names_only(env, monkeypatch, caplog):
    _init_registry(env.repo)
    monkeypatch.setenv("HOLON_MCP_TOKENS", f"seat_d={TOK_seat_d}")
    with caplog.at_level(logging.INFO, logger="holon.mcp_server"):
        create_server(repo=env.repo, bridge_root=env.bridge)
    joined = " ".join(r.message for r in caplog.records)
    assert "seat_d" in joined
    assert TOK_seat_d not in joined


# -- acceptance: redaction sweep -------------------------------------------------


def test_redaction_sweep_secrets_never_in_any_response(env, monkeypatch):
    monkeypatch.setenv("HOLON_MCP_TOKENS", f"seat_d={TOK_seat_d}")
    monkeypatch.setenv(ENV_SECRET_NAME, ENV_SECRET_VALUE)
    _init_registry(env.repo)
    # plant the env-secret inside a registry card (would flow through tools)
    (env.repo / "registry" / "seat_d.json").write_text(
        json.dumps(_card_json("seat_d", capabilities=[ENV_SECRET_VALUE, TOK_seat_d]))
    )
    # plant a mailbox message whose title carries both secrets
    inbox = env.bridge / "to-seat_d"
    inbox.mkdir(parents=True)
    spill = inbox / "2026-10-10_0900_principal-spill.md"
    spill.write_text(f"[RECEIPT]\n# {ENV_SECRET_VALUE} {TOK_seat_d}\n")

    async def go():
        server = create_server(repo=env.repo, bridge_root=env.bridge)
        async with _open_session(server) as session:
            _use_bearer(monkeypatch, TOK_seat_d)
            dumps = []
            # all six tools, success paths
            for name, args in [
                ("registry_list", {}),
                ("card_get", {"seat": "seat_d"}),
                ("inbox_poll", {"seat": "seat_d"}),
                ("inbox_read", {"path": str(spill)}),
                ("status", {}),
                (
                    "post_receipt",
                    {
                        "seat": "principal",
                        "topic": ENV_SECRET_VALUE[:12],
                        "title": ENV_SECRET_VALUE,
                        "body": TOK_seat_d,
                    },
                ),
            ]:
                res = await session.call_tool(name, args)
                dumps.append(_dump(res))
                if name == "post_receipt":
                    assert not res.is_error
            # error paths whose messages may echo caller-controlled input
            for name, args in [
                ("inbox_read", {"path": f"/etc/{ENV_SECRET_VALUE}/../x.md"}),
                ("inbox_poll", {"seat": f"{ENV_SECRET_VALUE}\nx"}),
                ("card_get", {"seat": ENV_SECRET_VALUE}),  # unknown seat → error
                ("post_receipt", {"seat": "..", "topic": "t", "title": "t", "body": "b"}),
            ]:
                res = await session.call_tool(name, args)
                assert res.is_error, (name, args)
                dumps.append(_dump(res))
            # success path whose ack echoes a secret-bearing (regex-valid) seat
            # name inside the written file path — the sweep must mask it too
            ack = await session.call_tool(
                "post_receipt",
                {"seat": f"leak-{ENV_SECRET_VALUE}", "topic": "t", "title": "ok", "body": "b"},
            )
            assert not ack.is_error
            dumps.append(_dump(ack))

            blob = "\n".join(dumps)
            assert TOK_seat_d not in blob, "seat token leaked into a response"
            assert ENV_SECRET_VALUE not in blob, "env secret leaked into a response"
            assert "[REDACTED]" in blob, "redaction produced no evidence of masking"

    anyio.run(go)


# -- acceptance: telemetry seat propagation ---------------------------------------


def _mcp_span_files(repo):
    exports = repo / "registry" / "telemetry" / "exports"
    return sorted(exports.glob("mcp-*-1spans.json")) if exports.is_dir() else []


def test_seat_propagates_to_telemetry_span_attribute(env, monkeypatch):
    _init_registry(env.repo)
    monkeypatch.setenv("HOLON_MCP_TOKENS", f"seat_d={TOK_seat_d}")
    monkeypatch.setenv("HOLON_OTEL_ENABLED", "1")

    async def go():
        server = create_server(repo=env.repo, bridge_root=env.bridge)
        async with _open_session(server) as session:
            _use_bearer(monkeypatch, TOK_seat_d)
            _call(await session.call_tool("status", {}))

            files = _mcp_span_files(env.repo)
            assert files, "expected an exported tool-call span"
            payload = json.loads(files[-1].read_text())
            span = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
            attrs = {a["key"]: a["value"]["stringValue"] for a in span["attributes"]}
            assert attrs["gen_ai.agent.name"] == "seat_d"
            assert attrs["gen_ai.operation.name"] == "mcp.tool"
            assert attrs["holon.tool.name"] == "status"
            assert span["name"] == "mcp.tool.status"
            # the seat token itself never rides the span (spec §2.3)
            assert TOK_seat_d not in files[-1].read_text()

            # rejected calls leave no span (no seat identity to record)
            _use_bearer(monkeypatch, None)
            await session.call_tool("status", {})
            assert len(_mcp_span_files(env.repo)) == 1

            # telemetry toggled off mid-flight ⇒ no further span files
            _use_bearer(monkeypatch, TOK_seat_d)
            monkeypatch.delenv("HOLON_OTEL_ENABLED")
            _call(await session.call_tool("status", {}))
            assert len(_mcp_span_files(env.repo)) == 1

    anyio.run(go)


def test_no_telemetry_span_without_auth(env, monkeypatch):
    _init_registry(env.repo)
    monkeypatch.setenv("HOLON_OTEL_ENABLED", "1")
    monkeypatch.delenv("HOLON_MCP_TOKENS", raising=False)

    async def go():
        server = create_server(repo=env.repo, bridge_root=env.bridge)
        async with _open_session(server) as session:
            _call(await session.call_tool("status", {}))
            assert _mcp_span_files(env.repo) == []  # no seat ⇒ no span (P1 contract)

    anyio.run(go)
