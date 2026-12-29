from fractions import Fraction
import math
from pathlib import Path
import random

import numpy as np
import pytest

from libreevolve.cli_benchmarks import scaffold_problem
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.examples.job_shop_scheduling import validate
from libreevolve.problems.loader import load_problem
from libreevolve.problems.benchmarks.job_shop import (
    Instance, evaluate, fifo, generate_instance, most_work_remaining,
    shortest_processing_time, simulate,
)


def assert_schedule(instance, result):
    assert len(result.schedule) == sum(map(len, instance.routes))
    by_job = {}
    by_machine = {}
    for op in result.schedule:
        machine, duration = instance.routes[op.job][op.op_index]
        assert op.machine == machine and op.end - op.start == duration
        assert op.start >= 0
        by_job.setdefault(op.job, []).append(op)
        by_machine.setdefault(machine, []).append(op)
    for job, ops in by_job.items():
        ops.sort(key=lambda op: op.op_index)
        assert [op.op_index for op in ops] == list(range(len(instance.routes[job])))
        assert all(a.end <= b.start for a, b in zip(ops, ops[1:]))
    for ops in by_machine.values():
        ops.sort(key=lambda op: op.start)
        assert all(a.end <= b.start for a, b in zip(ops, ops[1:]))
    assert result.makespan == max(op.end for op in result.schedule)


def test_hand_solved_and_dispatch_changes_makespan():
    instance = Instance((((0, 3), (1, 2)), ((0, 1), (1, 4))), (5, 5), 2)
    first = simulate(instance, fifo)
    spt = simulate(instance, shortest_processing_time)
    assert first.makespan == 9
    assert spt.makespan == 7
    assert_schedule(instance, first)
    assert_schedule(instance, spt)
    result = evaluate([instance], shortest_processing_time)
    assert result.makespans == (7,)
    assert result.fifo_ratios == (9 / 7,)
    assert result.spt_ratios == (1.0,)
    assert result.mean_fifo_ratio == 9 / 7
    assert result.mean_spt_ratio == 1.0


def test_simultaneous_completions_and_five_inputs():
    instance = Instance((((0, 2), (2, 1)), ((1, 2), (2, 3))), (8, 9), 3)
    calls = []
    def priority(*args):
        calls.append(args)
        return args[0]
    result = simulate(instance, priority)
    assert_schedule(instance, result)
    assert [(x.job, x.start) for x in result.schedule if x.machine == 2] == [(1, 2), (0, 5)]
    assert (1, 1, 4, 1, 8) in calls
    assert (3, 3, 4, 1, 9) in calls
    assert all(len(call) == 5 for call in calls)


def test_fifo_ties_use_ready_time_then_job_order():
    instance = Instance((((0, 3), (1, 1)), ((1, 2), (0, 1)), ((0, 1),)), (10, 10, 10), 2)
    result = simulate(instance, fifo)
    assert [(x.job, x.op_index) for x in result.schedule if x.machine == 0] == [(0, 0), (2, 0), (1, 1)]
    assert_schedule(instance, result)


@pytest.mark.parametrize('bad', [
    float('nan'), float('inf'), -float('inf'), 'x', None, True,
    np.timedelta64(1000, 'ps'), np.timedelta64(2, 'ns'),
    np.timedelta64(1, 's'), np.timedelta64('NaT', 'ns'),
])
def test_reject_invalid_priorities(bad):
    instance = Instance((((0, 1),),), (1,), 1)
    with pytest.raises(ValueError, match='priority'):
        simulate(instance, lambda *args: bad)


@pytest.mark.parametrize("lower,higher", [
    (np.float64(2**53), 2**53 + 1),
    (np.float64(2**53), Fraction(2**53 * 3 + 1, 3)),
    (np.float32(2**24), 2**24 + 1),
    (np.int64(2**53), 2**53 + 1),
])
def test_mixed_priority_types_preserve_exact_order(lower, higher):
    instance = Instance((((0, 3), (1, 2)), ((0, 1), (1, 4))), (0, 1), 2)
    result = simulate(instance, lambda duration, remaining, load, index, due: (lower, higher)[due])
    assert result.schedule[0].job == 1
    assert result.makespan == 7
    assert_schedule(instance, result)


@pytest.mark.skipif(
    np.finfo(np.longdouble).maxexp <= np.finfo(np.float64).maxexp,
    reason="longdouble needs a wider exponent range than float64",
)
def test_longdouble_priority_beyond_float_range():
    instance = Instance((((0, 1),), ((0, 2),)), (0, 1), 1)
    large = np.longdouble("1e400")
    priorities = (int(large) - 1, large)
    result = simulate(instance, lambda *args: priorities[args[-1]])
    assert [op.job for op in result.schedule] == [1, 0]
    assert_schedule(instance, result)


def test_large_fraction_priorities_preserve_exact_order():
    instance = Instance((((0, 1),), ((0, 2),)), (0, 1), 1)
    result = simulate(
        instance, lambda duration, remaining, load, index, due: Fraction(10**400 + due, 3)
    )
    assert [op.job for op in result.schedule] == [1, 0]
    assert_schedule(instance, result)


def test_large_integer_priorities_and_evaluation():
    duration = 10**400
    instance = Instance((((0, duration),),), (0,), 1)
    for rule in (shortest_processing_time, most_work_remaining):
        result = simulate(instance, rule)
        assert result.makespan == duration
        assert_schedule(instance, result)
    evaluation = evaluate([instance], fifo)
    assert evaluation.makespans == (duration,)
    assert evaluation.fifo_ratios == (1.0,)
    assert evaluation.spt_ratios == (1.0,)


