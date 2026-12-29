"""Engineering-preview portfolio runner and offline scoreboard builders.

Only the runner executes searches and verifies exports. The standalone builders
trust supplied trial records. Thresholds apply to verified training scores, not
saved fitness or holdout scores. Missing trials stay in the denominator.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import html
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any, Callable, Mapping, Sequence
from weakref import WeakSet

from libreevolve import alpha_report
from libreevolve.core.config import Config
from libreevolve.core.evaluator import (
    _split_evaluator_result, _validate_metrics, check_constraints, scalarize_fitness,
)
from libreevolve.core.export_validator_boundary import VALIDATOR_BOUNDARY_BINDING_FIELD
from libreevolve.core.jsonl import load_strict_json_object
from libreevolve.core.loop import evolve
from libreevolve.llm.ensemble import LLMEnsemble
from libreevolve.population.program import Program
from libreevolve.problems.benchmarks.example_scope import examples_root
from libreevolve.problems.loader import Problem, load_problem

# Only explicitly selected numeric budget settings are safe to publish.
_PUBLIC_CONFIG_KEYS = frozenset({
    'max_generations', 'max_evaluations', 'max_runtime_seconds',
    'max_evaluator_seconds', 'proposals_per_generation', 'max_llm_calls',
    'max_llm_provider_attempts', 'max_llm_tokens',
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


def _portfolio_problem(identity: str) -> Problem:
    path = Path(identity)
    if identity == path.name and (examples_root() / identity).is_dir():
        path = examples_root() / identity
    problem = load_problem(path)
    if (not problem.validate_path.is_file() or problem.candidate_language_runners
            or any(len(w.files) != 1 or w.static_files or not w.primary_file.endswith('.py')
                   for w in problem.initial_workspaces)):
        raise ValueError('portfolio verification requires single-file Python and validate.py')
    return problem


def _verify_split(problem: Problem, code: bytes, validator: bytes, entrypoint: str) -> Verification:
    evidence = alpha_report._verify(code, validator, entrypoint, metric=problem.primary_metric)
    if entrypoint == 'evaluate_holdout' and evidence['status'] == 'missing_entrypoint':
        return Verification('unavailable')
    if evidence['status'] == 'completed' and evidence['correctness'] is True:
        try:
            raw, _ = _split_evaluator_result(evidence['metrics'])
            metrics = _validate_metrics(raw, problem)
            if check_constraints(problem, metrics).feasible:
                return Verification('passed', scalarize_fitness(problem, metrics).fitness)
        except ValueError:
            # Invalid metrics cannot turn a saved best into a threshold success.
            pass
    return Verification('failed')


def _verify_export(problem: Problem, run_dir: Path, best: Program | None,
                   runtime: dict[str, Any]) -> tuple[Verification, Verification]:
    failed = Verification('failed')
    export = runtime.get('best_artifact_export', {})
    binding = export.get(VALIDATOR_BOUNDARY_BINDING_FIELD, {})
    if (best is None or runtime['status'] != 'completed' or export.get('status') != 'completed'
            or binding.get('best_program_id') != best.id
            or binding.get('validator_boundary_verified') is not True):
        return failed, failed
    workspace = best.workspace()
    if len(workspace.files) != 1 or workspace.static_files:
        return failed, failed
    try:
        code = alpha_report.read_exported_primary(run_dir, best.primary_file)
        validator = alpha_report._bytes(problem.validate_path)
    except (OSError, ValueError):
        return failed, failed
    pin = binding.get('validator')
    if (code != best.code.encode('utf-8') or not isinstance(pin, dict)
            or hashlib.sha256(validator).hexdigest() != pin.get('sha256')):
        return failed, failed
    return (_verify_split(problem, code, validator, 'evaluate'),
            _verify_split(problem, code, validator, 'evaluate_holdout'))


def run_benchmark_portfolio(
    spec: PortfolioSpec, backend_factory: Callable[[Config], LLMEnsemble], output_dir: str | Path,
) -> dict[str, Any]:
    """Run each problem × seed, then verify exports and write both scoreboards.

    Problems are bundled names or directory strings (also used as report labels).
    Validators must be self-contained Python with evaluate(code) and optionally
    evaluate_holdout(code). Verification requires exactly one positional parameter
    (no optional workspace or stage) and strict JSON results for each split.
    Local workers are not a sandbox. A callable must
    supply a fresh ensemble per active trial; there is no provider fallback.
    The output directory must be new or empty. Runs are stored under
    runs/<sorted problem index>/seed-<seed>/<problem name>. Search exceptions
    propagate; unsuccessful exports and verification failures count as failed checks.
    """
    _validate_spec(spec)
    if not callable(backend_factory):
        raise TypeError('backend_factory must be callable')
    owned = {'log_dir', 'problem_name', 'run_id', 'run_collision_policy'}
    if owned.intersection(spec.config_overrides):
        raise ValueError('portfolio controls the trial output and run identity')
    spec = PortfolioSpec(tuple(spec.problems), tuple(spec.seeds),
                         deepcopy(dict(spec.config_overrides)), dict(spec.targets))
    root = Path(output_dir).absolute()
    if root.exists() and any(root.iterdir()):
        raise ValueError('portfolio output directory must be empty')
    plan: list[tuple[str, Problem, Config]] = []
    for index, identity in enumerate(sorted(spec.problems)):
        problem = _portfolio_problem(identity)
        if root.resolve().is_relative_to(problem.problem_dir.resolve()):
            raise ValueError('portfolio output must be outside problem directories')
        for seed in sorted(spec.seeds):
            config = Config(**deepcopy(dict(spec.config_overrides)), seed=seed,
                            problem_name=problem.name,
                            log_dir=str(root / 'runs' / str(index) / f'seed-{seed}'))
            # Fresh workers run only the standalone validator, with no extra
            # stages, files, environment, stdin or network isolation policy.
            if (config.eval_stages or config.validator_network_policy != 'host'
                    or config.validator_env_allowlist or config.evaluator_data_include
                    or config.evaluator_stdin_text is not None or config.evaluator_stdin_file):
                raise ValueError('portfolio verification requires a self-contained validate.py stage')
            plan.append((identity, problem, config))

    # Reject shared schedulers without retaining every completed trial's history.
    used: WeakSet[LLMEnsemble] = WeakSet()

    def make_llm(config: Config) -> LLMEnsemble:
        ensemble = backend_factory(deepcopy(config))
        if not isinstance(ensemble, LLMEnsemble) or ensemble in used:
            raise ValueError('backend_factory must return a fresh LLMEnsemble')
        used.add(ensemble)
        return ensemble

    # No holdout is evaluated until even the last seed has stopped searching.
    root.mkdir(parents=True, exist_ok=True)
    bests = [evolve(problem, config, llm_factory=make_llm) for _, problem, config in plan]
    records = []
    for (identity, problem, config), best in zip(plan, bests, strict=True):
        run_dir = Path(config.log_dir) / config.problem_name
        manifest = load_strict_json_object(run_dir / 'manifest.json', source='manifest.json')
        runtime = manifest['runtime']
        training, holdout = _verify_export(problem, run_dir, best, runtime)
        consumed = runtime['consumed']
        # Budget accounting charges zero for unknown usage; report it as unknown.
        tokens = alpha_report._usage(run_dir, manifest, [])['total_tokens'] if consumed['llm_calls'] else 0
        records.append(TrialRecord(identity, config.seed, spec.config_overrides, training, holdout,
                                   consumed['runtime_seconds'], tokens, best.fitness if best else None))
    report = build_scoreboard(spec, records)
    (root / 'portfolio_scoreboard.json').write_text(scoreboard_json(report), encoding='utf-8')
    (root / 'portfolio_scoreboard.md').write_text(scoreboard_markdown(report), encoding='utf-8')
    return report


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
             '| Problem | Target | Successes / expected | Missing | Training passes | Training failures | Holdout passes | Holdout failures | Holdout unavailable | Observed elapsed seconds | Tokens |',
             '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    for row in scoreboard['problems']:
        values = [row['problem'], row['target'], f"{row['threshold_successes']} / {row['expected_trials']}",
                  row['missing_trials'], row['training_verification_passes'], row['training_verification_failures'],
                  row['holdout_verification_passes'], row['holdout_verification_failures'], row['holdout_unavailable'],
                  row['elapsed_seconds'], row['total_tokens'] if row['total_tokens'] is not None else 'unknown']
        lines.append('| ' + ' | '.join(_markdown_cell(value) for value in values) + ' |')
    return '\n'.join(lines) + '\n'
