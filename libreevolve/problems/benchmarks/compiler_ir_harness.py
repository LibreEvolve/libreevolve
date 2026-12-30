"""Seeded correctness-gated timing for the offline compiler pass simulator.

Correctness checks execute the reference and transformed graphs before timing.
Samples measure only the complete pass sequence; simulator operation costs are
reported separately and are not elapsed-time measurements.
"""

from __future__ import annotations

import hashlib
import math
import random
import statistics
import sys
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Callable, Sequence

from libreevolve.problems.benchmarks.compiler_passes.ir_sim import Graph

_MAX_CASES = 100_000
_MAX_WARMUPS = 100
_MAX_REPETITIONS = 1_000


def _display_int(value: int) -> str:
    if value.bit_length() > 1024:
        return f"<{'negative ' if value < 0 else ''}integer with {value.bit_length()} bits>"
    return str(value)


def _graph_digest(graph: Graph) -> str:
    def nodes(region):
        return tuple((node.name, node.op, node.args,
                      None if node.value is None else hex(node.value)) for node in region)

    identity = (graph.inputs, graph.index, hex(graph.iterations), nodes(graph.preheader),
                nodes(graph.body), graph.outputs)
    return hashlib.sha256(repr(identity).encode("utf-8")).hexdigest()


class EquivalenceMismatch(AssertionError):
    """A seeded input where a pass sequence changed the graph's output."""

    def __init__(
        self,
        *,
        seed: int,
        case_index: int,
        inputs: dict[str, int],
        reference: tuple[int, ...],
        transformed: tuple[int, ...],
    ) -> None:
        self.seed = seed
        self.case_index = case_index
        self.inputs = dict(inputs)
        self.reference = reference
        self.transformed = transformed
        # Mismatches happen before a timing loop starts, so no sample is accepted.
        self.samples_seconds: tuple[float, ...] = ()
        super().__init__(
            f"pass sequence mismatch at case {case_index} (seed {_display_int(seed)}): "
            f"inputs={{{', '.join(f'{name!r}: {_display_int(value)}' for name, value in inputs.items())}}}, "
            f"reference=({', '.join(map(_display_int, reference))}), "
            f"transformed=({', '.join(map(_display_int, transformed))})"
        )


@dataclass(frozen=True)
class BenchmarkResult:
    seed: int
    checked_cases: int
    samples_seconds: tuple[float, ...]
    mean_seconds: float
    median_seconds: float
    min_seconds: float
    max_seconds: float
    graph_digest: str
    pass_names: tuple[str, ...]
    python_version: str
    simulator_digest: str
    reference_code_size: int
    transformed_code_size: int
    reference_operation_cost: int
    transformed_operation_cost: int


