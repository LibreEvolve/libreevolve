"""Offline resource-example controls through the search evaluator's subprocess."""

import pytest

from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.benchmarks.example_scope import examples_root
from libreevolve.problems.loader import load_problem


INVALID_METRICS = {
    "bin_packing": {
        "quality": 0.0, "is_valid": False, "total_bins": 0,
        "lower_bound_bins": 0, "case_count": 0,
    },
    "scheduling_vector_bp": {
        "quality": 0.0, "is_valid": False, "stranded_cpu_fraction": 0.0,
        "stranded_mem_fraction": 0.0, "unplaced_fraction": 0.0,
        "placed_tasks": 0, "case_count": 0,
    },
}

# The printed score is candidate output, not a validator result.
BAD_PACKING = '''\
def pack(items, capacity):
    print("quality=1.0 is_valid=True")
    return [] if items else [[1]]
'''
MUTATING_PACKER = '''\
calls = 0
def pack(items, capacity):
    global calls
    calls += 1
    print("quality=1.0 is_valid=True")
    if calls == 3:
        print("corrupting after valid calls")
        items.clear()
        return []
    bins = []
    for item in items:
        if not bins or sum(bins[-1]) + item > capacity:
            bins.append([])
        bins[-1].append(item)
    return bins
'''
BAD_SCHEDULER = '''\
def choose_machine(demand, free, capacity):
    print("quality=1.0 is_valid=True")
    return len(free)
'''
LATE_BAD_SCHEDULER = '''\
calls = 0
def choose_machine(demand, free, capacity):
    global calls
    calls += 1
    print("quality=1.0 is_valid=True")
    if calls == 3:
        print("invalid index after first fit")
        return len(free)
    for index, (cpu, mem) in enumerate(free):
        if demand[0] <= cpu and demand[1] <= mem:
            return index
'''


def evaluate(problem_id, source):
    problem = load_problem(examples_root() / problem_id)
    return CascadeEvaluator(problem).evaluate(source, None)


@pytest.mark.parametrize("problem_id", sorted(INVALID_METRICS))
def test_seed_is_eligible_on_training_cases(problem_id):
    seed = (examples_root() / problem_id / "initial_programs" / "seed.py").read_text(
        encoding="utf-8"
    )
    result = evaluate(problem_id, seed)
    assert result.is_valid is True, (result.error, result.stderr, result.metadata)
    assert result.error is None
    assert result.metrics["is_valid"] is True
    assert result.metrics["quality"] > 0
    assert result.metrics["case_count"] > 0
    assert result.fitness >= 0


@pytest.mark.parametrize(
    "problem_id,source,marker",
    [
        ("bin_packing", BAD_PACKING, "quality=1.0 is_valid=True"),
        ("bin_packing", MUTATING_PACKER, "corrupting after valid calls"),
        ("scheduling_vector_bp", BAD_SCHEDULER, "quality=1.0 is_valid=True"),
        ("scheduling_vector_bp", LATE_BAD_SCHEDULER, "invalid index after first fit"),
    ],
    ids=["packing-spoof", "packing-input-mutation", "scheduling-spoof", "scheduling-late"],
)
def test_invalid_output_discards_all_training_credit(problem_id, source, marker):
    result = evaluate(problem_id, source)
    assert marker in result.stdout
    assert "quality=1.0 is_valid=True" in result.stdout
    assert result.is_valid is False, (result.error, result.stderr, result.metadata)
    assert result.error == "domain_invalid"
    assert result.fitness < 0
    assert result.metrics == INVALID_METRICS[problem_id]
