"""Equal-budget ablation runner for AlphaEvolve Figure 8 style variants.

The runner plans, executes and summarizes matched-seed replicates of these
arms (arXiv:2506.13131 §4, Fig. 8):

========================  ===================================================
Arm                       Mapping onto existing switches
========================  ===================================================
``full``                  the base :class:`~libreevolve.core.config.Config`
                          as declared (needs ``meta_prompt_interval > 0``
                          for ``no_meta_prompt`` to differ from it)
``no_evolution``          runner-native repeated sampling (Best-of-N): one
                          fixed prompt built from the task description and the
                          first seed only; no archive, parent selection,
                          inspirations, evaluator feedback or meta-prompt
``no_meta_prompt``        ``meta_prompt_interval = 0``
``small_llm_only``        ``backends`` restricted to the declared small model
                          (an ensemble of two or more backends is required)
``no_context``            **gap**: problem ``context/`` files have no Config
                          switch; ``prompt_context_mode`` (#611) is not wired
``no_full_file``          **gap**: ``mutation_mode = "diff"`` is not the
                          paper's "evolve only one function" variant
========================  ===================================================

A gap arm is planned, reported and never executed: it is documented, not faked.

Budget fairness is enforced before anything runs and fails closed
(:class:`BudgetMismatchError`): every executable arm uses the same
``max_llm_calls``, ``max_evaluations``, seed set, evaluator identity (a hash
of ``validate.py``, the evaluation stages, the timeout and the primary metric)
and every other hard limit in :data:`SHARED_BUDGET_KEYS` (generation,
runtime, provider-attempt, evaluator-subprocess and role limits, retry and
fallback knobs). Arm overrides may not touch those keys. Best-of-N spends
through the loop's own ``RunBudget`` and ``_generate_with_budget`` in the
loop's order, so a limit stops both arms at the same point; settings it cannot
mirror (:data:`BEST_OF_N_NEUTRAL_SETTINGS`) are refused before the first call.

Spend is what a run actually used: the loop's ``runtime.consumed`` counters
(a cached evaluation replay is not an evaluation) or Best-of-N's budget
counters, read even when the run fails. Pairing is *equal provider spend with
equal caps*: a seed is paired only when both runs completed with a valid score
under identical hard limits and spent the same LLM calls and provider
attempts; any other pair is listed as excluded with a typed reason. Evaluation
use is not required to match (a cached duplicate is not a new evaluation), so
it is reported separately per arm and per pair. ``--plan-only`` runs the same
pre-spend checks as execution (:func:`prepare_ablation`), including Config
validation of every run.

Every attempted run is reported, including failed and invalid runs. Search
statistics use public-partition scores only; held-out scores supplied by an
executor are reported in a separate post-search section and never enter the
curves, the summaries or any stopping decision. A search-time metric whose
name is held-out labeled (``evidence_partition.is_held_out_metric_name``)
makes that run invalid.

Model calls are made only by an executor. The runner refuses any backend that
is not a loopback Ollama server unless ``allow_non_local_providers`` is set
explicitly. Each run carries its provider/model labels. ``genuine_model_run``
is never taken from the executor type or a record's claim: it is true only for
a non-fixture run that recorded at least one provider response, and
``live_model_verified`` needs that for every completed run. One report never
mixes offline fixtures with other runs. Records that break a rule (negative
counts, a config-hash or provider mismatch, missing fixed-prompt evidence, a
best score that disagrees with its curve, non-finite scores, overspend) become
``invalid`` with a typed ``invalid_reason`` and stay in the report. Nothing
here claims parity with, or reproduction of, the
paper's results.
"""
from __future__ import annotations

import argparse
import copy
import dataclasses
import hashlib
import json
import math
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from libreevolve.core.evidence_partition import is_held_out_metric_name
from libreevolve.tools.model_comparison import (
    LOCALITY_LOCAL_LOOPBACK,
    backend_locality,
    backend_label,
    small_model_backends,
)

SPEC_KIND = 'ablation_runner_spec_v1'
REPORT_KIND = 'ablation_runner_report_v1'

ARM_FULL = 'full'
ARM_NO_EVOLUTION = 'no_evolution'
ARM_NO_CONTEXT = 'no_context'
ARM_NO_META_PROMPT = 'no_meta_prompt'
ARM_NO_FULL_FILE = 'no_full_file'
ARM_SMALL_LLM_ONLY = 'small_llm_only'
ALL_ARMS: tuple[str, ...] = (
    ARM_FULL, ARM_NO_EVOLUTION, ARM_NO_CONTEXT, ARM_NO_META_PROMPT,
    ARM_NO_FULL_FILE, ARM_SMALL_LLM_ONLY,
)

KIND_LOOP = 'evolution_loop'
KIND_BEST_OF_N = 'best_of_n'
KIND_GAP = 'gap'

STATUS_COMPLETED = 'completed'
STATUS_FAILED = 'failed'
STATUS_INVALID = 'invalid'
RUN_STATUSES = (STATUS_COMPLETED, STATUS_FAILED, STATUS_INVALID)

#: Keys the runner owns; neither the base config nor an arm may set them.
RUNNER_OWNED_KEYS = frozenset({
    'max_llm_calls', 'max_evaluations', 'seed', 'log_dir', 'problem_name', 'run_id',
})
#: Keys that define the evaluator or shared budgets; arms may not override them.
EVALUATOR_KEYS = frozenset({
    'eval_stages', 'eval_timeout_sec', 'validator_env_allowlist',
    'validator_network_policy', 'evaluator_data_include', 'evaluator_data_exclude',
    'evaluator_stdin_text', 'evaluator_stdin_file', 'candidate_language_runners',
    'candidate_build_systems', 'external_command_policy',
})
#: Every hard limit ``RunBudget`` or the LLM ensemble enforces, plus the call
#: retry/fallback knobs that change how many provider attempts one call uses.
#: All arms must share each of them exactly.
SHARED_BUDGET_KEYS = frozenset({
    'max_generations', 'max_runtime_seconds', 'proposals_per_generation',
    'max_evaluator_seconds', 'max_evaluator_subprocess_attempts',
    'max_evaluator_stage_samples', 'max_evaluator_retry_attempts',
    'max_evaluator_timeouts', 'max_evaluator_sample_budget_exhaustions',
    'max_evaluator_stage_budget_exhaustions',
    'max_llm_provider_attempts', 'max_llm_tokens', 'max_llm_cost_microusd',
    'max_llm_seconds', 'llm_role_call_limits', 'llm_role_provider_attempt_limits',
    'llm_role_token_limits', 'llm_role_cost_microusd_limits', 'llm_role_seconds_limits',
    'llm_max_retries', 'llm_max_call_attempts', 'llm_fallback', 'llm_call_timeout_sec',
    'compute_budget', 'async_candidate_evaluation', 'async_llm_sampling',
    'async_generation_window',
})
FORBIDDEN_ARM_KEYS = RUNNER_OWNED_KEYS | EVALUATOR_KEYS | SHARED_BUDGET_KEYS

#: Settings the runner-native Best-of-N cannot enforce the way the loop does.
#: A Best-of-N arm is refused, before anything is spent, when one is not at
#: its neutral value. (Token, cost and seconds limits are refused because the
#: arms would stop at different points for reasons Best-of-N cannot mirror.)
BEST_OF_N_NEUTRAL_SETTINGS: Mapping[str, Any] = {
    'max_evaluator_seconds': None,
    'max_evaluator_stage_samples': None,
    'max_evaluator_retry_attempts': None,
    'max_evaluator_timeouts': None,
    'max_evaluator_sample_budget_exhaustions': None,
    'max_evaluator_stage_budget_exhaustions': None,
    'max_llm_tokens': None,
    'max_llm_cost_microusd': None,
    'max_llm_seconds': None,
    'llm_role_token_limits': {},
    'llm_role_cost_microusd_limits': {},
    'llm_role_seconds_limits': {},
    'llm_max_retries': 0,
    'llm_max_call_attempts': 1,
    'llm_fallback': False,
    'compute_budget': None,
    'async_candidate_evaluation': False,
    'async_llm_sampling': False,
    'async_generation_window': 1,
}

