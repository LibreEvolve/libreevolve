"""Offline checks for the streaming bin-covering helper and bundled task."""
from decimal import Decimal
from fractions import Fraction
import json
import random

from click.testing import CliRunner
import numpy as np
import pytest

from libreevolve import cli_benchmarks as bench
from libreevolve.cli import cli
from libreevolve.core.candidate import CandidateWorkspace, extract_evolve_blocks
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.core.reference_verifier import run_reference_verification
from libreevolve.problems.benchmarks.online_bin_covering import CoveringResult, simulate
from libreevolve.problems.examples.online_bin_covering import validate
from libreevolve.problems.examples.online_bin_covering.held_out.validate_holdout import (
    evaluate_holdout,
    held_out_cases,
)
from libreevolve.problems.examples.online_bin_covering.initial_programs.seed import place_item
from libreevolve.problems.loader import load_problem


NAME = "online_bin_covering"


def next_fit(item, loads):
    return len(loads) - 1 if loads else None


def test_exact_fill_overshoot_and_closed_bin_removal():
    seen = []

    def place(item, loads):
        seen.append((item, loads))
        return 0 if loads else None

    result = simulate(items=[0.1, 0.2, 0.7, 0.8, 0.4, 0.1], place_item=place)
    assert isinstance(result, CoveringResult)
    assert result.covered_loads == (Fraction(1), Fraction(6, 5))
    assert result.open_loads == (Fraction(1, 10),)
    assert result.covered_count == 2
    assert result.volume_bound == 2
    assert result.ratio == 1
    assert seen[3][1] == () and seen[5][1] == ()


def test_fixed_width_fraction_components_do_not_overflow():
    item = Fraction(np.int64(2**62), 2**62 + 1)
    result = simulate([item, item], next_fit)
    expected = Fraction(2**63, 2**62 + 1)
    assert result.covered_loads == (expected,)
    assert result.open_loads == ()
    assert result.total_volume == expected
    assert result.volume_bound == 1
    assert result.ratio == 1


def test_policy_receives_fraction_with_unbounded_integers():
    def place(item, loads):
        assert type(item.numerator) is int
        assert type(item.denominator) is int
        return None

    simulate([Fraction(np.int64(1), np.int64(3))], place)


def test_callback_snapshots_can_be_reused_as_items():
    seen = []

    def save(item, loads):
        seen.append((item, loads))
        return next_fit(item, loads)

    simulate([Fraction(2, 5), Fraction(1, 5)], save)
    result = simulate([seen[0][0], seen[1][1][0], seen[1][0]], next_fit)
    assert result.covered_loads == (Fraction(1),)
    assert result.total_volume == Fraction(1)


def test_fraction_subclass_components_are_normalized_and_validated():
    class FractionSubclass(Fraction):
        pass

    item = FractionSubclass(np.int64(2**62), 2**62 + 1)
    result = simulate([item, item], next_fit)
    assert result.covered_loads == (Fraction(2**63, 2**62 + 1),)
    assert type(result.total_volume.numerator) is int
    assert type(result.total_volume.denominator) is int
    with pytest.raises(ValueError, match='positive and finite'):
        simulate([FractionSubclass(0)], next_fit)


def test_empty_and_subthreshold_volume_have_defined_ratio():
    for items, loads in [([], ()), ([0.2], (Fraction(1, 5),))]:
        result = simulate(items, next_fit)
        assert result.covered_count == result.volume_bound == 0
        assert result.ratio == 1
        assert result.open_loads == loads


def test_can_open_several_bins_and_select_index():
    choices = iter([None, None, 0, 0])
    result = simulate([0.4, 0.5, 0.7, 0.5], lambda *_: next(choices))
    assert result.covered_loads == (Fraction(11, 10), Fraction(1))
    assert result.open_loads == ()


@pytest.mark.parametrize('choice', [-1, 1, True, False, 0.0, '0'])
def test_invalid_decisions_stop_consumption(choice):
    consumed = []

    def stream():
        for item in [0.2, 0.3, 0.4]:
            consumed.append(item)
            yield item

    calls = []

    def place(item, loads):
        calls.append((item, loads))
        return None if len(calls) == 1 else choice

    with pytest.raises(ValueError):
        simulate(stream(), place)
    assert consumed == [0.2, 0.3]
    assert len(calls) == 2


@pytest.mark.parametrize('bad', [0, -1, float('nan'), float('inf'), True, '0.5', None])
def test_invalid_item_never_reaches_callback(bad):
    calls = []
    with pytest.raises(ValueError):
        simulate([bad], lambda *args: calls.append(args))
    assert calls == []


