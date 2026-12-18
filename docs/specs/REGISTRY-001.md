# REGISTRY-001 — `registry/` directory convention & loader (HOLON-011)

> Status: adopted (v0.1.1). Originates from deviation ① adjudication: the
> registry loader was a shim-private convention; it is now a `holon-core`
> API surface.

## 1. Directory convention

- Layout: `<HOLON_REPO>/registry/<seat>.json` — one JSON file per seat,
  filename = seat name. Files are read in name order.
- The directory is optional; a missing `registry/` means an empty roster
  (no error).

## 2. Loader API (`holon.core.registry`)

- `load_cards(repo_root) -> list[AgentCard]` — reads every
  `registry/*.json`, validates each against the `AgentCard` schema
  (non-empty string `name`; `coupler` ∈ `CouplerType` values, default
  `mailbox`; `capabilities`/`holons` lists of strings; `host`/
  `parent_holon` string-or-null; unknown keys ignored).
- `RegistryError` (subclass of `ValueError`) is raised on invalid JSON or
  any schema violation — bad cards fail loudly, never silently.

## 3. Producer responsibilities

- A **producer** is any party that writes `<seat>.json` files into
  `registry/` (today: manual ops; historically the mcp_server shim).
- Producers MUST: use the seat name as filename, emit schema-valid cards,
  and treat the directory as the single source of truth for the roster —
  consumers (`registry_list`, `card_get`, `status`) read files fresh on
  every call; no caching, no store.
- Producers MUST NOT rely on write-order or atomicity guarantees: card
  files are read whole per file; partial writes may surface as
  `RegistryError` until the write completes.

## 4. Note on naming scope

The filename convention (`<seat>.json`) is a shim-facing convention, not a
security boundary; seat-name validation lives in `holon.mcp_server.server`
(`_SEAT_RE`, `re.fullmatch`) and applies at the tool face.

## 5. Card name vs filename; duplicate behavior

- The `name` field in a card is the **logical name** (the seat's identity
  as registered in a `Registry`); the filename (`<seat>.json`) is only a
  carrier. The loader does not require `name == stem`.
- Current behavior on duplicate logical names across files: cards are
  loaded in filename order, and `Registry.register` overwrites —
  i.e. **the later file (by filename sort) wins**. This is the observed
  behavior, not a designed contract; no duplicate-name error is raised.
  Producers SHOULD keep `name` unique across `registry/*.json`.