# Typed reasons a record is invalid. Invalid records stay in the report.
REASON_UNKNOWN_STATUS = 'unknown_status'
REASON_INVALID_COUNT = 'invalid_count'
REASON_INVALID_FIELD = 'invalid_field'
REASON_UNEXPECTED_RECORD = 'unexpected_record'
REASON_CONFIG_HASH_MISMATCH = 'config_hash_mismatch'
REASON_PROVIDER_MISMATCH = 'provider_label_mismatch'
REASON_MISSING_PROMPT_EVIDENCE = 'missing_fixed_prompt_evidence'
REASON_PROMPT_VARIANCE = 'prompt_variance'
REASON_CONDITIONING_ENABLED = 'conditioning_enabled'
REASON_SCORE_CURVE_MISMATCH = 'best_score_curve_mismatch'
REASON_NON_FINITE = 'non_finite_score'
REASON_BUDGET_EXCEEDED = 'budget_exceeded'
REASON_HELD_OUT_IN_SEARCH = 'held_out_metric_in_search'
REASON_USAGE_EVIDENCE = 'usage_evidence_inconsistent'
#: Why a seed pair is excluded from a comparison.
REASON_UNEQUAL_ACTUAL_SPEND = 'unequal_actual_spend'
REASON_NOT_BOTH_COMPLETED = 'not_both_completed_with_valid_score'

EVIDENCE_OFFLINE_FIXTURE = 'offline_fixture'
EVIDENCE_LIVE_RESPONSES = 'live_provider_responses_recorded'
EVIDENCE_NO_RESPONSE = 'no_provider_response_recorded'

BEST_OF_N_CONDITIONING: Mapping[str, bool] = {
    'archive': False,
    'parent_selection': False,
    'inspirations': False,
    'evaluator_feedback': False,
    'meta_prompt': False,
}

MAX_SEEDS = 256
MAX_BUDGET = 100_000
MAX_ERROR_CHARS = 500

HONESTY_NOTE = (
    'Matched-budget ablation of this implementation only. It does not reproduce '
    'or claim parity with the AlphaEvolve paper; gap arms were not run; '
    'offline-fixture results say nothing about real models.'
)

# Two-sided 95% Student-t critical values; df > 120 uses the normal value.
_T95 = {
    1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365,
    8: 2.306, 9: 2.262, 10: 2.228, 11: 2.201, 12: 2.179, 13: 2.160, 14: 2.145,
    15: 2.131, 16: 2.120, 17: 2.110, 18: 2.101, 19: 2.093, 20: 2.086, 21: 2.080,
    22: 2.074, 23: 2.069, 24: 2.064, 25: 2.060, 26: 2.056, 27: 2.052, 28: 2.048,
    29: 2.045, 30: 2.042, 40: 2.021, 60: 2.000, 120: 1.980,
}
_Z95 = 1.960


class AblationSpecError(ValueError):
    """The spec, an arm mapping or a provider declaration is not acceptable."""


class BudgetMismatchError(AblationSpecError):
    """Arms do not share budgets, seeds or evaluator identity."""


class PromptInvarianceError(RuntimeError):
    """A Best-of-N sample saw a prompt different from the first one."""


# --------------------------------------------------------------------------
# Spec and plan


@dataclass(frozen=True)
class AblationSpec:
    base_config: Mapping[str, Any]
    seeds: tuple[int, ...]
    max_llm_calls: int
    max_evaluations: int
    arms: tuple[str, ...] = ALL_ARMS
    small_model: str | None = None
    allow_non_local_providers: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.base_config, Mapping):
            raise AblationSpecError('base_config must be a mapping of Config fields')
        owned = sorted(RUNNER_OWNED_KEYS & set(self.base_config))
        if owned:
            raise AblationSpecError(f'base_config may not set runner-owned keys: {owned}')
        for name in ('max_llm_calls', 'max_evaluations'):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= MAX_BUDGET:
                raise AblationSpecError(f'{name} must be an int in [1, {MAX_BUDGET}]')
        if self.max_evaluations < 2:
            raise AblationSpecError('max_evaluations must cover the seed and one candidate')
        seeds = self.seeds
        if (not isinstance(seeds, tuple) or not seeds or len(seeds) > MAX_SEEDS
                or any(type(s) is not int for s in seeds) or len(set(seeds)) != len(seeds)):
            raise AblationSpecError(f'seeds must be 1..{MAX_SEEDS} distinct ints')
        arms = self.arms
        arm_error = f'arms must be distinct names from {list(ALL_ARMS)}'
        if (not isinstance(arms, tuple) or not arms
                or any(not isinstance(arm, str) or arm not in ALL_ARMS for arm in arms)):
            raise AblationSpecError(arm_error)
        try:
            distinct_arms = set(arms)
        except TypeError as exc:
            raise AblationSpecError(arm_error) from exc
        if len(distinct_arms) != len(arms):
            raise AblationSpecError(arm_error)
        if self.small_model is not None and (not isinstance(self.small_model, str)
                                             or not self.small_model.strip()):
            raise AblationSpecError('small_model must be a non-empty string')
        if type(self.allow_non_local_providers) is not bool:
            raise AblationSpecError('allow_non_local_providers must be a bool')

    def to_json(self) -> dict[str, Any]:
        return {
            'kind': SPEC_KIND,
            'base_config': _json_safe(self.base_config),
            'seeds': list(self.seeds),
            'max_llm_calls': self.max_llm_calls,
            'max_evaluations': self.max_evaluations,
            'arms': list(self.arms),
            'small_model': self.small_model,
            'allow_non_local_providers': self.allow_non_local_providers,
        }


@dataclass(frozen=True)
class ArmPlan:
    name: str
    kind: str
    overrides: Mapping[str, Any]
    config_values: Mapping[str, Any] | None
    switches: str
    gap_reason: str | None = None

    @property
    def runnable(self) -> bool:
        return self.kind != KIND_GAP

    def config_sha256(self) -> str | None:
        if self.config_values is None:
            return None
        return _sha256_json(self.config_values)

    def to_json(self) -> dict[str, Any]:
        return {
            'name': self.name,
            'kind': self.kind,
            'overrides': _json_safe(self.overrides),
            'switches': self.switches,
            'gap_reason': self.gap_reason,
            'config_sha256': self.config_sha256(),
        }


def _config_field_names() -> frozenset[str]:
    from libreevolve.core.config import Config
    return frozenset(f.name for f in dataclasses.fields(Config))


def plan_arms(spec: AblationSpec) -> list[ArmPlan]:
    """Map each requested arm to config overrides, or document it as a gap."""
    base = copy.deepcopy(dict(spec.base_config))
    fields = _config_field_names()
    unknown = sorted(set(base) - fields)
    if unknown:
        raise AblationSpecError(f'base_config has unknown Config fields: {unknown}')
    meta_interval = base.get('meta_prompt_interval', 0)
    backends = base.get('backends')
    plans: list[ArmPlan] = []
    for arm in spec.arms:
        if arm == ARM_FULL:
            plans.append(_runnable(arm, KIND_LOOP, base, {}, 'base config as declared'))
        elif arm == ARM_NO_EVOLUTION:
            plans.append(_runnable(
                arm, KIND_BEST_OF_N, base, {},
                'runner-native Best-of-N: fixed seed prompt, conditioning disabled'))
        elif arm == ARM_NO_META_PROMPT:
            if not isinstance(meta_interval, int) or meta_interval <= 0:
                plans.append(_gap(arm, 'meta_prompt_interval',
                                  'base meta_prompt_interval is 0, so this arm would equal full'))
            else:
                plans.append(_runnable(arm, KIND_LOOP, base, {'meta_prompt_interval': 0},
                                       'meta_prompt_interval=0 (#597)'))
        elif arm == ARM_SMALL_LLM_ONLY:
            plans.append(_small_llm_plan(spec, base, backends))
        elif arm == ARM_NO_CONTEXT:
            reason = ('problem context/ files have no Config switch; '
                      'prompt_context_mode (#611) is not merged')
            if 'prompt_context_mode' in fields:
                reason = ('prompt_context_mode exists but this runner does not yet map it; '
                          'wire it before running this arm')
            plans.append(_gap(arm, 'prompt_context_mode / context retrieval', reason))
        elif arm == ARM_NO_FULL_FILE:
            plans.append(_gap(
                arm, 'mutation_mode',
                'mutation_mode="diff" changes the edit format, not the evolved scope; '
                'no switch restricts evolution to a single function'))
    for plan in plans:
        overlap = sorted(FORBIDDEN_ARM_KEYS & set(plan.overrides))
        if overlap:
            raise BudgetMismatchError(f'arm {plan.name} overrides budget/evaluator keys: {overlap}')
    return plans


