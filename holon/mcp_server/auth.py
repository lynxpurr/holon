"""Seat-token authN middleware for holon-mcp (spec: MCPSERVER-002-P1 §2.1).

- **Q1 (resolved): bearer token rides the ``Authorization`` header** —
  transport-level, matches gateway habits. On stdio there are no headers,
  so with auth enabled a stdio client cannot authenticate (by design: an
  authenticated boundary over a header-less pipe would be theater).
- **Q2 (resolved): ``HOLON_MCP_TOKENS`` unset/empty ⇒ auth disabled + loud
  startup warning** (dogfood-safe back-compat, see server.create_server);
  malformed config hard-fails at load (see config.parse_tokens).

Rejections are 401-shaped **tool** errors (``isError=True`` CallToolResult),
not JSON-RPC protocol errors, so the calling model reads an auth failure the
same way it reads any other tool failure — and the message never echoes any
token material (§2.3 redaction holds on the auth path too).
"""
from __future__ import annotations

import hmac
import logging
from collections.abc import Mapping
from typing import Any

from mcp.types import CallToolResult

from .config import Settings
from .redact import redact_result
from .telemetry_bridge import record_tool_call_span

logger = logging.getLogger("holon.mcp_server.auth")

BEARER_SCHEME = "bearer"
UNAUTHORIZED_MESSAGE = (
    "401 Unauthorized: missing, malformed, or unknown bearer token "
    "(send Authorization: Bearer <token>; seat tokens live server-side "
    "in HOLON_MCP_TOKENS)"
)


def _request_headers(ctx: Any) -> Mapping[str, str] | None:
    """Headers on the transport request, when the transport carries them.

    Same accessor the high-level Context uses: HTTP transports attach the
    request object; stdio/memory transports have none (→ ``None``).
    """
    return getattr(ctx.request, "headers", None)


def _bearer_token(headers: Mapping[str, str] | None) -> str | None:
    """Extract the bearer credential from request headers, if any."""
    if not headers:
        return None
    value = headers.get("authorization") or headers.get("Authorization")
    if not value:
        return None
    parts = value.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != BEARER_SCHEME:
        return None
    return parts[1].strip()


def seat_for_token(settings: Settings, token: str | None) -> str | None:
    """Resolve a bearer token to a seat identity; ``None`` ⇒ reject.

    Constant-time compares, and the loop walks the whole map (no
    early-exit oracle on how many seats are configured).
    """
    if token is None:
        return None
    seat: str | None = None
    for name, configured in settings.tokens.items():
        if hmac.compare_digest(token.encode(), configured.encode()):
            seat = name
    return seat


def unauthorized_result() -> dict[str, Any]:
    """The 401-shaped tool error (contains no token material)."""
    return CallToolResult(
        content=[{"type": "text", "text": UNAUTHORIZED_MESSAGE}], isError=True
    ).model_dump(by_alias=True, exclude_none=True)


class SeatTokenMiddleware:
    """ServerMiddleware gating every ``tools/call`` behind seat tokens.

    Non-``tools/call`` methods (initialize, tools/list, ping) pass through:
    the boundary protects tool *execution*, and clients must be able to see
    the tool surface before they can be expected to authenticate to it.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def __call__(self, ctx: Any, call_next: Any) -> Any:
        if not self._settings.auth_enabled or ctx.method != "tools/call":
            return await call_next(ctx)

        tool = (ctx.params or {}).get("name", "unknown")
        seat = seat_for_token(self._settings, _bearer_token(_request_headers(ctx)))
        if seat is None:
            logger.warning("tools/call rejected: unauthorized (tool=%s)", tool)
            return unauthorized_result()

        ok = True
        try:
            # tool failures arrive here already shaped as error results
            # (the SDK wraps ToolError inside the chain) — both paths get
            # swept by the §2.3 redaction contract before they leave.
            return redact_result(await call_next(ctx), self._settings.tokens)
        except Exception:
            ok = False
            raise
        finally:
            record_tool_call_span(self._settings.repo_path, tool=tool, seat=seat, ok=ok)
