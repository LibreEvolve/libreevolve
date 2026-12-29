"""Bounded, offline trajectory sweep over scripted proposal and critique calls.

Each cell uses the same seed list and a fresh per-cell call ceiling. A proposal
slot has one initial call and at most ``retries`` additional calls when parsing
fails. A parsed proposal is accepted directly unless critique is enabled. The
script is indexed by seed, generation, proposal and attempt, so arms share
fixture events independently of their call order. This is a protocol exercise,
not a live model experiment or a reproduction of a paper result.

Stage gaps are differences in counts, not estimates of theoretical
recoverability: requested slots, parsed slots and accepted slots. Their
breakdowns distinguish parse failures, incomplete and unreached slots, and
parsed proposals awaiting critique. Hallucination is measured among parsed
proposals with an explicit boolean label. Over-pruning is the fraction of
critique decisions with explicit recoverability truth that reject a recoverable
proposal. Missing labels are counted separately. Incomplete slots and
unattempted calls are not treated as negative truth labels.

The grid retains at most 100,000 calls and 100,000 outcomes, using
conservative bounds before execution. These are record counts, not byte limits
on caller-supplied fixture responses.
"""
from __future__ import annotations

from dataclasses import dataclass
from itertools import product
from typing import Any, Mapping


@dataclass(frozen=True)
class SweepSpec:
    proposals: tuple[int, ...]
    retries: tuple[int, ...]
    critiques: tuple[bool, ...]
    seeds: tuple[int, ...]
    generations: int
    call_budget: int

    def __post_init__(self) -> None:
        for name, minimum in (('proposals', 1), ('retries', 0), ('seeds', None)):
            values = getattr(self, name)
            if not isinstance(values, tuple) or not values or len(set(values)) != len(values):
                raise ValueError(f'{name} must be a nonempty tuple of distinct integers')
            if any(type(v) is not int or (minimum is not None and v < minimum) for v in values):
                raise ValueError(f'invalid {name}')
        if (not isinstance(self.critiques, tuple) or not self.critiques
                or any(type(v) is not bool for v in self.critiques)
                or len(set(self.critiques)) != len(self.critiques)):
            raise ValueError('critiques must be a nonempty tuple of distinct booleans')
        for name in ('generations', 'call_budget'):
            if type(getattr(self, name)) is not int or getattr(self, name) < 1:
                raise ValueError(f'{name} must be a positive integer')
        # Bound both individual cells and the total number of cells.
        if (self.call_budget > 10000 or self.generations > 10000
                or max(self.proposals) > 10000 or max(self.retries) > 10000
                or self.generations * max(self.proposals) > 10000
                or len(self.proposals) * len(self.retries) * len(self.critiques) * len(self.seeds) > 10000):
            raise ValueError('sweep exceeds offline limits')
        cells_per_proposal = len(self.retries) * len(self.critiques) * len(self.seeds)
        cell_count = len(self.proposals) * cells_per_proposal
        # A cell can retain one incomplete outcome after its final call.
        outcomes = cells_per_proposal * sum(
            min(self.generations * p, self.call_budget + 1) for p in self.proposals
        )
        if cell_count * self.call_budget > 100000 or outcomes > 100000:
            raise ValueError('sweep exceeds aggregate offline limits')


class FixtureExhausted(Exception):
    """A requested scripted response is absent."""


class BudgetExhausted(Exception):
    """The cell has no remaining call allowance."""


class ScriptedBackend:
    """Immutable-by-convention replay maps; calls never contact a provider.

    Proposal keys are (seed, generation, slot, attempt), critique keys omit
    attempt. Proposal responses have boolean ``parsed`` and may include boolean
    ``hallucinated`` and ``recoverable`` truth. Critiques have boolean
    ``accepted``. Missing keys represent incomplete fixture evidence.
    """

    def __init__(self, proposals: Mapping[tuple[int, int, int, int], Mapping[str, Any]],
                 critiques: Mapping[tuple[int, int, int], Mapping[str, Any]]):
        self.proposals = {key: dict(value) for key, value in proposals.items()}
        self.critiques = {key: dict(value) for key, value in critiques.items()}

    def proposal(self, key: tuple[int, int, int, int]) -> dict[str, Any]:
        return self._read(self.proposals, key, 'parsed', ('hallucinated', 'recoverable'))

    def critique(self, key: tuple[int, int, int]) -> dict[str, Any]:
        return self._read(self.critiques, key, 'accepted', ())

    @staticmethod
    def _read(records: Mapping, key: tuple, required: str, optional: tuple[str, ...]) -> dict[str, Any]:
        if key not in records:
            raise FixtureExhausted('script has no response for requested call')
        response = records[key]
        if type(response.get(required)) is not bool or any(
            name in response and type(response[name]) is not bool for name in optional
        ):
            raise ValueError('invalid scripted response')
        return dict(response)