@pytest.mark.parametrize('routes,due,machines', [
    ((), (), 1), ((((0, 1),),), (), 1), (((),), (1,), 1),
    ((((0, 0),),), (1,), 1), ((((0, 1.5),),), (1,), 1),
    ((((1, 1),),), (1,), 1), ((((True, 1),),), (1,), 1),
    ((((0, 1),),), (float('nan'),), 1), ((((0, 1),),), (1,), 0),
])
def test_invalid_instances(routes, due, machines):
    with pytest.raises(ValueError):
        Instance(routes, due, machines)


@pytest.mark.parametrize('size', [6, 10])
def test_seeded_baselines_and_local_rng(size):
    random.seed(42)
    expected = random.random()
    random.seed(42)
    instance = generate_instance(size, size, seed=123)
    assert random.random() == expected
    assert instance == generate_instance(size, size, seed=123)
    assert instance != generate_instance(size, size, seed=124)
    assert all(sorted(m for m, _ in route) == list(range(size)) for route in instance.routes)
    expected_makespans = {6: (130, 144, 129), 10: (221, 226, 196)}
    for rule, expected_makespan in zip(
        (fifo, shortest_processing_time, most_work_remaining), expected_makespans[size]
    ):
        result = simulate(instance, rule)
        assert result.makespan == expected_makespan
        assert_schedule(instance, result)
        assert result == simulate(instance, rule)
        score = evaluate([instance], rule)
        assert math.isfinite(score.mean_fifo_ratio) and math.isfinite(score.mean_spt_ratio)


def test_evaluate_mean_of_individual_ratios_and_empty_corpus():
    cases = [Instance((((0, 3), (1, 2)), ((0, 1), (1, 4))), (5, 5), 2),
             Instance((((0, 2),),), (2,), 1)]
    result = evaluate(cases, shortest_processing_time)
    assert result.mean_fifo_ratio == pytest.approx((9 / 7 + 1) / 2)
    with pytest.raises(ValueError):
        evaluate([], fifo)


EXAMPLE = Path(validate.__file__).parent
MWKR = "def priority(duration, remaining, load, index, due): return remaining"


def test_training_and_reporting_use_disjoint_deterministic_instances() -> None:
    training = validate.training_cases()
    reporting = validate.holdout_cases()
    assert training == validate.training_cases()
    assert reporting == validate.holdout_cases()
    assert len(set(training + reporting)) == 16
    for cases in (training, reporting):
        assert [(len(case.routes), case.machine_count) for case in cases] == (
            [(6, 6)] * 4 + [(10, 10)] * 4
        )
    problem = load_problem(EXAMPLE)
    assert problem.held_out is not None
    prompt = str(problem.prompt_material())
    for seed in (EXAMPLE / "held_out/seeds.txt").read_text(encoding="utf-8").split():
        assert seed not in prompt
    # The search runner denies reads of held_out/ even when it is present.
    result = CascadeEvaluator(problem).evaluate(MWKR, None)
    assert result.is_valid, (result.error, result.stderr)
    assert result.metrics == validate.evaluate(MWKR)
    assert result.metrics != validate.evaluate_holdout(MWKR)


def test_dispatch_scores_match_each_split_and_improve_on_seed() -> None:
    problem = load_problem(EXAMPLE)
    seed, = problem.initial_programs
    assert problem.primary_metric == "mean_spt_ratio"
    assert validate.evaluate(seed)["mean_spt_ratio"] == 1.0
    assert validate.evaluate("def priority(*args): return 0")["mean_fifo_ratio"] == 1.0
    for score, cases in (
        (validate.evaluate, validate.training_cases()),
        (validate.evaluate_holdout, validate.holdout_cases()),
    ):
        expected = evaluate(cases, most_work_remaining)
        assert score(MWKR) == {
            "is_valid": True,
            "mean_spt_ratio": expected.mean_spt_ratio,
            "mean_fifo_ratio": expected.mean_fifo_ratio,
        }
    assert validate.evaluate(MWKR)["mean_spt_ratio"] > 1.0


@pytest.mark.parametrize("code", [
    "priority = None",
    "def priority(): return 5",
    "def priority(*args): raise RuntimeError",
    "def priority(*args): return float('inf')",
    "def priority(*args): return float('-inf')",
    "def priority(d, r, load, index, due): return float('nan') if index == 9 else 0",
])
def test_invalid_rule_gets_no_partial_score(code: str) -> None:
    invalid = {"is_valid": False, "mean_spt_ratio": 0.0, "mean_fifo_ratio": 0.0}
    assert validate.evaluate(code) == invalid
    assert validate.evaluate_holdout(code) == invalid


def test_scaffold_runs_without_reporting_data_and_preserves_headroom(tmp_path: Path) -> None:
    target = tmp_path / "shop"
    report = scaffold_problem("job_shop_scheduling", target)
    assert report.seed_count == 1
    assert not (target / "held_out").exists()
    problem = load_problem(target)
    assert problem.held_out is None
    evaluator = CascadeEvaluator(problem)
    seed, = problem.initial_programs
    baseline = evaluator.evaluate(seed, None)
    assert baseline.is_valid, (baseline.error, baseline.stderr)
    assert baseline.metrics == validate.evaluate(seed)
    better = evaluator.evaluate(MWKR, None)
    assert better.is_valid and better.fitness > baseline.fitness
    bad = evaluator.evaluate("def priority(*args): return float('nan')", None)
    assert not bad.is_valid and bad.error == "domain_invalid"
