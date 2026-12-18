"""Configuration for holon-mcp — environment variables only, zero hardcoded paths.

- ``HOLON_REPO``: fabric repo path (required)
- ``HOLON_BRIDGE_ROOT``: mailbox root directory (required)
- ``HOLON_MCP_TOKENS``: seat token map (optional; spec MCPSERVER-002-P1 §2.1),
  ``seatA=<token>,seatB=<token>``. Empty/unset ⇒ token auth disabled (loud
  startup warning — see server.create_server). Malformed ⇒ ``ConfigError``:
  a misconfigured auth boundary must never silently degrade into "auth off".
"""
from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

ENV_TOKENS = "HOLON_MCP_TOKENS"

# Same charset as the tool-level seat guard (server.py): filesystem-safe names
# across couplers. Duplicated here because config must not import server code.
SEAT_NAME_RE = re.compile(r"[A-Za-z0-9._-]+")

# Below this, a "token" matches common substrings and over-redacts the world.
MIN_TOKEN_LEN = 8


class ConfigError(ValueError):
    """Raised when required configuration is missing or malformed."""


@dataclass(frozen=True)
class Settings:
    """Immutable view of the two required roots + the seat token map."""

    repo_path: Path
    bridge_root: Path
    tokens: Mapping[str, str] = field(default_factory=dict)

    @property
    def auth_enabled(self) -> bool:
        """True iff seat tokens are configured (auth middleware active)."""
        return bool(self.tokens)


def parse_tokens(raw: str | None) -> dict[str, str]:
    """Parse ``seatA=<token>,seatB=<token>`` into a seat→token map.

    - empty/unset input ⇒ ``{}`` (auth disabled — Q2: warning, not hard fail)
    - whitespace around seats/tokens/commas is tolerated (stripped)
    - malformed entries, short tokens, duplicate seats, or one token value
      shared by two seats (ambiguous identity) all raise ``ConfigError``
    - error messages name seats, never token values
    """
    if raw is None or not raw.strip():
        return {}
    tokens: dict[str, str] = {}
    seat_of: dict[str, str] = {}  # token value → seat (reverse uniqueness)
    for segment in raw.split(","):
        segment = segment.strip()
        if not segment:
            continue
        if "=" not in segment:
            raise ConfigError(
                f"{ENV_TOKENS}: malformed entry (expected seat=token): {segment!r}"
            )
        seat, _, token = segment.partition("=")
        seat, token = seat.strip(), token.strip()
        if SEAT_NAME_RE.fullmatch(seat) is None or seat in (".", ".."):
            raise ConfigError(f"{ENV_TOKENS}: invalid seat name: {seat!r}")
        if len(token) < MIN_TOKEN_LEN:
            raise ConfigError(
                f"{ENV_TOKENS}: token for seat {seat!r} shorter than {MIN_TOKEN_LEN} chars"
            )
        if seat in tokens:
            raise ConfigError(f"{ENV_TOKENS}: duplicate seat {seat!r}")
        if token in seat_of:
            raise ConfigError(
                f"{ENV_TOKENS}: one token value shared by seats {seat_of[token]!r} and {seat!r}"
            )
        tokens[seat] = token
        seat_of[token] = seat
    return tokens


def load_settings(
    repo: str | Path | None = None,
    bridge_root: str | Path | None = None,
    tokens_raw: str | None = None,
) -> Settings:
    """Resolve settings from arguments or the environment.

    (HOLON_REPO / HOLON_BRIDGE_ROOT / HOLON_MCP_TOKENS; explicit ``tokens_raw``
    overrides the env for tests.)
    """
    repo = repo or os.environ.get("HOLON_REPO")
    bridge = bridge_root or os.environ.get("HOLON_BRIDGE_ROOT")
    raw_tokens = tokens_raw if tokens_raw is not None else os.environ.get(ENV_TOKENS)
    missing = [
        name
        for name, value in (("HOLON_REPO", repo), ("HOLON_BRIDGE_ROOT", bridge))
        if not value
    ]
    if missing:
        raise ConfigError(f"missing required environment variable(s): {', '.join(missing)}")
    return Settings(
        repo_path=Path(repo).expanduser(),
        bridge_root=Path(bridge).expanduser(),
        tokens=parse_tokens(raw_tokens),
    )
