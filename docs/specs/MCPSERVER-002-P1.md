# SPEC: MCPSERVER-002-P1 — holon-mcp credential boundary, phase 1 (seat-scoped tokens)

> Status: v1 implemented (2026-10-10, seat_a) · milestone: v0.2 增量批（一周完工令内）
> · design input: 早期内部架构评审（未公开）
> Phase line: **P1 = authN/authZ on the existing stateless shim. LLM/provider proxying + fleet
> gateway migration = P2, explicitly out.**

## 1. Goal

Make holon-mcp the *shape* of a credential boundary now, so members never learn habits of carrying
secrets: seat-scoped tokens authenticate every MCP call; any server-side credential material lives
only in server config/env and never appears in tool responses or events.

## 2. Scope (P1)

1. **Token auth on the MCP server** (`holon/mcp_server/`):
   - Config: static seat→token map (env `HOLON_MCP_TOKENS`), e.g. `seatA=<token>,seatB=<token>`;
     empty/unset ⇒ **auth disabled + loud startup warning** (back-compat with local dev, visible
     in logs). Malformed config hard-fails (`ConfigError`) — never a silent degrade into "off".
   - Validation middleware on all 6 existing tools: `Authorization: Bearer <token>` → resolves to
     a seat identity; unauthenticated ⇒ 401-shaped **tool** error (`isError=True` result, so the
     calling model reads it like any tool failure — and it never echoes token material).
2. **Seat identity propagation**: authenticated seat id rides the existing telemetry hooks —
   one OTLP/JSON span per authenticated tool call under the OTEL-001 gate/state
   (`HOLON_OTEL_ENABLED`, `<repo>/registry/telemetry/exports/`), carrying
   `gen_ai.agent.name` = authenticated seat. Active only when both features are enabled.
3. **Secret hygiene contract** (test-enforced):
   - Tool responses and error messages pass a redaction sweep — no configured token or any
     `*_KEY`/`*_TOKEN` env value (≥8 chars) appears in any response payload; masked as
     `[REDACTED]`.
4. **Docs**: README section "credential boundary (P1)" — the pattern statement (credentials stay
   server-side; members hold scoped tokens) + P2 roadmap pointer.

## 3. Non-goals (P2+, out)

- Proxying LLM/provider traffic; Higress-class gatewaying
- Short-lived/minted tokens & rotation (static map first)
- Token issuance via registry/fabric identity ceremony
- Client-side token management tooling
- Shipping tool-call spans to `HOLON_OTEL_ENDPOINT` (they land in the exports dir in P1)

## 4. Open questions — RESOLVED

- **Q1: token transport** → **`Authorization: Bearer` header** (implemented; recommendation
  taken). Transport-level, matches gateway habits. Corollary: stdio carries no headers, so with
  auth enabled stdio clients cannot authenticate — by design.
- **Q2: auth default when unset** → **disabled-with-loud-warning** (implemented; recommendation
  taken). Dogfood safety until fleet cutover; malformed config still hard-fails.

## 5. Acceptance checklist (dispatcher-verified)

- [x] pytest: with tokens configured — valid bearer resolves seat, wrong/missing bearer rejected
      (`tests/test_mcp_server_auth.py::test_valid_bearer_resolves_seat_and_wrong_missing_rejected`)
- [x] pytest: unset config ⇒ server starts, warning logged, tools open (documented back-compat)
      (`test_unset_tokens_server_starts_warns_tools_open`)
- [x] pytest: redaction sweep — seeded fake secrets never appear in any tool response/error
      (`test_redaction_sweep_secrets_never_in_any_response`)
- [x] pytest: seat id propagates to telemetry span attribute when telemetry enabled
      (`test_seat_propagates_to_telemetry_span_attribute`)
- [x] smoke (worktree): manual bearer call against running server; 401 without token
      (streamable-http run, see PR body)
- [x] `docs/specs/MCPSERVER-002-P1.md` merged; README updated with P1/P2 split

## 6. Gates & rollback

- G1 → fix → G2 (seat_d batch 10-11). Rollback: middleware + config section; revert removes.

## 7. Implementation notes (as landed)

- `holon/mcp_server/config.py` — `HOLON_MCP_TOKENS` parsing (`parse_tokens`): whitespace
  tolerance, seat-name regex (shared charset with the tool-level seat guard), min token length 8,
  duplicate seat / shared-token-value rejection; error messages name seats, never token values.
- `holon/mcp_server/auth.py` — `SeatTokenMiddleware` (SDK `ServerMiddleware`): gates
  `tools/call` only (`initialize`/`tools/list` stay open — clients must see the surface before
  authenticating to it); constant-time token compare over the whole map; 401 result carries no
  token material; every outgoing `tools/call` result (success or error-shaped) is swept by the
  redaction contract; one telemetry span per authenticated call (rejected calls leave no span —
  no seat identity to record).
- `holon/mcp_server/redact.py` — secret collection (tokens + `*_KEY`/`*_TOKEN` env values ≥8
  chars) and deep masking of wire results.
- `holon/mcp_server/telemetry_bridge.py` — OTLP/JSON span per authenticated tool call
  (`gen_ai.agent.name`, `gen_ai.operation.name=mcp.tool`, `holon.tool.name`, `holon.mcp.auth`);
  reuses OTEL-001's `enabled()` gate, `otlp_request()` envelope, and exports dir; never raises
  (telemetry failure must not sink a tool call).
- Server-side logs are out of the §2.3 contract's scope (it covers client-visible
  responses/errors); the SDK may log tool exception tracebacks server-side.
