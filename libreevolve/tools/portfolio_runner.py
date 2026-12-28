"""Internal, offline portfolio scoreboard over supplied completed trial records.

This module does not run evolution or verify candidates. A caller supplies the
results of separate training and held-out checks; saved fitness is provenance,
not evidence for a threshold success. Thresholds apply to verified training
scores. Missing trials remain in the success-rate denominator.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import html
import hashlib
import json
import math
import re
from typing import Any, Mapping, Sequence

from libreevolve.core.config import Config

# Only explicitly selected numeric budget settings are safe to publish.
_PUBLIC_CONFIG_KEYS = frozenset({
    'max_generations', 'max_evaluations', 'max_runtime_seconds',
    'max_evaluator_seconds', 'proposals_per_generation',
})


@dataclass(frozen=True)
class PortfolioSpec:
    problems: Sequence[str]
    seeds: Sequence[int]
    config_overrides: Mapping[str, Any]
    targets: Mapping[str, float]

    def __post_init__(self) -> None:
        _validate_spec(self)


@dataclass(frozen=True)
class Verification:
    """A caller-supplied verification outcome, with a score only on success."""

    status: str  # passed, failed, or unavailable
    score: float | None = None


@dataclass(frozen=True)
class TrialRecord:
    problem: str
    seed: int
    config_overrides: Mapping[str, Any]
    training: Verification
    holdout: Verification
    elapsed_seconds: float
    total_tokens: int | None
    saved_fitness: float | None = None


def _number(value: object, label: str, *, nonnegative: bool = False) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f'{label} must be a finite number')
    try:
        finite = math.isfinite(value)
    except OverflowError:
        finite = False
    if not finite or (nonnegative and value < 0):
        raise ValueError(f'{label} must be finite and valid')


def _config_json(overrides: Mapping[str, Any]) -> str:
    if not isinstance(overrides, Mapping) or any(not isinstance(k, str) for k in overrides):
        raise ValueError('config overrides must be a string-keyed mapping')
    if 'seed' in overrides:
        raise ValueError('seed is controlled by the portfolio')
    try:
        # JSON would coerce invalid nested keys to strings before Config sees them.
        values = dict(overrides)
        Config(**deepcopy(values))
        encoded = json.dumps(values, sort_keys=True, allow_nan=False, separators=(',', ':'))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError('invalid shared config overrides') from exc
    return encoded


def _validate_spec(spec: PortfolioSpec) -> None:
    if (not isinstance(spec.problems, (list, tuple)) or not spec.problems
            or any(not isinstance(p, str) or not p.strip() for p in spec.problems)
            or len(set(spec.problems)) != len(spec.problems)):
        raise ValueError('problems must be unique nonempty identities')
    if (not isinstance(spec.seeds, (list, tuple)) or not spec.seeds
            or any(type(s) is not int for s in spec.seeds)
            or len(set(spec.seeds)) != len(spec.seeds)):
        raise ValueError('seeds must be unique integers')
    if not isinstance(spec.targets, Mapping) or set(spec.targets) != set(spec.problems):
        raise ValueError('targets must name every problem exactly once')
    for value in spec.targets.values():
        _number(value, 'target')
    _config_json(spec.config_overrides)


def _verification(value: Verification, *, training: bool) -> dict[str, Any]:
    if not isinstance(value, Verification):
        raise ValueError('invalid verification')
    if value.status == 'passed':
        _number(value.score, 'verification score')
    elif value.status in ('failed', 'unavailable'):
        if value.score is not None or (training and value.status == 'unavailable'):
            raise ValueError('invalid verification score or status')
    else:
        raise ValueError('invalid verification status')
    return {'status': value.status, 'score': value.score}


def build_scoreboard(spec: PortfolioSpec, records: Sequence[TrialRecord]) -> dict[str, Any]:
    """Build a deterministic report with only allowlisted config settings.

    The SHA-256 digest covers the full canonical JSON overrides and can reveal
    low-entropy values through guessing; it is not a confidentiality mechanism.
    Problem identities and trial results are also caller-supplied report content.
    """
    _validate_spec(spec)
    expected_config = _config_json(spec.config_overrides)
    rows: dict[tuple[str, int], dict[str, Any]] = {}
    for record in records:
        if not isinstance(record, TrialRecord):
            raise ValueError('invalid trial record')
        if record.problem not in spec.problems or type(record.seed) is not int or record.seed not in spec.seeds:
            raise ValueError('unknown problem or seed')
        key = (record.problem, record.seed)
        if key in rows:
            raise ValueError('duplicate trial')
        if _config_json(record.config_overrides) != expected_config:
            raise ValueError('trial overrides differ from portfolio')
        _number(record.elapsed_seconds, 'elapsed seconds', nonnegative=True)
        if record.total_tokens is not None and (type(record.total_tokens) is not int or record.total_tokens < 0):
            raise ValueError('token total must be a nonnegative integer or unknown')
        if record.saved_fitness is not None:
            _number(record.saved_fitness, 'saved fitness')
        training = _verification(record.training, training=True)
        holdout = _verification(record.holdout, training=False)
        rows[key] = {
            'problem': record.problem, 'seed': record.seed,
            'training': training, 'holdout': holdout,
            'saved_fitness': record.saved_fitness,
            'elapsed_seconds': record.elapsed_seconds, 'total_tokens': record.total_tokens,
            'threshold_success': training['status'] == 'passed' and bool(training['score'] >= spec.targets[record.problem]),
        }
    problems = []
    missing = []
    for problem in sorted(spec.problems):
        selected = [rows[(problem, seed)] for seed in sorted(spec.seeds) if (problem, seed) in rows]
        missing.extend({'problem': problem, 'seed': seed} for seed in sorted(spec.seeds) if (problem, seed) not in rows)
        successes = sum(row['threshold_success'] for row in selected)
        unknown = sum(row['total_tokens'] is None for row in selected)
        known = sum(row['total_tokens'] for row in selected if row['total_tokens'] is not None)
        missing_count = len(spec.seeds) - len(selected)
        problems.append({
            'problem': problem, 'target': spec.targets[problem],
            'expected_trials': len(spec.seeds), 'completed_trials': len(selected),
            'missing_trials': missing_count, 'threshold_successes': successes,
            'threshold_success_rate': successes / len(spec.seeds),
            'training_verification_passes': sum(row['training']['status'] == 'passed' for row in selected),
            'training_verification_failures': sum(row['training']['status'] == 'failed' for row in selected),
            'holdout_verification_passes': sum(row['holdout']['status'] == 'passed' for row in selected),
            'holdout_verification_failures': sum(row['holdout']['status'] == 'failed' for row in selected),
            'holdout_unavailable': sum(row['holdout']['status'] == 'unavailable' for row in selected),
            'elapsed_seconds': math.fsum(row['elapsed_seconds'] for row in selected),
            'elapsed_complete': not missing_count,
            'known_tokens': known, 'unknown_usage_trials': unknown,
            'total_tokens': None if unknown or missing_count else known,
        })
    return {'schema': 'libreevolve.portfolio_scoreboard.v1',
            'config_overrides': {k: v for k, v in json.loads(expected_config).items()
                                 if k in _PUBLIC_CONFIG_KEYS},
            'config_overrides_sha256': hashlib.sha256(expected_config.encode('utf-8')).hexdigest(),
            'problems': problems, 'trials': [rows[k] for k in sorted(rows)],
            'missing_trials': missing}


def scoreboard_json(scoreboard: Mapping[str, Any]) -> str:
    """Render stable, strict JSON with a trailing newline."""
    return json.dumps(scoreboard, sort_keys=True, indent=2, allow_nan=False, ensure_ascii=True) + '\n'


def _markdown_cell(value: object) -> str:
    escaped = re.sub(r'([\\`*_{}\[\]()#+.!|~-])', r'\\\1', str(value))
    return html.escape(escaped, quote=True).replace('\r', '&#13;').replace('\n', '&#10;')


def scoreboard_markdown(scoreboard: Mapping[str, Any]) -> str:
    """Render a summary table; unknown token totals remain explicit."""
    lines = ['# Portfolio scoreboard', '',
             'Threshold successes use verified training scores; rates include missing trials.', '',
             '| Problem | Target | Successes / expected | Missing | Training failures | Holdout failures | Holdout unavailable | Observed elapsed seconds | Tokens |',
             '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    for row in scoreboard['problems']:
        values = [row['problem'], row['target'], f"{row['threshold_successes']} / {row['expected_trials']}",
                  row['missing_trials'], row['training_verification_failures'],
                  row['holdout_verification_failures'], row['holdout_unavailable'],
                  row['elapsed_seconds'], row['total_tokens'] if row['total_tokens'] is not None else 'unknown']
        lines.append('| ' + ' | '.join(_markdown_cell(value) for value in values) + ' |')
    return '\n'.join(lines) + '\n'