def run_benchmark(
    graph: Graph,
    passes: Sequence[Callable[[Graph], Graph]],
    *,
    seed: int = 0,
    cases: int = 100,
    warmups: int = 3,
    repetitions: int = 10,
    clock: Callable[[], float] = time.perf_counter,
    pass_labels: Sequence[str] | None = None,
) -> BenchmarkResult:
    """Verify seeded inputs, then time bounded complete pass-sequence runs.

    The graph simulator uses arbitrary Python integers. Each input is drawn
    independently from [-1000, 1000] with a local RNG, keeping failures exactly
    reproducible from ``seed`` and ``case_index``.
    Partial functions are named for their underlying callable; their arguments
    are not recorded. Supply one nonempty label per pass to distinguish
    configurations or other ambiguous callable identities.
    """
    if not isinstance(graph, Graph):
        raise ValueError("graph must be a Graph")
    if type(seed) is not int:
        raise ValueError("seed must be an integer")
    if type(cases) is not int or not 1 <= cases <= _MAX_CASES:
        raise ValueError(f"cases must be from 1 to {_MAX_CASES}")
    if type(warmups) is not int or not 0 <= warmups <= _MAX_WARMUPS:
        raise ValueError(f"warmups must be from 0 to {_MAX_WARMUPS}")
    if type(repetitions) is not int or not 1 <= repetitions <= _MAX_REPETITIONS:
        raise ValueError(f"repetitions must be from 1 to {_MAX_REPETITIONS}")
    if not callable(clock):
        raise ValueError("clock must be callable")
    try:
        pass_sequence = tuple(passes)
    except TypeError as exc:
        raise ValueError("passes must be a sequence of graph transforms") from exc
    if any(not callable(transform) for transform in pass_sequence):
        raise ValueError("passes must contain only callable graph transforms")
    if pass_labels is not None:
        if isinstance(pass_labels, (str, bytes)):
            raise ValueError("pass_labels must contain one nonempty string per pass")
        try:
            names = tuple(pass_labels)
        except TypeError as exc:
            raise ValueError("pass_labels must contain one nonempty string per pass") from exc
        if len(names) != len(pass_sequence) or any(
            not isinstance(name, str) or not name.strip() for name in names
        ):
            raise ValueError("pass_labels must contain one nonempty string per pass")
    else:
        def pass_name(transform: Callable[[Graph], Graph]) -> str:
            while isinstance(transform, partial):
                transform = transform.func
            if hasattr(transform, "__module__") and hasattr(transform, "__qualname__"):
                return f"{transform.__module__}.{transform.__qualname__}"
            return f"{type(transform).__module__}.{type(transform).__qualname__}"

        names = tuple(pass_name(transform) for transform in pass_sequence)

    def apply_passes() -> Graph:
        transformed = graph
        for transform in pass_sequence:
            transformed = transform(transformed)
            if not isinstance(transformed, Graph):
                raise ValueError("each pass must return a Graph")
        return transformed

    transformed = apply_passes()
    rng = random.Random(seed)
    for case_index in range(cases):
        values = {name: rng.randint(-1000, 1000) for name in graph.inputs}
        reference_output = graph.execute(values)
        transformed_output = transformed.execute(values)
        if reference_output != transformed_output:
            raise EquivalenceMismatch(
                seed=seed,
                case_index=case_index,
                inputs=values,
                reference=reference_output,
                transformed=transformed_output,
            )

    samples: list[float] = []
    for run_index in range(warmups + repetitions):
        start = clock()
        run_graph = apply_passes()
        end = clock()
        try:
            valid = (type(start) in (int, float) and type(end) in (int, float)
                     and math.isfinite(start) and math.isfinite(end) and end >= start)
            duration = float(end - start) if valid else float("nan")
        except OverflowError:
            duration = float("nan")
        if not math.isfinite(duration):
            raise ValueError("clock returned an invalid interval")
        if run_graph != transformed:
            raise ValueError("pass sequence returned a graph different from the verified graph")
        del run_graph
        if run_index >= warmups:
            samples.append(duration)

    simulator_path = Path(__file__).with_name("compiler_passes") / "ir_sim.py"
    simulator_digest = hashlib.sha256(simulator_path.read_bytes()).hexdigest()
    graph_digest = _graph_digest(graph)
    sample_tuple = tuple(samples)
    ordered = sorted(samples)
    middle = len(ordered) // 2
    median = ordered[middle] if len(ordered) % 2 else (
        ordered[middle - 1] + (ordered[middle] - ordered[middle - 1]) / 2
    )
    try:
        mean = statistics.fmean(samples)
    except OverflowError:
        mean = statistics.mean(samples)
    return BenchmarkResult(
        seed=seed,
        checked_cases=cases,
        samples_seconds=sample_tuple,
        mean_seconds=mean,
        median_seconds=median,
        min_seconds=min(sample_tuple),
        max_seconds=max(sample_tuple),
        graph_digest=graph_digest,
        pass_names=names,
        python_version=sys.version,
        simulator_digest=simulator_digest,
        reference_code_size=graph.code_size,
        transformed_code_size=transformed.code_size,
        reference_operation_cost=graph.operation_cost,
        transformed_operation_cost=transformed.operation_cost,
    )