def _runnable(name: str, kind: str, base: Mapping[str, Any], overrides: Mapping[str, Any],
              switches: str) -> ArmPlan:
    values = copy.deepcopy(dict(base))
    values.update(copy.deepcopy(dict(overrides)))
    return ArmPlan(name, kind, dict(overrides), values, switches)


def _gap(name: str, switches: str, reason: str) -> ArmPlan:
    return ArmPlan(name, KIND_GAP, {}, None, switches, reason)


def _small_llm_plan(spec: AblationSpec, base: Mapping[str, Any], backends: Any) -> ArmPlan:
    if spec.small_model is None:
        return _gap(ARM_SMALL_LLM_ONLY, 'backends', 'spec declares no small_model')
    if not isinstance(backends, list) or len(backends) < 2:
        return _gap(ARM_SMALL_LLM_ONLY, 'backends',
                    'base backends is not an ensemble of two or more backends')
    if base.get('llm_role_backend_indices'):
        return _gap(ARM_SMALL_LLM_ONLY, 'backends',
                    'llm_role_backend_indices cannot be remapped safely')
    selected = small_model_backends(backends, spec.small_model)
    if not selected:
        raise AblationSpecError(f'small_model {spec.small_model!r} is not in base backends')
    if len(selected) == len(backends):
        return _gap(ARM_SMALL_LLM_ONLY, 'backends', 'every backend is the small model')
    return _runnable(ARM_SMALL_LLM_ONLY, KIND_LOOP, base, {'backends': selected},
                     f'backends restricted to model {spec.small_model!r}')


def run_config(spec: AblationSpec, plan: ArmPlan, seed: int, *, log_dir: str,
               problem_name: str, run_id: str):
    """Build the validated Config of one run of a runnable arm."""
    from libreevolve.core.config import Config
    if plan.config_values is None:
        raise AblationSpecError(f'arm {plan.name} is a gap and has no config')
    values = copy.deepcopy(dict(plan.config_values))
    values.update(max_llm_calls=spec.max_llm_calls, max_evaluations=spec.max_evaluations,
                  seed=seed, log_dir=log_dir, problem_name=problem_name, run_id=run_id)
    return Config(**values)


def check_providers(spec: AblationSpec, plans: Sequence[ArmPlan]) -> dict[str, list[dict]]:
    """Classify every arm's backends and refuse non-local ones unless allowed."""
    report: dict[str, list[dict]] = {}
    for plan in plans:
        if plan.config_values is None:
            continue
        backends = plan.config_values.get('backends')
        if backends is None:
            from libreevolve.core.config import Config
            backends = Config.__dataclass_fields__['backends'].default_factory()
        rows = []
        for backend in backends:
            locality = backend_locality(backend)
            rows.append({'label': backend_label(backend), 'locality': locality})
            if locality != LOCALITY_LOCAL_LOOPBACK and not spec.allow_non_local_providers:
                raise AblationSpecError(
                    f'arm {plan.name} uses non-local backend {backend_label(backend)} '
                    f'({locality}); set allow_non_local_providers explicitly to permit it')
        report[plan.name] = rows
    return report


def check_best_of_n_supported(config: Any) -> None:
    """Refuse, before spending, settings Best-of-N cannot enforce like the loop."""
    if getattr(config, 'mutation_mode', None) == 'ast_evolve_block_diff':
        raise AblationSpecError(
            'Best-of-N cannot enforce ast_evolve_block_diff target rules; '
            'choose another mutation mode or drop the no_evolution arm')
    unsupported = sorted(
        name for name, neutral in BEST_OF_N_NEUTRAL_SETTINGS.items()
        if getattr(config, name) != neutral
    )
    if unsupported:
        raise AblationSpecError(
            f'Best-of-N cannot enforce these settings the way the loop does: {unsupported}; '
            'remove them or drop the no_evolution arm')


def evaluator_identity(problem: Any, config: Any) -> str:
    """Hash of the evaluator contract every arm must share."""
    validate_path = Path(problem.validate_path)
    payload = {
        'validate_sha256': hashlib.sha256(validate_path.read_bytes()).hexdigest(),
        'eval_stages': _json_safe(config.eval_stages),
        'eval_timeout_sec': config.eval_timeout_sec,
        'primary_metric': problem.primary_metric,
    }
    return _sha256_json(payload)


def verify_equal_budget(spec: AblationSpec, configs: Mapping[str, Any],
                        identities: Mapping[str, str]) -> dict[str, Any]:
    """Fail closed unless every arm shares budgets, seeds and evaluator.

    ``configs`` maps arm name to one built Config per seed (a list), and
    ``identities`` maps arm name to its evaluator identity.
    """
    if not configs:
        raise BudgetMismatchError('no runnable arms')
    if set(configs) != set(identities):
        raise BudgetMismatchError('every arm needs an evaluator identity')
    signatures = {}
    for arm, per_seed in configs.items():
        seeds = tuple(cfg.seed for cfg in per_seed)
        if seeds != spec.seeds:
            raise BudgetMismatchError(f'arm {arm} seed set {seeds} != {spec.seeds}')
        calls = {cfg.max_llm_calls for cfg in per_seed}
        evals = {cfg.max_evaluations for cfg in per_seed}
        shared = {_sha256_json({k: _json_safe(getattr(cfg, k)) for k in sorted(SHARED_BUDGET_KEYS)})
                  for cfg in per_seed}
        if calls != {spec.max_llm_calls} or evals != {spec.max_evaluations}:
            raise BudgetMismatchError(f'arm {arm} budget differs from the spec')
        if len(shared) != 1:
            raise BudgetMismatchError(f'arm {arm} shared budgets differ across seeds')
        signatures[arm] = (shared.pop(), identities[arm])
    if len({sig[0] for sig in signatures.values()}) != 1:
        raise BudgetMismatchError('shared budget settings differ between arms')
    if len({sig[1] for sig in signatures.values()}) != 1:
        raise BudgetMismatchError('evaluator identity differs between arms')
    any_sig = next(iter(signatures.values()))
    first = next(iter(configs.values()))[0]
    return {
        'shared_hard_limits': {k: _json_safe(getattr(first, k)) for k in sorted(SHARED_BUDGET_KEYS)},
        'max_llm_calls': spec.max_llm_calls,
        'max_evaluations': spec.max_evaluations,
        'seeds': list(spec.seeds),
        'shared_budget_sha256': any_sig[0],
        'evaluator_identity_sha256': any_sig[1],
        'arms_verified': sorted(signatures),
    }


# --------------------------------------------------------------------------
# Run records


@dataclass
class RunRecord:
    """One attempted run. Usage fields are what the run actually spent.

    ``genuine_model_run`` is never trusted from an executor: validation sets
    it to true only for a non-fixture run that recorded at least one provider
    response (``provider_responses > 0``).
    """

    arm: str
    seed: int
    status: str
    provider_models: list[str]
    offline_fixture: bool = True
    genuine_model_run: bool = False
    best_public_score: float | None = None
    best_so_far: list[float | None] = field(default_factory=list)
    llm_calls_used: int = 0
    provider_attempts_used: int = 0
    provider_responses: int = 0
    evaluations_used: int = 0
    evaluation_cache_hits: int = 0
    evaluator_subprocess_attempts_used: int = 0
    stop_reason: str | None = None
    public_metric_names: list[str] = field(default_factory=list)
    candidate_sha256: str | None = None
    config_sha256: str | None = None
    held_out_score: float | None = None
    reference_verification: Mapping[str, Any] | None = None
    prompt_sha256s: list[str] = field(default_factory=list)
    conditioning: Mapping[str, bool] | None = None
    error: str | None = None
    invalid_reason: str | None = None
    elapsed_sec: float = 0.0

    def to_json(self) -> dict[str, Any]:
        data = dataclasses.asdict(self)
        data['reference_verification'] = _summarize_receipt(self.reference_verification)
        return _json_safe(_finite_or_none(data))


_COUNT_FIELDS = ('llm_calls_used', 'provider_attempts_used', 'provider_responses',
                 'evaluations_used', 'evaluation_cache_hits',
                 'evaluator_subprocess_attempts_used')


