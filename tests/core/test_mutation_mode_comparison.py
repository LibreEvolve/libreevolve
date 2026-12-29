from dataclasses import replace
import json

import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.config import Config
from libreevolve.core.mutation_mode_selection import select_mutation_mode
from libreevolve.problems.benchmarks.mutation_modes import (
    ComparisonContract, MutationAttempt, MutationRun, _budget_report_record,
    compare_mutation_runs,
)


def contract(seed=1):
    return ComparisonContract(
        problem="task", seed=seed, initial_program_id="program-hash",
        model_id="model", model_settings_id="settings-hash",
        evaluator_id="evaluator", evaluator_settings_id="evaluator-hash",
        llm_call_limit=3, evaluation_limit=2, initial_training_fitness=1.0,
    )


def runs(seed=1):
    settings = Config(mutation_mode="adaptive", adaptive_mutation_failure_switch_count=1)
    workspace = CandidateWorkspace.from_code("x = 1\n")
    _, first = select_mutation_mode(settings, workspace, "p", [])
    _, second = select_mutation_mode(settings, workspace, "p", [
        {"parent_id": "p", "mutation_mode_selection": first},
    ])
    assert (first["selected_mode"], second["selected_mode"]) == ("full", "diff")
    return [
        MutationRun(contract(seed), "diff", (
            MutationAttempt("diff", "application_failure"),
            MutationAttempt("diff", "valid"),
        ), 2.0),
        MutationRun(contract(seed), "full", (MutationAttempt("full", "invalid"),), 1.0),
        MutationRun(contract(seed), "adaptive", (
            MutationAttempt(first["selected_mode"], "application_failure"),
            MutationAttempt(second["selected_mode"], "valid"),
        ), 3.0),
    ]


def test_switch_counts_pairing_and_stable_order():
    items = runs(2) + runs(1)
    report = compare_mutation_runs(items)
    assert report == compare_mutation_runs(list(reversed(items)))
    assert [(group.problem, group.seed) for group in report.groups] == [("task", 1), ("task", 2)]
    group = report.groups[0]
    assert [arm.arm for arm in group.arms] == ["diff", "full", "adaptive"]
    adaptive = group.arms[2]
    assert (adaptive.attempted_edits, adaptive.application_failures, adaptive.valid_evaluations) == (2, 1, 1)
    assert (adaptive.diff_attempts, adaptive.full_attempts) == (1, 1)
    assert adaptive.application_failure_rate == 0.5
    assert adaptive.valid_evaluation_rate == 0.5
    assert [arm.training_fitness_change for arm in group.arms] == [1.0, 0.0, 2.0]
    assert [arm.change_vs_diff for arm in group.arms] == [0.0, -1.0, 1.0]
    assert report.to_record()["groups"][0]["seed"] == 1


def test_budget_report_preserves_contract_once_and_reports_consumed_and_remaining():
    items = runs()
    record = _budget_report_record(items)
    group = record["groups"][0]
    assert group["contract"] == {
        "problem": "task", "seed": 1, "initial_program_id": "program-hash",
        "model_id": "model", "model_settings_id": "settings-hash",
        "evaluator_id": "evaluator", "evaluator_settings_id": "evaluator-hash",
        "llm_call_limit": 3, "evaluation_limit": 2,
        "initial_training_fitness": 1.0,
    }
    assert group["arms"] == [
        {"arm": "diff", "consumed_proposal_calls": 2, "remaining_proposal_calls": 1,
         "consumed_evaluation_calls": 1, "remaining_evaluation_calls": 1},
        {"arm": "full", "consumed_proposal_calls": 1, "remaining_proposal_calls": 2,
         "consumed_evaluation_calls": 1, "remaining_evaluation_calls": 1},
        {"arm": "adaptive", "consumed_proposal_calls": 2, "remaining_proposal_calls": 1,
         "consumed_evaluation_calls": 1, "remaining_evaluation_calls": 1},
    ]
    assert json.loads(json.dumps(record)) == record
    assert "contract" not in compare_mutation_runs(items).to_record()["groups"][0]


def test_budget_report_zero_usage_and_distinct_seed_limits_are_ordered():
    first = [replace(run, attempts=()) for run in runs(2)]
    second = [replace(run, contract=replace(run.contract, llm_call_limit=7,
                                              evaluation_limit=5), attempts=())
              for run in runs(1)]
    record = _budget_report_record(first + second)
    assert [group["contract"]["seed"] for group in record["groups"]] == [1, 2]
    assert [group["contract"]["llm_call_limit"] for group in record["groups"]] == [7, 3]
    assert [group["contract"]["evaluation_limit"] for group in record["groups"]] == [5, 2]
    for group in record["groups"]:
        assert all(arm["consumed_proposal_calls"] == 0 for arm in group["arms"])
        assert all(arm["consumed_evaluation_calls"] == 0 for arm in group["arms"])
        assert all(arm["remaining_proposal_calls"] == group["contract"]["llm_call_limit"]
                   for arm in group["arms"])
        assert all(arm["remaining_evaluation_calls"] == group["contract"]["evaluation_limit"]
                   for arm in group["arms"])
    assert record == _budget_report_record(list(reversed(first + second)))