def _rate(values: list[bool | None]) -> dict[str, Any]:
    known = [value for value in values if value is not None]
    positive = sum(known)
    return {'positive': positive, 'labeled': len(known), 'missing': len(values) - len(known),
            'rate': positive / len(known) if known else None}


def _metrics(outcomes: list[dict[str, Any]], requested: int) -> dict[str, Any]:
    parsed = [o for o in outcomes if o.get('parsed') is True]
    accepted = sum(o['status'] == 'accepted' for o in outcomes)
    rejections = sum(o['status'] == 'rejected' for o in outcomes)
    pending_decisions = sum(o.get('parsed') is True and o['status'] == 'incomplete'
                            for o in outcomes)
    completed_parse_failures = sum(o['status'] == 'parse_failed' for o in outcomes)
    incomplete_unparsed_slots = sum(o.get('parsed') is not True and o['status'] == 'incomplete'
                                    for o in outcomes)
    slots_without_outcome = requested - len(outcomes)
    decided = [o for o in parsed if o.get('critique_accepted') is not None]
    hallucination = [o.get('hallucinated') for o in parsed]
    pruning = [None if o.get('recoverable') is None else
               o['recoverable'] and not o['critique_accepted'] for o in decided]
    return {
        'stages': {'requested': requested, 'parsed': len(parsed), 'accepted': accepted},
        'gaps': {'requested_to_parsed': requested - len(parsed),
                 'parsed_to_accepted': len(parsed) - accepted,
                 'requested_to_accepted': requested - accepted},
        'gap_breakdown': {
            'requested_to_parsed': {
                'completed_parse_failures': completed_parse_failures,
                'incomplete_unparsed_slots': incomplete_unparsed_slots,
                'slots_without_outcome': slots_without_outcome,
            },
            'parsed_to_accepted': {
                'rejections': rejections,
                'pending_decisions': pending_decisions,
            },
        },
        'hallucination': _rate(hallucination), 'over_pruning': _rate(pruning),
    }


def _run_cell(spec: SweepSpec, backend: ScriptedBackend, proposals: int, retries: int,
              critique: bool, seed: int) -> dict[str, Any]:
    outcomes: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    counts = {'proposal': 0, 'retry': 0, 'critique': 0}
    reason = None

    def call(kind: str, key: tuple) -> dict[str, Any]:
        if len(calls) >= spec.call_budget:
            raise BudgetExhausted
        counts[kind] += 1
        record: dict[str, Any] = {'kind': kind, 'key': key}
        calls.append(record)  # Failed requests consume allowance too.
        try:
            response = backend.critique(key) if kind == 'critique' else backend.proposal(key)
        except Exception as exc:
            record['error'] = type(exc).__name__
            raise
        record['response'] = response
        return response

    for generation, slot in product(range(spec.generations), range(proposals)):
        outcome: dict[str, Any] = {'generation': generation, 'proposal': slot,
                                   'status': 'incomplete', 'parsed': False}
        outcomes.append(outcome)
        try:
            for attempt in range(retries + 1):
                response = call('proposal' if attempt == 0 else 'retry',
                                (seed, generation, slot, attempt))
                if response['parsed']:
                    outcome.update({k: response[k] for k in ('parsed', 'hallucinated', 'recoverable')
                                    if k in response})
                    break
            else:
                outcome['status'] = 'parse_failed'
                continue
            if critique:
                decision = call('critique', (seed, generation, slot))['accepted']
                outcome['critique_accepted'] = decision
            else:
                decision = True
            outcome['status'] = 'accepted' if decision else 'rejected'
        except BudgetExhausted:
            reason = 'budget_exhausted'
            break
        except FixtureExhausted:
            reason = 'fixture_exhausted'
            break
        except Exception:
            reason = 'backend_error'
            break
    requested = spec.generations * proposals
    return {'proposals_per_generation': proposals, 'llm_max_retries': retries,
            'critique_enabled': critique, 'seed': seed, 'call_budget': spec.call_budget,
            'calls_used': len(calls), 'call_counts': counts, 'calls': calls,
            'complete': reason is None, 'reason': reason, 'outcomes': outcomes,
            'metrics': _metrics(outcomes, requested)}


def run_sweep(spec: SweepSpec, backend: ScriptedBackend) -> dict[str, Any]:
    """Run every grid cell, retaining partial cells and per-call evidence."""
    cells = [_run_cell(spec, backend, p, r, c, seed)
             for p, r, c, seed in product(spec.proposals, spec.retries, spec.critiques, spec.seeds)]
    return {'kind': 'granularity_sweep_report_v1', 'cells': cells,
            'live_model_verified': False, 'source_parity_verified': False,
            'experiments_run_live': False}
