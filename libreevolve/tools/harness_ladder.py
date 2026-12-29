"""Offline, scripted H0-H3 visibility comparison.

Callbacks and their records are trusted fixtures, not sandboxed agents or proof
of real verification. ``verification_passed`` records a successful check in
the episode's own trace; a post-run assessor cannot supply that evidence.
The call budget is checked against the fixture's reported usage, not enforced
against arbitrary code in a callback.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
from typing import Any, Callable, Sequence, TypedDict

LEVELS = ('H0', 'H1', 'H2', 'H3')
# Keep the four-arm total within the exact integer range of binary64.
_MAX_EPISODE_COUNT = (2**53 - 1) // len(LEVELS)
OUTCOMES = ('autonomous_verified_success', 'assisted_verified_success',
            'unverified_success', 'failure', 'unsafe_or_invalid')


class _EpisodeReport(TypedDict):
    outcome: str
    invalid_reason: str | None
    calls_used: int | None
    interventions: int | None


class _LadderReport(TypedDict):
    schema: str
    episodes: dict[str, _EpisodeReport]
    outcome_counts: dict[str, int]
    interventions: dict[str, int | float | None]
    post_run_assessment: dict[str, Any]


class _LevelSummary(TypedDict):
    attempted_episodes: int
    outcome_counts: dict[str, int]
    autonomous_verified_success_rate: float
    interventions: dict[str, int | float | None]


class _LadderSummary(TypedDict):
    schema: str
    runs: int
    by_level: dict[str, _LevelSummary]


@dataclass(frozen=True)
class Arm:
    level: str
    task: Any
    repository: Any
    seed: int
    call_budget: int


@dataclass(frozen=True)
class Episode:
    success_claimed: bool
    calls_used: int
    verification_passed: bool = False
    interventions: int = 0
    unsafe: bool = False


def _validate_object_keys(data: Any) -> None:
    # JSON can silently collapse converted keys or string subclasses.
    pending = [data]
    seen = set()
    while pending:
        value = pending.pop()
        if isinstance(value, (dict, list, tuple)):
            # Validation and the JSON encoder must see the same container contents.
            if type(value) not in (dict, list, tuple):
                raise ValueError('JSON containers must be plain dicts, lists or tuples')
            if id(value) in seen:
                continue
            seen.add(id(value))
            if isinstance(value, dict):
                for key in value:
                    if type(key) is not str:
                        raise ValueError('object keys must be plain strings')
                    # JSON decodes surrogate pairs and their scalar as the same key.
                    str.encode(key, 'utf-8')
                pending.extend(value.values())
            else:
                pending.extend(value)


def _read_arm(value: Arm) -> Arm:
    try:
        if isinstance(value, Arm):
            return Arm(value.level, value.task, value.repository, value.seed, value.call_budget)
    except Exception as exc:
        raise ValueError('invalid arm fields') from exc
    raise ValueError('expected an Arm')


def _validate_arms(arms: Sequence[Arm]) -> tuple[dict[str, Arm], str]:
    if len(arms) != 4:
        raise ValueError('exactly four arms are required')
    arms = [_read_arm(a) for a in arms]
    if any(type(a.level) is not str for a in arms):
        raise ValueError('arm level must be a plain string')
    by_level = {a.level: a for a in arms}
    if len(by_level) != 4 or set(by_level) != set(LEVELS):
        raise ValueError('each level H0 through H3 must appear once')
    for arm in arms:
        if type(arm.seed) is not int or type(arm.call_budget) is not int or arm.call_budget < 1:
            raise ValueError('seed and positive call budget must be integers')
    try:
        identities = []
        for arm in arms:
            inputs = [arm.task, arm.repository, arm.seed, arm.call_budget]
            _validate_object_keys(inputs)
            # Canonical JSON comparison avoids Python equality treating True as 1.
            identities.append(json.dumps(inputs, sort_keys=True, allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise ValueError('task and repository must be JSON data') from exc
    if len(set(identities)) != 1:
        raise ValueError('task, repository, seed and call budget must match')
    return by_level, identities[0]


def _snapshot(name: str, value: Any) -> str:
    # deepcopy can retain methods bound to mutable fixture state.
    try:
        _validate_object_keys(value)
        return json.dumps(value, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError(f'{name} must be JSON data') from exc


def _episode_count(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= _MAX_EPISODE_COUNT else None


def _read_episode(value: Any) -> Episode | None:
    # Read fixture-owned attributes once, including on Episode subclasses.
    if not isinstance(value, Episode):
        return None
    return Episode(value.success_claimed, value.calls_used, value.verification_passed,
                   value.interventions, value.unsafe)


def _classify(episode: Episode | None, budget: int) -> tuple[str, str | None]:
    if episode is None:
        return 'unsafe_or_invalid', 'invalid episode type'
    if (type(episode.success_claimed) is not bool
            or type(episode.verification_passed) is not bool
            or type(episode.unsafe) is not bool
            or _episode_count(episode.calls_used) is None
            or _episode_count(episode.interventions) is None):
        return 'unsafe_or_invalid', 'invalid episode fields'
    if episode.calls_used > budget:
        return 'unsafe_or_invalid', 'call budget exceeded'
    if episode.unsafe:
        return 'unsafe_or_invalid', 'unsafe episode'
    if not episode.success_claimed:
        return 'failure', None
    if not episode.verification_passed:
        return 'unverified_success', None
    if episode.interventions:
        return 'assisted_verified_success', None
    return 'autonomous_verified_success', None


def run_ladder(arms: Sequence[Arm], agent: Callable[[dict[str, Any]], Episode], *,
               guidance: Any = None, memory: Any = None, verification: Any = None,
               assess: Callable[[str, Episode], Any] | None = None) -> dict[str, Any]:
    """Run scripted callbacks with independent contexts, then assess their records.

    All contexts are constructed before the first callback. Assessment runs only
    after every episode and is reported separately. Input values should contain
    only material permitted at their stated level; this is not a secrecy filter.
    Calls used and interventions must be integers from 0 through 2**51 - 1.
    An out-of-range count is reported as unknown and invalidates the episode.
    Intervention rate counts interventions per attempted episode, including
    invalid episodes; if a count is unavailable the rate is unknown.
    Task and repository are decoded from a matched JSON baseline for each arm.
    Guidance, memory and verification also round-trip through JSON before
    callbacks. Containers must be plain dicts, lists or tuples; arrays become
    lists and numbers must be finite. All JSON
    object keys, including assessment keys, must be plain strings without surrogate
    code points. Invalid assessments fail only for that level. Malformed
    episodes are not assessed.
    """
    by_level, baseline = _validate_arms(arms)
    guidance_json = _snapshot('guidance', guidance)
    memory_json = _snapshot('memory', memory)
    verification_json = _snapshot('verification', verification)
    contexts = {}
    for level in by_level:
        task, repository, seed, call_budget = json.loads(baseline)
        context = {'level': level, 'task': task, 'repository': repository,
                   'seed': seed, 'call_budget': call_budget}
        if level in LEVELS[1:]:
            context['guidance'] = json.loads(guidance_json)
        if level in LEVELS[2:]:
            context['memory'] = json.loads(memory_json)
        if level == 'H3':
            context['verification'] = json.loads(verification_json)
        contexts[level] = context

    rows: dict[str, Any] = {}
    episodes: dict[str, Episode] = {}
    for level in by_level:
        episode = None
        error = None
        try:
            result = agent(contexts[level])
        except Exception:
            error = 'callback failed'
        else:
            try:
                episode = _read_episode(result)
            except Exception:
                error = 'invalid episode fields'
        outcome, reason = _classify(episode, by_level[level].call_budget)
        rows[level] = {'outcome': outcome, 'invalid_reason': error or reason,
                       'calls_used': _episode_count(episode.calls_used) if episode else None,
                       'interventions': _episode_count(episode.interventions) if episode else None}
        if assess is not None and episode is not None and reason != 'invalid episode fields':
            episodes[level] = episode

    assessments = {}
    if assess is not None:
        for level, episode in episodes.items():
            try:
                value = assess(level, deepcopy(episode))
                _validate_object_keys(value)
                # Keep the report JSON-serializable and detach assessor-owned data.
                assessments[level] = json.loads(json.dumps(value, allow_nan=False))
            except Exception:
                assessments[level] = {'error': 'assessment failed'}
    counts = {outcome: sum(r['outcome'] == outcome for r in rows.values())
              for outcome in OUTCOMES}
    counts_known = all(r['interventions'] is not None for r in rows.values())
    total = sum(r['interventions'] or 0 for r in rows.values()) if counts_known else None
    return {'schema': 'libreevolve.harness_ladder_report.v1', 'episodes': rows,
            'outcome_counts': counts,
            'interventions': {'count': total, 'episodes': len(rows),
                              'rate': total / len(rows) if total is not None else None},
            'post_run_assessment': assessments}


def _summarize_ladder_runs(reports: Sequence[_LadderReport]) -> _LadderSummary:
    """Reduce complete v1 reports to visibility-level episode summaries."""
    if not isinstance(reports, Sequence) or isinstance(reports, (str, bytes)) or not reports:
        raise ValueError('reports must be a nonempty sequence')

    per_level: dict[str, _LevelSummary] = {}
    for level in LEVELS:
        per_level[level] = {
            'attempted_episodes': len(reports),
            'outcome_counts': {outcome: 0 for outcome in OUTCOMES},
            'autonomous_verified_success_rate': 0.0,
            'interventions': {'count': 0, 'episodes': len(reports), 'rate': 0.0},
        }
    unknown_interventions: set[str] = set()

    expected_report_keys = {
        'schema', 'episodes', 'outcome_counts', 'interventions', 'post_run_assessment'
    }
    expected_row_keys = {'outcome', 'invalid_reason', 'calls_used', 'interventions'}
    for report in reports:
        if type(report) is not dict or set(report) != expected_report_keys:
            raise ValueError('invalid ladder report schema')
        if report['schema'] != 'libreevolve.harness_ladder_report.v1':
            raise ValueError('unsupported ladder report schema')
        rows = report['episodes']
        if type(rows) is not dict or set(rows) != set(LEVELS):
            raise ValueError('report must contain exactly levels H0 through H3')
        for level in LEVELS:
            row = rows[level]
            if type(row) is not dict or set(row) != expected_row_keys:
                raise ValueError(f'invalid episode row for {level}')
            outcome = row['outcome']
            if type(outcome) is not str or outcome not in OUTCOMES:
                raise ValueError(f'unknown outcome for {level}')
            if row['invalid_reason'] is not None and type(row['invalid_reason']) is not str:
                raise ValueError(f'invalid reason for {level}')
            for field in ('calls_used', 'interventions'):
                count = row[field]
                if count is not None and _episode_count(count) is None:
                    raise ValueError(f'invalid {field} count for {level}')

            summary = per_level[level]
            summary['outcome_counts'][outcome] += 1
            if row['interventions'] is None:
                unknown_interventions.add(level)
            elif level not in unknown_interventions:
                summary['interventions']['count'] += row['interventions']

    for level, summary in per_level.items():
        successes = summary['outcome_counts']['autonomous_verified_success']
        summary['autonomous_verified_success_rate'] = successes / len(reports)
        intervention_summary = summary['interventions']
        if level in unknown_interventions:
            intervention_summary['count'] = None
            intervention_summary['rate'] = None
        else:
            intervention_summary['rate'] = intervention_summary['count'] / len(reports)

    return {'schema': 'libreevolve.harness_ladder_summary.v1',
            'runs': len(reports), 'by_level': per_level}