def validate_run_record(record: RunRecord, spec: AblationSpec,
                        plan: ArmPlan | None) -> RunRecord:
    """Check one record against the spec and its plan.

    A record that breaks a rule becomes ``invalid`` with a typed
    ``invalid_reason``; it is never dropped. Count and identity checks apply to
    failed runs too, so a failure cannot carry forged spend.
    """
    record.genuine_model_run = False
    if not isinstance(record.status, str) or record.status not in RUN_STATUSES:
        return _invalid(record, REASON_UNKNOWN_STATUS, f'unknown status {record.status!r}')
    if type(record.offline_fixture) is not bool:
        return _invalid(record, REASON_INVALID_FIELD, 'offline_fixture must be a bool')
    for name in _COUNT_FIELDS:
        value = getattr(record, name)
        if type(value) is not int or value < 0:
            return _invalid(record, REASON_INVALID_COUNT, f'{name} must be a non-negative int')
    if plan is None or not plan.runnable or record.seed not in spec.seeds:
        return _invalid(record, REASON_UNEXPECTED_RECORD,
                        f'no runnable planned arm {record.arm!r} for seed {record.seed!r}')
    if record.config_sha256 != plan.config_sha256():
        return _invalid(record, REASON_CONFIG_HASH_MISMATCH,
                        'config_sha256 does not match the planned arm config')
    expected_labels = [backend_label(b) for b in _plan_backends(plan)]
    if list(record.provider_models) != expected_labels:
        return _invalid(record, REASON_PROVIDER_MISMATCH,
                        f'provider_models {record.provider_models} != planned {expected_labels}')
    if record.provider_responses > record.llm_calls_used:
        return _invalid(record, REASON_USAGE_EVIDENCE, 'more provider responses than calls')
    if record.llm_calls_used > spec.max_llm_calls or record.evaluations_used > spec.max_evaluations:
        return _invalid(record, REASON_BUDGET_EXCEEDED, 'actual spend exceeds the shared budget')
    attempts_cap = plan.config_values.get('max_llm_provider_attempts', 3)
    if attempts_cap is not None and record.provider_attempts_used > attempts_cap:
        return _invalid(record, REASON_BUDGET_EXCEEDED, 'provider attempts exceed the shared limit')
    subprocess_cap = plan.config_values.get('max_evaluator_subprocess_attempts')
    if subprocess_cap is not None and record.evaluator_subprocess_attempts_used > subprocess_cap:
        return _invalid(record, REASON_BUDGET_EXCEEDED, 'evaluator subprocess attempts exceed the limit')
    numbers = [record.best_public_score, record.held_out_score, *record.best_so_far]
    for value in numbers:
        if value is not None and (not isinstance(value, (int, float)) or isinstance(value, bool)):
            return _invalid(record, REASON_INVALID_FIELD, 'scores must be numbers or null')
        if value is not None and not math.isfinite(value):
            return _invalid(record, REASON_NON_FINITE, 'non-finite score')
    if record.status == STATUS_COMPLETED:
        held = [n for n in record.public_metric_names if is_held_out_metric_name(n)]
        if held:
            return _invalid(record, REASON_HELD_OUT_IN_SEARCH,
                            f'search-time metrics are held-out labeled: {held}')
        reason = _curve_problem(record)
        if reason is not None:
            return _invalid(record, REASON_SCORE_CURVE_MISMATCH, reason)
    if plan.kind == KIND_BEST_OF_N:
        if record.conditioning is None or len(record.prompt_sha256s) != record.llm_calls_used \
                or (record.status == STATUS_COMPLETED and record.llm_calls_used > 0
                    and not record.prompt_sha256s):
            return _invalid(record, REASON_MISSING_PROMPT_EVIDENCE,
                            'Best-of-N needs its conditioning record and one prompt hash per call')
        if dict(record.conditioning) != dict(BEST_OF_N_CONDITIONING):
            return _invalid(record, REASON_CONDITIONING_ENABLED,
                            'Best-of-N conditioning was not fully disabled')
        if len(set(record.prompt_sha256s)) > 1:
            return _invalid(record, REASON_PROMPT_VARIANCE,
                            'Best-of-N prompts changed across samples')
    record.genuine_model_run = (not record.offline_fixture) and record.provider_responses > 0
    return record


def _curve_problem(record: RunRecord) -> str | None:
    curve = record.best_so_far
    if len(curve) != record.evaluations_used:
        return f'curve has {len(curve)} points for {record.evaluations_used} evaluations'
    seen = [v for v in curve if v is not None]
    if any(v is None for v in curve[len(curve) - len(seen):]):
        return 'best-so-far curve loses a valid score'
    if any(b < a for a, b in zip(seen, seen[1:])):
        return 'best-so-far curve decreases'
    final = seen[-1] if seen else None
    if record.best_public_score != final:
        return f'best_public_score {record.best_public_score} != curve final {final}'
    return None


def _plan_backends(plan: ArmPlan) -> list:
    backends = plan.config_values.get('backends') if plan.config_values else None
    if backends is None:
        from libreevolve.core.config import Config
        backends = Config.__dataclass_fields__['backends'].default_factory()
    return backends


def _invalid(record: RunRecord, code: str, detail: str) -> RunRecord:
    record.status = STATUS_INVALID
    record.invalid_reason = code
    record.genuine_model_run = False
    previous = f'; original error: {record.error}' if record.error else ''
    record.error = _bounded(f'{code}: {detail}{previous}')
    return record


def verify_prompt_invariance(prompt_sha256s: Sequence[str]) -> str:
    """Return the single prompt hash, or raise when samples saw different prompts."""
    if not prompt_sha256s:
        raise PromptInvarianceError('no Best-of-N prompt hashes were recorded')
    distinct = set(prompt_sha256s)
    if len(distinct) != 1:
        raise PromptInvarianceError(
            f'Best-of-N prompts changed across samples ({len(distinct)} distinct)')
    return prompt_sha256s[0]


# --------------------------------------------------------------------------
# Executors


class ArmExecutor(Protocol):
    def run(self, plan: ArmPlan, seed: int, config: Any) -> RunRecord: ...


class Sampler(Protocol):
    def generate(self, prompt: str, role: str = 'mutation') -> tuple[str, int]: ...


class CandidateEvaluator(Protocol):
    def evaluate(self, code: Any, diff_error: object | None) -> Any: ...


def build_best_of_n_prompt(task_description: str, seed_files: Mapping[str, str],
                           mutation_mode: str) -> str:
    """The one fixed Best-of-N prompt: task text and the first seed only.

    Its inputs exclude archive state, parent selection, inspirations, evaluator
    feedback and meta-prompt output, so they cannot condition it.
    """
    if mutation_mode == 'diff':
        fmt = ('Reply with one or more edits in the form\n'
               '<<<SEARCH\n<exact text>\n===\n<replacement>\n>>>REPLACE')
    else:
        fmt = 'Reply with the complete improved file only.'
    parts = ['# Task', task_description.strip(), '', '# Current program']
    for path in sorted(seed_files):
        parts.extend([f'## {path}', '```', seed_files[path].rstrip('\n'), '```'])
    parts.extend(['', '# Output format', fmt])
    return '\n'.join(parts) + '\n'


@dataclass
class BestOfNProgress:
    """Mutable spend and evidence of a Best-of-N run, kept even if it fails."""

    best_public_score: float | None = None
    best_workspace: Any = None
    best_so_far: list[float | None] = field(default_factory=list)
    prompt_sha256s: list[str] = field(default_factory=list)
    public_metric_names: set[str] = field(default_factory=set)
    provider_responses: int = 0
    cache_hits: int = 0
    failed_proposals: int = 0