def test_budget_report_rejects_mismatched_contract_before_returning_record():
    items = runs()
    items[1] = replace(items[1], contract=replace(items[1].contract, model_id="other"))
    with pytest.raises(ValueError, match="model_id differs"):
        _budget_report_record(items)


@pytest.mark.parametrize("kind", ["missing", "duplicate", "seed", "model", "model_settings", "evaluator", "evaluator_settings", "budget", "llm_budget", "initial", "fitness"])
def test_unpaired_or_mismatched_runs_are_rejected(kind):
    items = runs()
    if kind == "missing":
        items.pop()
    elif kind == "duplicate":
        items.append(items[0])
    else:
        changes = {
            "seed": {"seed": 2}, "model": {"model_id": "other"},
            "model_settings": {"model_settings_id": "other"},
            "evaluator": {"evaluator_id": "other"},
            "evaluator_settings": {"evaluator_settings_id": "other"},
            "budget": {"evaluation_limit": 1}, "llm_budget": {"llm_call_limit": 4}, "initial": {"initial_program_id": "other"},
            "fitness": {"initial_training_fitness": 2.0},
        }
        items[1] = replace(items[1], contract=replace(items[1].contract, **changes[kind]))
    with pytest.raises(ValueError):
        compare_mutation_runs(items)


def test_invalid_observations_and_budget_are_rejected():
    items = runs()
    for bad in [
        replace(items[0], attempts=(MutationAttempt("full", "valid"),)),
        replace(items[0], attempts=(MutationAttempt("diff", "unknown"),)),
        replace(items[0], attempts=(MutationAttempt("diff", "valid"),) * 4),
        replace(items[0], attempts=(MutationAttempt("diff", "valid"),) * 3),
        replace(items[0], final_training_fitness=float("nan")),
    ]:
        with pytest.raises(ValueError):
            compare_mutation_runs([bad, *items[1:]])
    with pytest.raises(ValueError):
        compare_mutation_runs([])


def test_empty_attempts_have_undefined_rates():
    items = [replace(run, attempts=()) for run in runs()]
    arm = compare_mutation_runs(items).groups[0].arms[0]
    assert arm.application_failure_rate is None and arm.valid_evaluation_rate is None


def test_paired_difference_uses_final_scores_without_rounding_away_gap():
    items = [
        replace(run, contract=replace(run.contract, initial_training_fitness=-1e20),
                final_training_fitness=score)
        for run, score in zip(runs(), (1.0, 1000.0, -3.0))
    ]
    arms = compare_mutation_runs(items).groups[0].arms
    assert [arm.change_vs_diff for arm in arms] == [0.0, 999.0, -4.0]


def test_nonfinite_paired_difference_is_rejected():
    items = [replace(run, contract=replace(run.contract, initial_training_fitness=0.0),
                     final_training_fitness=score)
             for run, score in zip(runs(), (-1e308, 1e308, 0.0))]
    with pytest.raises(ValueError, match="paired fitness change must be finite"):
        compare_mutation_runs(items)


@pytest.mark.parametrize("field", ["initial", "final"])
@pytest.mark.parametrize("score", [2**53 + 1, 10**400])
def test_unrepresentable_integer_fitness_is_rejected(field, score):
    items = [replace(run, contract=replace(run.contract, initial_training_fitness=float(2**53)),
                     final_training_fitness=float(2**53)) for run in runs()]
    if field == "initial":
        items = [replace(run, contract=replace(run.contract, initial_training_fitness=score))
                 for run in items]
    else:
        items[1] = replace(items[1], final_training_fitness=score)
    with pytest.raises(ValueError, match="training fitness"):
        compare_mutation_runs(items)


def test_representable_large_integer_fitness_is_accepted():
    items = [replace(run, contract=replace(run.contract, initial_training_fitness=float(2**53)),
                     final_training_fitness=score)
             for run, score in zip(runs(), (float(2**53), 2**53 + 2, float(2**53)))]
    full = compare_mutation_runs(items).groups[0].arms[1]
    assert full.training_fitness_change == full.change_vs_diff == 2
