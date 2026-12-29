"""Offline tests using callbacks that inspect synthetic source, never execute it."""
import ast
import json
import random

import pytest

from libreevolve.core.config import Config
from libreevolve.tools.evaluator_equivalence import Probe, _same_tree, compare_evaluators


def oracle(source, cases, seed):
    return float(int(source.split('=')[1].split()[0]) + sum(cases))


def probes():
    return [Probe(str(i), f'"""Sample."""\nvalue = {i}\n', (1, 2, 3)) for i in range(3)]


def test_consistent_oracle_and_seeded_local_randomness():
    state = random.getstate()
    report = compare_evaluators(oracle, oracle, probes(), seed=17)
    assert random.getstate() == state
    assert report == compare_evaluators(oracle, oracle, probes(), seed=17)
    assert report['schema'] == 'libreevolve.evaluator_equivalence_report.v1'
    assert report['rank']['kendall_tau_b'] == 1.0
    assert report['rank']['inversions'] == []
    assert all(c['status'] == 'pass' for c in report['checks'])
    json.dumps(report, allow_nan=False)


def test_order_sensitive_and_flaky_validators_are_detected():
    def order_sensitive(source, cases, seed):
        return oracle(source, cases, seed) + cases[0]

    count = iter(range(100))
    def flaky(source, cases, seed):
        return float(next(count))

    report = compare_evaluators(order_sensitive, flaky, probes(), seed=9)
    assert any(c['evaluator'] == 'proxy' and c['transformation'] == 'case_order'
               and c['status'] == 'changed' for c in report['checks'])
    assert any(c['evaluator'] == 'reference' and c['transformation'] == 'repeat'
               and c['status'] == 'changed' for c in report['checks'])


def test_inversions_ties_and_missing_results():
    report = compare_evaluators(lambda s, c, seed: -oracle(s, c, seed), oracle, probes(), seed=4)
    assert report['rank']['kendall_tau_b'] == -1.0
    assert len(report['rank']['inversions']) == 3
    assert report['rank']['inversions'][0]['probes'] == ['0', '1']
    constant = compare_evaluators(lambda *args: 1, oracle, probes(), seed=4)
    assert constant['rank']['spearman_rho'] is None
    assert constant['rank']['kendall_tau_b'] is None
    assert constant['rank']['proxy_ties'] == 3
    missing = compare_evaluators(lambda s, c, seed: None if '1' in s else oracle(s, c, seed), oracle, probes(), seed=4)
    assert missing['rank']['comparable_probes'] == 2
    assert missing['rank']['kendall_tau_b'] == 1.0
    assert missing['rank']['spearman_rho'] == 1.0
    assert any(c['status'] == 'evaluation_failed' for c in missing['checks'])


def test_seed_and_perturbations_expose_one_proxy_inversion():
    items = [Probe(name, f'value = {i}\n', (1, 2, 3))
             for i, name in enumerate(('seed', 'small', 'medium', 'large'))]

    def proxy(source, cases, seed):
        value = int(source.split('=')[1].split()[0])
        return (0, 2, 1, 3)[value] + sum(cases)

    rank = compare_evaluators(proxy, oracle, items, seed=7)['rank']
    assert rank['spearman_rho'] == pytest.approx(0.8)
    assert rank['kendall_tau_b'] == pytest.approx(2 / 3)
    assert rank['inversions'] == [{'probes': ['small', 'medium'],
                                   'proxy_scores': [8, 7], 'reference_scores': [7, 8]}]


def test_failure_is_not_reported_as_changed_score():
    def failing(source, cases, seed):
        if '# harmless' in source:
            raise ValueError('failure')
        return oracle(source, cases, seed)
    report = compare_evaluators(failing, oracle, probes(), seed=1)
    assert all(c['status'] == 'evaluation_failed' for c in report['checks']
               if c['evaluator'] == 'proxy' and c['transformation'] == 'comment')


def test_invalid_inputs_are_rejected_before_callbacks():
    calls = []
    def callback(*args):
        calls.append(args)
        return 0
    with pytest.raises(ValueError):
        compare_evaluators(callback, callback, [Probe('bad', 'invalid (', (1, 2))], seed=1)
    with pytest.raises(ValueError):
        compare_evaluators(callback, callback, [Probe('same', 'x=1\n', (1, 2))] * 2, seed=1)
    assert calls == []


