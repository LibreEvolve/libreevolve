from collections.abc import Callable
from dataclasses import FrozenInstanceError
import json
from pathlib import Path
import shutil
import sys
from types import ModuleType

import pytest

from libreevolve.core.evaluator import CascadeEvaluator, preflight_evaluator_contracts
from libreevolve.problems.benchmarks.storage_tier import (
    ObjectFeatures, TierSpec, TraceEntry, simulate,
)
from libreevolve.problems.examples.storage_tier_placement import validate
from libreevolve.problems.loader import load_problem


TIERS = (
    TierSpec("NVMe", 4, 1.0, 2.0),
    TierSpec("SSD", 4, 5.0, 1.5),
    TierSpec("HDD", 8, 10.0, 1.0),
)


def obj(size=4, reads=1, writes=1, ttl=1):
    return ObjectFeatures(size, reads, writes, ttl)


def test_hand_accounting_expiry_and_same_tick_order():
    seen = []

    def choose(features, free, specs):
        seen.append(free)
        return 0 if free[0] >= features.size_bytes else 1

    trace = (TraceEntry(0, obj(ttl=2)), TraceEntry(1, obj()),
             TraceEntry(2, obj(reads=8, writes=0)))
    result = simulate(trace, TIERS, choose)
    assert seen == [(4, 4, 8), (0, 4, 8), (4, 4, 8)]
    assert result.placements == (0, 1, 0)
    # 14 accesses: 12 at 1 us and 2 at 5 us. 95th percentile is 5.
    # 12 logical write bytes produce 16 + 6 = 22 physical bytes.
    assert result.tail_latency_us == 5
    assert result.write_amplification == pytest.approx(22 / 12)
    assert result.combined_cost == pytest.approx(5 + 22 / 12)


def test_same_tick_preserves_input_order_and_immutable_arguments():
    seen = []
    def choose(features, free, specs):
        with pytest.raises(FrozenInstanceError):
            features.ttl = 9
        with pytest.raises(TypeError):
            free[0] = 10
        with pytest.raises(FrozenInstanceError):
            specs[0].capacity_bytes = 10
        seen.append(features.read_freq)
        return len(seen) - 1
    result = simulate((TraceEntry(0, obj(reads=3)), TraceEntry(0, obj(reads=2))), TIERS, choose)
    assert seen == [3, 2]
    assert result.placements == (0, 1)


@pytest.mark.parametrize("index", [-1, 3, True, 1.0, None])
def test_invalid_index_rejected(index):
    with pytest.raises(ValueError):
        simulate((TraceEntry(0, obj()),), TIERS, lambda *_: index)


def test_capacity_overflow_and_impossible_sizes_rejected():
    with pytest.raises(ValueError, match="capacity"):
        simulate((TraceEntry(0, obj()), TraceEntry(0, obj())), TIERS, lambda *_: 0)
    calls = []
    with pytest.raises(ValueError, match="size"):
        simulate((TraceEntry(0, obj(size=9)),), TIERS, lambda *args: calls.append(args))
    assert calls == []


@pytest.mark.parametrize("entry", [TraceEntry(-1, obj()), TraceEntry(0, obj(size=0)),
                                  TraceEntry(0, obj(ttl=0)), TraceEntry(0, obj(reads=-1)),
                                  TraceEntry(0, obj(writes=0.5))])
def test_bad_trace_rejected(entry):
    with pytest.raises(ValueError):
        simulate((entry,), TIERS, lambda *_: 0)


def test_out_of_order_trace_and_bad_specs_rejected():
    with pytest.raises(ValueError):
        simulate((TraceEntry(1, obj()), TraceEntry(0, obj())), TIERS, lambda *_: 0)
    with pytest.raises(ValueError):
        simulate((), TIERS[:2], lambda *_: 0)
    with pytest.raises(ValueError):
        simulate((), (TierSpec("bad", 4, float("nan"), 1), *TIERS[1:]), lambda *_: 0)


def test_empty_and_no_accesses():
    result = simulate((TraceEntry(0, obj(reads=0, writes=0)),), TIERS, lambda *_: 0)
    assert (result.tail_latency_us, result.write_amplification, result.combined_cost) == (0, 0, 0)
    assert simulate((), TIERS, lambda *_: 0).placements == ()