def run_best_of_n(*, prompt: str, seed_workspaces: Sequence[Any], mutation_mode: str,
                  config: Any, sampler: Sampler, evaluator: CandidateEvaluator,
                  apply_mutation: Callable[..., tuple[Any, str | None]],
                  budget: Any = None, progress: BestOfNProgress | None = None,
                  ) -> tuple[BestOfNProgress, Any]:
    """Repeated sampling of one fixed prompt under the loop's own budget rules.

    Spend goes through the loop's :class:`~libreevolve.core.budget.RunBudget`
    and ``_generate_with_budget``, in the loop's order: every seed is
    evaluated, then each generation of ``proposals_per_generation`` proposals
    checks the generation, evaluation and LLM limits before its call. A
    workspace already evaluated is a cache hit and is not a new evaluation; a
    proposal whose edit fails to apply is still evaluated (as the loop does).
    Returns the progress and the budget (whose counters are the actual spend).
    """
    from libreevolve.core.budget import RunBudget
    from libreevolve.core.evaluator import evaluation_accounting
    from libreevolve.core.loop import _generate_with_budget

    budget = RunBudget.from_config(config) if budget is None else budget
    progress = BestOfNProgress() if progress is None else progress
    prompt_hash = _sha256_text(prompt)
    cache: dict[str, Any] = {}

    def evaluate(workspace: Any, error: str | None, *, seed: bool) -> None:
        key = None if error is not None else _sha256_json(workspace.to_dict())
        if key is not None and key in cache:
            progress.cache_hits += 1
            return
        result = evaluator.evaluate(workspace, error)
        budget.record_evaluation(float(getattr(result, 'elapsed_sec', 0.0)), seed=seed,
                                 accounting=evaluation_accounting(result))
        if key is not None:
            cache[key] = result
        progress.public_metric_names.update(_metric_names(result))
        progress.best_public_score, progress.best_workspace = _better(
            progress.best_public_score, progress.best_workspace, result, workspace)
        progress.best_so_far.append(progress.best_public_score)

    for seed_workspace in seed_workspaces:
        if budget.check_before_evaluation():
            break
        evaluate(seed_workspace, None, seed=True)
        budget.check_before_evaluation()
    first_seed = seed_workspaces[0]
    per_generation = config.proposals_per_generation
    generation_open = False
    # Same iteration bound as the loop: max_generations x proposals_per_generation.
    for index in range(config.max_generations * per_generation):
        if budget.stop_reason is not None:
            break
        proposal_index = index % per_generation
        if proposal_index == 0 and generation_open:
            budget.record_generation_complete()
            generation_open = False
        if proposal_index == 0 and budget.check_before_generation():
            break
        if budget.check_before_evaluation() or budget.check_before_llm_call(role='mutation'):
            break
        if proposal_index == 0:
            budget.record_generation_start()
            generation_open = True
        # The prompt is never rebuilt: one immutable string for every call.
        progress.prompt_sha256s.append(_sha256_text(prompt))
        verify_prompt_invariance([prompt_hash, *progress.prompt_sha256s])
        try:
            text, _backend = _generate_with_budget(sampler, budget, prompt, role='mutation')
        except Exception:
            progress.failed_proposals += 1
            continue
        progress.provider_responses += 1
        child, error = apply_mutation(first_seed, text, mutation_mode=mutation_mode)
        evaluate(child, error, seed=False)
    if generation_open:
        budget.record_generation_complete()
    budget.finish(progress.best_public_score is not None)
    return progress, budget


def _metric_names(result: Any) -> list[str]:
    metrics = getattr(result, 'metrics', None)
    return sorted(str(k) for k in metrics) if isinstance(metrics, Mapping) else []


def _better(best: float | None, best_ws: Any, result: Any, workspace: Any) -> tuple[float | None, Any]:
    if getattr(result, 'is_valid', False) is not True:
        return best, best_ws
    score = float(result.fitness)
    if not math.isfinite(score):
        return best, best_ws
    if best is None or score > best:
        return score, workspace
    return best, best_ws


class LoopArmExecutor:
    """Run evolution arms through ``evolve`` and Best-of-N with loop components.

    ``offline_fixture=True`` marks every run as fixture evidence; use it
    whenever provider SDKs are faked. A run counts as a genuine model run only
    if it is not a fixture *and* recorded at least one provider response; the
    executor type alone never makes a run live. Usage is the run's actual
    spend: the loop's ``manifest.json`` ``runtime.consumed`` counters (cache
    hits are not evaluations), or Best-of-N's ``RunBudget`` counters, read
    even when the run fails.
    """

    def __init__(self, problem: Any, *, offline_fixture: bool,
                 evolve_fn: Callable[..., Any] | None = None,
                 llm_factory: Callable[[Any], Sampler] | None = None,
                 evaluator_factory: Callable[[Any, Any], CandidateEvaluator] | None = None,
                 held_out_scorer: Callable[[Any], float | None] | None = None,
                 reference_verifier: Callable[[Any], Mapping[str, Any] | None] | None = None):
        if type(offline_fixture) is not bool:
            raise TypeError('offline_fixture must be a bool')
        self.problem = problem
        self.offline_fixture = offline_fixture
        self._evolve = evolve_fn
        self._llm_factory = llm_factory
        self._evaluator_factory = evaluator_factory
        self._held_out_scorer = held_out_scorer
        self._reference_verifier = reference_verifier

    def run(self, plan: ArmPlan, seed: int, config: Any) -> RunRecord:
        record = RunRecord(arm=plan.name, seed=seed, status=STATUS_FAILED,
                           provider_models=[backend_label(b) for b in config.backends],
                           offline_fixture=self.offline_fixture,
                           config_sha256=plan.config_sha256())
        if plan.kind == KIND_BEST_OF_N:
            return self._run_best_of_n(record, config)
        if plan.kind == KIND_LOOP:
            return self._run_loop(record, config)
        raise AblationSpecError(f'arm {plan.name} is not runnable')

    def _run_loop(self, record: RunRecord, config: Any) -> RunRecord:
        evolve_fn = self._evolve
        if evolve_fn is None:
            from libreevolve.core.loop import evolve as evolve_fn
        error: BaseException | None = None
        try:
            evolve_fn(self.problem, config)
        except Exception as exc:  # the spend is still read and reported
            error = exc
        run_dir = Path(config.log_dir) / config.problem_name
        best_row = _read_loop_usage(record, run_dir)
        if error is not None:
            record.status = STATUS_FAILED
            record.error = _bounded(f'{type(error).__name__}: {error}')
            return record
        record.status = STATUS_COMPLETED
        if best_row is not None:
            files = best_row.get('files')
            record.candidate_sha256 = _sha256_json(files if files is not None else best_row.get('code'))
            self._post_search(record, best_row)
        return record

    def _run_best_of_n(self, record: RunRecord, config: Any) -> RunRecord:
        from libreevolve.core.budget import RunBudget
        from libreevolve.core.candidate import CandidateWorkspace, apply_workspace_mutation
        record.conditioning = dict(BEST_OF_N_CONDITIONING)
        seeds = list(self.problem.initial_workspaces) or [
            CandidateWorkspace.from_code(code) for code in self.problem.initial_programs]
        mode = config.mutation_mode if config.mutation_mode in ('diff', 'full') else 'full'
        prompt = build_best_of_n_prompt(self.problem.task_description,
                                        seeds[0].to_dict().get('files', {}), mode)
        budget = RunBudget.from_config(config)
        progress = BestOfNProgress()
        error: BaseException | None = None
        try:
            check_best_of_n_supported(config)
            sampler = (self._llm_factory or _default_llm)(config)
            evaluator = (self._evaluator_factory or _default_evaluator)(self.problem, config)
            run_best_of_n(prompt=prompt, seed_workspaces=seeds, mutation_mode=mode,
                          config=config, sampler=sampler, evaluator=evaluator,
                          apply_mutation=apply_workspace_mutation, budget=budget,
                          progress=progress)
        except Exception as exc:  # the spend is still read and reported
            error = exc
        record.best_public_score = progress.best_public_score
        record.best_so_far = list(progress.best_so_far)
        record.llm_calls_used = budget.llm_calls
        record.provider_attempts_used = budget.llm_provider_attempts
        record.provider_responses = progress.provider_responses
        record.evaluations_used = budget.evaluations
        record.evaluation_cache_hits = progress.cache_hits
        record.evaluator_subprocess_attempts_used = budget.evaluator_subprocess_attempts
        record.stop_reason = budget.stop_reason
        record.prompt_sha256s = list(progress.prompt_sha256s)
        record.public_metric_names = sorted(progress.public_metric_names)
        if error is not None:
            record.status = STATUS_FAILED
            record.error = _bounded(f'{type(error).__name__}: {error}')
            return record
        record.status = STATUS_COMPLETED
        if progress.best_workspace is not None:
            ws_dict = progress.best_workspace.to_dict()
            record.candidate_sha256 = _sha256_json(ws_dict.get('files'))
            self._post_search(record, ws_dict)
        return record

    def _post_search(self, record: RunRecord, best: Mapping[str, Any]) -> None:
        # Held-out scoring and reference verification run only after search ends.
        if self._held_out_scorer is not None:
            record.held_out_score = self._held_out_scorer(best)
        if self._reference_verifier is not None:
            record.reference_verification = self._reference_verifier(best)


