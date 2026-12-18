"""MCPSERVER-001 tests — in-memory ClientSession round-trips over the six tools.

Uses mcp SDK ClientSession wired to the server's lowlevel Server via anyio
memory streams (no real subprocess). All filesystem use is tmp_path.
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import anyio
import pytest
from mcp import ClientSession
from mcp.shared.memory import create_client_server_memory_streams

from holon.mcp_server.config import ConfigError, Settings, load_settings
from holon.mcp_server.server import create_server
from holon.substrate.events import Event
from holon.substrate.fabric import Fabric
from holon.substrate.inbox import scan_inbox, write_message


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
    reg_dir.mkdir()
    for seat in seats:
        (reg_dir / f"{seat}.json").write_text(json_dumps(_card_json(seat)))


def json_dumps(d) -> str:
    import json

    return json.dumps(d)


@asynccontextmanager
async def _open_session(server) -> AsyncIterator[ClientSession]:
    """Wire a ClientSession to the server over anyio memory streams."""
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
    """Unwrap a CallToolResult payload (structured content preferred)."""
    import json

    assert not session_result.is_error, session_result
    sc = session_result.structured_content
    if sc is not None:
        if isinstance(sc, dict) and set(sc) == {"result"}:
            return sc["result"]
        return sc
    return json.loads(session_result.content[0].text)


def test_six_tools_registered(env):
    _init_registry(env.repo)
    server = create_server(repo=env.repo, bridge_root=env.bridge)
    names = {t.name for t in anyio.run(server.list_tools)}
    assert names == {
        "registry_list",
        "card_get",
        "inbox_poll",
        "inbox_read",
        "post_receipt",
        "status",
    }


def test_registry_list_and_card_get(env):
    _init_registry(env.repo)

    async def go():
        server = create_server(repo=env.repo, bridge_root=env.bridge)
        async with _open_session(server) as session:
            seats = _call(await session.call_tool("registry_list", {}))
            assert [c["name"] for c in seats] == ["principal", "seat_d"]
            card = _call(await session.call_tool("card_get", {"seat": "seat_d"}))
            assert card["parent_holon"] == "fleet"
            assert card["holons"] == []
            assert card["coupler"] == "mailbox"

    anyio.run(go)


def test_post_receipt_naming_roundtrip_with_inbox(env):
    async def go():
        server = create_server(repo=env.repo, bridge_root=env.bridge)
        async with _open_session(server) as session:
            ack = _call(
                await session.call_tool(
                    "post_receipt",
                    {"seat": "principal", "topic": "mcp-scaffold", "title": "done", "body": "it runs"},
                )
            )
            # written file parses back through the substrate inbox reader (互逆)
            parsed = [m for m in scan_inbox(env.bridge) if m["seat"] == "principal"]
            assert len(parsed) == 1
            assert parsed[0]["seat"] == "principal"
            assert parsed[0]["topic"] == "mcp-scaffold"
            assert parsed[0]["is_receipt"] is True
            assert parsed[0]["file"] == ack["file"]

            # inbox_poll surfaces the same message through MCP
            polled = _call(await session.call_tool("inbox_poll", {"seat": "principal"}))
            assert polled["messages"] == parsed
            assert polled["skipped"] == 0

            # inbox_read returns the parsed single message
            read = _call(await session.call_tool("inbox_read", {"path": ack["file"]}))
            assert read["title"] == "done"
            assert read["is_receipt"] is True

    anyio.run(go)


def test_inbox_read_rejects_escapes(env):
    outside = env.bridge.parent / "outside.md"
    outside.write_text("secret")

    async def go():
        server = create_server(repo=env.repo, bridge_root=env.bridge)
        async with _open_session(server) as session:
            # absolute path outside any to-<seat>/ mailbox
            res = await session.call_tool("inbox_read", {"path": str(outside)})
            assert res.is_error
            # path traversal from inside a mailbox
            bad = env.bridge / "to-seat_d"
            bad.mkdir()
            res = await session.call_tool("inbox_read", {"path": str(bad / "../../outside.md")})
            assert res.is_error
            # file directly under bridge root (not inside a mailbox)
            stray = env.bridge / "2026-10-06_1200_seat_d-hi.md"
            stray.write_text("hi")
            res = await session.call_tool("inbox_read", {"path": str(stray)})
            assert res.is_error

    anyio.run(go)


def test_stateless_two_fresh_servers_same_result(env):
    _init_registry(env.repo)
    Fabric(env.repo).init()
    Fabric(env.repo).append(
        Event(actor="principal", kind="task", payload={"title": "t1"})
    )

    async def go():
        s1 = create_server(repo=env.repo, bridge_root=env.bridge)
        s2 = create_server(repo=env.repo, bridge_root=env.bridge)
        async with _open_session(s1) as c1, _open_session(s2) as c2:
            a = _call(await c1.call_tool("status", {}))
            b = _call(await c2.call_tool("status", {}))
            assert a == b
            assert a["seats"] == ["principal", "seat_d"]
            assert len(a["recent_events"]) == 1
            assert a["mailbox_depths"] == {}
            write_message(env.bridge, "principal", "ping", "hello")
            # fresh call on either server sees the new file (no caching)
            a2 = _call(await c1.call_tool("status", {}))
            assert a2["mailbox_depths"] == {"to-principal": 1}
            b2 = _call(await c2.call_tool("status", {}))
            assert b2 == a2

    anyio.run(go)


def test_config_requires_env(monkeypatch):
    monkeypatch.delenv("HOLON_REPO", raising=False)
    monkeypatch.delenv("HOLON_BRIDGE_ROOT", raising=False)
    with pytest.raises(ConfigError):
        load_settings()
    monkeypatch.setenv("HOLON_REPO", "/repo")
    monkeypatch.setenv("HOLON_BRIDGE_ROOT", "/bridge")
    s = load_settings()
    assert isinstance(s, Settings)
    # as_posix: the configured root is separator-independent (str() is native)
    assert s.repo_path.as_posix() == "/repo"


def test_inbox_poll_recipient_directory_semantics(env):
    # real fleet layout: directory = recipient, filename = sender
    inbox_seat_d = env.bridge / "to-seat_d"
    inbox_seat_d.mkdir(parents=True)
    (inbox_seat_d / "2026-10-06_1000_seat_a-x.md").write_text("[RECEIPT]\n# from seat_a\n")
    inbox_seat_a = env.bridge / "to-seat_a"
    inbox_seat_a.mkdir()
    (inbox_seat_a / "2026-10-06_1001_seat_d-y.md").write_text("[RECEIPT]\n# from seat_d\n")

    async def go():
        server = create_server(repo=env.repo, bridge_root=env.bridge)
        async with _open_session(server) as session:
            polled = _call(await session.call_tool("inbox_poll", {"seat": "seat_d"}))
            assert len(polled["messages"]) == 1
            assert polled["skipped"] == 0
            assert polled["messages"][0]["file"] == str(
                inbox_seat_d / "2026-10-06_1000_seat_a-x.md"
            )
            assert polled["messages"][0]["seat"] == "seat_a"
            # a file named seat_d-... inside to-seat_a/ is not seat_d's inbox
            other = _call(await session.call_tool("inbox_poll", {"seat": "seat_a"}))
            assert [m["file"] for m in other["messages"]] == [
                str(inbox_seat_a / "2026-10-06_1001_seat_d-y.md")
            ]
            # unknown recipient inbox => empty result, not an error
            empty = _call(await session.call_tool("inbox_poll", {"seat": "nobody"}))
            assert empty == {"messages": [], "skipped": 0}

    anyio.run(go)


def test_inbox_poll_skips_bad_files_without_silence(env):
    # HOLON-011 observation ②: one non-conforming .md must not sink the mailbox
    inbox = env.bridge / "to-seat_d"
    inbox.mkdir(parents=True)
    good = inbox / "2026-10-06_1000_seat_a-x.md"
    good.write_text("[RECEIPT]\n# fine\n")
    (inbox / "2026-10-06_1001_garbage.md").write_text("not-a-mailbox-name")
    (inbox / "notes.md").write_text("# stray note\n")

    async def go():
        server = create_server(repo=env.repo, bridge_root=env.bridge)
        async with _open_session(server) as session:
            polled = _call(await session.call_tool("inbox_poll", {"seat": "seat_d"}))
            assert polled["skipped"] == 2
            assert [m["file"] for m in polled["messages"]] == [str(good)]
            assert polled["messages"][0]["seat"] == "seat_a"

    anyio.run(go)


def test_inbox_read_still_rejects_bad_filenames(env):
    inbox = env.bridge / "to-seat_d"
    inbox.mkdir(parents=True)
    bad = inbox / "garbage.md"
    bad.write_text("x")

    async def go():
        server = create_server(repo=env.repo, bridge_root=env.bridge)
        async with _open_session(server) as session:
            res = await session.call_tool("inbox_read", {"path": str(bad)})
            assert res.is_error

    anyio.run(go)


def test_post_receipt_rejects_malicious_seat(env):
    outside_marker = env.bridge.parent / "evil"

    async def go():
        server = create_server(repo=env.repo, bridge_root=env.bridge)
        async with _open_session(server) as session:
            for bad in ("../evil", "/tmp/evil-abs", "a/b", "..", ".", "seat_d\n", "seat_d\nx"):
                res = await session.call_tool(
                    "post_receipt",
                    {"seat": bad, "topic": "t", "title": "t", "body": "b"},
                )
                assert res.is_error, bad
            # trailing-newline seat must also be rejected at the read face
            res = await session.call_tool("inbox_poll", {"seat": "seat_d\n"})
            assert res.is_error
            # nothing outside the bridge root was created
            import os

            assert not os.path.exists(str(outside_marker))
            assert not os.path.exists("/tmp/evil-abs")
            assert sorted(os.listdir(str(env.bridge))) == []

    anyio.run(go)


def test_post_receipt_same_minute_no_silent_overwrite(env):
    async def go():
        server = create_server(repo=env.repo, bridge_root=env.bridge)
        async with _open_session(server) as session:
            a = _call(
                await session.call_tool(
                    "post_receipt",
                    {"seat": "principal", "topic": "same", "title": "one", "body": "first"},
                )
            )
            b = _call(
                await session.call_tool(
                    "post_receipt",
                    {"seat": "principal", "topic": "same", "title": "two", "body": "second"},
                )
            )
            assert a["file"] != b["file"]
            assert b["file"].removesuffix(".md").endswith("-1")
            fa, fb = a["file"], b["file"]
            import os

            assert os.path.exists(fa) and os.path.exists(fb)
            ca, cb = open(fa).read(), open(fb).read()
            assert "first" in ca and "# one" in ca
            assert "second" in cb and "# two" in cb

    anyio.run(go)


def test_post_receipt_from_seat_roundtrip(env):
    async def go():
        server = create_server(repo=env.repo, bridge_root=env.bridge)
        async with _open_session(server) as session:
            ack = _call(
                await session.call_tool(
                    "post_receipt",
                    {
                        "seat": "seat_d",
                        "topic": "g2-fix",
                        "title": "done",
                        "body": "all green",
                        "from_seat": "seat_a",
                    },
                )
            )
            # recipient directory, sender in filename: seat_a -> seat_d
            # as_posix: the tool returns a native path (backslashes on Windows)
            assert "/to-seat_d/" in Path(ack["file"]).as_posix()
            assert "seat_a-g2-fix" in ack["file"]
            polled = _call(await session.call_tool("inbox_poll", {"seat": "seat_d"}))
            assert len(polled["messages"]) == 1
            assert polled["messages"][0]["seat"] == "seat_a"
            assert polled["messages"][0]["is_receipt"] is True
            scanned = scan_inbox(env.bridge)
            assert scanned[0]["seat"] == "seat_a"

    anyio.run(go)
