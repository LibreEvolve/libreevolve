"""Offline fixture tests for the bounded granularity sweep."""
from pathlib import Path

import pytest

from libreevolve.tools.granularity_sweep import ScriptedBackend, SweepSpec, run_sweep


def spec(**changes):
    values = dict(proposals=(1,), retries=(0,), critiques=(False,), seeds=(7,),
                  generations=1, call_budget=4)
    values.update(changes)
    return SweepSpec(**values)


def assert_gap_breakdowns(metrics):
    breakdown = metrics['gap_breakdown']
    assert sum(breakdown['requested_to_parsed'].values()) == metrics['gaps']['requested_to_parsed']
    assert sum(breakdown['parsed_to_accepted'].values()) == metrics['gaps']['parsed_to_accepted']


def test_roadmap_lists_sweep_as_available_offline():
    roadmap = (Path(__file__).resolve().parents[2] / 'docs/roadmap.md').read_text(encoding='utf-8')
    section = roadmap.partition('### 10. Observability & Provenance')[2].partition('\n##')[0]
    assert any(
        entry.startswith('Available today:') and 'tools/granularity_sweep.py' in entry
        and 'offline' in entry and 'scripted' in entry
        for entry in section.split('\n- ')
    )


def test_matched_seeds_and_reproducibility():
    fixture = {(s, 0, 0, 0): {'parsed': True} for s in (2, 7)}
    config = spec(proposals=(1, 2), retries=(0, 1), critiques=(False, True),
                  seeds=(2, 7), call_budget=8)
    a = run_sweep(config, ScriptedBackend(fixture, {}))
    assert a == run_sweep(config, ScriptedBackend(fixture, {}))
    assert len(a['cells']) == 16
    assert {c['seed'] for c in a['cells']} == {2, 7}
    assert all(c['calls_used'] <= 8 for c in a['cells'])
    assert any(not c['complete'] for c in a['cells'])


def test_retry_budget_exhaustion_records_partial_and_no_extra_calls():
    backend = ScriptedBackend({(7, 0, 0, 0): {'parsed': False},
                               (7, 0, 0, 1): {'parsed': False}}, {})
    cell = run_sweep(spec(retries=(3,), call_budget=2), backend)['cells'][0]
    assert cell['calls_used'] == 2
    assert cell['call_counts'] == {'proposal': 1, 'retry': 1, 'critique': 0}
    assert cell['complete'] is False and cell['reason'] == 'budget_exhausted'
    assert cell['outcomes'][0]['status'] == 'incomplete'
    assert_gap_breakdowns(cell['metrics'])
    assert cell['metrics']['gap_breakdown']['requested_to_parsed'] == {
        'completed_parse_failures': 0, 'incomplete_unparsed_slots': 1, 'slots_without_outcome': 0}


def test_critique_consumes_last_call():
    backend = ScriptedBackend({(7, 0, 0, 0): {'parsed': True}},
                              {(7, 0, 0): {'accepted': True}})
    cell = run_sweep(spec(proposals=(2,), critiques=(True,), call_budget=2), backend)['cells'][0]
    assert cell['calls_used'] == 2 and cell['call_counts']['critique'] == 1
    assert not cell['complete'] and cell['reason'] == 'budget_exhausted'
    assert [x['status'] for x in cell['outcomes']] == ['accepted', 'incomplete']


def test_truth_labels_and_stage_attrition_are_measured():
    proposals = {(7, 0, i, 0): {'parsed': True, **truth} for i, truth in enumerate([
        {'hallucinated': True, 'recoverable': True},
        {'hallucinated': False, 'recoverable': True},
        {'hallucinated': False, 'recoverable': False},
        {},
    ])}
    critiques = {(7, 0, i): {'accepted': i == 1} for i in range(4)}
    cell = run_sweep(spec(proposals=(4,), critiques=(True,), call_budget=8),
                     ScriptedBackend(proposals, critiques))['cells'][0]
    assert cell['complete']
    metrics = cell['metrics']
    assert metrics['stages'] == {'requested': 4, 'parsed': 4, 'accepted': 1}
    assert metrics['gaps'] == {'requested_to_parsed': 0, 'parsed_to_accepted': 3,
                               'requested_to_accepted': 3}
    assert metrics['hallucination'] == {'positive': 1, 'labeled': 3, 'missing': 1, 'rate': 1 / 3}
    assert metrics['over_pruning'] == {'positive': 1, 'labeled': 3, 'missing': 1, 'rate': 1 / 3}
    assert_gap_breakdowns(metrics)
    assert metrics['gap_breakdown']['requested_to_parsed'] == {
        'completed_parse_failures': 0, 'incomplete_unparsed_slots': 0, 'slots_without_outcome': 0}
    assert metrics['gap_breakdown']['parsed_to_accepted'] == {
        'rejections': 3, 'pending_decisions': 0}


def test_missing_fixture_and_backend_error_are_incomplete_and_counted():
    cell = run_sweep(spec(), ScriptedBackend({}, {}))['cells'][0]
    assert not cell['complete'] and cell['reason'] == 'fixture_exhausted'
    assert cell['calls_used'] == 1
    assert cell['metrics']['hallucination']['rate'] is None
    assert_gap_breakdowns(cell['metrics'])
    assert cell['metrics']['gap_breakdown']['requested_to_parsed'] == {
        'completed_parse_failures': 0, 'incomplete_unparsed_slots': 1, 'slots_without_outcome': 0}


