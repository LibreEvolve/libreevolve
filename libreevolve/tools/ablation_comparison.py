"""Offline, matched-budget controlled ablation comparison harness.

The harness runs three ablation arms on the same toy target, seeds and LLM-call
budget, using only deterministic mock or replay proposers and a deterministic
local evaluator:

* ``context_only``: the prompt carries top-ranked archive context; the
  instruction (meta-prompt) is fixed.
* ``meta_prompt_evolution``: no archive context; the instruction is chosen
  from a small instruction population by UCB1 and rewarded by improvement.
* ``loss_only_evolution``: no context and a fixed instruction; the prompt shows
  only the parent and its loss. It is the paired reference arm.

A positive control (proposes the known optimum) and a negative control (echoes
the parent unchanged) run under the same budget and seeds. A comparison is
``comparable`` only when the inputs are marked reviewed, both controls behave
as expected and every arm consumed exactly the declared budget.

This exercises the comparison *protocol* informed by AlphaEvolve v1 §4. It does
not run the paper's experiments, contact any model or reproduce any reported
result: every report states ``live_model_verified: false`` and
``source_parity_verified: false``, and mock scores say nothing about the
relative value of the arms on real tasks.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

SPEC_KIND = 'ablation_comparison_spec_v1'
REPLAY_KIND = 'ablation_replay_fixture_v1'
REPORT_KIND = 'ablation_comparison_report_v1'

MODES: tuple[str, ...] = ('context_only', 'meta_prompt_evolution', 'loss_only_evolution')
REFERENCE_MODE = 'loss_only_evolution'
POSITIVE_CONTROL = 'positive_control'
NEGATIVE_CONTROL = 'negative_control'
CONTROLS: tuple[str, ...] = (POSITIVE_CONTROL, NEGATIVE_CONTROL)

CONTEXT_K = 3
FIXED_INSTRUCTION = 'step=0.3'
INSTRUCTION_POPULATION: tuple[str, ...] = ('step=0.1', 'step=0.3', 'step=1.0')
UCB_EXPLORE = 1.0
MAX_DIMENSION = 64
MAX_BUDGET = 10_000
MAX_SEEDS = 256

INTERPRETATION = (
    'Harness self-test on mock or replay fixtures only. Scores describe the '
    'fixtures, not the value of context, meta-prompt evolution or loss-only '
    'evolution on real tasks; no live ablation has been run.'
)


class SpecError(ValueError):
    """Raised when a spec or replay fixture is malformed."""


class ReplayExhausted(RuntimeError):
    """Raised when a replay fixture has no response for a requested call."""


@dataclass(frozen=True)
class ComparisonSpec:
    target_name: str
    target_vector: tuple[float, ...]
    initial_candidate: tuple[float, ...]
    llm_calls_per_arm_seed: int
    seeds: tuple[int, ...]
    reviewed: bool
    review_ref: str | None
    sha256: str


@dataclass(frozen=True)
class ProposalRequest:
    mode: str
    seed: int
    call_index: int
    parent: tuple[float, ...]
    parent_score: float
    context: tuple[tuple[float, ...], ...]
    instruction: str
    target_vector: tuple[float, ...] = field(repr=False)

    def render(self) -> str:
        """Render the prompt text; the target is never included."""
        lines = [
            f'mode: {self.mode}',
            f'instruction: {self.instruction}',
            f'parent: {_vector_text(self.parent)}',
            f'parent_score: {self.parent_score!r}',
        ]
        lines.extend(f'context[{i}]: {_vector_text(c)}' for i, c in enumerate(self.context))
        lines.append('respond with a JSON array of numbers')
        return '\n'.join(lines) + '\n'


class Proposer(Protocol):
    def propose(self, prompt: str, request: ProposalRequest) -> str: ...


def derive_rng(seed: int, mode: str, call_index: int) -> random.Random:
    """Run-local RNG derived from (seed, mode, call); never reseeds globals."""
    digest = hashlib.sha256(f'{seed}:{mode}:{call_index}'.encode()).digest()
    return random.Random(int.from_bytes(digest[:8], 'big'))


class DeterministicMockLLM:
    """Mock proposer: Gaussian perturbation of the parent, scaled by the step.

    With context, the perturbation is centred between the parent and the
    context centroid. This is fixture behaviour, not a model of any LLM.
    """

    def propose(self, prompt: str, request: ProposalRequest) -> str:
        rng = derive_rng(request.seed, request.mode, request.call_index)
        step = _instruction_step(request.instruction)
        centre = list(request.parent)
        if request.context:
            for i in range(len(centre)):
                centroid = sum(c[i] for c in request.context) / len(request.context)
                centre[i] = 0.75 * centre[i] + 0.25 * centroid
        return json.dumps([round(v + rng.gauss(0.0, step), 12) for v in centre])


class ReplayLLM:
    """Proposer that returns recorded responses keyed by mode, seed and call."""

    def __init__(self, responses: Mapping[str, Mapping[int, Sequence[str]]], sha256: str):
        self._responses = responses
        self.sha256 = sha256

    def propose(self, prompt: str, request: ProposalRequest) -> str:
        seq = self._responses.get(request.mode, {}).get(request.seed, ())
        if request.call_index >= len(seq):
            raise ReplayExhausted(
                f'no replay response for {request.mode} seed {request.seed} call {request.call_index}'
            )
        return seq[request.call_index]


class _PositiveControl:
    def propose(self, prompt: str, request: ProposalRequest) -> str:
        return json.dumps(list(request.target_vector))


class _NegativeControl:
    def propose(self, prompt: str, request: ProposalRequest) -> str:
        return json.dumps(list(request.parent))


def evaluate(candidate: Sequence[float], target: Sequence[float]) -> float:
    """Deterministic fit score in (0, 1]; 1.0 only at the target."""
    mse = sum((c - t) ** 2 for c, t in zip(candidate, target)) / len(target)
    return 1.0 / (1.0 + mse)


def parse_candidate(text: str, dimension: int) -> tuple[float, ...]:
    try:
        value = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise ValueError('response is not JSON') from exc
    if not isinstance(value, list) or len(value) != dimension:
        raise ValueError('response is not a vector of the target dimension')
    if any(type(v) not in (int, float) or not math.isfinite(v) for v in value):
        raise ValueError('response contains a non-finite or non-numeric entry')
    return tuple(float(v) for v in value)


def run_arm(spec: ComparisonSpec, mode: str, seed: int, proposer: Proposer) -> dict[str, Any]:
    """Run one arm for one seed under the declared LLM-call budget."""
    target = spec.target_vector
    initial = spec.initial_candidate
    archive: list[tuple[tuple[float, ...], float]] = [(initial, evaluate(initial, target))]
    instruction_stats = {text: [0, 0.0] for text in INSTRUCTION_POPULATION}
    calls: list[dict[str, Any]] = []
    llm_calls = evaluations = parse_failures = 0
    error: str | None = None
    for call_index in range(spec.llm_calls_per_arm_seed):
        ranked = sorted(archive, key=lambda item: -item[1])
        parent, parent_score = ranked[0]
        context: tuple[tuple[float, ...], ...] = ()
        instruction = FIXED_INSTRUCTION
        if mode == 'context_only':
            context = tuple(c for c, _ in ranked[1:1 + CONTEXT_K])
        elif mode == 'meta_prompt_evolution':
            instruction = _ucb_select(instruction_stats)
        request = ProposalRequest(mode, seed, call_index, parent, parent_score, context, instruction, target)
        prompt = request.render()
        try:
            response = proposer.propose(prompt, request)
        except ReplayExhausted as exc:
            error = str(exc)
            break
        llm_calls += 1
        record: dict[str, Any] = {
            'call_index': call_index,
            'instruction': instruction,
            'context_size': len(context),
            'prompt_sha256': _sha256_text(prompt),
            'response_sha256': _sha256_text(response),
        }
        try:
            child = parse_candidate(response, len(target))
        except ValueError as exc:
            parse_failures += 1
            record.update(parsed=False, parse_error=str(exc), score=None)
            reward = 0.0
        else:
            score = evaluate(child, target)
            evaluations += 1
            archive.append((child, score))
            record.update(parsed=True, score=score)
            reward = max(0.0, score - parent_score)
        if mode == 'meta_prompt_evolution':
            instruction_stats[instruction][0] += 1
            instruction_stats[instruction][1] += reward
        record['best_score'] = max(s for _, s in archive)
        calls.append(record)
    initial_score = archive[0][1]
    best_score = max(s for _, s in archive)
    result: dict[str, Any] = {
        'mode': mode,
        'seed': seed,
        'rng_derivation': 'sha256(f"{seed}:{mode}:{call_index}")[:8] -> random.Random',
        'initial_score': initial_score,
        'best_score': best_score,
        'improvement': best_score - initial_score,
        'llm_calls': llm_calls,
        'evaluations': evaluations,
        'parse_failures': parse_failures,
        'complete': error is None and llm_calls == spec.llm_calls_per_arm_seed,
        'error': error,
        'calls': calls,
    }
    if mode == 'meta_prompt_evolution':
        result['instruction_stats'] = {
            k: {'uses': uses, 'reward_sum': total} for k, (uses, total) in instruction_stats.items()
        }
    return result


def run_comparison(spec: ComparisonSpec, proposer: Proposer, *, evidence_kind: str,
                   replay_sha256: str | None = None) -> dict[str, Any]:
    """Run every arm and both controls; return a self-describing report."""
    if evidence_kind not in ('offline_mock', 'offline_replay'):
        raise SpecError('evidence_kind must be offline_mock or offline_replay')
    arms = {mode: {str(seed): run_arm(spec, mode, seed, proposer) for seed in spec.seeds} for mode in MODES}
    control_proposers: dict[str, Proposer] = {POSITIVE_CONTROL: _PositiveControl(), NEGATIVE_CONTROL: _NegativeControl()}
    controls = {name: {str(seed): run_arm(spec, name, seed, control_proposers[name]) for seed in spec.seeds}
                for name in CONTROLS}

    positive_ok = all(r['complete'] and r['best_score'] == 1.0 and r['improvement'] > 0.0
                      for r in controls[POSITIVE_CONTROL].values())
    negative_ok = all(r['complete'] and r['improvement'] == 0.0
                      for r in controls[NEGATIVE_CONTROL].values())
    accounting = {
        name: {
            'llm_calls': sum(r['llm_calls'] for r in runs.values()),
            'evaluations': sum(r['evaluations'] for r in runs.values()),
            'parse_failures': sum(r['parse_failures'] for r in runs.values()),
            'incomplete_seeds': sorted(int(s) for s, r in runs.items() if not r['complete']),
        }
        for name, runs in {**arms, **controls}.items()
    }
    expected_calls = spec.llm_calls_per_arm_seed * len(spec.seeds)
    budget_matched = all(a['llm_calls'] == expected_calls and not a['incomplete_seeds'] for a in accounting.values())

    reasons: list[str] = []
    if not spec.reviewed:
        reasons.append('inputs_not_reviewed')
    if not positive_ok:
        reasons.append('positive_control_failed')
    if not negative_ok:
        reasons.append('negative_control_failed')
    if not budget_matched:
        reasons.append('budget_not_matched')
    comparable = not reasons

    report: dict[str, Any] = {
        'kind': REPORT_KIND,
        'status': 'comparable' if comparable else 'not_comparable',
        'reasons': reasons,
        'evidence_kind': evidence_kind,
        'live_model_verified': False,
        'source_parity_verified': False,
        'experiments_run_live': False,
        'interpretation': INTERPRETATION,
        'inputs': {
            'spec_sha256': spec.sha256,
            'replay_sha256': replay_sha256,
            'reviewed': spec.reviewed,
            'review_ref': spec.review_ref,
        },
        'target': {'name': spec.target_name, 'dimension': len(spec.target_vector), 'metric': 'fit_score',
                   'direction': 'maximize', 'optimum': 1.0},
        'budget': {'llm_calls_per_arm_seed': spec.llm_calls_per_arm_seed,
                   'expected_llm_calls_per_arm': expected_calls,
                   'baseline_evaluations_per_arm_seed': 1},
        'seeds': list(spec.seeds),
        'constants': {'context_k': CONTEXT_K, 'fixed_instruction': FIXED_INSTRUCTION,
                      'instruction_population': list(INSTRUCTION_POPULATION), 'ucb_explore': UCB_EXPLORE},
        'budget_accounting': {'matched': budget_matched, 'per_arm': accounting},
        'controls': {'positive_passed': positive_ok, 'negative_passed': negative_ok, 'runs': controls},
        'arms': arms,
        'comparison': _summarize(spec, arms) if comparable else None,
    }
    report['report_sha256'] = _sha256_text(_canonical(report))
    return report


def _summarize(spec: ComparisonSpec, arms: Mapping[str, Mapping[str, Mapping[str, Any]]]) -> dict[str, Any]:
    summary: dict[str, Any] = {'reference_mode': REFERENCE_MODE, 'per_mode': {}}
    reference = arms[REFERENCE_MODE]
    for mode in MODES:
        runs = arms[mode]
        best = [runs[str(s)]['best_score'] for s in spec.seeds]
        paired = [runs[str(s)]['best_score'] - reference[str(s)]['best_score'] for s in spec.seeds]
        summary['per_mode'][mode] = {
            'mean_best_score': sum(best) / len(best),
            'paired_best_score_delta_vs_reference': dict(zip((str(s) for s in spec.seeds), paired)),
            'mean_paired_delta_vs_reference': sum(paired) / len(paired),
        }
    return summary


def _ucb_select(stats: Mapping[str, list]) -> str:
    for text in INSTRUCTION_POPULATION:
        if stats[text][0] == 0:
            return text
    total = sum(stats[t][0] for t in INSTRUCTION_POPULATION)
    return max(INSTRUCTION_POPULATION, key=lambda t: stats[t][1] / stats[t][0]
               + UCB_EXPLORE * math.sqrt(math.log(total + 1) / stats[t][0]))


def _instruction_step(instruction: str) -> float:
    prefix = 'step='
    if not instruction.startswith(prefix):
        raise ValueError(f'unknown instruction: {instruction!r}')
    return float(instruction[len(prefix):])


def _vector_text(vector: Sequence[float]) -> str:
    return '[' + ', '.join(repr(float(v)) for v in vector) + ']'


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise SpecError(f'duplicate key: {key}')
        result[key] = value
    return result


def _reject_constant(name: str) -> Any:
    raise SpecError(f'non-finite constant: {name}')


def _load_json(text: str) -> Any:
    try:
        return json.loads(text, object_pairs_hook=_unique, parse_constant=_reject_constant)
    except json.JSONDecodeError as exc:
        raise SpecError(f'invalid JSON: {exc}') from exc


def _vector(value: Any, label: str) -> tuple[float, ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_DIMENSION:
        raise SpecError(f'{label} must be a list of 1..{MAX_DIMENSION} numbers')
    if any(type(v) not in (int, float) or not math.isfinite(v) for v in value):
        raise SpecError(f'{label} must contain finite numbers')
    return tuple(float(v) for v in value)


def _fields(data: Any, expected: set[str], label: str) -> dict[str, Any]:
    if not isinstance(data, dict) or set(data) != expected:
        raise SpecError(f'{label} must have exactly the fields {sorted(expected)}')
    return data


def parse_spec(text: str) -> ComparisonSpec:
    """Parse and validate a comparison spec from JSON text.

    The recorded digest covers the canonical JSON, so line endings and
    whitespace do not change input identity across platforms.
    """
    loaded = _load_json(text)
    data = _fields(loaded, {'kind', 'target', 'initial_candidate', 'budget', 'seeds', 'modes',
                                      'inputs_review'}, 'spec')
    if data['kind'] != SPEC_KIND:
        raise SpecError(f'kind must be {SPEC_KIND}')
    target = _fields(data['target'], {'name', 'vector'}, 'target')
    if not isinstance(target['name'], str) or not target['name'].strip():
        raise SpecError('target name must be non-empty text')
    vector = _vector(target['vector'], 'target vector')
    initial = _vector(data['initial_candidate'], 'initial_candidate')
    if len(initial) != len(vector):
        raise SpecError('initial_candidate must match the target dimension')
    if initial == vector:
        raise SpecError('initial_candidate must differ from the target so controls can detect change')
    budget = _fields(data['budget'], {'llm_calls_per_arm_seed'}, 'budget')['llm_calls_per_arm_seed']
    if type(budget) is not int or not 1 <= budget <= MAX_BUDGET:
        raise SpecError(f'llm_calls_per_arm_seed must be an integer in 1..{MAX_BUDGET}')
    seeds = data['seeds']
    if (not isinstance(seeds, list) or not 1 <= len(seeds) <= MAX_SEEDS
            or any(type(s) is not int or s < 0 for s in seeds) or len(set(seeds)) != len(seeds)):
        raise SpecError(f'seeds must be 1..{MAX_SEEDS} distinct nonnegative integers')
    modes = data['modes']
    if not isinstance(modes, list) or sorted(modes) != sorted(MODES) or len(set(modes)) != len(modes):
        raise SpecError(f'modes must list each of {list(MODES)} exactly once')
    review = _fields(data['inputs_review'], {'reviewed', 'review_ref'}, 'inputs_review')
    if type(review['reviewed']) is not bool:
        raise SpecError('inputs_review.reviewed must be a boolean')
    ref = review['review_ref']
    if ref is not None and (not isinstance(ref, str) or not ref.strip()):
        raise SpecError('inputs_review.review_ref must be null or non-empty text')
    if review['reviewed'] and ref is None:
        raise SpecError('reviewed inputs need a review_ref')
    return ComparisonSpec(target['name'], vector, initial, budget, tuple(seeds), review['reviewed'], ref,
                          _sha256_text(_canonical(loaded)))


def parse_replay(text: str, spec: ComparisonSpec) -> ReplayLLM:
    """Parse a replay fixture covering every mode and seed of ``spec``."""
    loaded = _load_json(text)
    data = _fields(loaded, {'kind', 'responses'}, 'replay fixture')
    if data['kind'] != REPLAY_KIND:
        raise SpecError(f'kind must be {REPLAY_KIND}')
    raw = data['responses']
    if not isinstance(raw, dict) or set(raw) != set(MODES):
        raise SpecError(f'replay responses must cover exactly {list(MODES)}')
    expected_seeds = {str(s) for s in spec.seeds}
    responses: dict[str, dict[int, tuple[str, ...]]] = {}
    for mode in MODES:
        by_seed = raw[mode]
        if not isinstance(by_seed, dict) or set(by_seed) != expected_seeds:
            raise SpecError(f'replay responses for {mode} must cover exactly the spec seeds')
        responses[mode] = {}
        for seed_text, seq in by_seed.items():
            if not isinstance(seq, list) or any(not isinstance(r, str) for r in seq):
                raise SpecError(f'replay responses for {mode} seed {seed_text} must be a list of strings')
            responses[mode][int(seed_text)] = tuple(seq)
    return ReplayLLM(responses, _sha256_text(_canonical(loaded)))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n', 1)[0])
    parser.add_argument('spec', type=Path)
    parser.add_argument('--replay', type=Path, help='replay fixture; default is the deterministic mock')
    parser.add_argument('--output', type=Path, help='write the JSON report here instead of stdout')
    args = parser.parse_args(argv)
    try:
        spec = parse_spec(args.spec.read_text(encoding='utf-8'))
        if args.replay is not None:
            replay = parse_replay(args.replay.read_text(encoding='utf-8'), spec)
            report = run_comparison(spec, replay, evidence_kind='offline_replay', replay_sha256=replay.sha256)
        else:
            report = run_comparison(spec, DeterministicMockLLM(), evidence_kind='offline_mock')
    except (OSError, UnicodeError, SpecError) as exc:
        print(f'invalid comparison input: {exc}', file=sys.stderr)
        return 2
    text = json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + '\n'
    if args.output is not None:
        args.output.write_text(text, encoding='utf-8')
    else:
        sys.stdout.write(text)
    print(f"{report['status']}: {', '.join(report['reasons']) or 'controls passed, budget matched'}",
          file=sys.stderr)
    return 0 if report['status'] == 'comparable' else 1


if __name__ == '__main__':
    raise SystemExit(main())
