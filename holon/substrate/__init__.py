"""substrate — the git event fabric: append-only event log + mailbox (inbox) protocol.

One event = one commit under events/<yyyymm>/<id>.json; replay is chain-ordered
(refs before dependents, ts monotonic). Inbox reads/writes to-<seat>/ mailboxes
using the bridge naming convention. Spec: docs/specs/SUBSTRATE-001.md.
"""
