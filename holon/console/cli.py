"""holon console — `holon status` / `holon telemetry export` / `holon registry` / `holon station run` / `holon station status`."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Annotated

import typer

from holon import __version__
from holon.core.registry import (
    Card,
    RegistryError,
    card_key,
    card_kind,
    card_to_dict,
    dispatch_blockers,
    load_deck,
)

app = typer.Typer(help="Holon — a holonic multi-agent governance harness.")
telemetry_app = typer.Typer(help="OTel telemetry export (OTEL-001, v0.2 slice A).")
app.add_typer(telemetry_app, name="telemetry")
registry_app = typer.Typer(
    help="Registry deck: agent / human / team cards (governance as data)."
)
app.add_typer(registry_app, name="registry")

station_app = typer.Typer(help="Per-seat station watcher — wake lines (WAKEGRID-001, v0.2 slice B).")
app.add_typer(station_app, name="station")

dualrun_app = typer.Typer(
    help="Dual-run accounting harness — L1 bridge ↔ fabric diff (DUALLANE-001)."
)
app.add_typer(dualrun_app, name="dualrun")

RepoArg = Annotated[
    Path,
    typer.Option(
        "--repo",
        help="Fabric repo root holding registry/ (defaults to the current directory).",
    ),
]


def _summary(card: Card) -> str:
    kind = card_kind(card)
    if kind == "agent":
        return f"{card.coupler.value} @ {card.host or '-'}"
    if kind == "human":
        return f"{card.display_name} (tier {card.authority_tier})"
    veto = card.voting.veto_window_hours
    return f"{card.display_name} — quorum {card.voting.quorum}" + (
        f", veto {veto}h" if veto else ""
    )


@app.command()
def version() -> None:
    typer.echo(f"holon {__version__}")


@app.command()
def status() -> None:
    """Show the whole organization (v0.1 stub)."""
    typer.echo("holon status: fabric not yet initialized (v0.1 scaffold)")


@telemetry_app.command("export")
def telemetry_export(
    since: str = typer.Option(
        "", "--since", help="Export events after this event id or ISO8601 ts (default: all)."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Print span/trace counts; write nothing."
    ),
    endpoint: str = typer.Option(
        "",
        "--endpoint",
        help="OTLP/JSON HTTP endpoint (default: HOLON_OTEL_ENDPOINT; none ⇒ export file).",
    ),
    repo: str = typer.Option(
        "", "--repo", help="Fabric repo path (default: HOLON_REPO)."
    ),
) -> None:
    """Batch-export fabric events as OpenTelemetry spans (OTLP/JSON).

    Gated by HOLON_OTEL_ENABLED (default off: exporter no-ops, dry-run stays
    available). Offline-safe: endpoint down ⇒ buffer to file, exit 0.
    """
    repo = repo or os.environ.get("HOLON_REPO", "")
    if not repo:
        typer.secho(
            "error: no fabric repo given (--repo or HOLON_REPO)", fg=typer.colors.RED
        )
        raise typer.Exit(code=2)
    if not os.path.isdir(repo):
        typer.secho(f"error: fabric repo not found: {repo}", fg=typer.colors.RED)
        raise typer.Exit(code=2)

    # Lazy imports: CLI startup and `holon --help` stay free of telemetry code.
    from holon.substrate.fabric import Fabric
    from holon.telemetry import exporter

    try:
        result = exporter.export(
            Fabric(repo), since=since or None, dry_run=dry_run, endpoint=endpoint or None
        )
    except ValueError as exc:  # SubstrateError (unknown event id, bad ts, …)
        typer.secho(f"error: {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=2) from exc

    typer.echo(result.summary())
    if result.buffered:
        raise typer.Exit(code=0)  # offline path is non-fatal by design


@registry_app.command("list")
def registry_list(repo: RepoArg = Path(".")) -> None:
    """List all cards in the registry deck (agent / human / team)."""
    cards = sorted(load_deck(repo).all(), key=card_key)
    if not cards:
        typer.echo("registry deck is empty (no registry/ cards found)")
        return
    pad = max(len(card_key(c)) for c in cards)
    for card in cards:
        typer.echo(f"{card_kind(card):<6} {card_key(card):<{pad}}  {_summary(card)}")


@registry_app.command("get")
def registry_get(card_id: str, repo: RepoArg = Path(".")) -> None:
    """Show one card as JSON, by seat name / card id (agent / human / team)."""
    reg = load_deck(repo)
    try:
        card = reg.get(card_id)
    except KeyError as e:
        typer.echo(str(e.args[0]), err=True)
        raise typer.Exit(1) from None
    typer.echo(json.dumps(card_to_dict(card), indent=2, ensure_ascii=False))


@registry_app.command("validate")
def registry_validate(repo: RepoArg = Path(".")) -> None:
    """Validate the deck: per-file schema + coherence (unique ids, refs resolve)."""
    try:
        reg = load_deck(repo)
    except RegistryError as e:
        typer.echo(f"registry validate: FAILED — {e}", err=True)
        raise typer.Exit(1) from None
    counts: dict[str, int] = {}
    for card in reg.all():
        counts[card_kind(card)] = counts.get(card_kind(card), 0) + 1
    summary = ", ".join(f"{n} {k}" for k, n in sorted(counts.items()))
    typer.echo(f"registry validate: OK — {summary} card(s)")


@registry_app.command("dispatch-check")
def registry_dispatch_check(repo: RepoArg = Path(".")) -> None:
    """Refuse dispatch for seats with no pinned `model`.

    Fail-closed view of the deck: every agent card on a dispatching coupler
    (api / cli) must name its `model`. file / mailbox seats are waived — they
    address a transport, not a model. Exits non-zero when any seat would be
    refused, so a rotation round cannot start against an unpinned row.
    """
    try:
        reg = load_deck(repo)
    except RegistryError as e:
        typer.echo(f"registry dispatch-check: FAILED — {e}", err=True)
        raise typer.Exit(1) from None
    blockers = dispatch_blockers(sorted(reg.all(), key=card_key))
    if blockers:
        typer.echo(f"registry dispatch-check: REFUSED — {len(blockers)} unpinned seat(s)", err=True)
        for line in blockers:
            typer.echo(f"  - {line}", err=True)
        raise typer.Exit(1)
    typer.echo("registry dispatch-check: OK — every dispatchable seat has a pinned model")


@station_app.command("run")
def station_run(
    seat: str = typer.Option(..., "--seat", help="Seat id whose `to:` queue this station watches."),
    fabric: str = typer.Option(
        "", "--fabric", help="Fabric repo path (default: HOLON_REPO)."
    ),
    interval: str = typer.Option(
        "30s", "--interval", help="Poll interval: 30s, 500ms, 2m, 1h, or bare seconds."
    ),
    once: bool = typer.Option(
        False, "--once", help="Run a single sweep and exit 0 (cron-composable)."
    ),
    watch: Path | None = typer.Option(
        None,
        "--watch",
        help="Wake sentinel dir (optional cache; `<event-id>.wake` files hint poll-now).",
    ),
    cursor_root: Path | None = typer.Option(
        None,
        "--cursor-root",
        help="Cursor state root (default: the fabric root; registry/station/ under it).",
    ),
    escalate: str = typer.Option(
        "auto",
        "--escalate",
        help=(
            "WAKEGRID-002 escalation mode: auto (post governed escalation events to "
            "the fabric) | dry (print plans only) | off (pure WAKEGRID-001 hook)."
        ),
    ),
    no_autopost: bool = typer.Option(
        False,
        "--no-autopost",
        help="Force pure WAKEGRID-001 hook behavior (same as --escalate=off).",
    ),
) -> None:
    """Poll the fabric for `to:<seat>` events; print WAKE/ESCALATE lines to stdout.

    Wake = cache, poll = correctness: losing every sentinel changes nothing —
    the interval poll still delivers. Compose downstream as
    `holon station run ... | while read -r line; do ...; done`.

    WAKEGRID-002: when registry/station/<seat>/escalation.json exists, an
    overdue unclaimed post additionally posts a governed escalation event
    (auto; ESCALATION lines) or prints a plan (dry; ESCALATE-PLAN lines).
    --no-autopost restores the pure-hook behavior; without the config file
    nothing changes (zero behavior change by default).
    """
    repo = fabric or os.environ.get("HOLON_REPO", "")
    if not repo:
        typer.secho("error: no fabric repo given (--fabric or HOLON_REPO)", fg=typer.colors.RED)
        raise typer.Exit(code=2)
    if not os.path.isdir(repo):
        typer.secho(f"error: fabric repo not found: {repo}", fg=typer.colors.RED)
        raise typer.Exit(code=2)

    # Lazy imports: CLI startup and `holon --help` stay free of station code.
    from holon.station.runner import Station, StationError, parse_interval
    from holon.substrate.fabric import Fabric

    try:
        seconds = parse_interval(interval)
    except StationError as exc:
        raise typer.BadParameter(str(exc), param_hint="--interval") from exc

    mode = "off" if no_autopost else escalate
    try:
        station = Station(
            Fabric(repo),
            seat,
            cursor_root if cursor_root is not None else repo,
            escalate_mode=mode,
        )
    except StationError as exc:
        raise typer.BadParameter(str(exc), param_hint="--escalate") from exc
    try:
        station.run(seconds, once=once, watch_dir=watch)
    except KeyboardInterrupt:
        return  # Ctrl-C: quiet, clean exit (pipeline-friendly)


@station_app.command("status")
def station_status(
    seat: str = typer.Option(..., "--seat", help="Seat id whose station runtime state is summarized."),
    fabric: str = typer.Option(
        "", "--fabric", help="Fabric repo path (default: HOLON_REPO)."
    ),
    cursor_root: Path | None = typer.Option(
        None,
        "--cursor-root",
        help="Cursor state root (default: the fabric root; registry/station/ under it).",
    ),
) -> None:
    """Print a read-only runtime summary of one seat's station.

    Strictly zero writes — cursor, fabric and station state files are only
    ever read (safe to run against a live station). Reports the seat, the
    cursor (last acked event id), the escalated count, and the WAKEGRID-002
    escalation chain head + after_s (a pure WAKEGRID-001 hook placeholder
    when unconfigured). A fresh seat (never run) reports cursor none /
    escalated 0; corrupt state fails loud (exit 2), never silently swallowed.
    """
    repo = fabric or os.environ.get("HOLON_REPO", "")
    if not repo:
        typer.secho(
            "error: no fabric repo given (--fabric or HOLON_REPO)", fg=typer.colors.RED
        )
        raise typer.Exit(code=2)
    if not os.path.isdir(repo):
        typer.secho(f"error: fabric repo not found: {repo}", fg=typer.colors.RED)
        raise typer.Exit(code=2)

    # Lazy imports: CLI startup and `holon --help` stay free of station code.
    # Reuse Station's own parsers (_load_state / _load_escalation_config)
    # for both state and path resolution — no logic is re-implemented here.
    from holon.station.runner import Station, StationError
    from holon.substrate.fabric import Fabric

    try:
        station = Station(
            Fabric(repo), seat, cursor_root if cursor_root is not None else repo
        )
        state = station._load_state()
        cfg = station._load_escalation_config()
    except StationError as exc:  # corrupt cursor / escalation config, bad seat
        typer.secho(f"error: {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=2) from exc

    typer.echo(f"seat: {state['seat']}")
    typer.echo(f"cursor: {state['cursor'] if state['cursor'] is not None else 'none'}")
    typer.echo(f"escalated: {len(state['escalated'])}")
    if cfg is None:
        typer.echo("escalation: pure WAKEGRID-001 hook (no chain configured)")
    else:
        typer.echo(f"escalation: {cfg['chain']} (after_s: {cfg['after_s']})")


@dualrun_app.command("mirror")
def dualrun_mirror(
    bridge: Path = typer.Option(
        ...,
        "--bridge",
        help="L1 bridge root containing to-<seat>/ dirs (read-only: never written).",
    ),
    fabric: str = typer.Option("", "--fabric", help="Fabric repo path (default: HOLON_REPO)."),
    pattern: str | None = typer.Option(
        None,
        "--pattern",
        help=(
            "Traffic-class glob on bridge-relative posix paths (e.g. 'to-seat_c/20*'). "
            "Default: 'to-*/*'. Mutually exclusive with --rolling-months."
        ),
    ),
    rolling_months: int | None = typer.Option(
        None,
        "--rolling-months",
        help=(
            "Mirror the trailing N calendar months (computed from the wall clock at "
            "each sweep) instead of a literal --pattern. N <= 0 is an error (exit 2). "
            "Mutually exclusive with --pattern."
        ),
    ),
    interval: str = typer.Option(
        "30s", "--interval", help="Poll interval: 30s, 500ms, 2m, 1h, or bare seconds."
    ),
    once: bool = typer.Option(
        False, "--once", help="Run a single sweep and exit 0 (cron-composable)."
    ),
    settle: float = typer.Option(
        2.0,
        "--settle",
        help="Seconds a new bridge file must age before mirroring (mid-write guard).",
    ),
    stability: float = typer.Option(
        2.0,
        "--stability",
        help=(
            "Seconds between the two hashes of the stability guard before "
            "anchoring a new file (0 disables; negative is an error; "
            "unstable files are deferred)."
        ),
    ),
    revision_reanchor: bool = typer.Option(
        False,
        "--revision-reanchor",
        help=(
            "STALE-DRIFT-001 option A (opt-in): re-anchor a bridge file whose "
            "content changed after anchoring, appending a revision event that "
            "cites the superseded anchor, instead of refusing forever. Default "
            "off — refusal stays the default."
        ),
    ),
    max_revisions: int | None = typer.Option(
        None,
        "--max-revisions",
        help=(
            "With --revision-reanchor: refuse to re-anchor a path that already "
            "has this many anchors (omit for unlimited)."
        ),
    ),
) -> None:
    """Mirror L1 bridge files onto the fabric as bridge-mirror events (idempotent).

    Zero-disruption: the bridge root is only ever stat-ed and read — never
    written. Fabric is the dedup ledger: re-run mirrors nothing. Emits one
    `MIRROR <bridge-id> <event-id>` line per mirrored file (station stdout
    contract), a `deferred-unstable <bridge-id>` line per file whose content
    moved inside the stability window (anchored on a later sweep instead),
    then a `sweep:` summary line per sweep.

    Window selection is either a literal `--pattern` glob or a rolling
    `--rolling-months N` calendar window (trailing N months, computed from
    the wall clock at each sweep). The two are mutually exclusive: giving
    both, or N <= 0, exits 2 (fail loud, never a silent empty window).
    """
    if rolling_months is not None and pattern is not None:
        typer.secho(
            "error: --rolling-months and --pattern are mutually exclusive",
            fg=typer.colors.RED,
        )
        raise typer.Exit(code=2)
    if rolling_months is not None and rolling_months <= 0:
        typer.secho(
            f"error: rolling-months must be >= 1 (got {rolling_months})",
            fg=typer.colors.RED,
        )
        raise typer.Exit(code=2)

    repo = fabric or os.environ.get("HOLON_REPO", "")
    if not repo:
        typer.secho(
            "error: no fabric repo given (--fabric or HOLON_REPO)", fg=typer.colors.RED
        )
        raise typer.Exit(code=2)
    if not os.path.isdir(repo):
        typer.secho(f"error: fabric repo not found: {repo}", fg=typer.colors.RED)
        raise typer.Exit(code=2)

    # Lazy imports: CLI startup and `holon --help` stay free of dualrun code.
    from holon.dualrun.mirror import DEFAULT_PATTERN, BridgeMirror, DualrunError
    from holon.station.runner import StationError, parse_interval
    from holon.substrate.fabric import Fabric

    try:
        seconds = parse_interval(interval)
    except StationError as exc:
        raise typer.BadParameter(str(exc), param_hint="--interval") from exc

    try:
        mirror = BridgeMirror(
            Fabric(repo),
            bridge,
            pattern=pattern if pattern is not None else DEFAULT_PATTERN,
            rolling_months_n=rolling_months,
            settle=settle,
            stability=stability,
            revision_reanchor=revision_reanchor,
            max_revisions=max_revisions,
        )
    except DualrunError as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=2) from exc
    try:
        mirror.run(seconds, once=once)
    except (KeyboardInterrupt, DualrunError) as exc:
        if isinstance(exc, DualrunError):
            typer.secho(f"error: {exc}", fg=typer.colors.RED)
            raise typer.Exit(code=2) from exc
        return  # Ctrl-C: quiet, clean exit (pipeline-friendly)


@dualrun_app.command("reconcile")
def dualrun_reconcile(
    bridge: Path = typer.Option(
        ...,
        "--bridge",
        help="L1 bridge root containing to-<seat>/ dirs (read-only: never written).",
    ),
    fabric: str = typer.Option("", "--fabric", help="Fabric repo path (default: HOLON_REPO)."),
    pattern: str = typer.Option(
        "to-*/*",
        "--pattern",
        help="Traffic-class glob on bridge-relative posix paths (e.g. 'to-seat_c/20*').",
    ),
    date: str = typer.Option(
        "", "--date", help="Report date YYYY-MM-DD (default: today UTC)."
    ),
    strict: bool = typer.Option(
        False,
        "--strict",
        help="Exit 1 when any mismatch class is non-zero (EOD cron gate).",
    ),
) -> None:
    """Diff bridge files vs mirror events for a day window; write the EOD report.

    Human table to stdout; machine JSON to
    <fabric>/registry/dualrun/report-YYYY-MM-DD.json (runtime state).
    Mismatch classes: BRIDGE_ONLY (missed mirror), FABRIC_ONLY (phantom
    event), HASH_MISMATCH (category ``content_change``: bridge file and its
    fabric anchor both exist but the content differs from the latest anchor).
    """
    repo = fabric or os.environ.get("HOLON_REPO", "")
    if not repo:
        typer.secho(
            "error: no fabric repo given (--fabric or HOLON_REPO)", fg=typer.colors.RED
        )
        raise typer.Exit(code=2)
    if not os.path.isdir(repo):
        typer.secho(f"error: fabric repo not found: {repo}", fg=typer.colors.RED)
        raise typer.Exit(code=2)

    # Lazy imports: CLI startup and `holon --help` stay free of dualrun code.
    from holon.dualrun.reconcile import Reconciler, ReconcileError
    from holon.substrate.fabric import Fabric

    try:
        report = Reconciler(bridge, Fabric(repo), pattern=pattern).reconcile(
            date or None
        )
    except ReconcileError as exc:
        typer.secho(f"error: {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=2) from exc

    typer.echo(report.render_table())
    typer.echo(
        f"  report: {Path(repo) / 'registry' / 'dualrun' / f'report-{report.date}.json'}"
    )
    if strict and not report.clean:
        raise typer.Exit(code=1)
