import json

import pytest

from libreevolve.core import diff as engine


def patch(search, replacement):
    return f'<<<SEARCH\n{search}\n===\n{replacement}\n>>>REPLACE'


def test_second_hunk_uses_intermediate_lines_and_fails_atomically():
    code = 'first = 1\nheader\nanswer = calculate(value)\nreturn answer\n'
    changes = patch('first = 1', 'first = 2\ninserted = True') + '\n' + patch(
        'answer = calculate(vaule)\nreturn answer', 'return 0'
    )
    result = engine.apply_diff_detailed(code, changes)
    assert result.error == 'search_not_found'
    assert result.code == code
    match = result.diagnostics['closest_match']
    assert (match['hunk_index'], match['best_line_start'], match['best_line_end']) == (1, 3, 5)
    assert 0 < match['similarity'] < 1
    assert '-answer = calculate(vaule)' in match['unified_diff']
    assert '+answer = calculate(value)' in match['unified_diff']
    json.dumps(result.diagnostics)


def test_ties_choose_earliest_window_and_crlf_is_normalized():
    result = engine.apply_diff_detailed(
        'value = compute(1)\r\nother\r\nvalue = compute(1)\r\n',
        patch('value = compute(2)', 'done'),
    )
    match = result.diagnostics['closest_match']
    assert (match['best_line_start'], match['best_line_end']) == (0, 1)
    assert '\r' not in match['unified_diff']


def test_secrets_redacted_before_diff_and_private_key_excerpt_omitted():
    result = engine.apply_diff_detailed(
        'token = "fake-sensitive-value"\nreturn good\n',
        patch('token = "another-sensitive-value"\nreturn bad', 'done'),
    )
    diagnostic = json.dumps(result.diagnostics)
    assert 'fake-sensitive-value' not in diagnostic
    assert 'another-sensitive-value' not in diagnostic
    assert '[REDACTED]' in diagnostic
    result = engine.apply_diff_detailed(
        '-----BEGIN ' + 'PRIVATE KEY-----\nfake-private-material\n-----END ' + 'PRIVATE KEY-----\n',
        patch('fake-private-materiel', 'done'),
    )
    assert 'fake-private-material' not in json.dumps(result.diagnostics)
    assert not result.diagnostics['closest_match'].get('unified_diff')


def test_budget_exhaustion_skips_matcher(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('matcher must not run')
    monkeypatch.setattr(engine, '_CLOSEST_MAX_COMPARISONS', 1)
    monkeypatch.setattr(engine, 'SequenceMatcher', forbidden)
    result = engine.apply_diff_detailed('first\nsecond\n', patch('third', 'done'))
    assert result.error == 'search_not_found'
    assert 'closest_match' not in result.diagnostics


def test_size_limit_skips_matcher(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('matcher must not run')
    monkeypatch.setattr(engine, 'SequenceMatcher', forbidden)
    result = engine.apply_diff_detailed('x' * (engine._CLOSEST_MAX_INPUT_CHARS + 1), patch('missing', 'done'))
    assert result.error == 'search_not_found'
    assert result.diagnostics == {}


@pytest.mark.parametrize('code,search,replacement,error', [
    ('x = 1', 'x = 1', 'x = 2', None),
    ('x\nx', 'x', 'y', 'ambiguous_search_match'),
    ('x', 'x', 'x', 'no_valid_changes'),
])
def test_diagnostics_do_not_change_other_outcomes(code, search, replacement, error):
    result = engine.apply_diff_detailed(code, patch(search, replacement))
    assert result.error == error
    assert result.diagnostics == {}


def test_fuzzy_failure_reports_diagnostic_without_changing_fuzzy_outcome():
    code = 'result = calculate(value)\n'
    result = engine.apply_diff_detailed(
        code, patch('result = calculate(vaule)', 'result = 0'),
        fuzzy=engine.FuzzyMatchPolicy(),
    )
    assert result.code == code
    assert result.error == 'search_not_found'
    assert result.blocks[0].fuzzy_outcome == 'no_match'
    assert result.diagnostics['closest_match']['best_line_start'] == 0


def test_fuzzy_budget_failure_has_no_closest_diagnostic():
    code = 'result = calculate(value)\nsecond = calculate(value)\n'
    result = engine.apply_diff_detailed(
        code, patch('result = calculate(value) ', 'result = 0'),
        fuzzy=engine.FuzzyMatchPolicy(max_line_comparisons=1),
    )
    assert result.code == code
    assert result.error == engine.FUZZY_MATCH_BOUNDS_EXCEEDED
    assert result.diagnostics == {}