def _read_loop_usage(record: RunRecord, run_dir: Path) -> Mapping[str, Any] | None:
    """Fill actual spend and the public curve from a loop run directory.

    Spend comes from ``runtime.consumed``; history rows that replayed a cached
    evaluation are left out of the curve because they were not evaluations.
    Returns the best valid history row.
    """
    manifest_path = run_dir / 'manifest.json'
    runtime: Mapping[str, Any] = {}
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        if isinstance(manifest, Mapping) and isinstance(manifest.get('runtime'), Mapping):
            runtime = manifest['runtime']
    consumed = runtime.get('consumed') if isinstance(runtime.get('consumed'), Mapping) else {}
    record.llm_calls_used = _count(consumed.get('llm_calls'))
    record.provider_attempts_used = _count(consumed.get('llm_provider_attempts'))
    record.evaluations_used = _count(consumed.get('evaluations'))
    record.evaluator_subprocess_attempts_used = _count(consumed.get('evaluator_subprocess_attempts'))
    stop_reason = runtime.get('stop_reason')
    record.stop_reason = stop_reason if isinstance(stop_reason, str) else None
    accounting = runtime.get('llm_accounting')
    roles = accounting.get('role_accounting') if isinstance(accounting, Mapping) else None
    if isinstance(roles, Mapping):
        record.provider_responses = sum(
            _count(r.get('successes')) for r in roles.values() if isinstance(r, Mapping))
    best: float | None = None
    best_row: Mapping[str, Any] | None = None
    names: set[str] = set()
    for row in _jsonl(run_dir / 'history.jsonl'):
        metadata = row.get('metadata') if isinstance(row.get('metadata'), Mapping) else {}
        cache = metadata.get('evaluation_cache')
        if isinstance(cache, Mapping) and cache.get('cache_hit') is True:
            record.evaluation_cache_hits += 1
            continue
        metrics = row.get('metrics') if isinstance(row.get('metrics'), Mapping) else {}
        names.update(str(k) for k in metrics)
        fitness = row.get('fitness')
        if (metrics.get('is_valid') is True and isinstance(fitness, (int, float))
                and not isinstance(fitness, bool) and math.isfinite(fitness)
                and (best is None or fitness > best)):
            best, best_row = float(fitness), row
        record.best_so_far.append(best)
    record.best_public_score = best
    record.public_metric_names = sorted(names)
    return best_row


def _count(value: Any) -> int:
    return value if type(value) is int and value >= 0 else 0


def _default_llm(config: Any) -> Sampler:
    from libreevolve.llm.ensemble import build_llm
    return build_llm(config)


def _default_evaluator(problem: Any, config: Any) -> CandidateEvaluator:
    from libreevolve.core.evaluator import CascadeEvaluator
    return CascadeEvaluator(
        problem,
        timeout_sec=config.eval_timeout_sec,
        stages=config.eval_stages,
        validator_env_allowlist=config.validator_env_allowlist,
        data_include=config.evaluator_data_include,
        data_exclude=config.evaluator_data_exclude,
        output_max_chars=config.evaluator_output_max_chars,
        stdin_text=config.evaluator_stdin_text,
        stdin_file=config.evaluator_stdin_file,
        validator_network_policy=config.validator_network_policy,
        candidate_language_runners=config.candidate_language_runners,
        candidate_build_systems=config.candidate_build_systems,
        external_command_policy=config.external_command_policy,
    )


# --------------------------------------------------------------------------
# Orchestration


@dataclass(frozen=True)
class PreparedAblation:
    """Everything checked before spending: plans, providers, built configs, budget."""

    plans: list[ArmPlan]
    providers: dict[str, list[dict]]
    configs: dict[str, list[Any]]
    budget: dict[str, Any]

    def to_json(self) -> dict[str, Any]:
        return {
            'arms': [p.to_json() for p in self.plans],
            'providers': _json_safe(self.providers),
            'budget_verification': _json_safe(self.budget),
            'runs_planned': [
                {'arm': arm, 'seed': cfg.seed, 'run_id': cfg.run_id}
                for arm, per_seed in self.configs.items() for cfg in per_seed
            ],
        }


def prepare_ablation(spec: AblationSpec, problem: Any, *,
                     output_dir: str | Path) -> PreparedAblation:
    """Run every pre-spend check; ``--plan-only`` and execution share it.

    Builds and validates each run's ``Config`` (so an invalid value such as
    ``max_generations=-1`` is refused here), classifies providers, refuses
    unsupported Best-of-N settings and verifies equal budgets. Spends nothing.
    """
    plans = plan_arms(spec)
    providers = check_providers(spec, plans)
    runnable = [p for p in plans if p.runnable]
    if not runnable:
        raise AblationSpecError('every requested arm is a gap')
    out = Path(output_dir)
    configs: dict[str, list[Any]] = {}
    identities: dict[str, str] = {}
    for plan in runnable:
        per_seed = []
        for seed in spec.seeds:
            run_id = f'{plan.name}-seed{seed}'
            per_seed.append(run_config(spec, plan, seed, log_dir=str(out / 'runs'),
                                       problem_name=run_id, run_id=run_id))
        if plan.kind == KIND_BEST_OF_N:
            check_best_of_n_supported(per_seed[0])
        configs[plan.name] = per_seed
        identities[plan.name] = evaluator_identity(problem, per_seed[0])
    budget = verify_equal_budget(spec, configs, identities)
    return PreparedAblation(plans, providers, configs, budget)


def run_ablation(spec: AblationSpec, problem: Any, executor: ArmExecutor, *,
                 output_dir: str | Path, seed_public_score: float | None = None) -> dict[str, Any]:
    """Plan, verify and execute every arm x seed, then build the report.

    Every refusal (spec, config validation, providers, unequal or unsupported
    limits) happens in :func:`prepare_ablation`, before the first executor
    call, so nothing is spent on a run that could not be compared.
    """
    prepared = prepare_ablation(spec, problem, output_dir=output_dir)
    offline_fixture = getattr(executor, 'offline_fixture', None)
    if type(offline_fixture) is not bool:
        raise AblationSpecError('executor must declare offline_fixture as a bool')
    records: list[RunRecord] = []
    for plan in prepared.plans:
        if not plan.runnable:
            continue
        for config in prepared.configs[plan.name]:
            started = time.monotonic()
            try:
                record = executor.run(plan, config.seed, config)
            except Exception as exc:  # every attempt is reported, never dropped
                record = RunRecord(
                    arm=plan.name, seed=config.seed, status=STATUS_FAILED,
                    provider_models=[backend_label(b) for b in config.backends],
                    offline_fixture=offline_fixture,
                    config_sha256=plan.config_sha256(),
                    error=_bounded(f'{type(exc).__name__}: {exc}'))
            record.elapsed_sec = round(time.monotonic() - started, 6)
            records.append(record)
    return build_report(spec, prepared.plans, records, budget=prepared.budget,
                        providers=prepared.providers, seed_public_score=seed_public_score)


