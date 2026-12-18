"""station — per-seat watcher: wake lines with poll-correct, wake-cache (WAKEGRID-001).

One station process per seat. Polls the fabric for events addressed ``to: <seat>``
and prints one wake line per event (stdout, flushed immediately). An optional
sentinel-file watch dir (`--watch`) is a **cache** that only accelerates the next
poll — losing every sentinel changes nothing: the interval poll still delivers.
Spec: docs/specs/WAKEGRID-001.md.
"""