def test_frequency_aware_beats_naive_on_skewed_trace():
    trace = (TraceEntry(0, obj(reads=1, writes=0, ttl=10)),
             TraceEntry(1, obj(reads=100, writes=1, ttl=9)))
    def naive(features, free, specs):
        return next(i for i, available in enumerate(free) if available >= features.size_bytes)
    def aware(features, free, specs):
        order = (0, 1, 2) if features.read_freq >= 10 else (2, 1, 0)
        return next(i for i in order if free[i] >= features.size_bytes)
    baseline = simulate(trace, TIERS, naive)
    improved = simulate(trace, TIERS, aware)
    assert baseline.placements == (0, 1)
    assert improved.placements == (2, 0)
    assert improved.combined_cost < baseline.combined_cost


def test_percentile_boundary_and_equal_latency_ties():
    tiers = (TierSpec("a", 4, 1, 1), TierSpec("b", 4, 1, 1),
             TierSpec("c", 4, 10, 1))
    trace = (TraceEntry(0, obj(reads=94, writes=0)),
             TraceEntry(0, obj(reads=1, writes=0)),
             TraceEntry(0, obj(reads=5, writes=0)))
    picks = iter((0, 1, 2))
    assert simulate(trace, tiers, lambda *_: next(picks)).tail_latency_us == 1


def test_validation_precedes_all_policy_calls_and_policy_errors_propagate():
    calls = []
    with pytest.raises(ValueError):
        simulate((TraceEntry(0, obj()), TraceEntry(1, obj(ttl=0))), TIERS,
                 lambda *args: calls.append(args))
    assert not calls
    def fail(*args):
        raise RuntimeError("policy failed")
    with pytest.raises(RuntimeError, match="policy failed"):
        simulate((TraceEntry(0, obj()),), TIERS, fail)


def test_numeric_accounting_overflow_is_rejected():
    tiers = (TierSpec("a", 4, 1, 1e308), *TIERS[1:])
    with pytest.raises(ValueError, match="numeric range"):
        simulate((TraceEntry(0, obj()),), tiers, lambda *_: 0)


EXAMPLE = Path(validate.__file__).parent
SEED = (EXAMPLE / "initial_programs/seed.py").read_text(encoding="utf-8")
AWARE = """
def select_tier(obj, free, specs):
    if obj.read_freq + obj.write_freq < 10:
        order = (2, 1, 0)
    elif obj.write_freq > obj.read_freq:
        order = (1, 0, 2)
    else:
        order = (0, 1, 2)
    return next(i for i in order if free[i] >= obj.size_bytes)
"""


def test_seed_averages_per_trace_costs_not_pooled_operations() -> None:
    # First-fit p95 lands on HDD, SSD, HDD respectively. Each ratio uses
    # only the bytes written in its own trace, regardless of trace volume.
    tail = (14 + 5 + 14) / 3
    amplification = (
        (736 * 1.25 + 24) / 760
        + (2520 * 2.5 + 12 * 1.25) / 2532
        + (54 * 2.5 + 360) / 414
    ) / 3
    result = validate.evaluate(SEED)
    assert result["tail_latency_us"] == pytest.approx(tail)
    assert result["write_amplification"] == pytest.approx(amplification)
    assert result["negative_cost"] == pytest.approx(-tail - amplification)


