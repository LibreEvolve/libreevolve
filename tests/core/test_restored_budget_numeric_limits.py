from copy import deepcopy

import pytest

from libreevolve.core.budget import (
    BudgetSnapshotError,
    RunBudget,
    validate_restored_budget_snapshot,
)
from libreevolve.core.runtime_restore import (
    RuntimeRestoreTamperError,
    _validated_snapshot,
)


def _snapshot() -> dict:
    budget = RunBudget(
        max_generations=10,
        max_evaluations=None,
        max_evaluator_seconds=None,
        max_runtime_seconds=None,
        started_at=0.0,
        started_at_utc="2000-01-01T00:00:00.000Z",
    )
    return budget.snapshot()


@pytest.mark.parametrize(
    ("path", "field"),
    [
        (("consumed", "evaluator_seconds"), "consumed.evaluator_seconds"),
        (("limits", "max_llm_seconds"), "limits.max_llm_seconds"),
        (("consumed", "llm_seconds_by_role"), "consumed.llm_seconds_by_role[mutation]"),
    ],
)
def test_restored_snapshot_rejects_integer_outside_float_range_with_context(path, field):
    snapshot = _snapshot()
    target = snapshot
    for part in path[:-1]:
        target = target[part]
    if path[-1] == "llm_seconds_by_role":
        target[path[-1]] = {"mutation": 10**400}
    else:
        target[path[-1]] = 10**400

    with pytest.raises(BudgetSnapshotError, match=field.replace("[", r"\[").replace("]", r"\]")):
        validate_restored_budget_snapshot(snapshot)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("consumed", "evaluator_seconds"), 10**300),
        (("limits", "max_llm_seconds"), 0),
        (("limits", "max_runtime_seconds"), None),
        (("consumed", "llm_seconds_by_role"), {"mutation": 0}),
        (("consumed", "evaluations"), 10**400),
    ],
)
def test_restored_snapshot_preserves_valid_numeric_edges(path, value):
    snapshot = _snapshot()
    target = snapshot
    for part in path[:-1]:
        target = target[part]
    if path[-1] == "evaluations":
        target[path[-1]] = value
        target["seed_evaluations"] = value
    else:
        target[path[-1]] = value

    restored = validate_restored_budget_snapshot(snapshot)

    if path[-1] == "evaluations":
        assert restored["consumed"]["evaluations"] == 10**400
        assert type(restored["consumed"]["evaluations"]) is int
    elif path[-1] == "llm_seconds_by_role":
        assert restored["consumed"][path[-1]] == value
    else:
        assert restored[path[0]][path[-1]] == value


def test_runtime_restore_wraps_oversized_number_and_does_not_mutate_input():
    snapshot = _snapshot()
    snapshot["consumed"]["runtime_seconds"] = 10**400
    original = deepcopy(snapshot)

    with pytest.raises(RuntimeRestoreTamperError) as info:
        _validated_snapshot(snapshot, "manifest")

    assert info.value.code == "budget_snapshot_malformed"
    assert "consumed.runtime_seconds" in str(info.value)
    assert snapshot == original
