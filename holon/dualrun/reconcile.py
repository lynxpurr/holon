"""Dual-run reconcile — L1 bridge vs fabric mirror events (DUALLANE-001 §2.2).

Deterministic join semantics (documented, test-enforced):

- **window**: report date ``YYYY-MM-DD``. Bridge side, a file is in-window
  when its *window date* — the ``YYYY-MM-DD_HHMM`` filename prefix if
  parseable (L1 inbox convention), else the UTC mtime date — equals it.
  Fabric side, an event is in-window when its ``ts`` UTC date equals it.
- **existence checks are window-free**: pairing and phantom detection look at
  ALL mirror events and ALL bridge files (any date), so a file whose window
  classification drifted (mtime fallback) never yields a false mismatch.
- pairs join on ``bridge_id`` (= event ``payload["path"]``).
- ``BRIDGE_ONLY`` — in-window bridge file with no mirror event at all: a
  missed mirror.
- ``FABRIC_ONLY`` — in-window mirror event whose bridge file exists nowhere
  under the bridge root: a phantom event.
- ``HASH_MISMATCH`` — paired (in-window event, existing file) but payload
  sha256 ≠ bridge file sha256.

Mismatch taxonomy (2026-10-22): every mismatch carries an explicit
``category`` distinguishing *what kind* of inconsistency it is —

- ``content_change`` — the bridge file and its fabric anchor both exist,
  but the bridge sha256 ≠ the path's *latest* fabric anchor sha256
  (content differs from the latest anchor; which side moved is not derivable
  from the sha pair). This is the HASH_MISMATCH class; counts and the summary
  table expose it explicitly as ``content_change``.
- ``delivery_gap`` — one side never arrived (BRIDGE_ONLY missed mirror /
  FABRIC_ONLY phantom event); kept as independent classes.

Legacy report fields (BRIDGE_ONLY / FABRIC_ONLY / HASH_MISMATCH counts and
mismatch ``class`` values) are unchanged for backward compatibility;
``content_change`` is additive. The mismatch ``detail`` VALUE is also
byte-identical to the pre-taxonomy form (C2.1 NB-1): the category rides the
structured ``category`` field, not the human-readable detail.

Output: human table to stdout + machine JSON at
``<fabric>/registry/dualrun/report-YYYY-MM-DD.json`` (runtime state, never an
event). Rolling counts + EOD report.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from holon.dualrun.mirror import (
    _EPOCH_MIRROR,
    _SEAT_DIR,
    _window_date,
    DEFAULT_PATTERN,
    MIRROR_KIND,
    sha256_file,
)
from holon.substrate.fabric import Fabric

MISMATCH_CLASSES = ("BRIDGE_ONLY", "FABRIC_ONLY", "HASH_MISMATCH")

#: Mismatch categories (content-change vs delivery-gap taxonomy, 2026-10-22).
#: ``content_change`` — bridge file AND fabric anchor both exist, but bridge
#: sha256 ≠ the path's latest fabric anchor sha256 (content differs from
#: the latest anchor; direction of change is not derivable from the shas).
#: ``delivery_gap`` — one side is missing entirely (missed mirror / phantom).
MISMATCH_CATEGORIES = ("delivery_gap", "content_change")

#: Category for every legacy mismatch class (1:1 mapping).
CATEGORY_BY_CLASS = {
    "BRIDGE_ONLY": "delivery_gap",
    "FABRIC_ONLY": "delivery_gap",
    "HASH_MISMATCH": "content_change",
}

#: Report date format guard (``YYYY-MM-DD``).
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ReconcileError(ValueError):
    """Raised for bad reconcile invocation."""


@dataclass
class Mismatch:
    cls: str  # one of MISMATCH_CLASSES
    bridge_id: str
    detail: str
    category: str = ""  # one of MISMATCH_CATEGORIES; derived from cls

    def __post_init__(self) -> None:
        if not self.category:
            self.category = CATEGORY_BY_CLASS.get(self.cls, "unknown")


@dataclass
class Report:
    """One day-window reconciliation result (JSON-ready)."""

    date: str
    pattern: str
    counts: dict = field(default_factory=dict)
    by_seat: dict = field(default_factory=dict)
    mismatches: list[Mismatch] = field(default_factory=list)
    #: STALE-DRIFT-001 option B — post-anchor drift across ALL dates, so an
    #: unresolved content change stays on the surface after its own report date
    #: passes. ``clean`` stays window-scoped by design (see ``clean``).
    unresolved: list[dict] = field(default_factory=list)
    #: Drift entries explicitly waived in ``registry/dualrun/waivers.json``.
    #: Recorded, never silently dropped.
    waived: list[dict] = field(default_factory=list)
    #: Anchors superseded by a later re-anchor (option A audit surface).
    superseded: list[dict] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        """Window-scoped verdict: no mismatch inside this report date.

        Carry-over drift is reported separately (``unresolved`` / ``waived``)
        and does not flip this flag — existing consumers of ``clean`` keep
        their meaning, and the drift stays visible in every report until it is
        repaired or waived.
        """
        return not self.mismatches

    def to_dict(self) -> dict:
        return {
            "date": self.date,
            "pattern": self.pattern,
            "counts": self.counts,
            "by_seat": self.by_seat,
            "clean": self.clean,
            "mismatches": [
                {
                    "class": m.cls,
                    "category": m.category,
                    "bridge_id": m.bridge_id,
                    "detail": m.detail,
                }
                for m in self.mismatches
            ],
            # additive carry-over surface (STALE-DRIFT-001 option B)
            "unresolved": self.unresolved,
            "waived": self.waived,
            "superseded": self.superseded,
        }

    def render_table(self) -> str:
        """Human summary (fixed-width; no deps)."""
        lines = [
            f"dualrun reconcile {self.date}  pattern={self.pattern}",
            (f"  {'seat':<12} {'bridge':>6} {'mirror':>6} {'pairs':>6} "
            f"{'BRIDGE_ONLY':>11} {'FABRIC_ONLY':>12} {'HASH_MISMATCH':>13} "
            f"{'CONTENT_CHANGE':>14}"),
        ]
        for seat in sorted(self.by_seat):
            row = self.by_seat[seat]
            lines.append(
                f"  {seat:<12} {row['bridge_files']:>6} {row['mirror_events']:>6} "
                f"{row['pairs']:>6} {row['BRIDGE_ONLY']:>11} "
                f"{row['FABRIC_ONLY']:>12} {row['HASH_MISMATCH']:>13} "
                f"{row['content_change']:>14}"
            )
        total = self.counts
        lines.append(
            f"  {'TOTAL':<12} {total.get('bridge_files', 0):>6} "
            f"{total.get('mirror_events', 0):>6} {total.get('pairs', 0):>6} "
            f"{total.get('BRIDGE_ONLY', 0):>11} {total.get('FABRIC_ONLY', 0):>12} "
            f"{total.get('HASH_MISMATCH', 0):>13} "
            f"{total.get('content_change', 0):>14}"
        )
        verdict = (
            "clean: yes"
            if self.clean
            else f"clean: NO — {len(self.mismatches)} mismatch(es)"
        )
        lines.append(f"  {verdict}")
        for m in self.mismatches:
            lines.append(f"  ! {m.cls:<13} {m.bridge_id}  {m.detail}")
        if self.unresolved or self.waived:
            lines.append(
                f"  carry-over drift (any date): {len(self.unresolved)} unresolved, "
                f"{len(self.waived)} waived"
            )
            for u in self.unresolved:
                lines.append(
                    f"  ~ DRIFT  {u['bridge_id']}  anchored {u['anchored_sha256'][:12]}… "
                    f"-> current {u['current_sha256'][:12]}… "
                    f"({u['current_size']}B @ {u['current_mtime']})"
                )
            for u in self.waived:
                lines.append(f"  ~ WAIVED {u['bridge_id']}  ({u['waiver_reason']})")
        if self.superseded:
            lines.append(f"  superseded anchors: {len(self.superseded)}")
            for s in self.superseded:
                lines.append(
                    f"  ~ SUPERSEDED {s['bridge_id']}  {s['superseded_event_id'][:8]} "
                    f"({s['superseded_sha256'][:12]}…) -> {s['latest_event_id'][:8]} "
                    f"rev={s['latest_revision']}"
                )
        return "\n".join(lines)


class Reconciler:
    """Diff one bridge root against one fabric for a day window."""

    def __init__(
        self,
        bridge_root: str | Path,
        fabric: Fabric,
        *,
        pattern: str = DEFAULT_PATTERN,
    ) -> None:
        self.bridge_root = Path(bridge_root)
        self.fabric = fabric
        self.pattern = pattern

    # -- sides ----------------------------------------------------------------

    def _bridge_side(self) -> dict[str, dict]:
        """ALL in-pattern bridge files: ``bridge_id → {sha256, seat, date}``."""
        out: dict[str, dict] = {}
        root = self.bridge_root
        if not root.is_dir():
            raise ReconcileError(f"bridge root not found: {root}")
        for path in sorted(root.glob("*/*")):
            rel = path.relative_to(root).as_posix()
            m = _SEAT_DIR.match(rel)
            if m is None or path.name.startswith("."):
                continue
            if not fnmatch.fnmatchcase(rel, self.pattern):
                continue
            if not path.is_file():
                continue
            st = path.stat()
            out[rel] = {
                "sha256": sha256_file(path),
                "seat": m.group("seat"),
                "date": _window_date(path),
                "size": st.st_size,
                "mtime": datetime.fromtimestamp(st.st_mtime, tz=UTC).isoformat(),
            }
        return out

    def _fabric_side(self) -> dict[str, dict]:
        """ALL in-pattern mirror events: ``bridge_id → {sha256, to, event_id,
        date}`` (latest event wins on duplicate bridge_id)."""
        out: dict[str, dict] = {}
        for ev in self.fabric.read_since(_EPOCH_MIRROR):
            if ev.kind != MIRROR_KIND:
                continue
            bridge_id = ev.payload.get("path")
            if not isinstance(bridge_id, str):
                continue
            if not fnmatch.fnmatchcase(bridge_id, self.pattern):
                continue
            out[bridge_id] = {
                "sha256": ev.payload.get("sha256", ""),
                "to": ev.payload.get("to", "?"),
                "event_id": ev.id,
                "date": ev.ts[:10],
            }
        return out

    def _load_waivers(self) -> dict[str, dict]:
        """``<fabric>/registry/dualrun/waivers.json`` — explicit drift waivers.

        Shape: ``{"waivers": [{"bridge_id": "...", "reason": "...",
        "anchored_sha256": "..."}]}``. ``anchored_sha256`` is optional; when
        present the waiver applies only while that anchor is still the latest
        one, so a re-anchor re-surfaces the drift. A corrupt file fails loud
        (ReconcileError) — never a silent empty list.
        """
        path = self.fabric.repo_path / "registry" / "dualrun" / "waivers.json"
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise ReconcileError(f"corrupt drift waiver file {path}: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("waivers", []), list):
            raise ReconcileError(
                f"corrupt drift waiver file {path}: expected an object with a "
                f'"waivers" list'
            )
        out: dict[str, dict] = {}
        for idx, item in enumerate(data.get("waivers", [])):
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("bridge_id"), str)
                or not item["bridge_id"].strip()
            ):
                raise ReconcileError(
                    f"corrupt drift waiver file {path}: waivers[{idx}] needs a "
                    f"non-empty string 'bridge_id'"
                )
            reason = item.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                raise ReconcileError(
                    f"corrupt drift waiver file {path}: waivers[{idx}] needs a "
                    f"non-empty string 'reason' (a waiver must be justified)"
                )
            out[item["bridge_id"]] = item
        return out

    def _unresolved(
        self, bridge: dict[str, dict], events: dict[str, dict]
    ) -> tuple[list[dict], list[dict]]:
        """Post-anchor drift across ALL dates (STALE-DRIFT-001 option B).

        Returns ``(unresolved, waived)``. A bridge file whose sha differs from
        the latest fabric anchor for the same path is unresolved drift: the
        mirror refuses to re-anchor it by design, and the day-window report
        stops carrying it once its report date passes. This list is
        date-independent, so the obligation stays on the surface until it is
        repaired or explicitly waived. Delivery gaps (one side missing) are not
        drift and stay in the window-scoped classes.
        """
        waivers = self._load_waivers()
        unresolved: list[dict] = []
        waived: list[dict] = []
        for bid, b in sorted(bridge.items()):
            ev = events.get(bid)
            if ev is None or ev["sha256"] == b["sha256"]:
                continue
            entry = {
                "bridge_id": bid,
                "seat": b["seat"],
                "date": b["date"],
                "anchored_sha256": ev["sha256"],
                "anchored_event_id": ev["event_id"],
                "current_sha256": b["sha256"],
                "current_size": b["size"],
                "current_mtime": b["mtime"],
            }
            waiver = waivers.get(bid)
            if waiver is not None and waiver.get("anchored_sha256") in (None, ev["sha256"]):
                entry["waiver_reason"] = waiver["reason"]
                waived.append(entry)
            else:
                unresolved.append(entry)
        return unresolved, waived

    def _superseded(self) -> list[dict]:
        """Prior anchors superseded by a later one (option A audit surface).

        Append-only means a re-anchored path keeps every earlier anchor; this
        lists them, so the audit record shows what the latest anchor replaced
        instead of dropping it silently. A second fabric read is deliberate:
        reconcile is an EOD job and this keeps ``_fabric_side`` (latest-wins
        pairing) untouched.
        """
        chains: dict[str, list[dict]] = {}
        for ev in self.fabric.read_since(_EPOCH_MIRROR):
            if ev.kind != MIRROR_KIND:
                continue
            bridge_id = ev.payload.get("path")
            if not isinstance(bridge_id, str):
                continue
            if not fnmatch.fnmatchcase(bridge_id, self.pattern):
                continue
            chains.setdefault(bridge_id, []).append(
                {
                    "event_id": ev.id,
                    "sha256": ev.payload.get("sha256", ""),
                    "ts": ev.ts,
                    "revision": ev.payload.get("revision"),
                }
            )
        out: list[dict] = []
        for bid, anchors in sorted(chains.items()):
            if len(anchors) < 2:
                continue
            latest = anchors[-1]
            for prior in anchors[:-1]:
                out.append(
                    {
                        "bridge_id": bid,
                        "superseded_event_id": prior["event_id"],
                        "superseded_sha256": prior["sha256"],
                        "superseded_ts": prior["ts"],
                        "latest_event_id": latest["event_id"],
                        "latest_sha256": latest["sha256"],
                        "latest_revision": latest["revision"],
                    }
                )
        return out

    # -- the diff ---------------------------------------------------------------

    def reconcile(self, date: str | None = None, *, write: bool = True) -> Report:
        """Run the diff for ``date`` (default: today UTC); write the EOD JSON."""
        if date is None:
            date = datetime.now(UTC).strftime("%Y-%m-%d")
        if not _DATE_RE.match(date):
            raise ReconcileError(f"bad date {date!r}: expected YYYY-MM-DD")

        bridge = self._bridge_side()
        events = self._fabric_side()
        window_bridge = {bid: b for bid, b in bridge.items() if b["date"] == date}
        window_events = {bid: e for bid, e in events.items() if e["date"] == date}

        report = Report(date=date, pattern=self.pattern)
        mismatches: list[Mismatch] = []
        seat_rows: dict[str, dict] = {}

        def _row(seat: str) -> dict:
            return seat_rows.setdefault(
                seat,
                {
                    "bridge_files": 0,
                    "mirror_events": 0,
                    "pairs": 0,
                    "BRIDGE_ONLY": 0,
                    "FABRIC_ONLY": 0,
                    "HASH_MISMATCH": 0,
                    "content_change": 0,
                },
            )

        # bridge lane: every in-window file must have been mirrored (any day)
        for bid, b in sorted(window_bridge.items()):
            row = _row(b["seat"])
            row["bridge_files"] += 1
            ev = events.get(bid)
            if ev is None:
                row["BRIDGE_ONLY"] += 1
                mismatches.append(
                    Mismatch("BRIDGE_ONLY", bid, "bridge file has no mirror event")
                )

        # fabric lane: every in-window event must have an existing file
        pairs = 0
        for bid, ev in sorted(window_events.items()):
            row = _row(str(ev["to"]))
            row["mirror_events"] += 1
            b = bridge.get(bid)
            if b is None:
                row["FABRIC_ONLY"] += 1
                mismatches.append(
                    Mismatch(
                        "FABRIC_ONLY",
                        bid,
                        f"mirror event {str(ev['event_id'])[:8]} has no bridge file",
                    )
                )
                continue
            pairs += 1
            row["pairs"] += 1
            if ev["sha256"] != b["sha256"]:
                row["HASH_MISMATCH"] += 1
                row["content_change"] += 1
                mismatches.append(
                    Mismatch(
                        "HASH_MISMATCH",
                        bid,
                        f"event sha {str(ev['sha256'])[:12]}… != file sha "
                        f"{b['sha256'][:12]}…",
                    )
                )

        report.counts = {
            "bridge_files": len(window_bridge),
            "mirror_events": len(window_events),
            "pairs": pairs,
            "BRIDGE_ONLY": sum(1 for m in mismatches if m.cls == "BRIDGE_ONLY"),
            "FABRIC_ONLY": sum(1 for m in mismatches if m.cls == "FABRIC_ONLY"),
            "HASH_MISMATCH": sum(1 for m in mismatches if m.cls == "HASH_MISMATCH"),
            # explicit content-change output (≡ HASH_MISMATCH count: both
            # sides exist but the anchored content moved) — additive key
            "content_change": sum(
                1 for m in mismatches if m.category == "content_change"
            ),
        }
        report.by_seat = seat_rows
        report.mismatches = mismatches
        report.unresolved, report.waived = self._unresolved(bridge, events)
        report.superseded = self._superseded()

        if write:
            out_dir = self.fabric.repo_path / "registry" / "dualrun"
            out_dir.mkdir(parents=True, exist_ok=True)
            out = out_dir / f"report-{date}.json"
            tmp = out.with_name(f".report-{date}.json.tmp")
            tmp.write_text(json.dumps(report.to_dict(), indent=2, sort_keys=True) + "\n")
            os.replace(tmp, out)
        return report