def build_report(spec: AblationSpec, plans: Sequence[ArmPlan], records: Sequence[RunRecord], *,
                 budget: Mapping[str, Any], providers: Mapping[str, Any],
                 seed_public_score: float | None = None) -> dict[str, Any]:
    """Validate every record, then summarize. Invalid records are kept and listed."""
    by_name = {p.name: p for p in plans}
    for record in records:
        validate_run_record(record, spec, by_name.get(record.arm))
    fixture_flags = {r.offline_fixture for r in records if type(r.offline_fixture) is bool}
    if len(fixture_flags) > 1:
        raise AblationSpecError('one report may not mix genuine model runs and offline fixtures')
    expected = {(p.name, s) for p in plans if p.runnable for s in spec.seeds}
    seen = [(r.arm, r.seed) for r in records]
    if len(seen) != len(set(seen)) or set(seen) != expected:
        raise AblationSpecError('records must cover every runnable arm x seed exactly once')
    offline = fixture_flags.pop() if fixture_flags else True
    completed = [r for r in records if r.status == STATUS_COMPLETED]
    live_verified = (not offline) and bool(completed) and all(r.genuine_model_run for r in completed)
    any_genuine = any(r.genuine_model_run for r in records)
    if offline:
        evidence = EVIDENCE_OFFLINE_FIXTURE
    elif any_genuine:
        evidence = EVIDENCE_LIVE_RESPONSES
    else:
        evidence = EVIDENCE_NO_RESPONSE
    arms: dict[str, Any] = {}
    done_by_arm: dict[str, dict[int, RunRecord]] = {}
    for plan in plans:
        if not plan.runnable:
            arms[plan.name] = {'plan': plan.to_json(), 'executed': False}
            continue
        mine = [r for r in records if r.arm == plan.name]
        done = [r for r in mine if r.status == STATUS_COMPLETED]
        done_by_arm[plan.name] = {r.seed: r for r in done}
        arms[plan.name] = {
            'plan': plan.to_json(),
            'executed': True,
            'counts': {s: sum(r.status == s for r in mine) for s in RUN_STATUSES},
            'invalid_reasons': sorted({r.invalid_reason for r in mine if r.invalid_reason}),
            'completed_without_valid_candidate': sum(r.best_public_score is None for r in done),
            'final_public_score': summarize([r.best_public_score for r in done
                                             if r.best_public_score is not None]),
            'sample_efficiency_curve': _curve(done, spec.max_evaluations),
            'actual_evaluation_use': {
                name: _summarize_with_range([float(getattr(r, name)) for r in done])
                for name in _EVALUATION_FIELDS
            },
            'actual_spend_all_attempts': {
                name: summarize([float(getattr(r, name)) for r in mine
                                 if r.invalid_reason != REASON_INVALID_COUNT])
                for name in _COUNT_FIELDS
            },
        }
    comparisons: dict[str, Any] = {}
    for baseline in (ARM_NO_EVOLUTION, ARM_FULL):
        if baseline not in done_by_arm:
            continue
        comparisons[f'vs_{baseline}'] = {
            arm: _paired(done_by_arm[arm], done_by_arm[baseline], spec.seeds)
            for arm in done_by_arm if arm != baseline
        }
    seed_source = 'supplied'
    if seed_public_score is None:
        seed_public_score, seed_source = _derive_seed_score(completed)
    if seed_public_score is not None:
        comparisons['vs_seed'] = {
            arm: summarize([r.best_public_score - seed_public_score for r in done.values()
                            if r.best_public_score is not None])
            for arm, done in done_by_arm.items()
        }
    held_out = {
        arm: summarize([float(r.held_out_score) for r in done.values()
                        if r.held_out_score is not None])
        for arm, done in done_by_arm.items()
    }
    return {
        'kind': REPORT_KIND,
        'genuine_model_run': any_genuine,
        'evidence_label': evidence,
        'spec': spec.to_json(),
        'spec_sha256': _sha256_json(spec.to_json()),
        'budget_verification': _json_safe(dict(budget)),
        'providers': _json_safe(providers),
        'seed_public_score': seed_public_score,
        'seed_public_score_source': seed_source,
        'arms': arms,
        'comparisons': comparisons,
        'pairing_rule': PAIRING_RULE,
        'post_search_held_out': {
            'note': 'Computed after search; never used for search, curves or stopping.',
            'arms': held_out,
        },
        'runs': [r.to_json() for r in records],
        'gaps': [p.to_json() for p in plans if not p.runnable],
        'honesty_note': HONESTY_NOTE,
        'live_model_verified': live_verified,
        'source_parity_verified': False,
    }


_SPEND_FIELDS = ('llm_calls_used', 'provider_attempts_used')
_EVALUATION_FIELDS = ('evaluations_used', 'evaluation_cache_hits',
                      'evaluator_subprocess_attempts_used')
PAIRING_RULE = (
    'equal provider spend with equal caps: a seed is paired only when both runs completed '
    'with a valid score under identical hard limits and spent the same LLM calls and '
    'provider attempts. Evaluation use is NOT required to match (a cached duplicate '
    'proposal is not a new evaluation), so it is reported separately per arm and per pair.'
)


def _paired(arm: Mapping[int, RunRecord], baseline: Mapping[int, RunRecord],
            seeds: Sequence[int]) -> dict[str, Any]:
    diffs: dict[int, float] = {}
    excluded = []
    evaluation_use: list[dict[str, Any]] = []
    for seed in seeds:
        a, b = arm.get(seed), baseline.get(seed)
        if a is None or b is None or a.best_public_score is None or b.best_public_score is None:
            excluded.append({'seed': seed, 'reason': REASON_NOT_BOTH_COMPLETED})
        elif any(getattr(a, f) != getattr(b, f) for f in _SPEND_FIELDS):
            excluded.append({'seed': seed, 'reason': REASON_UNEQUAL_ACTUAL_SPEND})
        else:
            diffs[seed] = a.best_public_score - b.best_public_score
            evaluation_use.append({
                'seed': seed,
                'arm': {f: getattr(a, f) for f in _EVALUATION_FIELDS},
                'baseline': {f: getattr(b, f) for f in _EVALUATION_FIELDS},
                'evaluations_equal': a.evaluations_used == b.evaluations_used,
            })
    result = summarize(list(diffs.values()))
    result['paired_seeds'] = sorted(diffs)
    result['excluded'] = excluded
    result['paired_evaluation_use'] = evaluation_use
    result['pairs_with_unequal_evaluations'] = sum(
        not e['evaluations_equal'] for e in evaluation_use)
    return result


def _derive_seed_score(records: Sequence[RunRecord]) -> tuple[float | None, str]:
    """Evaluation 1 of every run is the seed; use it only if all runs agree."""
    firsts = {r.best_so_far[0] for r in records
              if r.status == STATUS_COMPLETED and r.best_so_far}
    if len(firsts) == 1 and None not in firsts:
        return float(firsts.pop()), 'first_evaluation_of_every_completed_run'
    return None, 'unavailable_or_inconsistent_first_evaluation'


def _curve(done: Sequence[RunRecord], length: int) -> list[dict[str, Any]]:
    rows = []
    for k in range(length):
        values = []
        for r in done:
            if not r.best_so_far:
                continue
            # A run that stopped early keeps its last best-so-far value.
            value = r.best_so_far[min(k, len(r.best_so_far) - 1)]
            if value is not None:
                values.append(float(value))
        rows.append({'evaluation': k + 1, **summarize(values)})
    return rows


# --------------------------------------------------------------------------
# Statistics (pure stdlib, deterministic)


def t_critical_95(df: int) -> float:
    if df < 1:
        raise ValueError('df must be >= 1')
    if df in _T95:
        return _T95[df]
    if df > 120:
        return _Z95
    upper = min(k for k in _T95 if k > df)
    lower = max(k for k in _T95 if k < df)
    # Interpolate in 1/df, which is close to linear for the t quantile.
    w = (1 / df - 1 / upper) / (1 / lower - 1 / upper)
    return _T95[upper] + w * (_T95[lower] - _T95[upper])


def summarize(values: Sequence[float]) -> dict[str, Any]:
    """Mean, sample std and a two-sided 95% t interval; ``None`` where undefined."""
    n = len(values)
    if n == 0:
        return {'n': 0, 'mean': None, 'std': None, 'ci95_low': None, 'ci95_high': None}
    mean = math.fsum(values) / n
    if n == 1:
        return {'n': 1, 'mean': _r(mean), 'std': None, 'ci95_low': None, 'ci95_high': None}
    std = math.sqrt(math.fsum((v - mean) ** 2 for v in values) / (n - 1))
    half = t_critical_95(n - 1) * std / math.sqrt(n)
    return {'n': n, 'mean': _r(mean), 'std': _r(std),
            'ci95_low': _r(mean - half), 'ci95_high': _r(mean + half)}


def _summarize_with_range(values: Sequence[float]) -> dict[str, Any]:
    result = summarize(values)
    result['min'] = min(values) if values else None
    result['max'] = max(values) if values else None
    return result


def paired_difference(arm: Mapping[int, float], baseline: Mapping[int, float]) -> dict[str, Any]:
    """Seed-paired ``arm - baseline`` summary over seeds both completed."""
    common = sorted(set(arm) & set(baseline))
    result = summarize([arm[s] - baseline[s] for s in common])
    result['paired_seeds'] = common
    return result


def _r(value: float) -> float:
    return round(value, 12)


# --------------------------------------------------------------------------
# Markdown