@pytest.mark.parametrize('changes', [dict(call_budget=0), dict(seeds=()), dict(retries=(-1,)),
                                     dict(proposals=(True,)), dict(critiques=(1,)),
                                     dict(seeds=(1, 1)), dict(generations=0)])
def test_invalid_specs_are_rejected(changes):
    with pytest.raises(ValueError):
        spec(**changes)


def test_aggregate_call_limit_rejects_large_grid_before_execution():
    with pytest.raises(ValueError, match='aggregate offline limits'):
        spec(proposals=(10000,), retries=tuple(range(10000)), call_budget=10000)


def test_aggregate_outcome_limit_accounts_for_incomplete_slots():
    grid = dict(retries=tuple(range(1000)), seeds=tuple(range(10)), call_budget=10)
    spec(proposals=(10,), **grid)  # Exactly 100,000 calls and outcomes.
    with pytest.raises(ValueError, match='aggregate offline limits'):
        spec(proposals=(11,), **grid)  # One extra incomplete outcome per cell.


def test_failed_parse_without_retry_completes_slot():
    backend = ScriptedBackend({(7, 0, 0, 0): {'parsed': False}}, {})
    cell = run_sweep(spec(), backend)['cells'][0]
    assert cell['complete'] and cell['outcomes'][0]['status'] == 'parse_failed'
    assert cell['calls_used'] == 1
    assert cell['metrics']['gaps']['requested_to_parsed'] == 1
    assert_gap_breakdowns(cell['metrics'])
    assert cell['metrics']['gap_breakdown']['requested_to_parsed'] == {
        'completed_parse_failures': 1, 'incomplete_unparsed_slots': 0, 'slots_without_outcome': 0}


def test_gap_breakdown_counts_rejection_pending_and_slots_without_outcomes():
    proposals = {
        (7, 0, 0, 0): {'parsed': True, 'recoverable': True},
        (7, 0, 1, 0): {'parsed': True},
    }
    critiques = {(7, 0, 0): {'accepted': False}}
    cell = run_sweep(spec(proposals=(4,), critiques=(True,), call_budget=3),
                     ScriptedBackend(proposals, critiques))['cells'][0]
    metrics = cell['metrics']
    assert cell['calls_used'] == 3 and cell['reason'] == 'budget_exhausted'
    assert metrics['gaps'] == {'requested_to_parsed': 2, 'parsed_to_accepted': 2,
                               'requested_to_accepted': 4}
    assert metrics['gap_breakdown'] == {
        'requested_to_parsed': {'completed_parse_failures': 0,
                                'incomplete_unparsed_slots': 0,
                                'slots_without_outcome': 2},
        'parsed_to_accepted': {'rejections': 1, 'pending_decisions': 1},
    }
    assert metrics['over_pruning'] == {'positive': 1, 'labeled': 1, 'missing': 0, 'rate': 1.0}
    assert_gap_breakdowns(metrics)


def test_backend_error_during_critique_is_pending_decision():
    class BrokenCritique(ScriptedBackend):
        def critique(self, key):
            raise RuntimeError('failure')

    backend = BrokenCritique({(7, 0, 0, 0): {'parsed': True}}, {})
    cell = run_sweep(spec(critiques=(True,)), backend)['cells'][0]
    assert cell['reason'] == 'backend_error'
    assert cell['metrics']['gap_breakdown']['parsed_to_accepted'] == {
        'rejections': 0, 'pending_decisions': 1}
    assert_gap_breakdowns(cell['metrics'])


def test_missing_critique_fixture_is_pending_decision():
    backend = ScriptedBackend({(7, 0, 0, 0): {'parsed': True}}, {})
    cell = run_sweep(spec(critiques=(True,)), backend)['cells'][0]
    assert cell['reason'] == 'fixture_exhausted'
    assert cell['metrics']['gap_breakdown']['parsed_to_accepted'] == {
        'rejections': 0, 'pending_decisions': 1}
    assert_gap_breakdowns(cell['metrics'])


def test_backend_failure_counts_call_and_leaves_other_cells():
    class Broken(ScriptedBackend):
        def proposal(self, key):
            raise RuntimeError('failure')

    cells = run_sweep(spec(seeds=(7, 8)), Broken({}, {}))['cells']
    assert len(cells) == 2
    assert all(c['reason'] == 'backend_error' and c['calls_used'] == 1 for c in cells)
    assert all(c['calls'][0]['error'] == 'RuntimeError' for c in cells)
    for cell in cells:
        assert_gap_breakdowns(cell['metrics'])


def test_critique_disabled_does_not_consume_or_infer_pruning():
    backend = ScriptedBackend({(7, 0, 0, 0): {'parsed': True, 'recoverable': True}}, {})
    cell = run_sweep(spec(), backend)['cells'][0]
    assert cell['complete'] and cell['calls_used'] == 1
    assert cell['metrics']['over_pruning']['rate'] is None
    assert cell['metrics']['hallucination']['missing'] == 1
    assert_gap_breakdowns(cell['metrics'])
