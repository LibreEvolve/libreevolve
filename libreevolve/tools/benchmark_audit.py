"""Offline problem audit using the training evaluator, with a redacted certificate.

Only trusted tasks and fixtures should be evaluated: subprocesses have host access.
The replay here compares training results exactly. benchmark_hardening.check_replay
requires separately pinned benchmark contracts and verification receipts, which a
problem-level training evaluation does not produce.
"""
from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.core.config import Config
from libreevolve.core.evidence_partition import HeldOutIsolationError
from libreevolve.problems.abstractions import problem_seed_workspace
from libreevolve.problems.loader import (
    ProblemLoadError, ProblemLoadReason, SeedValidationCode,
    _problem_config_mapping, classify_seed, load_problem,
)

_CHECKS = ('problem_load', 'held_out_isolation', 'metric_schema',
           'seed_validity', 'replay', 'negative_controls')


def audit_problem(
    problem_dir: str | Path,
    *,
    negative_fixtures: Sequence[CandidateWorkspace] = (),
    expected_seed_validity: Sequence[bool] | None = None,
    evaluator_options: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Audit all loaded seeds twice and explicitly supplied negative workspaces.

    By default every seed must pass the strict seed contract. An explicit boolean
    per seed can instead expect domain-invalid seeds. Missing fixtures are skipped,
    not passed. Options are forwarded identically to the training evaluator.
    The returned JSON-compatible record contains only fixed labels and indices.
    """
    if any(not isinstance(item, CandidateWorkspace) for item in negative_fixtures):
        raise ValueError('negative fixtures must be candidate workspaces')
    if expected_seed_validity is not None and any(
        type(value) is not bool for value in expected_seed_validity
    ):
        raise ValueError('seed expectations must be booleans')
    states = {name: 'skipped' for name in _CHECKS}
    findings: list[dict[str, Any]] = []

    def fail(check: str, code: str, index: int | None = None) -> None:
        states[check] = 'failed'
        finding: dict[str, Any] = {'check': check, 'code': code}
        if index is not None:
            finding['index'] = index
        findings.append(finding)

    def certificate() -> dict[str, Any]:
        return {'schema': 'libreevolve.benchmark_audit.v1',
                'passed': all(value == 'passed' for value in states.values()),
                'checks': [{'check': name, 'status': states[name]} for name in _CHECKS],
                'findings': findings}

    try:
        problem = load_problem(problem_dir)
    except (ProblemLoadError, HeldOutIsolationError) as exc:
        fail('problem_load', 'load_failed')
        if (isinstance(exc, HeldOutIsolationError)
                or exc.reason == ProblemLoadReason.HELD_OUT_REFERENCE):
            fail('held_out_isolation', 'held_out_violation')
        return certificate()
    except Exception:
        fail('problem_load', 'load_failed')
        return certificate()
    states['problem_load'] = 'passed'
    # load_problem performs the security preflight, prompt material and seed checks.
    states['held_out_isolation'] = 'passed' if problem.held_out is not None else 'skipped'
    states['metric_schema'] = 'passed'
    count = len(problem.initial_workspaces)
    if expected_seed_validity is None:
        expected_seed_validity = [True] * count
    if len(expected_seed_validity) != count:
        raise ValueError('seed expectations must match the number of seeds')
    try:
        config = _problem_config_mapping(problem.problem_dir)
        if config is None and (problem.problem_dir / 'config.yaml').exists():
            raise ValueError('invalid problem configuration')
        config = config or {}
        defaults = Config()
        option_fields = {
            'timeout_sec': 'eval_timeout_sec',
            'stages': 'eval_stages',
            'validator_env_allowlist': 'validator_env_allowlist',
            'validator_network_policy': 'validator_network_policy',
            'artifact_include': 'evaluator_artifact_include',
            'artifact_exclude': 'evaluator_artifact_exclude',
            'artifact_max_files': 'evaluator_artifact_max_files',
            'artifact_max_bytes': 'evaluator_artifact_max_bytes',
            'artifact_redact_secrets': 'evaluator_artifact_redact_secrets',  # pragma: allowlist secret
            'data_include': 'evaluator_data_include',
            'data_exclude': 'evaluator_data_exclude',
            'output_max_chars': 'evaluator_output_max_chars',
            'stdin_text': 'evaluator_stdin_text',
            'stdin_file': 'evaluator_stdin_file',
            'candidate_language_runners': 'candidate_language_runners',
            'candidate_build_systems': 'candidate_build_systems',
            'external_command_policy': 'external_command_policy',
        }
        options = {key: config.get(field, getattr(defaults, field))
                   for key, field in option_fields.items()}
        options.update(evaluator_options or {})
        evaluator = CascadeEvaluator(problem, **options)
    except Exception:
        fail('seed_validity', 'evaluator_setup_failed')
        return certificate()
    names = tuple(metric['name'] for metric in problem.metrics)
    states['seed_validity'] = states['replay'] = 'passed'
    for index in range(count):
        workspace = problem_seed_workspace(problem, index)
        observations = []
        for _ in range(2):
            try:
                result = evaluator.evaluate(workspace, None)
                classification = classify_seed(
                    problem.seed_pins[index], workspaces_after=(workspace,),
                    evaluation={'error': result.error, 'is_valid': result.is_valid},
                    metrics=result.metrics, fitness=result.fitness,
                    declared_metrics=names, valid_threshold=0.0,
                )
                observations.append((result, classification))
            except Exception:
                observations.append(None)
        for item in observations:
            if item is None:
                fail('seed_validity', 'evaluation_failed', index)
                continue
            _, classification = item
            expected = (SeedValidationCode.VALID if expected_seed_validity[index]
                        else SeedValidationCode.EVALUATOR_INVALID)
            if classification.code != expected:
                fail('seed_validity', classification.code.value, index)
        if any(item is None for item in observations):
            fail('replay', 'evaluation_failed', index)
            continue
        first, second = observations
        assert first is not None and second is not None
        a, ac = first
        b, bc = second
        if (ac.code != bc.code or a.is_valid != b.is_valid or a.error != b.error
                or a.fitness != b.fitness or a.metrics != b.metrics):
            fail('replay', 'result_changed', index)
    if negative_fixtures:
        states['negative_controls'] = 'passed'
        for index, workspace in enumerate(negative_fixtures):
            try:
                result = evaluator.evaluate(workspace, None)
            except Exception:
                fail('negative_controls', 'evaluation_failed', index)
                continue
            if result.is_valid and not result.error:
                fail('negative_controls', 'negative_accepted', index)
            elif result.error != 'domain_invalid':
                fail('negative_controls', 'evaluation_failed', index)
    return certificate()


def certificate_json(certificate: Mapping[str, Any]) -> str:
    """Serialize a certificate in a stable, strict JSON form."""
    return json.dumps(certificate, sort_keys=True, indent=2, allow_nan=False) + '\n'
