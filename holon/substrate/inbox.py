"""Inbox protocol — bridge mailbox conventions.

Naming: YYYY-MM-DD_HHMM_<seat>-<topic>.md inside a to-<seat>/ directory.
First line may carry a [RECEIPT] header. Only touches paths passed in.

Thread model: the current implementation assumes a **single-agent,
sequential writer** per mailbox. The ``exists()`` collision check in
``write_message`` has a TOCTOU race window under concurrent writers; before
attaching multiple simultaneous writers, switch to atomic naming
(``O_EXCL`` creation or a prefix-lease scheme) — see docs/architecture.md §9.
"""
from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

_FILENAME = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})_(?P<hhmm>\d{4})_(?P<seat>[^-\s]+)-(?P<topic>.+)\.md$"
)
_DIRNAME = re.compile(r"^to-(?P<seat>[^/\s]+)$")


def _stamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d_%H%M")


def write_message(
    inbox_root: str | Path,
    seat: str,
    topic: str,
    body: str,
    *,
    is_receipt: bool = False,
    ts: str | None = None,
    from_seat: str | None = None,
) -> Path:
    """Write one mailbox message using the bridge naming convention.

    Fleet convention: the ``to-<seat>/`` directory carries the recipient;
    the filename carries the sender. By default the sender in the filename
    is ``seat`` itself (legacy single-seat behaviour). Passing ``from_seat``
    makes the receipt readable as A -> B (A in filename, B in directory).

    ``ts`` overrides the timestamp prefix (``YYYY-MM-DD_HHMM``).
    Never silently overwrites: a same-minute name collision gets a
    ``-1``/``-2``/... suffix before ``.md``.
    Returns the written file path.
    """
    stamp = ts or _stamp()
    sender = seat if from_seat is None else from_seat
    dir_path = Path(inbox_root) / f"to-{seat}"
    dir_path.mkdir(parents=True, exist_ok=True)
    base = f"{stamp}_{sender}-{topic}"
    path = dir_path / f"{base}.md"
    n = 0
    while path.exists():
        n += 1
        path = dir_path / f"{base}-{n}.md"
    header = "[RECEIPT]\n" if is_receipt else ""
    path.write_text(f"{header}{body}")
    return path


def scan_message(path: str | Path) -> dict[str, object]:
    """Parse one message file into {file,seat,topic,ts,is_receipt,title}."""
    path = Path(path)
    m = _FILENAME.match(path.name)
    if not m:
        raise ValueError(f"not a mailbox filename: {path.name!r}")
    dm = re.match(r"(\d{4}-\d{2}-\d{2})_(\d{4})", path.name)
    ts = f"{dm.group(1)}T{dm.group(2)[:2]}:{dm.group(2)[2:]}:00+00:00" if dm else ""
    lines = path.read_text().splitlines()
    is_receipt = bool(lines) and lines[0].strip() == "[RECEIPT]"
    body = lines[1:] if is_receipt else lines
    title = next((ln.lstrip("# ").strip() for ln in body if ln.strip()), "")
    return {
        "file": str(path),
        "seat": m.group("seat"),
        "topic": m.group("topic"),
        "ts": ts,
        "is_receipt": is_receipt,
        "title": title,
    }


def scan_inbox(inbox_root: str | Path) -> list[dict[str, object]]:
    """Scan all to-<seat>/ mailboxes under ``inbox_root``; newest last (name order).

    Per-file tolerance: a non-conforming ``.md`` file is skipped rather than
    failing the whole mailbox scan (the MCP ``inbox_poll`` tool reports such
    files via its ``skipped`` count, so bad drops stay visible).
    """
    root = Path(inbox_root)
    if not root.is_dir():
        return []
    out: list[dict[str, object]] = []
    for dir_path in sorted(root.iterdir()):
        if not dir_path.is_dir() or not _DIRNAME.match(dir_path.name):
            continue
        for msg in sorted(dir_path.glob("*.md")):
            try:
                out.append(scan_message(msg))
            except ValueError:
                continue
    return out
