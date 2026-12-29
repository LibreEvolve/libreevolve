import json
import math

import pytest

from libreevolve.problems.benchmarks.kernel_shape_matrix import (
    _coverage_summary,
    cases,
    masked_matmul,
    mutants,
    run_matrix,
)


def test_cases_cover_quadrants_and_independent_contraction_remainders():
    sample = cases()
    assert sample == cases()
    assert len({case.id for case in sample}) == len(sample)
    assert {(c.m % c.bm != 0, c.n % c.bn != 0, c.k % c.bk != 0) for c in sample} == {
        (m, n, k) for m in (False, True) for n in (False, True) for k in (False, True)
    }
    for c in sample:
        assert math.isnan(c.a[-1][-1])
        assert math.isnan(c.b[-1][-1])


def test_masked_implementation_and_controls():
    report = run_matrix(masked_matmul)
    assert report['schema'] == 'libreevolve.kernel_shape_matrix_report.v1'
    assert set(report) == {
        'schema', 'backend', 'hardware', 'python', 'implementation', 'passed', 'cases'
    }
    assert report['passed']
    assert len(report['cases']) == 8
    assert all(c['passed'] for c in report['cases'])
    summary = _coverage_summary(report['cases'])
    assert summary['complete_quadrant_coverage']
    assert summary['complete_combination_coverage']
    assert summary['covered_quadrants'] == [
        'even/even', 'even/partial', 'partial/even', 'partial/partial'
    ]
    assert [(item['m'], item['n'], item['k'], item['attempted'], item['passed'])
            for item in summary['combinations']] == [
        (m, n, k, 1, 1)
        for m in ('even', 'partial')
        for n in ('even', 'partial')
        for k in ('even', 'partial')
    ]
    for mutant in mutants().values():
        result = run_matrix(mutant)
        assert not result['passed']
        assert any(not c['passed'] for c in result['cases'])
        json.dumps(result, allow_nan=False)


@pytest.mark.parametrize('output', [[], [[1]], [[float('nan')]], [[float('inf')]]])
def test_wrong_shapes_and_nonfinite_fail_closed(output):
    report = run_matrix(lambda case: output)
    assert not report['passed']
    json.dumps(report, allow_nan=False)


@pytest.mark.parametrize('invalid', [float('nan'), 10**400, -(10**400)])
def test_nonfinite_and_mismatch_and_failure_details_are_bounded(invalid):
    def broken(case):
        return [[invalid if i == 0 and j == 0 else 999.0 for j in range(case.n)] for i in range(case.m)]

    report = run_matrix(broken, max_failures=2)
    for c in report['cases']:
        assert not c['passed']
        assert c['failure_count'] == c['shape'][0] * c['shape'][1]
        assert len(c['failures']) == 2
        assert [failure['reason'] for failure in c['failures']] == ['nonfinite', 'mismatch']
        assert c['failures'][0] == {'reason': 'nonfinite', 'row': 0, 'column': 0}
    json.dumps(report, allow_nan=False)


def test_exceptions_are_reported_and_other_cases_continue():
    report = run_matrix(lambda c: 1 / 0)
    assert len(report['cases']) == 8
    assert all(c['failures'][0]['reason'] == 'candidate_error' for c in report['cases'])


def test_mismatch_reports_coordinates_and_checks_all_valid_cells():
    def changed_last(c):
        output = masked_matmul(c)
        output[-1][-1] += 0.5
        return output

    result = run_matrix(changed_last)
    for case in result['cases']:
        assert case['failure_count'] == 1
        assert case['failures'][0]['reason'] == 'mismatch'
        assert [case['failures'][0]['row'], case['failures'][0]['column']] == [case['shape'][0] - 1, case['shape'][1] - 1]


def test_tail_mutant_only_fails_partial_contractions():
    result = run_matrix(mutants()['dropped_k_tail'])
    summary = _coverage_summary(result['cases'])
    assert summary['complete_quadrant_coverage']
    assert summary['complete_combination_coverage']
    failures = [case for case in result['cases'] if not case['passed']]
    assert len(failures) == 4
    assert all(case['shape'][2] % case['block'][2] != 0 for case in failures)
    for combination in summary['combinations']:
        expected_ids = []
        if combination['k'] == 'partial':
            m = 4 if combination['m'] == 'even' else 5
            n = 6 if combination['n'] == 'even' else 7
            expected_ids = [f'm{m}_n{n}_k5']
        assert combination['failing_case_ids'] == expected_ids


def test_missing_case_keeps_quadrants_but_reports_incomplete_combinations():
    records = [record for record in run_matrix(masked_matmul)['cases']
               if record['id'] != 'm5_n7_k5']
    summary = _coverage_summary(records)
    assert summary['complete_quadrant_coverage']
    assert not summary['complete_combination_coverage']
    assert summary['covered_quadrants'] == [
        'even/even', 'even/partial', 'partial/even', 'partial/partial'
    ]
    assert [(item['m'], item['n'], item['k'])
            for item in summary['combinations'] if item['attempted'] == 0] == [
        ('partial', 'partial', 'partial')
    ]


def test_coverage_summary_is_stable_and_rejects_bad_records():
    records = run_matrix(masked_matmul)['cases']
    assert json.dumps(_coverage_summary(records), sort_keys=True) == json.dumps(
        _coverage_summary(list(reversed(records))), sort_keys=True
    )
    with pytest.raises(ValueError):
        _coverage_summary(records + [records[0]])
    malformed = [dict(records[0], shape=[0, 6, 4])]
    with pytest.raises(ValueError):
        _coverage_summary(malformed)
    malformed = [dict(records[0], block=[2, True, 2])]
    with pytest.raises(ValueError):
        _coverage_summary(malformed)


def test_failure_limit_must_be_positive():
    with pytest.raises(ValueError):
        run_matrix(masked_matmul, max_failures=0)
