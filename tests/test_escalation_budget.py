from datetime import datetime, timedelta, timezone

import pytest

from holon.governance.budget import (
    BudgetConfig,
    BudgetExceeded,
    EscalationBudget,
)

T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
WINDOW = timedelta(seconds=60)


def make_budget(limit: int) -> EscalationBudget:
    return EscalationBudget(BudgetConfig(limit=limit, window=WINDOW))


def exhaust(budget: EscalationBudget, seat: str, limit: int, now: datetime) -> None:
    for _ in range(limit):
        budget.allow_post(seat, now=now)


def test_budget_exhaustion_refuses_post_and_names_seat():
    budget = make_budget(2)
    seat = "alpha"

    budget.allow_post(seat, now=T0)
    budget.allow_post(seat, now=T0)

    with pytest.raises(BudgetExceeded) as excinfo:
        budget.allow_post(seat, now=T0)

    assert seat in str(excinfo.value)


def test_budget_is_per_seat_not_global():
    budget = make_budget(2)

    budget.allow_post("alpha", now=T0)
    budget.allow_post("alpha", now=T0)
    with pytest.raises(BudgetExceeded):
        budget.allow_post("alpha", now=T0)

    assert budget.allow_post("beta", now=T0) == 1
    assert budget.allow_post("beta", now=T0) == 0


def test_refusal_reports_remaining_budget_and_deadline():
    budget = make_budget(2)
    seat = "alpha"

    budget.allow_post(seat, now=T0)
    budget.allow_post(seat, now=T0)

    with pytest.raises(BudgetExceeded) as excinfo:
        budget.allow_post(seat, now=T0)

    error = excinfo.value
    assert error.remaining == 0
    assert error.rearm_at == T0 + WINDOW


def test_rearm_boundary_refills_via_injected_clock():
    budget = make_budget(2)
    seat = "alpha"

    budget.allow_post(seat, now=T0)
    budget.allow_post(seat, now=T0)

    deadline = T0 + WINDOW
    with pytest.raises(BudgetExceeded):
        budget.allow_post(seat, now=deadline - timedelta(seconds=1))

    assert budget.allow_post(seat, now=deadline) == 1


def test_budget_state_survives_restart():
    config = BudgetConfig(limit=2, window=WINDOW)
    budget = EscalationBudget(config)
    seat = "alpha"

    budget.allow_post(seat, now=T0)
    budget.allow_post(seat, now=T0)

    rebuilt = EscalationBudget.from_state(budget.to_state(), config)
    deadline = T0 + WINDOW

    with pytest.raises(BudgetExceeded) as excinfo:
        rebuilt.allow_post(seat, now=deadline - timedelta(seconds=1))
    assert excinfo.value.rearm_at == deadline

    assert rebuilt.allow_post(seat, now=deadline) == 1


def test_zero_budget_refuses_first_post():
    budget = make_budget(0)

    with pytest.raises(BudgetExceeded) as excinfo:
        budget.allow_post("alpha", now=T0)

    assert excinfo.value.remaining == 0