def test_policy_can_compare_items_and_loads_with_floats():
    def place(item, loads):
        if not loads:
            assert item == 0.25
            return None
        assert item > 0.5
        assert loads[0] == 0.25
        return 0 if loads[0] < 0.5 else None

    result = simulate([0.25, 0.75], place)
    assert result.covered_loads == (Fraction(1),)
    assert result.open_loads == ()


@pytest.mark.parametrize('source', [0.1, Decimal('0.1')])
def test_snapshot_conversions_are_exact_and_read_only(source):
    def place(item, loads):
        convert = item.from_float if isinstance(source, float) else item.from_decimal
        value = convert(source)
        assert value == Fraction(source)
        with pytest.raises(AttributeError):
            value._numerator = 9
        return None

    simulate([0.1], place)


def test_snapshot_and_its_values_are_immutable_and_detached():
    snapshots = []

    def place(item, loads):
        snapshots.append(loads)
        if loads:
            with pytest.raises(TypeError):
                loads[0] = 99
            with pytest.raises(AttributeError):
                loads.clear()
        return 0 if loads else None

    result = simulate([0.4, 0.4, 0.4], place)
    assert snapshots == [(), (Fraction(2, 5),), (Fraction(4, 5),)]
    assert result.covered_loads == (Fraction(6, 5),)


def test_callback_values_reject_assignment_and_cannot_corrupt_simulation():
    def place(item, loads):
        for value in (item, *loads):
            with pytest.raises(AttributeError):
                value._numerator = 9
            with pytest.raises(AttributeError):
                value._denominator = 1
            with pytest.raises(AttributeError):
                del value._numerator
        # Even bypassing the normal attribute guard must only alter copies.
        object.__setattr__(item, '_numerator', 9)
        if loads:
            object.__setattr__(loads[0], '_numerator', 9)
        return 0 if loads else None

    result = simulate([0.4, 0.4, 0.4], place)
    assert result.covered_loads == (Fraction(6, 5),)
    assert result.open_loads == ()
    assert result.total_volume == Fraction(6, 5)
    assert result.volume_bound == 1
    assert result.ratio == 1


def test_mutated_callback_copies_do_not_change_open_loads_or_volume():
    def place(item, loads):
        object.__setattr__(item, '_denominator', 1)
        if loads:
            object.__setattr__(loads[0], '_numerator', 9)
        return 0 if loads else None

    result = simulate([0.4, 0.4], place)
    assert result.covered_loads == ()
    assert result.open_loads == (Fraction(4, 5),)
    assert result.total_volume == Fraction(4, 5)
    assert result.volume_bound == 0


def test_identical_prefixes_give_identical_observations_without_reading_future():
    def run(future):
        consumed = []
        seen = []

        def source():
            for item in [0.3, 0.4, *future]:
                consumed.append(item)
                yield item

        def place(item, loads):
            seen.append((item, loads, len(consumed)))
            return next_fit(item, loads)

        simulate(source(), place)
        return seen

    a, b = run([0.3]), run([0.9, 0.8])
    assert a[:2] == b[:2]
    assert [entry[2] for entry in a] == [1, 2, 3]


@pytest.mark.parametrize('family', ['uniform', 'weibull'])
def test_seeded_next_fit_streams_match_independent_reference(family):
    rng = random.Random(42)
    values = [min(1.0, rng.random() if family == 'uniform' else rng.weibullvariate(0.4, 1.5))
              for _ in range(500)]
    items = [Fraction(str(x)) for x in values]
    load = Fraction(0)
    closed = []
    for item in items:
        load += item
        if load >= 1:
            closed.append(load)
            load = Fraction(0)
    result = simulate(iter(values), next_fit)
    assert result.covered_loads == tuple(closed)
    assert result.open_loads == ((load,) if load else ())
    assert result.volume_bound == sum(items) // 1
    assert result.ratio == Fraction(len(closed), result.volume_bound)
    assert result == simulate(iter(values), next_fit)


def test_large_item_covers_immediately_and_contributes_full_volume():
    result = simulate([2.5, 0.5, 0.5], next_fit)
    assert result.covered_loads == (Fraction(5, 2), Fraction(1))
    assert result.total_volume == Fraction(7, 2)
    assert result.volume_bound == 3
    assert result.ratio == Fraction(2, 3)


def test_policy_failure_propagates_without_consuming_the_future():
    consumed = []

    def source():
        for item in [0.2, 0.3]:
            consumed.append(item)
            yield item

    def fail(*args):
        raise RuntimeError('policy failed')

    with pytest.raises(RuntimeError, match='policy failed'):
        simulate(source(), fail)
    assert consumed == [0.2]


def _seed_code():
    return bench.seed_workspace(bench.get_benchmark(NAME)).code


