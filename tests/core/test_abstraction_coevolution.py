"""Offline contract tests for co-evolution witness carry-forward."""
from __future__ import annotations

import math

import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.prompt_guards import HoldoutLeakGuard
from libreevolve.problems.abstractions import (
    ArtifactIdentity,
    CandidateAbstraction,
    CandidateAbstractionSpec,
    CoevolutionSpec,
    ConstructorRole,
    DirectSolutionSpec,
    EntrypointSpec,
    SearchAlgorithmSpec,
    bind_candidate,
)
from libreevolve.core.abstraction_coevolution import run_coevolution


SEED = {"generation": 0}


@pytest.fixture
def bound():
    spec = CandidateAbstractionSpec(
        CandidateAbstraction.COEVOLUTION,
        CoevolutionSpec(
            DirectSolutionSpec("solution.json"),
            SearchAlgorithmSpec(
                EntrypointSpec("search.py", "improve", ("solution", "budget")),
                "budget",
                1.0,
                "problem_seed",
                "solution",
            ),
            max_rounds=8,
        ),
    )
    workspace = CandidateWorkspace({
        "solution.json": '{"generation": 0}',
        "search.py": "def improve(solution, budget):\n    return solution\n",
    }, "solution.json")
    binding = bind_candidate(spec, workspace)
    seed_identity = ArtifactIdentity.from_workspace("seed", workspace, ConstructorRole.COEVOLUTION)
    return binding, seed_identity


def run(bound, search, verify, *, rounds=4, guard=None, budget=None):
    binding, seed_identity = bound
    return run_coevolution(
        binding, seed_identity, rounds, search, verify,
        guard or HoldoutLeakGuard(), round_budget_seconds=budget,
    )


def test_carries_witness_across_multiple_generations_and_keeps_best(bound):
    seen = []
    candidates = iter([
        ({"generation": 1}, 2.0),
        ({"generation": 2}, 5.0),
        ({"generation": 3}, 3.0),
    ])

    def search(witness, budget):
        seen.append((witness, budget))
        return next(candidates)[0]

    scores = iter([2.0, 5.0, 3.0])
    result = run(bound, search, lambda witness: next(scores), rounds=3)

    assert [w for w, _ in seen] == [SEED, {"generation": 1}, {"generation": 2}]
    assert all(b > 0 for _, b in seen)
    assert result.witness == {"generation": 2}
    assert result.score == 5.0
    assert result.rounds_completed == 3


def test_regression_does_not_replace_best_witness(bound):
    candidates = iter([{"generation": 1}, {"generation": 2}])
    scores = iter([4.0, 1.0])
    result = run(bound, lambda witness, budget: next(candidates), lambda w: next(scores), rounds=2)
    assert result.witness == {"generation": 1}
    assert result.score == 4.0


def test_tie_keeps_earlier_witness_deterministically(bound):
    candidates = iter([{"generation": 1}, {"generation": 2}])
    result = run(bound, lambda witness, budget: next(candidates), lambda w: 7.0, rounds=2)
    assert result.witness == {"generation": 1}
    assert result.score == 7.0


@pytest.mark.parametrize("bad_score", [float("nan"), float("inf"), "not-a-score"])
def test_invalid_verification_result_does_not_replace_prior_witness(bound, bad_score):
    candidates = iter([{"generation": 1}, {"generation": 2}])
    scores = iter([3.0, bad_score])
    result = run(bound, lambda witness, budget: next(candidates), lambda w: next(scores), rounds=2)
    assert result.witness == {"generation": 1}
    assert result.score == 3.0


def test_malformed_witness_does_not_replace_prior_witness(bound):
    candidates = iter([{"generation": 1}, {"bad": object()}])
    scores = iter([3.0])
    result = run(bound, lambda witness, budget: next(candidates),
                 lambda witness: next(scores), rounds=2)
    assert result.witness == {"generation": 1}
    assert result.score == 3.0
    assert result.stop_reason.value == "malformed_witness"


def test_mismatched_seed_refuses_without_search_or_verification(bound):
    binding, _ = bound
    wrong_seed = ArtifactIdentity.from_bytes("wrong", b"wrong seed", ConstructorRole.COEVOLUTION)
    calls = []
    result = run_coevolution(binding, wrong_seed, 2,
                             lambda *args: calls.append("search"),
                             lambda *args: calls.append("verify"), HoldoutLeakGuard())
    assert calls == []
    assert result.witness == SEED
    assert result.stop_reason.value == "seed_mismatch"


def test_budget_exhaustion_stops_before_another_search(bound):
    calls = []
    result = run(bound, lambda witness, budget: calls.append(witness) or witness,
                 lambda witness: 0.0, rounds=3, budget=0)
    assert calls == []
    assert result.rounds_completed == 0
    assert result.witness == SEED


def test_search_timeout_reports_exhausted_budget_and_keeps_prior(bound):
    calls = []

    def search(witness, budget):
        calls.append(witness)
        if len(calls) == 2:
            raise TimeoutError
        return {"generation": 1}

    result = run(bound, search, lambda witness: 2.0, rounds=3)
    assert calls == [SEED, {"generation": 1}]
    assert result.witness == {"generation": 1}
    assert result.rounds_completed == 1
    assert result.stop_reason.value == "budget_exhausted"


def test_holdout_contaminated_witness_never_reaches_verifier_or_replaces_best(bound):
    seen_by_verifier = []
    candidates = iter([{"generation": 1}, {"note": "SECRET_HOLDOUT_TOKEN"}])
    scores = iter([2.0])
    guard = HoldoutLeakGuard.from_partition(None, ["SECRET_HOLDOUT_TOKEN"])

    def verify(witness):
        seen_by_verifier.append(witness)
        return next(scores)

    result = run(bound, lambda witness, budget: next(candidates), verify, rounds=2, guard=guard)
    assert seen_by_verifier == [{"generation": 1}]
    assert result.witness == {"generation": 1}
    assert result.score == 2.0


def test_holdout_contaminated_seed_is_not_passed_to_search(bound):
    contaminated_spec = CandidateAbstractionSpec(
        CandidateAbstraction.COEVOLUTION,
        CoevolutionSpec(
            DirectSolutionSpec("solution.json"),
            SearchAlgorithmSpec(
                EntrypointSpec("search.py", "improve", ("solution", "budget")),
                "budget", 1.0, "problem_seed", "solution",
            ),
            max_rounds=8,
        ),
    )
    contaminated_workspace = CandidateWorkspace({
        "solution.json": '{"note": "SECRET_HOLDOUT_TOKEN"}',
        "search.py": "def improve(solution, budget):\n    return solution\n",
    }, "solution.json")
    binding = bind_candidate(contaminated_spec, contaminated_workspace)
    seed_identity = ArtifactIdentity.from_workspace(
        "different-name", contaminated_workspace, ConstructorRole.COEVOLUTION
    )
    calls = []
    guard = HoldoutLeakGuard.from_partition(None, ["SECRET_HOLDOUT_TOKEN"])
    result = run_coevolution(
        binding, seed_identity, 2,
        lambda *args: calls.append("search"),
        lambda *args: calls.append("verify"), guard,
    )
    assert calls == []
    assert result.witness == {"note": "SECRET_HOLDOUT_TOKEN"}
    assert result.stop_reason.value == "holdout_contamination"
