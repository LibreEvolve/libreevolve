"""Offline contracts for standalone stepping-stone selection."""
from __future__ import annotations

import pytest

from libreevolve.population.lineage import PhylogenyGraph, PhylogenyNode
from libreevolve.population.stepping_stones import (
    SteppingStoneError,
    SteppingStonePolicy,
    SteppingStoneResurfacer,
)


@pytest.fixture
def graph() -> PhylogenyGraph:
    return PhylogenyGraph(
        PhylogenyNode(
            program_id=program_id,
            generation=generation,
            parent_id=parent_id,
            candidate_type=None,
            inspirations=(),
            models=(),
            lanes=(),
            fitness=fitness,
            valid=True,
            gate_passed=True,
            sampling_eligible=True,
            admission_reason=None,
            lineage_source="derived",
        )
        for program_id, generation, parent_id, fitness in (
            ("seed", 0, None, 0.1),
            ("child", 1, "seed", 0.2),
            ("best", 2, "child", 0.9),
        )
    )


@pytest.mark.parametrize(
    ("enabled", "rate", "k", "role", "generation"),
    [
        pytest.param(True, 0.5, 1, "inspiration", -1, id="rate-triggers"),
        pytest.param(False, 0.5, 1, "inspiration", True, id="disabled"),
        pytest.param(True, 0.0, 1, "inspiration", -1, id="zero-rate"),
        pytest.param(True, 0.5, 0, "inspiration", -1, id="zero-requested"),
        pytest.param(True, 0.5, 1, "parent", -1, id="role-not-enabled"),
        pytest.param(True, 1.0, 1, "inspiration", 1.0, id="float-generation"),
        pytest.param(True, 1.0, 1, "inspiration", "1", id="string-generation"),
    ],
)
def test_invalid_generation_preserves_state_and_next_decision(
    graph, enabled, rate, k, role, generation
):
    policy = SteppingStonePolicy(enabled=enabled, rate=rate, seed=1)
    resurfacer = SteppingStoneResurfacer(policy)
    before = resurfacer.snapshot()

    with pytest.raises(SteppingStoneError, match="current_generation"):
        resurfacer.select(PhylogenyGraph(()), current_generation=generation, k=k, role=role)

    assert resurfacer.snapshot() == before
    fresh = SteppingStoneResurfacer(policy)
    decision = resurfacer.select(graph, current_generation=2)
    assert decision == fresh.select(graph, current_generation=2)
    assert resurfacer.snapshot() == fresh.snapshot()


@pytest.mark.parametrize(
    ("request_fields", "field"),
    [
        ({"current_generation": -1}, "current_generation"),
        ({"k": True}, "k"),
        ({"role": "sibling"}, "role"),
    ],
)
def test_rejected_request_preserves_existing_resurfacing_counts(graph, request_fields, field):
    policy = SteppingStonePolicy(enabled=True, rate=0.5, seed=1)
    resurfacer = SteppingStoneResurfacer(policy)
    fresh = SteppingStoneResurfacer(policy)
    first = resurfacer.select(graph, current_generation=2)
    assert first == fresh.select(graph, current_generation=2)
    assert len(first.selected_ids) == 1
    assert resurfacer.resurfaced_counts() == {first.selected_ids[0]: 1}
    before = resurfacer.snapshot()

    with pytest.raises(SteppingStoneError, match=rf"\b{field}\b"):
        resurfacer.select(graph, **({"current_generation": 2} | request_fields))

    assert resurfacer.snapshot() == before
    decision = resurfacer.select(graph, current_generation=2)
    assert decision == fresh.select(graph, current_generation=2)
    assert resurfacer.snapshot() == fresh.snapshot()


@pytest.mark.parametrize(
    ("enabled", "k", "reason"),
    [(False, 1, "disabled"), (True, 0, "zero_requested")],
)
def test_valid_no_op_does_not_change_state(graph, enabled, k, reason):
    resurfacer = SteppingStoneResurfacer(SteppingStonePolicy(enabled=enabled, rate=0.5, seed=1))
    before = resurfacer.snapshot()

    decision = resurfacer.select(graph, current_generation=0, k=k)

    assert decision.reason == reason
    assert decision.current_generation == 0
    assert not decision.triggered
    assert decision.selected_ids == ()
    assert decision.decision_index is None
    assert decision.rng_state_sha256_before is None
    assert decision.rng_state_sha256_after is None
    assert resurfacer.snapshot() == before


@pytest.mark.parametrize(
    ("mapping", "field"),
    [
        ({"roles": [["inspiration"]]}, "roles"),
        ({"rate": 10**400}, "rate"),
        ({"enabled": True, "other": None, 1: None}, "keys"),
    ],
)
def test_malformed_policy_mapping_raises_stepping_stone_error(mapping, field):
    with pytest.raises(SteppingStoneError, match=field):
        SteppingStonePolicy.from_mapping(mapping)
