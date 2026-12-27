"""Pure reducer for completed, matched seed-variant trials.

Observations are (evaluation number, public fitness), starting with the seed
at evaluation 1. Higher fitness is better. The best-so-far curve is carried
forward to max_evaluations and its unnormalized area is the trapezoidal
integral from evaluation 1 to that cap. Each trial supplies its own budget
configuration and usage evidence; these are declarations, not independent
verification of execution or workspace contents. No model or evaluator runs.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from itertools import combinations
from typing import Sequence

from libreevolve.core.config import Config
from libreevolve.tools.ablation_runner import (
    AblationSpec, BudgetMismatchError, summarize, verify_equal_budget,
)


@dataclass(frozen=True)
class Trial:
    """One completed replicate, including its seed evaluation and usage."""

    variant: str
    seed: int
    workspace_sha256: str
    evaluator_identity: str
    config: Config
    observations: Sequence[tuple[int, float]]
    llm_calls_used: int
    provider_attempts_used: int
    evaluations_used: int
    completed: bool


def _digest(value: str) -> bool:
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) is not None


def reduce_trials(trials: Sequence[Trial], *, seeds: tuple[int, ...],
                  max_llm_calls: int, max_evaluations: int) -> dict:
    """Validate complete matched trials and return a deterministic summary.

    All variants must have one completed trial per scheduled seed and a stable,
    distinct workspace digest. Hard limits and evaluator identity must match;
    paired trials must also spend equal calls and provider attempts, as in the
    ablation runner. Evaluation use may differ, and is reported per trial.
    """
    spec = AblationSpec(base_config={}, seeds=seeds, max_llm_calls=max_llm_calls,
                        max_evaluations=max_evaluations)
    grouped: dict[str, dict[int, Trial]] = {}
    for trial in trials:
        if not isinstance(trial, Trial) or not isinstance(trial.variant, str) or not trial.variant.strip():
            raise ValueError('each trial needs a non-empty variant name')
        if type(trial.seed) is not int or trial.seed not in seeds:
            raise ValueError('trial seed is outside the schedule')
        if not _digest(trial.workspace_sha256) or not _digest(trial.evaluator_identity):
            raise ValueError('workspace and evaluator identities must be lowercase SHA-256 digests')
        if trial.completed is not True:
            raise ValueError('all trials must be completed')
        group = grouped.setdefault(trial.variant, {})
        if trial.seed in group:
            raise ValueError('duplicate variant and seed')
        group[trial.seed] = trial
    if len(grouped) < 2 or any(set(group) != set(seeds) for group in grouped.values()):
        raise ValueError('at least two variants must each cover the complete seed schedule')
    names = sorted(grouped)
    pins = {}
    identities = {}
    configs = {}
    for name in names:
        group = grouped[name]
        digests = {t.workspace_sha256 for t in group.values()}
        evaluators = {t.evaluator_identity for t in group.values()}
        if len(digests) != 1 or len(evaluators) != 1:
            raise ValueError('variant workspace pin and evaluator identity must be consistent')
        pins[name] = digests.pop()
        identities[name] = evaluators.pop()
        configs[name] = [group[seed].config for seed in seeds]
    if len(set(pins.values())) != len(pins):
        raise ValueError('variants must have distinct workspace pins')
    budget = verify_equal_budget(spec, configs, identities)
    results: dict[str, dict[int, dict]] = {}
    for name in names:
        results[name] = {}
        for seed in sorted(seeds):
            trial = grouped[name][seed]
            for field in ('llm_calls_used', 'provider_attempts_used', 'evaluations_used'):
                value = getattr(trial, field)
                if type(value) is not int or value < 0:
                    raise ValueError(f'{field} must be a non-negative integer')
            if trial.llm_calls_used > max_llm_calls or not 1 <= trial.evaluations_used <= max_evaluations:
                raise BudgetMismatchError('actual usage exceeds budget or omits baseline')
            attempt_cap = trial.config.max_llm_provider_attempts
            if attempt_cap is not None and trial.provider_attempts_used > attempt_cap:
                raise BudgetMismatchError('provider attempts exceed budget')
            observations = {}
            for index, score in trial.observations:
                if type(index) is not int or index in observations:
                    raise ValueError('duplicate or invalid evaluation index')
                if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
                    raise ValueError('fitness must be finite')
                observations[index] = float(score)
            if set(observations) != set(range(1, trial.evaluations_used + 1)):
                raise ValueError('observations must cover each used evaluation exactly once')
            curve = []
            best = observations[1]
            for index in range(1, max_evaluations + 1):
                if index in observations:
                    best = max(best, observations[index])
                curve.append(best)
            area = math.fsum((a / 2 + b / 2) for a, b in zip(curve, curve[1:]))
            if not math.isfinite(area):
                raise ValueError('fitness area is not finite')
            results[name][seed] = {
                'seed': seed, 'baseline': observations[1], 'best_so_far': curve,
                'final': curve[-1], 'area': area,
                'llm_calls_used': trial.llm_calls_used,
                'provider_attempts_used': trial.provider_attempts_used,
                'evaluations_used': trial.evaluations_used,
            }
    for seed in seeds:
        spends = {(grouped[name][seed].llm_calls_used,
                   grouped[name][seed].provider_attempts_used) for name in names}
        if len(spends) != 1:
            raise BudgetMismatchError('matched seeds must have equal provider spend')
    variants = {name: {
        'seed_workspace_sha256': pins[name],
        'trials': [results[name][seed] for seed in sorted(seeds)],
        **{metric: summarize([results[name][seed][metric] for seed in sorted(seeds)])
           for metric in ('baseline', 'final', 'area')},
    } for name in names}
    comparisons: dict[str, dict] = {name: {} for name in names}
    for left, right in combinations(names, 2):
        metrics = {}
        for metric in ('baseline', 'final', 'area'):
            pairs = [{'seed': seed, 'delta': results[left][seed][metric] - results[right][seed][metric]}
                     for seed in sorted(seeds)]
            if any(not math.isfinite(pair['delta']) for pair in pairs):
                raise ValueError('paired difference is not finite')
            metrics[metric] = {'per_seed': pairs, 'summary': summarize([p['delta'] for p in pairs])}
        comparisons[left][right] = metrics
    return {'kind': 'libreevolve.seed_variant_benchmark.v1', 'budget': budget,
            'axis': 'evaluation 1 is the seed; best-so-far carried to cap; trapezoidal area',
            'variants': variants, 'comparisons': comparisons}