@pytest.mark.parametrize('expression', [
    pytest.param('0x' + 'f' * 3600, id='large-hex-literal'),
    pytest.param('+'.join(['1'] * 1200), id='deep-expression'),
])
def test_valid_probe_trees_do_not_require_string_conversion(expression):
    probe = Probe('valid', f'x={expression}\n', (1, 2))
    report = compare_evaluators(lambda *args: 1, lambda *args: 2, [probe], seed=1)

    baseline = report['baselines'][0]
    assert baseline['proxy']['score'] == 1
    assert baseline['reference']['score'] == 2
    for label in ('proxy', 'reference'):
        checks = {c['transformation']: c['status'] for c in report['checks']
                  if c['evaluator'] == label}
        assert checks['line_endings'] == checks['comment'] == 'pass'
    json.dumps(report, allow_nan=False)


def test_tree_comparison_ignores_locations_but_preserves_types_values_and_order():
    original = ast.parse('x = [1, 2]')
    assert _same_tree('\n# comment\nx=[1,2]', original)
    assert not _same_tree('x = (1, 2)', original)
    assert not _same_tree('x = [True, 2]', original)
    assert not _same_tree('x = [2, 1]', original)
    assert not _same_tree('x = [1, 2, 3]', original)


def test_unavailable_permutation_and_invalid_scores():
    report = compare_evaluators(lambda *args: float('nan'), oracle,
                                [Probe('only', 'x=1\n', (1, 1))], seed=1)
    assert report['rank']['kendall_tau_b'] is None
    assert any(c['status'] == 'skipped' and c['transformation'] == 'case_order'
               for c in report['checks'])
    assert any(c['status'] == 'evaluation_failed' for c in report['checks'])


def test_transformation_assumptions_and_partial_ties():
    # Python normalizes physical line endings even inside a triple-quoted literal.
    source = 'value = """a\r\nb"""\r\n'
    report = compare_evaluators(lambda *args: 1, lambda *args: 1,
                                [Probe('literal', source, (2, 1))], seed=3)
    assert all(c['status'] == 'pass' for c in report['checks']
               if c['transformation'] == 'line_endings')
    tied = compare_evaluators(lambda s, c, seed: min(oracle(s, c, seed), 7),
                              oracle, probes(), seed=2)
    assert tied['rank']['proxy_ties'] == 1
    assert tied['rank']['spearman_rho'] == pytest.approx(3 ** 0.5 / 2)
    assert tied['rank']['kendall_tau_b'] == pytest.approx(2 / (6 ** 0.5))


def test_callbacks_receive_same_seed_for_all_variants():
    seen = []
    def seeded(source, cases, seed):
        seen.append(seed)
        return random.Random(seed).random()
    config = Config(seed=123)
    report = compare_evaluators(seeded, seeded, probes(), seed=config.seed)
    assert set(seen) == {report['seed']} == {config.seed}
    assert all(c['status'] == 'pass' for c in report['checks'])


@pytest.mark.parametrize('source', ['x=1\r\n', 'x=1\r', 'x=1\n', 'x=1\r\ny=2'])
def test_line_endings_are_isolated_from_comments(source):
    def carriage_return(source, cases, seed):
        return int('\r' in source)

    report = compare_evaluators(carriage_return, carriage_return,
                                [Probe('newline', source, (1, 2))], seed=1)
    checks = {c['transformation']: c['status'] for c in report['checks']
              if c['evaluator'] == 'proxy'}
    assert checks == {'repeat': 'pass', 'line_endings': 'changed',
                      'comment': 'pass', 'docstring': 'skipped', 'case_order': 'pass'}


@pytest.mark.parametrize('prefix', ['', 'def example():\r\n    ', 'class Example:\n    '])
def test_docstring_spelling_preserves_value_line_endings_and_assertions(prefix):
    literal = '"""First line\r\ncafé"""'
    source = prefix + '(' + literal + ')\nassert "café"\r\n'
    expected = source.replace(literal, literal + " ''")

    def spelling_sensitive(text, cases, seed):
        return int(text == expected)

    def invariant(text, cases, seed):
        tree = ast.parse(text)
        return int(ast.get_docstring(tree.body[0] if prefix else tree) == 'First line\ncafé')

    report = compare_evaluators(spelling_sensitive, invariant,
                                [Probe('doc', source, (1, 2))], seed=5)
    checks = [c for c in report['checks'] if c['transformation'] == 'docstring']
    assert [c['status'] for c in checks] == ['changed', 'pass']
    assert [c['result']['score'] for c in checks] == [1, 1]


def test_string_literals_in_assignments_and_assertions_are_not_docstrings():
    source = 'message = "sample"\nassert message == "sample"\n'
    report = compare_evaluators(lambda *args: 1, lambda *args: 1,
                                [Probe('literal', source, (1, 2))], seed=2)
    checks = [c for c in report['checks'] if c['transformation'] == 'docstring']
    assert [c['status'] for c in checks] == ['skipped', 'skipped']
    assert all(c['result'] is None for c in checks)


