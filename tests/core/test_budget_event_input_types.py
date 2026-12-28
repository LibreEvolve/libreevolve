from copy import deepcopy

import pytest

from libreevolve.core.budget import (
    BudgetSnapshotError,
    CONTROLLER_BUDGET_EVENT_SCHEMA,
    CONTROLLER_BUDGET_STATE_SCHEMA,
    RunBudget,
    apply_controller_budget_event,
    validate_controller_budget_event,
    validate_controller_budget_state,
)


def event(kind, sequence=0):
    record = {
        "schema": CONTROLLER_BUDGET_EVENT_SCHEMA, "kind": kind, "sequence": sequence
    }
    if kind in ("seed_evaluation", "candidate_evaluation"):
        record.update(elapsed_sec=0.25, accounting={"subprocess_attempts": 1})
    elif kind == "llm_call":
        record.update(
            role="mutation", provider_attempts=2, tokens=3, cost_microusd=4, seconds=0.5
        )
    elif kind == "candidate_evaluation_cache_hit":
        record.update(
            cache_key_sha256="a" * 64,
            workspace_sha256="b" * 64,
            source_program_id="candidate",
        )
    elif kind == "stop":
        record["stop_reason"] = "completed"
    return record


def budget():
    return RunBudget(
        max_generations=10, max_evaluations=20, max_evaluator_seconds=None,
        max_runtime_seconds=None, started_at=0.0,
        started_at_utc="2000-01-01T00:00:00.000Z",
    )


KINDS = (
    "seed_evaluation", "candidate_evaluation", "candidate_evaluation_cache_hit",
    "llm_call", "generation_started", "generation_completed", "stop",
)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("invalid", [[], {}, None, True, 1, "unknown"])
def test_invalid_kind_rejected_at_all_entry_points(kind, invalid):
    record = event(kind, 1)
    record["kind"] = invalid
    assert_rejected_without_mutation(record)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("invalid", [[], {}, None, True, -1, 0.5, "1"])
def test_invalid_sequence_rejected_at_all_entry_points(kind, invalid):
    record = event(kind, 1)
    record["sequence"] = invalid
    assert_rejected_without_mutation(record)


@pytest.mark.parametrize("kind,field", [
    ("seed_evaluation", "elapsed_sec"), ("candidate_evaluation", "elapsed_sec"),
    ("llm_call", "provider_attempts"), ("llm_call", "tokens"),
    ("llm_call", "cost_microusd"), ("llm_call", "seconds"),
])
@pytest.mark.parametrize("invalid", [[], {}, None, True, -1, "1"])
def test_invalid_numeric_values_rejected_at_all_entry_points(kind, field, invalid):
    record = event(kind, 1)
    record[field] = invalid
    assert_rejected_without_mutation(record)


@pytest.mark.parametrize(
    "kind,field", [("seed_evaluation", "elapsed_sec"), ("llm_call", "seconds")]
)
def test_unrepresentable_json_integer_rejected(kind, field):
    record = event(kind, 1)
    record[field] = 10**400
    assert_rejected_without_mutation(record)


def assert_rejected_without_mutation(record):
    current = budget()
    first = event("seed_evaluation")
    events = [apply_controller_budget_event(current, first)]
    before_budget = deepcopy(current.__dict__)
    before_events = deepcopy(events)
    with pytest.raises(BudgetSnapshotError):
        validate_controller_budget_event(record)
    state = {
        "schema": CONTROLLER_BUDGET_STATE_SCHEMA,
        "snapshot": current.snapshot(),
        "events": events + [record],
    }
    with pytest.raises(BudgetSnapshotError):
        validate_controller_budget_state(state)
    with pytest.raises(BudgetSnapshotError):
        events.append(apply_controller_budget_event(current, record))
    assert current.__dict__ == before_budget
    assert events == before_events
    valid = event("llm_call", 1)
    events.append(apply_controller_budget_event(current, valid))
    assert events == [validate_controller_budget_event(first), valid]
    assert current.llm_calls == 1
    assert current.llm_tokens == 3
    assert current.llm_cost_microusd == 4
    assert validate_controller_budget_state({**state, "events": events})["events"] == events


def test_nested_state_requires_contiguous_sequences():
    state = {
        "schema": CONTROLLER_BUDGET_STATE_SCHEMA,
        "snapshot": budget().snapshot(),
        "events": [event("generation_started"), event("generation_completed", 2)],
    }
    with pytest.raises(BudgetSnapshotError, match="contiguous sequence"):
        validate_controller_budget_state(state)


@pytest.mark.parametrize(
    "field",
    [
        "subprocess_attempts", "configured_stage_samples", "retry_attempts",
        "timeout_count", "sample_budget_exhaustions", "stage_budget_exhaustions",
    ],
)
@pytest.mark.parametrize("invalid", [[], {}, None, True, -1, 0.5, "1"])
def test_invalid_accounting_values_rejected(field, invalid):
    record = event("candidate_evaluation", 1)
    record["accounting"][field] = invalid
    assert_rejected_without_mutation(record)
