import hashlib

import numpy as np
import pytest

from libreevolve.tools.harness_observability import (
    index_trace,
    prepare_edit,
    review_edit,
)


def sha(data):
    return hashlib.sha256(data).hexdigest()


TRACE = (
    b'{"generation":0,"status":"fail","trace":"secret"}\n'
    b'{"generation":0,"status":"fail","trace":"secret"}\n'
    b'{"generation":1,"status":"pass"}\n'
)


def test_tiers_keep_distinct_exact_byte_pointers_and_are_stable():
    digest = index_trace(TRACE)
    assert digest == index_trace(bytes(TRACE))
    assert digest.trace_sha256 == sha(TRACE)
    assert digest.record_count == 3
    assert digest.failure_count == 2
    assert [batch.generation for batch in digest.generations] == [0, 1]
    failures = digest.generations[0].failures
    assert len(failures) == 2
    assert failures[0].sha256 == failures[1].sha256 == sha(TRACE.splitlines(keepends=True)[0])
    assert failures[0].offset == 0
    assert failures[1].offset == failures[0].length
    assert b'secret' not in repr(digest).encode()
    assert digest != index_trace(TRACE.replace(b'secret', b'changed', 1))


def test_lf_delimits_rows_and_pointers_preserve_original_bytes():
    rows = [
        b'{"generation":0,\r"status":"fail"}\n',
        b'{"generation":0,"status":"fail"}\r\n',
        b'{"generation":1,"status":"fail"}',
    ]
    trace = b''.join(rows)
    digest = index_trace(trace)
    assert digest.record_count == digest.failure_count == 3
    failures = [failure for batch in digest.generations for failure in batch.failures]
    offset = 0
    for row, failure in zip(rows, failures):
        assert (failure.offset, failure.length, failure.sha256) == (offset, len(row), sha(row))
        assert trace[failure.offset:failure.offset + failure.length] == row
        offset += len(row)
    plan = prepare_edit(trace, b'original', b'edited', minimum=1)
    assert review_edit(plan, trace, b'original', b'edited', observation=1).passed


def test_cr_alone_does_not_separate_records():
    trace = b'{"generation":0,"status":"fail"}\r{"generation":1,"status":"fail"}'
    with pytest.raises(ValueError):
        index_trace(trace)
    with pytest.raises(ValueError):
        prepare_edit(trace, b'original', b'edited', minimum=1)


def test_edit_pass_and_regression_bound_to_pre_edit_evidence():
    plan = prepare_edit(TRACE, b'original', b'edited', minimum=0.9)
    passed = review_edit(plan, TRACE, b'original', b'edited', observation=0.95)
    failed = review_edit(plan, TRACE, b'original', b'edited', observation=0.8)
    assert passed.passed is True and failed.passed is False
    assert failed.expectation == plan
    assert plan.original_sha256 == sha(b'original')
    assert plan.edited_sha256 == sha(b'edited')


@pytest.mark.parametrize('minimum,observation,passed', [
    (float(2**54), 2**54 - 1, False),
    (2**54 + 1, float(2**54), False),
    (2**54 + 1, 2**54 + 1, True),
    (10**400, 10**400 - 1, False),
])
def test_integer_scores_keep_exact_value(minimum, observation, passed):
    plan = prepare_edit(TRACE, b'original', b'edited', minimum=minimum)
    result = review_edit(plan, TRACE, b'original', b'edited', observation=observation)
    assert type(plan.minimum) is type(minimum)
    assert plan.minimum == minimum
    assert type(result.observation) is type(observation)
    assert result.observation == observation
    assert result.passed is passed


@pytest.mark.parametrize('minimum,observation', [
    (2**54 + 1, np.float64(2**54)),
    (np.float64(2**54), 2**54 - 1),
])
def test_float_subclasses_do_not_round_integer_comparisons(minimum, observation):
    plan = prepare_edit(TRACE, b'original', b'edited', minimum=minimum)
    result = review_edit(plan, TRACE, b'original', b'edited', observation=observation)
    assert type(plan.minimum) in (int, float)
    assert type(result.observation) in (int, float)
    assert result.passed is False


def test_integer_subclasses_are_normalized_without_losing_precision():
    class IntegerScore(int):
        pass

    minimum = IntegerScore(10**400)
    observation = IntegerScore(10**400 - 1)
    plan = prepare_edit(TRACE, b'original', b'edited', minimum=minimum)
    result = review_edit(plan, TRACE, b'original', b'edited', observation=observation)
    assert type(plan.minimum) is int and plan.minimum == 10**400
    assert type(result.observation) is int and result.observation == 10**400 - 1
    assert result.passed is False


@pytest.mark.parametrize('trace', [TRACE.replace(b'secret', b'changed', 1), b''.join(reversed(TRACE.splitlines(keepends=True)))])
def test_changed_or_reordered_evidence_refused(trace):
    plan = prepare_edit(TRACE, b'original', b'edited', minimum=0.9)
    with pytest.raises(ValueError):
        review_edit(plan, trace, b'original', b'edited', observation=1.0)


@pytest.mark.parametrize('original,edited', [(b'other', b'edited'), (b'original', b'other')])
def test_mismatched_artifacts_refused(original, edited):
    plan = prepare_edit(TRACE, b'original', b'edited', minimum=0.9)
    with pytest.raises(ValueError):
        review_edit(plan, TRACE, original, edited, observation=1.0)


@pytest.mark.parametrize('number', [float('nan'), float('inf'), float('-inf'), True])
def test_nonfinite_and_boolean_numbers_refused(number):
    with pytest.raises(ValueError):
        prepare_edit(TRACE, b'original', b'edited', minimum=number)
    plan = prepare_edit(TRACE, b'original', b'edited', minimum=0.9)
    with pytest.raises(ValueError):
        review_edit(plan, TRACE, b'original', b'edited', observation=number)


@pytest.mark.parametrize('trace', [
    b'{"generation":1,"status":"pass"}\n{"generation":0,"status":"fail"}\n',
    b'{"generation":0,"status":"oops"}\n',
    b'{"generation":true,"status":"fail"}\n',
    b'{"generation":0,"status":"fail"',
    b'{"generation":0,"generation":1,"status":"fail"}\n',
    b'\n',
])
def test_invalid_trace_rejected(trace):
    with pytest.raises(ValueError):
        index_trace(trace)


def test_unchanged_edit_refused():
    with pytest.raises(ValueError):
        prepare_edit(TRACE, b'same', b'same', minimum=0.9)


def test_reordering_within_generation_is_rejected():
    trace = b'{"generation":0,"status":"pass"}\n' + TRACE.splitlines(keepends=True)[0]
    plan = prepare_edit(trace, b'original', b'edited', minimum=1.0)
    reordered = b''.join(reversed(trace.splitlines(keepends=True)))
    assert index_trace(reordered).record_count == 2
    with pytest.raises(ValueError):
        review_edit(plan, reordered, b'original', b'edited', observation=1.0)
    assert review_edit(plan, trace, b'original', b'edited', observation=1.0).passed