@pytest.mark.parametrize("evaluate", [validate.evaluate, validate.evaluate_holdout])
def test_typed_dataclass_policy_matches_seed(
    evaluate: Callable[[str], validate.Metrics], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(sys.modules, "_candidate", raising=False)
    code = SEED.replace("def select_tier(", """from dataclasses import dataclass

@dataclass
class State:
    count: int = 0


def select_tier(""")
    baseline = evaluate(SEED)
    assert baseline["is_valid"]
    assert evaluate(code) == baseline
    assert "_candidate" not in sys.modules


def test_candidate_module_is_fresh_and_restored_even_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous = ModuleType("_candidate")
    monkeypatch.setitem(sys.modules, "_candidate", previous)
    code = """
import sys
assert 'seen' not in globals()
seen = True

def select_tier(*args):
    assert sys.modules[__name__].__dict__ is globals()
    return 2
"""
    assert validate.evaluate(code)["is_valid"]
    assert sys.modules["_candidate"] is previous
    assert not validate.evaluate("def select_tier(*args): raise SystemExit()")["is_valid"]
    assert sys.modules["_candidate"] is previous


@pytest.mark.parametrize("evaluate", [validate.evaluate, validate.evaluate_holdout])
def test_write_and_frequency_aware_policy_beats_first_fit(
    evaluate: Callable[[str], validate.Metrics],
) -> None:
    baseline = evaluate(SEED)
    aware = evaluate(AWARE)
    assert baseline["is_valid"] and aware["is_valid"]
    assert evaluate(SEED) == baseline
    assert evaluate(AWARE) == aware
    assert aware["negative_cost"] > baseline["negative_cost"]
    assert aware["tail_latency_us"] < baseline["tail_latency_us"]
    assert aware["write_amplification"] < baseline["write_amplification"]
    for metrics in (baseline, aware):
        assert metrics["negative_cost"] == pytest.approx(
            -metrics["tail_latency_us"] - metrics["write_amplification"]
        )


@pytest.mark.parametrize("evaluate", [validate.evaluate, validate.evaluate_holdout])
@pytest.mark.parametrize("code", [
    "select_tier = None",
    "def select_tier(*args): return True",
    "def select_tier(*args): return -1",
    "def select_tier(*args): return 3",
    "def select_tier(*args): return 0",  # first placement fits, later overflow
    "def select_tier(*args): raise RuntimeError()",
    "def select_tier(*args): raise SystemExit()",
])
def test_failed_policy_has_no_partial_credit(
    evaluate: Callable[[str], validate.Metrics], code: str,
) -> None:
    assert evaluate(code) == {
        "negative_cost": -16.5, "tail_latency_us": 14.0,
        "write_amplification": 2.5, "is_valid": False,
    }


def test_bursts_shift_capacity_pressure_and_do_not_call_training(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    all_hdd = "def select_tier(*args): return 2"
    assert validate.evaluate(all_hdd) == {
        "negative_cost": -15.0, "tail_latency_us": 14.0,
        "write_amplification": 1.0, "is_valid": True,
    }
    bursts = json.loads((EXAMPLE / "held_out/bursts.json").read_text(encoding="utf-8"))
    assert all(len({row[0] for row in trace}) < len(trace) for trace in bursts)
    assert all(len({e.tick for e in trace}) == len(trace) for trace in validate.training_cases())
    monkeypatch.setattr(validate, "training_cases", lambda: pytest.fail("training requested"))
    assert validate.evaluate_holdout(all_hdd)["is_valid"] is False
    assert validate.evaluate_holdout(SEED)["is_valid"] is True


def test_copied_problem_scores_training_only_in_subprocess(tmp_path: Path) -> None:
    root = shutil.copytree(EXAMPLE, tmp_path / EXAMPLE.name, ignore=shutil.ignore_patterns("__pycache__"))
    # Any accidental read for scoring would encounter invalid JSON.
    sentinel = "report-only evidence must not reach candidate inputs or results"
    (root / "held_out/bursts.json").write_text(sentinel, encoding="utf-8")
    problem = load_problem(root)
    assert problem.primary_metric == "negative_cost"
    assert problem.held_out is not None
    assert problem.initial_programs == [SEED]
    assert sentinel not in problem.task_description
    assert sentinel not in str(problem.context_files)
    assert sentinel not in str(problem.initial_workspaces)
    preflight_evaluator_contracts(problem)
    evaluator = CascadeEvaluator(problem)
    seed = evaluator.evaluate(problem.initial_programs[0], None)
    assert seed.is_valid, (seed.error, seed.stderr)
    assert seed.metrics == validate.evaluate(SEED)
    assert sentinel not in str(seed.metrics)
    assert seed.fitness == pytest.approx((16.5 + seed.metrics["negative_cost"]) / 16.5)
    assert evaluator.evaluate(AWARE, None).fitness > seed.fitness >= 0
    invalid = evaluator.evaluate("def select_tier(*args): return 0", None)
    assert not invalid.is_valid and invalid.error == "domain_invalid"
    assert invalid.fitness < 0
