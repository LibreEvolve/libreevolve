"""Standalone epsilon-lexicase selection over eligible, comparable programs.

Case scores, when supplied in every evaluation metadata, take precedence over
normalized metrics. Named case mappings are screened for held-out labels;
sequences must contain training cases only. All scores are maximized.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from fractions import Fraction
import math
from numbers import Integral, Real
import random
from statistics import median

from libreevolve.core.evidence_partition import is_held_out_metric_name
from libreevolve.population.map_elites import _selection_key
from libreevolve.population.program import Program


def _number(value: object) -> Fraction:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError("lexicase scores and epsilon must be finite numbers")
    if isinstance(value, Integral):
        return Fraction(int(value))
    try:
        result = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError("lexicase scores and epsilon must be finite numbers") from exc
    if not math.isfinite(result):
        raise ValueError("lexicase scores and epsilon must be finite numbers")
    return Fraction.from_float(result)


def _public_names(names: Sequence[str]) -> list[str]:
    if any(not isinstance(name, str) or not name for name in names):
        raise ValueError("lexicase case names must be non-empty strings")
    public = [name for name in names if not is_held_out_metric_name(name)]
    if len(public) != len(set(public)):
        raise ValueError("lexicase case names must be unique")
    return public


def select_lexicase_parent(
    programs: Sequence[Program],
    metric_order: Sequence[str],
    rng: random.Random,
    epsilon: float | None = None,
) -> Program:
    """Select a parent using a caller-owned RNG and stable identity tie-breaks.

    The caller supplies eligible programs. All public cases must be present and
    finite for every program; invalid inputs raise ValueError before shuffling.
    Automatic epsilon is the median absolute deviation among current survivors.
    Integer selection scores and fitness must fit the float tie-break key.
    Equal final selection keys favor the lexicographically smallest program id.
    """
    tolerance = None if epsilon is None else _number(epsilon)
    if tolerance is not None and tolerance < 0:
        raise ValueError("epsilon must be non-negative")
    pool = list(programs)
    if not pool or any(not isinstance(p, Program) for p in pool):
        raise ValueError("lexicase requires eligible programs")
    if len({p.id for p in pool}) != len(pool):
        raise ValueError("lexicase program ids must be unique")
    orders = _public_names(list(metric_order))
    missing = object()
    sources = []
    for p in pool:
        # Unlike case comparisons, MAP-Elites tie-breaks convert integers to float.
        for value in (p.metadata.get("selection_score"), p.fitness):
            if isinstance(value, int):
                try:
                    float(value)
                except OverflowError as exc:
                    raise ValueError("lexicase tie-break score exceeds float range") from exc
        metadata = p.evaluation.get("metadata", {})
        if not isinstance(metadata, Mapping):
            raise ValueError("evaluation metadata must be a mapping")
        sources.append(metadata.get("case_scores", missing))
    has_cases = [source is not missing for source in sources]
    if any(has_cases) and not all(has_cases):
        raise ValueError("case scores must be supplied for every program")
    vectors: list[list[Fraction]] = []
    if all(has_cases):
        first = sources[0]
        if isinstance(first, Mapping):
            names = sorted(_public_names(list(first)))
            for source in sources:
                if (
                    not isinstance(source, Mapping)
                    or sorted(_public_names(list(source))) != names
                ):
                    raise ValueError("case score names must match")
                vectors.append([_number(source[name]) for name in names])
        elif isinstance(first, (list, tuple)):
            names = list(range(len(first)))
            for source in sources:
                if not isinstance(source, (list, tuple)) or len(source) != len(names):
                    raise ValueError("case score vectors must have equal lengths")
                vectors.append([_number(value) for value in source])
        else:
            raise ValueError("case scores must be a mapping or sequence")
    else:
        names = orders
        for p in pool:
            source = p.metadata.get("normalized_metrics")
            if not isinstance(source, Mapping) or any(
                name not in source for name in names
            ):
                raise ValueError("normalized metrics must be complete")
            vectors.append([_number(source[name]) for name in names])
    if not names:
        raise ValueError("lexicase requires at least one public case")
    # Exact arithmetic avoids overflow in finite extremes and median midpoints.
    cases = list(range(len(names)))
    rng.shuffle(cases)
    survivors = list(range(len(pool)))
    for case in cases:
        values = [vectors[index][case] for index in survivors]
        elite = max(values)
        if tolerance is None:
            center = median(values)
            width = median([abs(value - center) for value in values])
        else:
            width = tolerance
        survivors = [
            index for index in survivors
            if elite - vectors[index][case] <= width
        ]
        if len(survivors) == 1:
            return pool[survivors[0]]
    best_key = max(_selection_key(pool[index]) for index in survivors)
    return min(
        (pool[index] for index in survivors if _selection_key(pool[index]) == best_key),
        key=lambda p: p.id,
    )
