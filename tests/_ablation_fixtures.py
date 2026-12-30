"""Fictional runner reports for the ablation registry/results/exhibits tests.

Every report is built by the real ``ablation_runner.build_report`` from
scripted ``RunRecord`` values. No executor runs, no provider is contacted, and
reports default to ``offline_fixture=True``. The "live" variants below only
set ``offline_fixture=False`` on fictional records to exercise label rules;
they are not evidence of any model run.
"""
from __future__ import annotations

import json
from typing import Any

from libreevolve.tools import ablation_runner as ar

LOOPBACK = 'http://127.0.0.1:11434'
SMALL = {'type': 'ollama', 'model': 'small-fake', 'host': LOOPBACK}
LARGE = {'type': 'ollama', 'model': 'large-fake', 'host': LOOPBACK}
BASE_CONFIG = {'backends': [LARGE, SMALL], 'meta_prompt_interval': 2,
               'mutation_mode': 'diff', 'max_generations': 3}
SEEDS = (1, 2, 3)
MAX_CALLS = 3
MAX_EVALS = 4

# Fictional best-so-far curves (one per arm); seed adds a small offset.
ARM_CURVES = {
    'full': (0.25, 0.5, 0.75, 0.875),
    'no_evolution': (0.25, 0.25, 0.375, 0.5),
    'no_meta_prompt': (0.25, 0.5, 0.625, 0.75),
    'small_llm_only': (0.25, 0.375, 0.5, 0.625),
}


def spec(**overrides: Any) -> ar.AblationSpec:
    values: dict[str, Any] = dict(base_config=BASE_CONFIG, seeds=SEEDS, max_llm_calls=MAX_CALLS,
                                  max_evaluations=MAX_EVALS, small_model='small-fake')
    values.update(overrides)
    return ar.AblationSpec(**values)


def runner_report(*, offline: bool = True, responses: int = MAX_CALLS,
                  arms: tuple[str, ...] = ar.ALL_ARMS, mutate=None,
                  seed_public_score: float | None = None) -> dict[str, Any]:
    """A JSON round-tripped ``ablation_runner_report_v1`` built from fake records."""
    the_spec = spec(arms=arms)
    plans = ar.plan_arms(the_spec)
    records = []
    for plan in plans:
        if not plan.runnable:
            continue
        for seed in SEEDS:
            curve = [round(v + seed / 64, 6) if i else v for i, v in enumerate(ARM_CURVES[plan.name])]
            record = ar.RunRecord(
                arm=plan.name, seed=seed, status=ar.STATUS_COMPLETED,
                provider_models=[ar.backend_label(b) for b in ar._plan_backends(plan)],
                offline_fixture=offline, best_public_score=curve[-1], best_so_far=curve,
                llm_calls_used=MAX_CALLS, provider_attempts_used=MAX_CALLS,
                provider_responses=responses, evaluations_used=MAX_EVALS,
                public_metric_names=['is_valid', 'score'], config_sha256=plan.config_sha256(),
                stop_reason='max_llm_calls')
            if plan.kind == ar.KIND_BEST_OF_N:
                record.conditioning = dict(ar.BEST_OF_N_CONDITIONING)
                record.prompt_sha256s = ['a' * 64] * MAX_CALLS
            if mutate is not None:
                mutate(record)
            records.append(record)
    runnable = sorted(p.name for p in plans if p.runnable)
    budget = {'max_llm_calls': MAX_CALLS, 'max_evaluations': MAX_EVALS, 'seeds': list(SEEDS),
              'shared_budget_sha256': '0' * 64, 'evaluator_identity_sha256': '1' * 64,
              'arms_verified': runnable, 'shared_hard_limits': {}}
    report = ar.build_report(the_spec, plans, records, budget=budget, providers={},
                             seed_public_score=seed_public_score)
    return json.loads(json.dumps(report, sort_keys=True))
