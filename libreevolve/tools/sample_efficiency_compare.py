"""Offline target attainment for paired, fully accounted LLM-call trajectories.

Each trajectory contains one Sample for every logical call, including failures
represented by ``score=None``. Indices are one-based; input order is immaterial.
Only runs that used their full positive LLM-call budget are accepted. A miss is
right-censored at that budget, not counted as a hit at the budget. Curves are
fractions of all replicates hit by each call; normalized area is their mean over
calls 1..budget. The median is undefined unless its middle observation(s) are
observed hits. Ratios are undefined when either median is undefined.

The input scores and metadata are supplied evidence; this module does not
verify provenance or perform evaluations. It produces no significance tests.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import math

from libreevolve.problems.benchmarks.scientific_report import (
    ArmRunRecord,
    ComparisonSpec,
    ScientificReportError,
    UnfairComparisonError,
    audit_fairness,
)


@dataclass(frozen=True)
class Sample:
    """A logical call and its score, or None for an unsuccessful call."""

    index: int
    score: float | None


def _finite(value: object) -> bool:
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(value))


def compare_sample_efficiency(
    runs: Iterable[ArmRunRecord],
    spec: ComparisonSpec,
    trajectories: Mapping[tuple[str, int], Sequence[Sample]],
    thresholds: Sequence[float],
) -> dict[str, object]:
    """Compare target attainment using fairness-audited matched replicate runs.

    Trajectory keys are (arm, seed). Thresholds are finite, distinct raw values
    of the matched metric; equality counts as attainment. Other arms in runs
    are ignored, as in the fairness audit, and must not appear in trajectories.
    """
    run_list = list(runs)
    issues = audit_fairness(run_list, spec)
    if issues:
        raise UnfairComparisonError(issues)
    if any(not isinstance(key, tuple) or len(key) != 2
           or not isinstance(key[0], str)
           or isinstance(key[1], bool) or not isinstance(key[1], int)
           for key in trajectories):
        raise ScientificReportError('trajectory keys must be (arm, integer seed) tuples')
    selected = [r for r in run_list if r.arm in (spec.baseline_arm, spec.treatment_arm)]
    budget = selected[0].compute_budget.llm_calls
    if budget is None or budget <= 0:
        raise ScientificReportError('a positive LLM-call budget is required')
    if not thresholds or any(not _finite(t) for t in thresholds):
        raise ScientificReportError('thresholds must be non-empty and finite')
    if len(set(thresholds)) != len(thresholds):
        raise ScientificReportError('thresholds must be distinct')
    keys = {(r.arm, r.seed) for r in selected}
    if set(trajectories) != keys:
        raise ScientificReportError('trajectories must match the audited runs exactly')
    ordered: dict[tuple[str, int], list[Sample]] = {}
    for run in selected:
        samples = trajectories[(run.arm, run.seed)]
        if run.compute_usage.llm_calls != budget or len(samples) != budget:
            raise ScientificReportError('each run must account for its full LLM-call budget')
        if any(not isinstance(s, Sample) or type(s.index) is not int
               or s.index < 1 or s.index > budget
               or (s.score is not None and not _finite(s.score)) for s in samples):
            raise ScientificReportError('invalid sample index or score')
        sorted_samples = sorted(samples, key=lambda s: s.index)
        if any(s.index != i for i, s in enumerate(sorted_samples, 1)):
            raise ScientificReportError('sample indices must cover the budget exactly once')
        ordered[(run.arm, run.seed)] = sorted_samples

    direction = selected[0].metric_direction
    arms = (spec.baseline_arm, spec.treatment_arm)
    seeds = sorted(r.seed for r in selected if r.arm == spec.baseline_arm)
    targets: list[dict[str, object]] = []
    for threshold in thresholds:
        summaries: dict[str, dict[str, object]] = {}
        medians: dict[str, float | None] = {}
        for arm in arms:
            hits: dict[int, int | None] = {}
            for seed in seeds:
                hits[seed] = next((s.index for s in ordered[(arm, seed)]
                                   if s.score is not None and
                                   (s.score >= threshold if direction == 'maximize'
                                    else s.score <= threshold)), None)
            observed = sorted(hit for hit in hits.values() if hit is not None)
            curve = [sum(hit <= i for hit in observed) / len(seeds)
                     for i in range(1, budget + 1)]
            middle = len(seeds) // 2
            median = None
            if len(observed) > middle:
                median = (float(observed[middle]) if len(seeds) % 2
                          else (observed[middle - 1] + observed[middle]) / 2)
            medians[arm] = median
            summaries[arm] = {
                'target_hit_sample_index': hits,
                'hit_rate': len(observed) / len(seeds),
                'survival_rate': 1 - len(observed) / len(seeds),
                'attainment_curve': curve,
                'area_under_attainment_curve': math.fsum(curve) / budget,
                'median_samples': median,
            }
        baseline, evolution = medians[arms[0]], medians[arms[1]]
        targets.append({'threshold': threshold, 'arms': summaries,
                        'sample_efficiency_ratio': (baseline / evolution
                                                    if baseline is not None and evolution is not None
                                                    else None)})
    return {'metric': selected[0].metric, 'metric_direction': direction,
            'llm_call_budget': budget, 'targets': targets}
