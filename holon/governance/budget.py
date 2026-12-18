from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class BudgetExceeded(Exception):
    """Raised when a seat has spent its escalation budget."""

    def __init__(self, seat: str, remaining: int, rearm_at: datetime) -> None:
        self.seat = seat
        self.remaining = remaining
        self.rearm_at = _as_utc(rearm_at)
        super().__init__(
            f"seat {seat!r} exceeded its escalation budget; "
            f"rearm at {self.rearm_at.isoformat()}"
        )


@dataclass
class BudgetConfig:
    limit: int = 2
    window: timedelta = timedelta(hours=1)


@dataclass
class _SeatWindow:
    window_start: datetime
    count: int


class EscalationBudget:
    def __init__(self, config: BudgetConfig | None = None) -> None:
        self._config = config if config is not None else BudgetConfig()
        self._seats: dict[str, _SeatWindow] = {}

    def allow_post(self, seat: str, *, now: datetime | None = None) -> int:
        if now is None:
            now = _utcnow()
        else:
            now = _as_utc(now)

        limit = self._config.limit
        window = self._config.window
        state = self._seats.get(seat)

        if state is not None and now >= state.window_start + window:
            state = None

        if state is None:
            anchor = now
            count = 0
        else:
            anchor = state.window_start
            count = state.count

        if count >= limit:
            raise BudgetExceeded(seat, 0, anchor + window)

        count += 1
        self._seats[seat] = _SeatWindow(window_start=anchor, count=count)
        return max(limit - count, 0)

    def rearm_at(self, seat: str, *, now: datetime | None = None) -> datetime | None:
        if now is None:
            now = _utcnow()
        else:
            now = _as_utc(now)

        state = self._seats.get(seat)
        if state is None:
            if self._config.limit <= 0:
                return now + self._config.window
            return None

        if now >= state.window_start + self._config.window:
            if self._config.limit <= 0:
                return now + self._config.window
            return None

        if state.count >= self._config.limit:
            return state.window_start + self._config.window
        return None

    def to_state(self) -> dict:
        return {
            "seats": {
                seat: {
                    "window_start": window.window_start.isoformat(),
                    "count": window.count,
                }
                for seat, window in self._seats.items()
            }
        }

    @classmethod
    def from_state(
        cls, state: dict, config: BudgetConfig | None = None
    ) -> "EscalationBudget":
        budget = cls(config)
        for seat, window in (state or {}).get("seats", {}).items():
            budget._seats[seat] = _SeatWindow(
                window_start=_as_utc(datetime.fromisoformat(window["window_start"])),
                count=int(window["count"]),
            )
        return budget
