"""Internal, planning-only policy for matched meta-harness candidates.

This module does not execute trials or select a winner. Task identities are
opaque, caller-supplied strings and must identify the underlying task across
both partitions, not merely its display name.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping, Sequence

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
    return result


def prepare_candidates(candidates: Sequence[HarnessCandidate], *, base_config: Mapping[str, Any],
                       training_tasks: Sequence[str], held_out_tasks: Sequence[str],
                       seeds: Sequence[int]) -> CandidatePlan:
    """Validate all candidates and build the complete matched training schedule."""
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
    if not isinstance(base_config, Mapping):
        raise ValueError('base_config must be a mapping')
    # JSON snapshot detaches all nested inputs, and rejects nonportable objects.
    base = json.loads(_canonical(dict(base_config)))
    base_validated = Config(**base)
    schedule = []
    for candidate in candidates:
        values = dict(base)
        values.update(candidate.config_overrides)
        values.update(candidate.mutation_policy)
        values['prompt_variants'] = [candidate.prompt_template]
        for task in train:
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
    return CandidatePlan(candidates, train, held, seeds, tuple(schedule))
