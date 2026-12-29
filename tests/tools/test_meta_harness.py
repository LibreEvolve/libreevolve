import json
import sys

import pytest

from libreevolve.core.prompt import DEFAULT_TEMPLATE
from libreevolve.tools.meta_harness import (
    HarnessCandidate, ScheduledEvaluation, TrialResult, run_meta_harness,
)


def candidates():
    return [HarnessCandidate(DEFAULT_TEMPLATE),
            HarnessCandidate('Try a pair.\n' + DEFAULT_TEMPLATE,
                             config_overrides={'num_inspirations': 2},
                             mutation_policy={'mutation_mode': 'full'})]


@pytest.mark.parametrize('field', ['config_overrides', 'mutation_policy'])
@pytest.mark.parametrize('key', ['max_evaluations', 'max_llm_calls', 'eval_timeout_sec'])
def test_rejects_candidate_budget_or_evaluator_overrides(field, key):
    with pytest.raises(ValueError, match='forbidden'):
        HarnessCandidate(DEFAULT_TEMPLATE, **{field: {key: 999}})


def test_scripted_multi_task_search_only_tests_the_training_winner(tmp_path):
    first, second = candidates()
    base = {'run_id': 'offline', 'max_evaluations': 1, 'max_llm_calls': 1,
            'compute_budget': {'enabled': True}}
    held = ['transfer', 'other']
    calls = []

    def fake_llm(template: str, seed: int) -> int:
        return seed + (2 if template.startswith('Try a pair.') else 1)

    def evaluate(row: ScheduledEvaluation) -> TrialResult:
        cfg = row.config
        assert cfg.max_evaluations == cfg.max_llm_calls == 1
        assert cfg.compute_budget['budget_id'] == cfg.run_id
        assert cfg.seed == row.seed
        if row.candidate_id == second.identity:
            assert cfg.num_inspirations == 2 and cfg.mutation_mode == 'full'
        calls.append((row.candidate_id, row.task_id, row.seed, cfg.run_id))
        prediction = fake_llm(cfg.prompt_variants[0], cfg.seed)
        # The first candidate wins one task, but the second wins on average.
        target = {'a': 1, 'b': 2, 'transfer': 1, 'other': 1}[row.task_id]
        reward = {'a': 1, 'b': 3, 'transfer': 100, 'other': 100}[row.task_id]
        score = reward if prediction == cfg.seed + target else 0
        # Neither shared inputs nor this trial's config may change the winner's schedule.
        held.clear()
        base['max_evaluations'] = cfg.max_evaluations = 999
        return TrialResult(score, 1, 1)

    report = run_meta_harness([first, second], base_config=base, training_tasks=['a', 'b'],
                              held_out_tasks=held, seeds=[7, 8], evaluate=evaluate,
                              output_dir=tmp_path / 'out', max_trials=12)
    text = (tmp_path / 'out' / 'meta_harness_report.json').read_text(encoding='utf-8')
    assert json.loads(text) == report
    assert 'Try a pair.' not in text and 'backends' not in text
    assert report['kind'] == 'meta_harness_report_v1'
    assert report['evidence'] == 'offline_fixture'
    assert report['max_trials'] == 12
    assert report['max_llm_calls'] == report['max_evaluations'] == 1
    assert report['winner_id'] == second.identity
    assert report['training_means'] == {first.identity: 0.5, second.identity: 1.5}
    assert [call[:3] for call in calls] == [
        (c.identity, task, seed) for c in (first, second) for task in ('a', 'b') for seed in (7, 8)
    ] + [(second.identity, task, seed) for task in ('transfer', 'other') for seed in (7, 8)]
    trace = report['trace']
    assert [(r['candidate_id'], r['task_id'], r['seed'], r['run_id']) for r in trace] == calls
    assert [r['split'] for r in trace] == ['training'] * 8 + ['held_out'] * 4
    assert [r['score'] for r in trace[8:]] == [0] * 4
    assert all(r['llm_calls'] == r['evaluations'] == 1 for r in trace)
    assert len({r['run_id'] for r in trace}) == len({r['config_sha256'] for r in trace}) == 12


def run_small(path, evaluate, **kwargs):
    return run_meta_harness(candidates(), base_config={'run_id': 'repeatable'},
                            training_tasks=['train'], held_out_tasks=['test'], seeds=[1],
                            evaluate=evaluate, output_dir=path, **kwargs)


def test_repeatable_ties_and_no_report_overwrite(tmp_path):
    def tie(row):
        return TrialResult(1, 1, 1)

    report = run_small(tmp_path, tie)
    assert report['winner_id'] == candidates()[0].identity
    assert run_small(tmp_path / 'again', tie) == report
    with pytest.raises(FileExistsError):
        run_small(tmp_path, lambda _: pytest.fail('report already exists'))


def test_selection_uses_all_scores_without_overflow_or_rounding_tie(tmp_path):
    first, second = candidates()

    def evaluate(row):
        if row.seed == 0:
            return TrialResult(int(row.candidate_id == second.identity), 1, 1)
        return TrialResult(sys.float_info.max, 1, 1)

    report = run_meta_harness([first, second], base_config={}, training_tasks=['train'],
                              held_out_tasks=['test'], seeds=[0, 1, 2], evaluate=evaluate,
                              output_dir=tmp_path)
    assert report['winner_id'] == second.identity


@pytest.mark.parametrize('limit', [None, True, 0, 2])
def test_preflight_counts_held_out_trials_before_first_callback(tmp_path, limit):
    with pytest.raises(ValueError, match='max_trials'):
        run_small(tmp_path, lambda _: pytest.fail('should not start'), max_trials=limit)


@pytest.mark.parametrize('train,held', [('same', 'same'), ('\U00010000', '\ud800\udc00')])
def test_overlapping_task_identities_rejected_before_trial(tmp_path, train, held):
    with pytest.raises(ValueError):
        run_meta_harness(candidates(), base_config={}, training_tasks=[train],
                         held_out_tasks=[held], seeds=[1], output_dir=tmp_path,
                         evaluate=lambda _: pytest.fail('should not start'))


@pytest.mark.parametrize('bad', [(float('nan'), 1, 1), (float('inf'), 1, 1), (True, 1, 1),
                                 (2, -1, 1), (2, 1, True), (2, 999, 1), (2, 1, 999),
                                 (2, 1, 2), (2, 2, 1)])
def test_invalid_or_unmatched_trial_aborts_before_held_out(tmp_path, bad):
    seen = []

    def evaluate(row):
        seen.append(row.task_id)
        return TrialResult(1, 1, 1) if len(seen) == 1 else TrialResult(*bad)

    with pytest.raises(ValueError):
        run_small(tmp_path, evaluate)
    assert seen == ['train', 'train']
    assert not (tmp_path / 'meta_harness_report.json').exists()


@pytest.mark.parametrize('task', ['train', 'test'])
def test_overspend_rejected_even_without_another_trial_for_comparison(tmp_path, task):
    def evaluate(row):
        return TrialResult(1, 1, 999 if row.task_id == task else 1)

    with pytest.raises(ValueError, match='exceeds shared limits'):
        run_small(tmp_path, evaluate)
    assert not (tmp_path / 'meta_harness_report.json').exists()


def test_held_out_cancellation_propagates_without_publishing(tmp_path):
    def evaluate(row):
        if row.task_id == 'test':
            raise KeyboardInterrupt('cancelled')
        return TrialResult(1, 1, 1)

    with pytest.raises(KeyboardInterrupt, match='cancelled'):
        run_small(tmp_path, evaluate)
    assert not (tmp_path / 'meta_harness_report.json').exists()
