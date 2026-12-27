"""Run an explicitly supplied, offline-testable feedback calibration suite.

References are normalized to [0, 1]. Each task/grader pair must include
positive and negative training controls. Kendall tau-b is computed on pairs
within each task and grader, with ties accounted for in its denominator; it
is None when the denominator vanishes. Failed feedback is excluded from all
statistics. The canonical report remains separate from the extra statistics.
"""
from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import EvaluationResult
from libreevolve.core.feedback import (
    FEEDBACK_RECORD_SCHEMA,
    FeedbackGrader,
    FeedbackLLM,
    apply_llm_feedback,
)
from libreevolve.llm.feedback_calibration import (
    FeedbackCalibrationError,
    FeedbackCalibrationValidation,
    build_feedback_calibration_report,
    feedback_calibration_artifact_inventory,
    validate_feedback_calibration_report,
)
from libreevolve.problems.loader import Problem


@dataclass(frozen=True)
class CalibrationCase:
    """One training fixture with a human reference and configured grader."""

    task_id: str
    seed: int
    problem: Problem
    workspace: CandidateWorkspace
    reference_score: float
    reference_discard: bool
    control: Literal['positive', 'negative']
    grader: Mapping[str, object]


@dataclass(frozen=True)
class CalibrationResult:
    report: dict[str, Any]
    validation: FeedbackCalibrationValidation
    inventory: dict[str, Any]
    statistics: dict[str, Any]


def _statistics(rows: list[tuple[str, str, float, float, bool, bool]]) -> dict[str, Any]:
    errors = [abs(expected - observed) for _, _, expected, observed, _, _ in rows]
    concordant = discordant = tied_reference = tied_observed = 0
    for i, (task, grader, expected, observed, _, _) in enumerate(rows):
        for other_task, other_grader, x, y, _, _ in rows[i + 1:]:
            if (task, grader) != (other_task, other_grader):
                continue
            a = (expected > x) - (expected < x)
            b = (observed > y) - (observed < y)
            if a and b:
                if a == b:
                    concordant += 1
                else:
                    discordant += 1
            elif a:
                tied_observed += 1
            elif b:
                tied_reference += 1
    denominator = math.sqrt((concordant + discordant + tied_reference) *
                            (concordant + discordant + tied_observed))
    return {
        'record_count': len(rows),
        'mean_absolute_error': math.fsum(errors) / len(errors) if errors else None,
        'rank_agreement': (concordant - discordant) / denominator if denominator else None,
        'rank_method': 'kendall_tau_b_within_task_and_grader',
        'discard_agreement': (sum(expected == observed for *_, expected, observed in rows)
                              / len(rows) if rows else None),
    }


def run_feedback_calibration(
    suite_spec: Sequence[CalibrationCase], llm: FeedbackLLM, *, report_id: str,
    artifacts: Sequence[Mapping[str, Any]], artifact_root: str | Path,
) -> CalibrationResult:
    """Grade the supplied training fixtures and verify their referenced artifacts.

    No workspace code is executed. The caller supplies the backend and existing
    artifact references; neither raw responses nor prompts are returned. A
    report may be structurally invalid or not ready when feedback is missing;
    its validation and inventory results are always returned explicitly.
    """
    cases = list(suite_spec)
    if any(not isinstance(case, CalibrationCase) for case in cases):
        raise FeedbackCalibrationError('suite must contain training cases')
    if len({c.task_id for c in cases}) < 2:
        raise FeedbackCalibrationError('suite needs at least two tasks')
    planned = []
    identities: dict[str, FeedbackGrader] = {}
    controls: dict[tuple[str, str], set[str]] = defaultdict(set)
    seen: set[tuple[str, str, int]] = set()
    preview = []
    for case in cases:
        if not isinstance(case.problem, Problem) or not isinstance(case.workspace, CandidateWorkspace):
            raise FeedbackCalibrationError('suite must contain training cases')
        if (isinstance(case.reference_score, bool) or not isinstance(case.reference_score, (int, float))
                or not math.isfinite(case.reference_score) or not 0 <= case.reference_score <= 1):
            raise FeedbackCalibrationError('reference score must be finite and in [0, 1]')
        if not isinstance(case.reference_discard, bool) or case.control not in ('positive', 'negative'):
            raise FeedbackCalibrationError('reference discard and control must be explicit')
        grader = FeedbackGrader.from_mapping(case.grader, default_name='feedback_0')
        if grader.metric in ('score', 'is_valid', 'feedback_adjusted_fitness'):
            raise FeedbackCalibrationError('grader metric conflicts with evaluation metrics')
        if grader.name in identities and identities[grader.name] != grader:
            raise FeedbackCalibrationError('grader identity has inconsistent configuration')
        identities[grader.name] = grader
        key = (case.task_id, grader.name, case.seed)
        if key in seen:
            raise FeedbackCalibrationError('duplicate task, grader and seed')
        seen.add(key)
        controls[(case.task_id, grader.name)].add(case.control)
        planned.append((case, grader))
        preview.append({'task_id': case.task_id, 'seed': case.seed,
                        'expected_normalized_score': case.reference_score,
                        'feedback_record': {'schema': FEEDBACK_RECORD_SCHEMA, 'name': grader.name,
                            'metric': grader.metric, 'score_direction': grader.direction,
                            'score_bounds': list(grader.bounds), 'normalized_score': case.reference_score}})
    tasks = {case.task_id for case in cases}
    if any(controls[(task, name)] != {'positive', 'negative'} for task in tasks for name in identities):
        raise FeedbackCalibrationError('each task and grader needs positive and negative controls')
    preflight = build_feedback_calibration_report(report_id, preview, artifacts=artifacts)
    if not validate_feedback_calibration_report(preflight).ok:
        raise FeedbackCalibrationError('invalid calibration suite')
    if not feedback_calibration_artifact_inventory(preflight, artifact_root)['ok']:
        raise FeedbackCalibrationError('artifact inventory failed verification')
    observations = []
    rows: list[tuple[str, str, float, float, bool, bool]] = []
    for case, grader in planned:
        initial = EvaluationResult(fitness=0.0, metrics={'score': 0.0}, is_valid=True, stages=[])
        updated = apply_llm_feedback(initial, case.workspace, case.problem, [grader], llm,
                                     feedback_retention_mode='off')
        record = updated.metadata['llm_feedback'][0]
        observations.append({'task_id': case.task_id, 'seed': case.seed,
                             'expected_normalized_score': case.reference_score,
                             'feedback_record': record})
        if record.get('error') is None:
            rows.append((case.task_id, grader.name, case.reference_score,
                         record['normalized_score'], case.reference_discard, record['discard']))
    report = build_feedback_calibration_report(report_id, observations, artifacts=artifacts)
    return CalibrationResult(
        report=report,
        validation=validate_feedback_calibration_report(report),
        inventory=feedback_calibration_artifact_inventory(report, artifact_root),
        statistics={'aggregate': _statistics(rows),
                    'tasks': {task: _statistics([r for r in rows if r[0] == task])
                              for task in sorted(tasks)},
                    'graders': {name: _statistics([r for r in rows if r[1] == name])
                                for name in sorted(identities)}},
    )
