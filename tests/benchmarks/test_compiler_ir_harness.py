"""Offline correctness gates and deterministic timing for compiler pass sequences."""

from dataclasses import replace
from functools import partial
import sys
import weakref

import pytest

from libreevolve.problems.benchmarks.compiler_passes.ir_sim import (
    Graph,
    Instruction,
    common_subexpression_elimination,
    constant_folding,
    dead_code_elimination,
    invariant_motion,
)
from libreevolve.problems.benchmarks.compiler_ir_harness import (
    EquivalenceMismatch,
    run_benchmark,
)


def smoke_graph():
    return Graph(
        inputs=("x", "y"),
        index="i",
        iterations=3,
        preheader=(Instruction("two", "const", value=2),),
        body=(
            Instruction("scaled", "mul", ("x", "two")),
            Instruction("out", "add", ("scaled", "i")),
            Instruction("copy", "mul", ("x", "two")),
            Instruction("unused", "mul", ("y", "y")),
        ),
        outputs=("out", "copy"),
    )


PASSES = (
    constant_folding,
    common_subexpression_elimination,
    dead_code_elimination,
    invariant_motion,
)


class TickClock:
    def __init__(self, ticks):
        self.ticks = iter(ticks)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return next(self.ticks)


def test_real_offline_smoke_reports_identity_and_separates_cycle_counts():
    graph = smoke_graph()
    result = run_benchmark(graph, PASSES, seed=17, cases=12, warmups=1, repetitions=2)

    assert result.seed == 17
    assert result.checked_cases == 12
    assert len(result.samples_seconds) == 2
    assert all(sample >= 0 for sample in result.samples_seconds)
    assert result.mean_seconds == sum(result.samples_seconds) / 2
    assert len(result.graph_digest) == 64
    assert result.graph_digest == run_benchmark(
        graph, (), cases=1, warmups=0, repetitions=1
    ).graph_digest
    assert result.pass_names == tuple(f"{p.__module__}.{p.__qualname__}" for p in PASSES)
    assert result.python_version == sys.version
    assert len(result.simulator_digest) == 64
    assert result.reference_operation_cost == graph.operation_cost
    assert result.transformed_operation_cost <= graph.operation_cost
    assert result.reference_operation_cost != result.samples_seconds[0]


def test_injected_clock_excludes_warmups_and_counts_repetitions():
    clock = TickClock([0, 100, 10, 10.25, 30, 30.5])
    result = run_benchmark(
        smoke_graph(), (), seed=3, cases=2, warmups=1, repetitions=2, clock=clock
    )
    assert result.samples_seconds == (0.25, 0.5)
    assert clock.calls == 6


def test_wrong_transform_reports_reproducible_case_without_timing():
    graph = smoke_graph()

    def wrong(candidate):
        return Graph(
            candidate.inputs,
            candidate.index,
            candidate.iterations,
            candidate.preheader,
            candidate.body,
            ("copy", "out"),
        )

    clock = TickClock([])
    with pytest.raises(EquivalenceMismatch) as caught:
        run_benchmark(
            graph, (wrong,), seed=991, cases=20, warmups=2, repetitions=3, clock=clock
        )

    failure = caught.value
    assert failure.seed == 991
    assert failure.case_index == 0
    assert failure.inputs == {"x": -699, "y": -58}
    assert failure.reference != failure.transformed
    assert failure.samples_seconds == ()
    assert clock.calls == 0
    with pytest.raises(EquivalenceMismatch) as again:
        run_benchmark(graph, (wrong,), seed=991, cases=20, warmups=0, repetitions=1)
    assert (again.value.case_index, again.value.inputs, again.value.reference,
            again.value.transformed) == (
        failure.case_index, failure.inputs, failure.reference, failure.transformed
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"seed": True},
        {"cases": 0},
        {"cases": True},
        {"warmups": -1},
        {"warmups": 101},
        {"repetitions": 0},
        {"repetitions": 1001},
    ],
)
def test_rejects_invalid_run_bounds(kwargs):
    with pytest.raises(ValueError):
        run_benchmark(smoke_graph(), (), **kwargs)


