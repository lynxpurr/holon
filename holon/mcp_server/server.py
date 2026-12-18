"""holon-mcp server — pure stateless shim (spec: MCPSERVER-001).

Every tool is a 1:1 mapping onto existing holon.core / holon.substrate functions.
No business state is held here: source of truth = fabric files + mailbox files.
Server restart ⇒ zero state recovery.

Registry cards are loaded via ``holon.core.registry.load_cards`` from
``<HOLON_REPO>/registry/<seat>.json`` files — file semantics, no store.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from holon.core.registry import Registry, card_key, card_to_dict, load_deck
from holon.substrate.fabric import Fabric
from holon.substrate.inbox import scan_message, write_message

from .auth import SeatTokenMiddleware
from .config import ENV_TOKENS, Settings, load_settings

logger = logging.getLogger("holon.mcp_server")

RECEIPT_EVENTS_SHOWN = 10
# fullmatch (not `$`-anchored search): a trailing newline in a seat name
# would otherwise pass and pollute the to-<seat>\n/ namespace.
_SEAT_RE = re.compile(r"[A-Za-z0-9._-]+")


@dataclass(frozen=True)
class McpServerBundle:
    """Server + the settings it was built with (settings are immutable; no other state)."""

    server: MCPServer
    settings: Settings


def _load_registry(settings: Settings) -> Registry:
    """Read the full deck (agent cards + governance seeds) from the fabric repo."""
    return load_deck(settings.repo_path)


def _validated_mailbox_path(settings: Settings, raw: str | Path) -> Path:
    """Whitelist: only files inside a to-<seat>/ directory under the bridge root."""
    root = settings.bridge_root.resolve()
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    if root not in resolved.parents:
        raise ValueError(f"path escapes bridge root: {raw}")
    if resolved.parent.name.startswith("to-") is False or resolved.parent.parent != root:
        raise ValueError(f"path is not inside a to-<seat>/ mailbox: {raw}")
    return resolved


def create_server(
    repo: str | Path | None = None, bridge_root: str | Path | None = None
) -> MCPServer:
    """Build a fresh, stateless holon-mcp MCPServer instance."""
    settings = load_settings(repo=repo, bridge_root=bridge_root)
    if settings.auth_enabled:
        # seat names only — token values never reach the log (spec §2.3)
        logger.info(
            "MCP token auth enabled for %d seat(s): %s",
            len(settings.tokens),
            ", ".join(sorted(settings.tokens)),
        )
    else:
        logger.warning(
            "%s unset/empty — MCP token auth DISABLED, all tools open "
            "(local-dev back-compat; set seat=token pairs to enable the "
            "credential boundary)",
            ENV_TOKENS,
        )
    server: MCPServer = MCPServer(
        name="holon-mcp",
        version="0.1.0",
        instructions=(
            "Holon MCP shim: registry / inbox / receipts over the local fabric. "
            "Tool calls require a seat bearer token (Authorization header) "
            "when HOLON_MCP_TOKENS is configured server-side."
        ),
        middleware=[SeatTokenMiddleware(settings)],
    )

    @server.tool()
    def registry_list() -> list[dict[str, object]]:
        """List all registered cards (agent / human / team) from the fabric repo registry."""
        return [card_to_dict(c) for c in _load_registry(settings).all()]

    @server.tool()
    def card_get(seat: str) -> dict[str, object]:
        """Get one card by seat name / card id (agent / human / team)."""
        return card_to_dict(_load_registry(settings).get(seat))

    @server.tool()
    def inbox_poll(seat: str) -> dict[str, object]:
        """Scan the recipient inbox to-<seat>/ under the bridge root.

        Fleet convention: directory name = recipient, filename seat = sender.
        Per-file tolerance: a non-conforming ``.md`` file is skipped, not
        fatal — it is counted in the returned ``skipped`` field so bad drops
        are never silent. Returns ``{"messages": [...], "skipped": int}``.
        """
        if not _SEAT_RE.fullmatch(seat):
            raise ValueError(f"invalid seat name: {seat!r}")
        inbox = settings.bridge_root / f"to-{seat}"
        messages: list[dict[str, object]] = []
        skipped = 0
        if inbox.is_dir():
            for path in sorted(inbox.glob("*.md")):
                try:
                    messages.append(scan_message(path))
                except ValueError:
                    skipped += 1
        return {"messages": messages, "skipped": skipped}

    @server.tool()
    def inbox_read(path: str) -> dict[str, object]:
        """Read one mailbox message (whitelisted to to-<seat>/ directories only)."""
        return scan_message(_validated_mailbox_path(settings, path))

    @server.tool()
    def post_receipt(
        seat: str, topic: str, title: str, body: str, from_seat: str | None = None
    ) -> dict[str, object]:
        """Write one [RECEIPT] message into to-<seat>/ using the inbox naming convention."""
        if not _SEAT_RE.fullmatch(seat) or seat in (".", ".."):
            raise ValueError(f"invalid seat name: {seat!r}")
        if from_seat is not None and (
            _SEAT_RE.fullmatch(from_seat) is None or from_seat in (".", "..")
        ):
            raise ValueError(f"invalid from_seat name: {from_seat!r}")
        # write-face guard (aligned with the read-face whitelist): reject before any mkdir
        root = settings.bridge_root.resolve()
        target_dir = (root / f"to-{seat}").resolve()
        if root not in target_dir.parents:
            raise ValueError(f"target escapes bridge root: {seat!r}")
        path = write_message(
            settings.bridge_root,
            seat,
            topic,
            f"# {title}\n\n{body}",
            is_receipt=True,
            from_seat=from_seat,
        )
        return {"file": str(path), "seat": seat, "topic": topic, "title": title}

    @server.tool()
    def status() -> dict[str, object]:
        """Registry summary + last N fabric events + per-mailbox depth."""
        reg = _load_registry(settings)
        seats = [card_key(c) for c in reg.all()]
        events: list[dict[str, object]] = []
        if (settings.repo_path / "events").is_dir():
            all_events = Fabric(settings.repo_path).read_since(
                "0000-01-01T00:00:00+00:00"
            )
            events = [
                {"id": e.id, "ts": e.ts, "kind": e.kind, "actor": e.actor}
                for e in all_events[-RECEIPT_EVENTS_SHOWN:]
            ]
        mailboxes = {
            d.name: len(list(d.glob("*.md")))
            for d in sorted(settings.bridge_root.glob("to-*"))
            if d.is_dir()
        } if settings.bridge_root.is_dir() else {}
        return {
            "seats": seats,
            "seat_count": len(seats),
            "recent_events": events,
            "mailbox_depths": mailboxes,
        }

    return server
