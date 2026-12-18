"""Dual-run accounting harness — L1 bridge ↔ fabric diff (DUALLANE-001).

Two lanes, one report: the L1 file bridge keeps running unchanged while its
deliveries get shadowed onto the fabric as ``bridge-mirror`` events
(:mod:`holon.dualrun.mirror`); reconciliation diffs the two lanes per day
window (:mod:`holon.dualrun.reconcile`). Zero cutover, zero disruption —
the bridge is only ever read.

Q1 (seat identity): all fabric writes carry actor ``dualrun`` — a dedicated
utility seat card (``registry/dualrun.json``, coupler ``file``), so mirror
events never impersonate a real seat.
Q2 (EOD vs rolling): mirror keeps rolling per-day counters in runtime state;
reconcile emits the EOD report artifact.
"""