def _next_fit_ratio(case):
    # Independent integer accounting: discard overshoot rather than carrying it.
    rng = random.Random(case["seed"])
    total = load = covered = 0
    for _ in range(case["count"]):
        draw = rng.random() if case["family"] == "uniform" else rng.weibullvariate(0.4, 1.5)
        ticks = min(999, max(1, round(1000 * draw)))
        total += ticks
        load += ticks
        if load >= 1000:
            covered += 1
            load = 0
    return Fraction(covered, total // 1000)


@pytest.mark.parametrize("cases,evaluate", [
    (validate.training_cases, validate.evaluate),
    (held_out_cases, evaluate_holdout),
])
def test_seed_scores_match_independent_next_fit_on_both_splits(cases, evaluate):
    code = _seed_code()
    block, = extract_evolve_blocks(code)
    assert block.name == "place_item" and "def place_item(" in block.content
    assert "play_stream" not in block.content
    assert {case["family"] for case in cases()} == {"uniform", "weibull"}
    ratios = [_next_fit_ratio(case) for case in cases()]
    state = random.getstate()
    result = evaluate(code)
    assert evaluate(code) == result
    assert random.getstate() == state
    assert result["is_valid"] and 0 < result["mean_ratio"] < 1
    assert result["mean_ratio"] == float(sum(ratios) / len(ratios))
    assert result["worst_ratio"] == float(min(ratios))
    assert result["outputs"]["stream_count"] == len(cases())


@pytest.mark.parametrize("code", [
    "def place_item(item, loads): return -1",
    "def place_item(item, loads): return len(loads)",
    "def place_item(item, loads): return False",
    "def place_item(item, loads): return (0, 1, 1.0)",
    "def place_item(item, loads):\n    if loads: loads[0] = 1",
    "def place_item(item, loads): item._numerator = 1000",
    "def place_item(item, loads): object.__setattr__(item, '_denominator', 1)",
    "def place_item(item, loads, future_items): return next(future_items)",
    "def place_item(item, loads): return next(items)",
    "place_item = 12",
    "invalid syntax!",
])
def test_invalid_indices_lookahead_and_capacity_tampering_fail_closed(code):
    for evaluate in (validate.evaluate, evaluate_holdout):
        result = evaluate(code)
        assert result["is_valid"] is False
        assert result["mean_ratio"] == result["worst_ratio"] == 0
        assert result["outputs"]["reason"]


def test_holdout_never_enters_prompts_search_or_reference_bundle(tmp_path):
    source = bench.problem_source(NAME)
    problem = load_problem(source)
    assert problem.held_out is not None
    assert problem.primary_metric == "mean_ratio"
    public = validate.reference_cases("")
    private = held_out_cases()
    assert public == validate.training_cases()
    assert {c["seed"] for c in public}.isdisjoint(c["seed"] for c in private)
    prompt = str(problem.prompt_material())
    assert "held_out" not in prompt and "evaluate_holdout" not in prompt
    assert all(str(c["seed"]) not in prompt for c in private)
    assert not validate.reference_score("", private, _next_fit_traces(private))["is_valid"]
    assert not hasattr(validate, "evaluate_holdout")
    assert evaluate_holdout(place_item) == evaluate_holdout(_seed_code())

    scaffold = tmp_path / "task"
    report = bench.scaffold_problem(NAME, scaffold)
    assert report.seed_count == report.evaluator_contracts == 1
    bundle = tmp_path / "reference"
    bench.build_reference_bundle(bench.get_benchmark(NAME), bundle)
    for root in (scaffold, bundle):
        assert not (root / "held_out").exists()
        for path in root.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            assert all(str(c["seed"]) not in text for c in private)
    evaluator = CascadeEvaluator(load_problem(scaffold))
    result = evaluator.evaluate(_seed_code(), None)
    assert result.is_valid, (result.error, result.stderr)
    assert result.metrics["mean_ratio"] == validate.evaluate(_seed_code())["mean_ratio"]
    assert not evaluator.evaluate("def place_item(item, loads): return -1", None).is_valid


def _next_fit_traces(cases):
    traces = []
    for case in cases:
        load = Fraction(0)
        trace = []
        for item in validate.items(case):
            trace.append(0 if load else None)
            load += item
            if load >= 1:
                load = Fraction(0)
        traces.append(trace)
    return traces


def test_reference_waits_for_each_observation_before_drawing_again(monkeypatch, tmp_path):
    entry = tmp_path / "main.py"
    entry.write_text('''
from fractions import Fraction
from pathlib import Path
calls = 0
def place_item(item, loads):
    global calls
    assert isinstance(item, Fraction) and isinstance(loads, tuple)
    assert loads == [(), (Fraction(1, 4),), (Fraction(1, 4), Fraction(1, 2)),
                     (Fraction(1, 2),)][calls]
    calls += 1
    Path("seen").write_text(str(calls))
    return None if calls <= 2 else 0
''', encoding="utf-8")

    def stream(case):
        for count, ticks in enumerate([1, 2, 3, 2], start=1):
            yield Fraction(ticks, 4)
            assert (tmp_path / "seen").read_text() == str(count)

    monkeypatch.setattr(validate, "items", stream)
    traces = validate.reference_interact(
        validate.training_cases()[:1], str(tmp_path), str(entry), "place_item"
    )
    assert traces == [[None, None, 0, 0]]


def test_cli_uses_only_place_item_and_agrees_with_stateful_search():
    code = '''
calls = 0
def place_item(item, loads):
    global calls
    calls += 1
    return None if len(loads) < 2 else (calls % 2 if item > 0.5 else 1)

def play_stream(case):
    raise AssertionError("must not receive stream metadata")
'''
    result = bench.verify_benchmark(bench.get_benchmark(NAME), CandidateWorkspace.from_code(code))
    assert result.passed and result.entrypoint == "place_item"
    assert result.score == validate.evaluate(code)["mean_ratio"] > 0


def test_positive_precomputed_traces_are_not_a_policy(tmp_path):
    cases = validate.reference_cases("")
    traces = _next_fit_traces(cases)
    assert validate.reference_score("", cases, traces)["score"] > 0
    code = f"answers = iter({traces!r})\ndef play_stream(case): return next(answers)\n"
    for evaluate in (validate.evaluate, evaluate_holdout):
        assert evaluate(code)["outputs"]["reason"] == "missing_place_item"
    candidate = tmp_path / "trace_only.py"
    candidate.write_text(code, encoding="utf-8")
    for args in ([], ["--entrypoint", "play_stream"]):
        result = CliRunner().invoke(cli, [
            "benchmark", "verify", NAME, "--candidate", str(candidate), "--json", *args,
        ])
        assert result.exit_code != 0, result.output
        verdict = json.loads(result.output)
        assert not verdict["accepted"] and not verdict["validity"]["passed"]
        assert verdict["validity"]["reason"] == "candidate_failed"


@pytest.mark.parametrize("body", [
    "return -1", "return len(loads)", "return False", "return (0, 1.0)",
    "if loads: loads[0] = 1", "object.__setattr__(item, '_denominator', 1)",
    "return next(items)",
])
def test_cli_rejects_invalid_placements_and_tampering(body):
    code = f"def place_item(item, loads):\n    {body}\n"
    result = bench.verify_benchmark(bench.get_benchmark(NAME), CandidateWorkspace.from_code(code))
    assert not result.passed and result.reason == "candidate_failed"


def test_interactive_worker_is_bounded_by_the_candidate_deadline(tmp_path):
    spec = bench.get_benchmark(NAME)
    pin = bench.build_reference_bundle(spec, tmp_path / "bundle")
    candidate = CandidateWorkspace.from_code(
        "import time\ndef place_item(item, loads): time.sleep(10)\n"
    )
    result = run_reference_verification(
        candidate, pin, entrypoint=spec.entrypoint, candidate_timeout_sec=0.5,
    )
    assert result.reason == "candidate_timeout" and not result.passed


def test_reference_replays_decisions_and_refuses_fabricated_or_incomplete_traces():
    cases = validate.reference_cases("")
    traces = _next_fit_traces(cases)
    result = validate.reference_score("", cases, traces)
    assert result["is_valid"] and result["score"] == validate.evaluate(_seed_code())["mean_ratio"]
    altered = [dict(cases[0], seed=float(cases[0]["seed"])), *cases[1:]]
    assert not validate.reference_score("", altered, traces)["is_valid"]
    for bad in (traces[0][:-1], traces[0] + [None], {"covered": 999},
                [-1, *traces[0][1:]], [0, *traces[0][1:]], [False, *traces[0][1:]]):
        verdict = validate.reference_score("", cases, [bad, *traces[1:]])
        assert not verdict["is_valid"] and verdict["score"] == 0


def test_registered_cli_verifies_seed_and_rejects_zero_coverage():
    spec = bench.get_benchmark(NAME)
    result = CliRunner().invoke(cli, ["benchmark", "verify", NAME, "--json"])
    assert result.exit_code == 0, result.output
    verdict = json.loads(result.output)
    assert verdict["accepted"]
    assert verdict["quality"]["observed"] == validate.evaluate(_seed_code())["mean_ratio"]
    assert verdict["validity"]["case_count"] == len(validate.training_cases())
    no_coverage = CandidateWorkspace.from_code(
        "def place_item(item, loads): return None\n"
    )
    zero = bench.verify_benchmark(spec, no_coverage)
    assert zero.is_valid and zero.score == 0
    assert not bench.BenchmarkVerdict(spec, zero).accepted
