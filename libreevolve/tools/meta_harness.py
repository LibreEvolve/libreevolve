"""Internal matched meta-harness planning and offline fixture comparison.

Task identities are opaque, caller-supplied strings and must identify the
underlying task across both partitions, not merely its display name.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass, field
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Mapping, Sequence

from libreevolve.core.config import Config
from libreevolve.tools.ablation_runner import FORBIDDEN_ARM_KEYS

# Deliberately narrow: these settings control search, not the evaluator,
# provider, shared limits, run identity, or prompt validation policy.
_SEARCH_KEYS = frozenset({
    'num_inspirations', 'explore_ratio', 'parent_selection_strategy',
    'inspiration_strategy', 'visit_balanced_offspring_alpha',
    'visit_balanced_rank_exponent',
})
_ADAPTIVE_KEYS = frozenset({
    'adaptive_mutation_full_max_chars', 'adaptive_mutation_full_max_files',
    'adaptive_mutation_full_max_evolve_blocks', 'adaptive_mutation_task_preference',
    'adaptive_mutation_failure_switch_count',
})
_MUTATION_KEYS = _ADAPTIVE_KEYS | {'mutation_mode'}


def _scalar_mapping(value: Mapping[str, Any], allowed: frozenset[str], label: str) -> dict:
    if not isinstance(value, Mapping):
        raise ValueError(f'{label} must be a mapping')
    result = dict(value)
    if any(not isinstance(key, str) for key in result):
        raise ValueError(f'{label} keys must be strings')
    forbidden = set(result) & FORBIDDEN_ARM_KEYS
    if forbidden or set(result) - allowed:
        raise ValueError(f'{label} contains unsupported or forbidden keys')
    if any(type(item) not in (str, int, float, bool) for item in result.values()):
        raise ValueError(f'{label} values must be scalars')
    return result


def _canonical(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError('values must be finite JSON data') from exc


@dataclass(frozen=True)
class HarnessCandidate:
    prompt_template: str
    config_overrides: Mapping[str, Any] = field(default_factory=dict)
    mutation_policy: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        overrides = _scalar_mapping(self.config_overrides, _SEARCH_KEYS, 'config_overrides')
        mutation = _scalar_mapping(self.mutation_policy, _MUTATION_KEYS, 'mutation_policy')
        if _ADAPTIVE_KEYS.intersection(mutation) and mutation.get('mutation_mode') != 'adaptive':
            raise ValueError('adaptive settings require mutation_mode adaptive')
        if not isinstance(self.prompt_template, str):
            raise ValueError('prompt_template must be a string')
        # Config validates the search choices, mutation settings, template syntax,
        # semantic channels and stochastic markers using the production rules.
        Config(**overrides, **mutation, prompt_variants=[self.prompt_template])
        _canonical([overrides, mutation, self.prompt_template])
        object.__setattr__(self, 'config_overrides', MappingProxyType(overrides))
        object.__setattr__(self, 'mutation_policy', MappingProxyType(mutation))

    @property
    def identity(self) -> str:
        data = {'config_overrides': dict(self.config_overrides),
                'mutation_policy': dict(self.mutation_policy),
                'prompt_template': self.prompt_template}
        return hashlib.sha256(_canonical(data).encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class ScheduledEvaluation:
    candidate_id: str
    task_id: str
    seed: int
    _config_json: str = field(repr=False)

    @property
    def config(self) -> Config:
        """Return a fresh validated copy; callers cannot mutate the plan."""
        return Config(**json.loads(self._config_json))


@dataclass(frozen=True)
class CandidatePlan:
    candidates: tuple[HarnessCandidate, ...]
    training_tasks: tuple[str, ...]
    held_out_tasks: tuple[str, ...]
    seeds: tuple[int, ...]
    schedule: tuple[ScheduledEvaluation, ...]


def _task_ids(values: Sequence[str], label: str) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValueError(f'{label} must be a sequence of task identities')
    result = tuple(values)
    if (not result or any(not isinstance(item, str) or not item or item != item.strip()
                          for item in result) or len(set(result)) != len(result)):
        raise ValueError(f'{label} must contain distinct nonempty task identities')
    for task in result:
        # Surrogate pairs could otherwise alias another task after JSON encoding.
        task.encode('utf-8')
    return result


def prepare_candidates(candidates: Sequence[HarnessCandidate], *, base_config: Mapping[str, Any],
                       training_tasks: Sequence[str], held_out_tasks: Sequence[str],
                       seeds: Sequence[int], max_trials: int | None = None) -> CandidatePlan:
    """Plan training, reserving room for winner testing if a limit is supplied."""
    if not isinstance(candidates, Sequence) or not candidates or any(
            type(c) is not HarnessCandidate for c in candidates):
        raise ValueError('candidates must be a nonempty sequence of HarnessCandidate')
    candidates = tuple(candidates)
    if len({c.identity for c in candidates}) != len(candidates):
        raise ValueError('candidate identities must be distinct')
    train = _task_ids(training_tasks, 'training_tasks')
    held = _task_ids(held_out_tasks, 'held_out_tasks')
    if set(train) & set(held):
        raise ValueError('training and held-out task identities overlap')
    if (not isinstance(seeds, Sequence) or isinstance(seeds, (str, bytes)) or not seeds
            or any(type(seed) is not int for seed in seeds) or len(set(seeds)) != len(seeds)):
        raise ValueError('seeds must be distinct integers')
    seeds = tuple(seeds)
    if max_trials is not None:
        required = (len(candidates) * len(train) + len(held)) * len(seeds)
        if type(max_trials) is not int or required > max_trials:
            raise ValueError('max_trials must cover training and winner evaluation')
    schedule = _schedule(candidates, _snapshot(base_config), train, seeds)
    return CandidatePlan(candidates, train, held, seeds, schedule)


def _snapshot(base_config: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(base_config, Mapping):
        raise ValueError('base_config must be a mapping')
    # JSON snapshot detaches all nested inputs, and rejects nonportable objects.
    return json.loads(_canonical(dict(base_config)))


def _schedule(candidates: Sequence[HarnessCandidate], base: Mapping[str, Any],
              tasks: Sequence[str], seeds: Sequence[int]) -> tuple[ScheduledEvaluation, ...]:
    base_validated = Config(**base)
    schedule = []
    for candidate in candidates:
        values = dict(base)
        values.update(candidate.config_overrides)
        values.update(candidate.mutation_policy)
        values['prompt_variants'] = [candidate.prompt_template]
        for task in tasks:
            for seed in seeds:
                # Hash opaque task identities instead of placing them in paths.
                # A generated base ID namespaces independently prepared plans.
                identity = [base_validated.run_id, candidate.identity, task, seed]
                run_id = hashlib.sha256(_canonical(identity).encode('utf-8')).hexdigest()
                run_values = dict(values, seed=seed, run_id=run_id,
                                  log_dir=str(Path(base_validated.log_dir) / run_id))
                Config(**run_values)
                schedule.append(ScheduledEvaluation(candidate.identity, task, seed,
                                                    _canonical(run_values)))
    return tuple(schedule)


@dataclass(frozen=True)
class TrialResult:
    """One completed offline trial, with fixture-reported spend."""

    score: float
    llm_calls: int
    evaluations: int

    def __post_init__(self) -> None:
        try:
            finite = type(self.score) in (int, float) and math.isfinite(self.score)
        except OverflowError:
            finite = False
        if not finite:
            raise ValueError('trial score must be a finite number')
        if any(type(n) is not int or n < 0 for n in (self.llm_calls, self.evaluations)):
            raise ValueError('trial usage must be nonnegative integers')


def run_meta_harness(candidates: Sequence[HarnessCandidate], *, base_config: Mapping[str, Any],
                     training_tasks: Sequence[str], held_out_tasks: Sequence[str],
                     seeds: Sequence[int], evaluate: Callable[[ScheduledEvaluation], TrialResult],
                     output_dir: Path, max_trials: int = 256) -> dict[str, Any]:
    """Select by mean training score (first candidate wins ties), then test once.

    The trusted offline callback sees only its own scheduled row. It must use
    independent task state and enforce the supplied config within each trial.
    Counts are checked, not independently metered. Failed or unmatched trials
    abort the comparison rather than silently changing the selection cohort.
    """
    if max_trials is None:
        raise ValueError('offline execution requires a max_trials limit')
    # Preserve shared settings for the winner even if the caller mutates the
    # original inputs during training. Never pass the whole plan to a callback.
    base = _snapshot(base_config)
    shared = Config(**base)
    base['run_id'] = shared.run_id
    plan = prepare_candidates(candidates, base_config=base, training_tasks=training_tasks,
                              held_out_tasks=held_out_tasks, seeds=seeds, max_trials=max_trials)
    path = Path(output_dir) / 'meta_harness_report.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise FileExistsError(path)

    trace: list[dict[str, Any]] = []

    def run_trial(row: ScheduledEvaluation, split: str) -> TrialResult:
        config = row.config
        result = evaluate(row)
        if type(result) is not TrialResult:
            raise ValueError('expected a TrialResult from the offline evaluator')
        if (config.max_llm_calls is None or result.llm_calls > config.max_llm_calls
                or config.max_evaluations is None or result.evaluations > config.max_evaluations):
            raise ValueError('reported trial usage exceeds shared limits')
        trace.append({
            'split': split, 'candidate_id': row.candidate_id, 'task_id': row.task_id,
            'seed': row.seed, 'run_id': config.run_id,
            'config_sha256': hashlib.sha256(_canonical(asdict(config)).encode()).hexdigest(),
            **asdict(result),
        })
        return result

    # Compare exact totals: every candidate has the same denominator. This
    # avoids overflow or a rounded tie when finite scores have very different scales.
    totals = {candidate.identity: Fraction() for candidate in plan.candidates}
    spend: dict[tuple[str, int], tuple[int, int]] = {}
    for row in plan.schedule:
        result = run_trial(row, 'training')
        usage = (result.llm_calls, result.evaluations)
        if spend.setdefault((row.task_id, row.seed), usage) != usage:
            raise ValueError('unmatched training usage for the same task and seed')
        totals[row.candidate_id] += Fraction(result.score)
    winner = max(plan.candidates, key=lambda candidate: totals[candidate.identity])
    for row in _schedule([winner], base, plan.held_out_tasks, plan.seeds):
        run_trial(row, 'held_out')

    count = len(plan.training_tasks) * len(plan.seeds)
    report = {
        'kind': 'meta_harness_report_v1', 'evidence': 'offline_fixture',
        'selection': 'max_training_mean_first_on_tie', 'winner_id': winner.identity,
        'training_means': {key: float(total / count) for key, total in totals.items()},
        'max_trials': max_trials, 'max_llm_calls': shared.max_llm_calls,
        'max_evaluations': shared.max_evaluations, 'trace': trace,
    }
    payload = _canonical(report) + '\n'
    with path.open('x', encoding='utf-8') as stream:
        stream.write(payload)
    return report