def test_large_integer_scores_preserve_inversions_and_changes():
    large = 2 ** 53
    probes = [Probe('low', 'x=0\n', (1,)), Probe('high', 'x=1\n', (1,))]

    def proxy(source, cases, seed):
        return large + int('x=1' in source) + int('# harmless' in source)

    report = compare_evaluators(proxy, lambda s, c, seed: int('x=0' in s),
                                probes, seed=1)
    assert report['rank']['kendall_tau_b'] == -1.0
    assert report['rank']['spearman_rho'] == -1.0
    assert report['rank']['inversions'][0]['proxy_scores'] == [large, large + 1]
    assert all(c['status'] == 'changed' for c in report['checks']
               if c['evaluator'] == 'proxy' and c['transformation'] == 'comment')

    huge = 10 ** 400
    result = compare_evaluators(lambda *args: huge, lambda *args: 0, probes, seed=1)
    assert result['baselines'][0]['proxy']['score'] == huge


@pytest.mark.parametrize('numpy_side', ['proxy', 'reference'])
def test_numpy_float_scores_are_normalized_for_ranking(numpy_side):
    import numpy as np

    items = [Probe('low', 'x=1', (1, 2)), Probe('high', 'x=2', (2, 3))]
    numpy_score = lambda source, cases, seed: np.mean(cases)
    integer_score = lambda source, cases, seed: sum(cases)
    callbacks = (numpy_score, integer_score) if numpy_side == 'proxy' else (integer_score, numpy_score)
    report = compare_evaluators(*callbacks, items, seed=1)
    assert report['rank']['kendall_tau_b'] == 1.0
    assert type(report['baselines'][0][numpy_side]['score']) is float
    json.dumps(report, allow_nan=False)


@pytest.mark.parametrize('source', ['x=1', 'x=1\ny=2', 'x=1\r\ny=2', 'x=1\n', 'x=1\r'])
def test_comment_variant_preserves_final_newline(source):
    def final_newline(text, cases, seed):
        return int(text.endswith(('\r', '\n')))

    report = compare_evaluators(final_newline, final_newline,
                                [Probe('newline', source, (1, 2))], seed=1)
    comments = [c for c in report['checks'] if c['transformation'] == 'comment']
    assert all(c['status'] == 'pass' for c in comments)


@pytest.mark.parametrize('source', ['x=1\ny=2\r\n', 'x=1\r\ny=2\n', 'x=1\ny=2\r'])
def test_comment_preserves_mixed_line_endings(source):
    def final_crlf(text, cases, seed):
        return int(text.endswith('\r\n'))

    def newline_sequence(text, cases, seed):
        return int([c for c in text if c in '\r\n'] == [c for c in source if c in '\r\n'])

    report = compare_evaluators(final_crlf, newline_sequence,
                                [Probe('mixed', source, (1, 2))], seed=1)
    comments = [c['status'] for c in report['checks'] if c['transformation'] == 'comment']
    assert comments == ['pass', 'pass']


def test_oversized_integers_are_rejected_or_reported_before_json_serialization():
    huge = 10 ** 5000
    items = [Probe('one', 'x=1', (1, 2))]
    calls = []
    def callback(*args):
        calls.append(args)
        return huge

    for seed in (huge, -huge):
        with pytest.raises(ValueError):
            compare_evaluators(callback, callback, items, seed=seed)
    assert not calls
    for score in (huge, -huge):
        report = compare_evaluators(lambda *args: score, lambda *args: 0, items, seed=1)
        assert report['baselines'][0]['proxy'] == {
            'status': 'failed', 'score': None, 'reason': 'missing_or_invalid_score'}
        json.dumps(report, allow_nan=False)


def test_integer_report_range_boundary():
    limit = 10 ** 640 - 1
    items = [Probe('one', 'x=1', (1, 2))]
    for value in (limit, -limit):
        report = compare_evaluators(lambda *args: value, lambda *args: 0,
                                    items, seed=value)
        assert report['baselines'][0]['proxy']['score'] == value
        json.dumps(report, allow_nan=False)
    for value in (limit + 1, -limit - 1):
        with pytest.raises(ValueError):
            compare_evaluators(lambda *args: 0, lambda *args: 0, items, seed=value)
        report = compare_evaluators(lambda *args: value, lambda *args: 0,
                                    items, seed=0)
        assert report['baselines'][0]['proxy']['status'] == 'failed'