@pytest.mark.parametrize("ticks", [[1, 0], [0, float("nan")], [0, float("inf")],
                                   [-1e308, 1e308]])
@pytest.mark.parametrize("warmups", [0, 1])
def test_invalid_clock_intervals_are_not_accepted(ticks, warmups):
    with pytest.raises(ValueError, match="clock"):
        run_benchmark(
            smoke_graph(), (), seed=0, cases=1, warmups=warmups, repetitions=1,
            clock=TickClock(ticks),
        )


def test_large_finite_samples_have_finite_summaries():
    result = run_benchmark(smoke_graph(), (), cases=1, warmups=0, repetitions=2,
                           clock=TickClock([0, 1e308, 0, 1e308]))
    assert result.mean_seconds == 1e308
    assert result.median_seconds == 1e308


def test_maximum_finite_samples_have_finite_mean():
    maximum = sys.float_info.max
    result = run_benchmark(smoke_graph(), (), cases=1, warmups=0, repetitions=3,
                           clock=TickClock([0, maximum] * 3))
    assert result.mean_seconds == maximum


def test_previous_results_are_released_outside_timing():
    events = []
    calls = 0

    def fresh(graph):
        nonlocal calls
        calls += 1
        result = replace(graph)
        weakref.finalize(result, events.append, ("released", calls))
        return result

    def clock():
        events.append(("clock", len(events)))
        return len(events)

    run_benchmark(smoke_graph(), (fresh,), cases=1, warmups=1, repetitions=2,
                  clock=clock)
    assert [event[0] for event in events] == [
        "clock", "clock", "released", "clock", "clock", "released",
        "clock", "clock", "released", "released",
    ]
    assert [event[1] for event in events if event[0] == "released"] == [2, 3, 4, 1]


def test_partial_pass_names_and_explicit_labels():
    passes = (partial(constant_folding), partial(dead_code_elimination))
    result = run_benchmark(smoke_graph(), passes, cases=1, warmups=0, repetitions=1)
    assert result.pass_names == tuple(f"{p.__module__}.{p.__qualname__}"
                                      for p in (constant_folding, dead_code_elimination))
    result = run_benchmark(smoke_graph(), passes, pass_labels=("fold configured", "remove dead"),
                           cases=1, warmups=0, repetitions=1)
    assert result.pass_names == ("fold configured", "remove dead")


@pytest.mark.parametrize("labels", [("one",), ("one", ""), ("one", 2), "bad"])
def test_invalid_pass_labels_are_rejected(labels):
    with pytest.raises(ValueError, match="pass_labels"):
        run_benchmark(smoke_graph(), PASSES[:2], pass_labels=labels, cases=1)


@pytest.mark.parametrize("warmups", [0, 1])
def test_stateful_pass_cannot_change_graph_after_verification(warmups):
    calls = 0

    def changing(graph):
        nonlocal calls
        calls += 1
        return graph if calls == 1 else replace(graph, outputs=("copy", "out"))

    clock = TickClock([0, 1])
    with pytest.raises(ValueError, match="different from the verified graph"):
        run_benchmark(smoke_graph(), (changing,), cases=1, warmups=warmups,
                      repetitions=1, clock=clock)
    assert clock.calls == 2


def test_large_integer_mismatch_and_graph_digest():
    huge = 10**5000
    graph = Graph(inputs=(), index="i", iterations=1,
                  preheader=(Instruction("out", "const", value=huge),),
                  body=(), outputs=("out",))

    def wrong(candidate):
        return replace(candidate, preheader=(Instruction("out", "const", value=0),))

    with pytest.raises(EquivalenceMismatch) as caught:
        run_benchmark(graph, (wrong,), seed=-huge, cases=1, warmups=0, repetitions=1)
    assert caught.value.reference == (huge,)
    assert caught.value.transformed == (0,)
    assert caught.value.seed == -huge
    assert "integer with" in str(caught.value)

    def digest(candidate):
        return run_benchmark(candidate, (), cases=1, warmups=0, repetitions=1,
                             clock=TickClock([0, 1])).graph_digest

    assert digest(graph) == digest(graph)
    assert digest(graph) != digest(replace(
        graph, preheader=(Instruction("out", "const", value=-huge),)))