def render_markdown(report: Mapping[str, Any]) -> str:
    label = report['evidence_label']
    lines = [
        '# Equal-budget ablation report', '',
        f'- Evidence: **{label}** (genuine_model_run={str(report["genuine_model_run"]).lower()}, '
        f'live_model_verified={str(report["live_model_verified"]).lower()})',
        f'- Pairing rule: {report["pairing_rule"]}',
        f'- Budget per run: max_llm_calls={report["budget_verification"]["max_llm_calls"]}, '
        f'max_evaluations={report["budget_verification"]["max_evaluations"]}',
        f'- Seeds: {report["budget_verification"]["seeds"]}',
        f'- Evaluator identity: `{report["budget_verification"]["evaluator_identity_sha256"]}`',
        f'- Seed public score: {_fmt(report["seed_public_score"])}', '',
        f'> {report["honesty_note"]}', '',
        '## Final public score by arm', '',
        '| Arm | Kind | Completed | Failed | Invalid | No valid | Mean | Std | 95% CI |',
        '|---|---|---|---|---|---|---|---|---|',
    ]
    for name, arm in report['arms'].items():
        if not arm['executed']:
            lines.append(f'| {name} | gap | - | - | - | - | - | - | not run |')
            continue
        c, s = arm['counts'], arm['final_public_score']
        lines.append(
            f'| {name} | {arm["plan"]["kind"]} | {c[STATUS_COMPLETED]} | {c[STATUS_FAILED]} | '
            f'{c[STATUS_INVALID]} | {arm["completed_without_valid_candidate"]} | '
            f'{_fmt(s["mean"])} | {_fmt(s["std"])} | {_ci(s)} |')
    for key, table in report['comparisons'].items():
        lines += ['', f'## Difference {key.replace("_", " ")}', '',
                  '| Arm | n | Mean diff | 95% CI | Pairs with unequal evaluations | Excluded seeds |',
                  '|---|---|---|---|---|---|']
        for name, s in table.items():
            excluded = ', '.join(f'{e["seed"]} ({e["reason"]})' for e in s.get('excluded', []))
            unequal = s.get('pairs_with_unequal_evaluations', '-')
            lines.append(f'| {name} | {s["n"]} | {_fmt(s["mean"])} | {_ci(s)} | {unequal} | '
                         f'{excluded or "-"} |')
    executed = [n for n, a in report['arms'].items() if a['executed']]
    lines += ['', '## Actual evaluation use (completed runs; not part of the pairing rule)', '',
              '| Arm | Evaluations mean | Evaluations range | Cache hits mean | '
              'Subprocess attempts mean |', '|---|---|---|---|---|']
    for name in executed:
        use = report['arms'][name]['actual_evaluation_use']
        ev = use['evaluations_used']
        span = '-' if ev['n'] == 0 else f'{_fmt(ev["min"])}-{_fmt(ev["max"])}'
        lines.append(f'| {name} | {_fmt(ev["mean"])} | {span} | '
                     f'{_fmt(use["evaluation_cache_hits"]["mean"])} | '
                     f'{_fmt(use["evaluator_subprocess_attempts_used"]["mean"])} |')
    lines += ['', '## Sample-efficiency curves (mean best-so-far public score)', '',
              '| Evaluation | ' + ' | '.join(executed) + ' |',
              '|---' * (len(executed) + 1) + '|']
    length = report['budget_verification']['max_evaluations']
    for k in range(length):
        cells = []
        for name in executed:
            point = report['arms'][name]['sample_efficiency_curve'][k]
            cells.append(f'{_fmt(point["mean"])} (n={point["n"]})')
        lines.append(f'| {k + 1} | ' + ' | '.join(cells) + ' |')
    lines += ['', '## Post-search held-out scores', '',
              report['post_search_held_out']['note'], '',
              '| Arm | n | Mean | 95% CI |', '|---|---|---|---|']
    for name, s in report['post_search_held_out']['arms'].items():
        lines.append(f'| {name} | {s["n"]} | {_fmt(s["mean"])} | {_ci(s)} |')
    lines += ['', '## Gaps (documented, not run)', '']
    if report['gaps']:
        for gap in report['gaps']:
            lines.append(f'- `{gap["name"]}` ({gap["switches"]}): {gap["gap_reason"]}')
    else:
        lines.append('- none')
    lines += ['', '## All attempted runs', '',
              '| Arm | Seed | Status | Reason | Provider/model | Genuine | Best public | Calls | '
              'Attempts | Responses | Evals | Cache hits | Subprocesses | Receipt | Error |',
              '|---' * 15 + '|']
    for run in report['runs']:
        receipt = run['reference_verification']
        receipt_text = '-' if receipt is None else (
            'usable' if receipt.get('acceptance_usable') else receipt.get('unusable_reason', 'unusable'))
        error = (run['error'] or '').replace('|', '\\|').replace('\n', ' ')
        lines.append(
            f'| {run["arm"]} | {run["seed"]} | {run["status"]} | {run["invalid_reason"] or "-"} | '
            f'{", ".join(map(str, run["provider_models"]))} | '
            f'{str(run["genuine_model_run"]).lower()} | {_fmt(run["best_public_score"])} | '
            f'{run["llm_calls_used"]} | {run["provider_attempts_used"]} | '
            f'{run["provider_responses"]} | {run["evaluations_used"]} | '
            f'{run["evaluation_cache_hits"]} | {run["evaluator_subprocess_attempts_used"]} | '
            f'{receipt_text} | {error} |')
    return '\n'.join(lines) + '\n'


def _fmt(value: Any) -> str:
    return '-' if value is None else f'{value:.6g}'


def _ci(s: Mapping[str, Any]) -> str:
    if s.get('ci95_low') is None:
        return '-'
    return f'[{s["ci95_low"]:.6g}, {s["ci95_high"]:.6g}]'


def write_reports(report: Mapping[str, Any], output_dir: str | Path) -> tuple[Path, Path]:
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    json_path, md_path = out / 'ablation_report.json', out / 'ablation_report.md'
    json_text = json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + '\n'
    with open(json_path, 'w', encoding='utf-8', newline='\n') as handle:
        handle.write(json_text)
    with open(md_path, 'w', encoding='utf-8', newline='\n') as handle:
        handle.write(render_markdown(report))
    return json_path, md_path


# --------------------------------------------------------------------------
# Helpers


def _summarize_receipt(record: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if record is None:
        return None
    from libreevolve.core.reference_verifier import read_reference_verification_record
    try:
        return read_reference_verification_record(dict(record))
    except ValueError as exc:
        return {'acceptance_usable': False, 'unusable_reason': _bounded(str(exc))}


def _jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding='utf-8').splitlines():
        if line.strip():
            value = json.loads(line)
            if isinstance(value, dict):
                rows.append(value)
    return rows


def _finite_or_none(value: Any) -> Any:
    """Replace non-finite floats with ``None`` so an invalid record never aborts JSON."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, Mapping):
        return {k: _finite_or_none(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite_or_none(v) for v in value]
    return value


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, sort_keys=True, allow_nan=False, default=str))


def _sha256_json(value: Any) -> str:
    text = json.dumps(_json_safe(value), sort_keys=True, separators=(',', ':'), allow_nan=False)
    return _sha256_text(text)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _bounded(text: str) -> str:
    return text if len(text) <= MAX_ERROR_CHARS else text[:MAX_ERROR_CHARS] + '...'


def parse_spec(data: Any) -> AblationSpec:
    expected = {'kind', 'base_config', 'seeds', 'max_llm_calls', 'max_evaluations'}
    optional = {'arms', 'small_model', 'allow_non_local_providers'}
    if not isinstance(data, dict) or not expected <= set(data) or set(data) - expected - optional:
        raise AblationSpecError('unexpected spec fields')
    if data['kind'] != SPEC_KIND:
        raise AblationSpecError(f'expected kind {SPEC_KIND}')
    if not isinstance(data['seeds'], list):
        raise AblationSpecError('seeds must be a list')
    arms = data.get('arms', list(ALL_ARMS))
    if not isinstance(arms, list):
        raise AblationSpecError('arms must be a list')
    return AblationSpec(
        base_config=data['base_config'], seeds=tuple(data['seeds']),
        max_llm_calls=data['max_llm_calls'], max_evaluations=data['max_evaluations'],
        arms=tuple(arms), small_model=data.get('small_model'),
        allow_non_local_providers=data.get('allow_non_local_providers', False))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Equal-budget ablation runner (#304).')
    parser.add_argument('spec', type=Path)
    parser.add_argument('--problem', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--plan-only', action='store_true',
                        help='validate the spec, arms, providers and budgets; run nothing')
    args = parser.parse_args(argv)
    try:
        spec = parse_spec(json.loads(args.spec.read_text(encoding='utf-8')))
        from libreevolve.problems.loader import load_problem
        problem = load_problem(args.problem)
        if args.plan_only:
            prepared = prepare_ablation(spec, problem, output_dir=args.output_dir)
            print(json.dumps(prepared.to_json(), indent=2, sort_keys=True))
            return 0
        report = run_ablation(spec, problem, LoopArmExecutor(problem, offline_fixture=False),
                              output_dir=args.output_dir)
        json_path, md_path = write_reports(report, args.output_dir)
    except (OSError, ValueError) as exc:
        print(f'ablation runner refused: {exc}', file=sys.stderr)
        return 1
    print(f'wrote {json_path} and {md_path}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
