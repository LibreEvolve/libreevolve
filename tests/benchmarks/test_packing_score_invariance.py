"""Metamorphic checks for the example's training score on synthetic cases."""

from collections import Counter
from itertools import permutations

import pytest

from libreevolve.problems.examples.bin_packing import validate


# Expected next-fit bins are specified independently of the candidate source.
EXAMPLES = (
    ((), 10, ()),
    ((4, 4, 2, 2), 6, ((4,), (4, 2), (2,))),
    ((3, 2, 3, 2), 5, ((3, 2), (3, 2))),
    ((7, 1, 1), 8, ((7, 1), (1,))),
    ((2, 2, 2), 3, ((2,), (2,), (2,))),
)

NEXT_FIT = '''\
# A deterministic next-fit candidate.
def pack(items, capacity):
    bins = []
    for item in items:
        if not bins or sum(bins[-1]) + item > capacity:
            bins.append([])
        bins[-1].append(item)
    return bins
'''
REVERSED = NEXT_FIT.replace(
    '    return bins\n', '    return [list(reversed(b)) for b in reversed(bins)]\n'
)
COMMENTED_CRLF = REVERSED.replace(
    '# A deterministic next-fit candidate.', '# Same packing, different presentation.'
).replace('\n', '\r\n')

INVALID = {
    "quality": 0.0,
    "is_valid": False,
    "total_bins": 0,
    "lower_bound_bins": 0,
    "case_count": 0,
}


def expected_score(examples):
    """Calculate the volume bound from the inputs and bins from the fixture."""
    total_bins = 0
    lower_bound = 0
    for items, capacity, bins in examples:
        assert Counter(items) == Counter(item for bin_items in bins for item in bin_items)
        assert all(bin_items and sum(bin_items) <= capacity for bin_items in bins)
        total_bins += len(bins)
        quotient, remainder = divmod(sum(items), capacity)
        lower_bound += quotient + bool(remainder)
    return {
        "quality": lower_bound / total_bins if total_bins else 1.0,
        "is_valid": True,
        "total_bins": total_bins,
        "lower_bound_bins": lower_bound,
        "case_count": len(examples),
    }


def evaluate_on(monkeypatch, code, examples):
    cases = tuple((items, capacity) for items, capacity, _ in examples)
    monkeypatch.setattr(validate, "training_cases", lambda: cases)
    return validate.evaluate(code)


@pytest.mark.parametrize("code", [NEXT_FIT, REVERSED, COMMENTED_CRLF])
@pytest.mark.parametrize("order", [tuple(range(5)), (4, 2, 0, 3, 1), (1, 3, 0, 2, 4)])
def test_equivalent_representations_have_the_expected_score(monkeypatch, code, order):
    examples = tuple(EXAMPLES[i] for i in order)
    expected = expected_score(examples)
    assert expected == {
        "quality": 0.8, "is_valid": True, "total_bins": 10,
        "lower_bound_bins": 8, "case_count": 5,
    }
    assert evaluate_on(monkeypatch, code, examples) == expected


@pytest.mark.parametrize("examples", [(), (EXAMPLES[0],)])
@pytest.mark.parametrize("code", [NEXT_FIT, REVERSED, COMMENTED_CRLF])
def test_empty_corpora_and_empty_instances(monkeypatch, examples, code):
    assert evaluate_on(monkeypatch, code, examples) == expected_score(examples)


# Same total weight and legal bin loads, but not the original multiset.
SUBSTITUTE = NEXT_FIT.replace(
    '    bins = []\n',
    '    if items == [4, 4, 2, 2] and capacity == 6:\n'
    '        return [[3, 3], [3, 3]]\n'
    '    bins = []\n',
)
FAIL_ON_CASE = NEXT_FIT.replace(
    '    bins = []\n',
    '    if items == [4, 4, 2, 2] and capacity == 6:\n'
    '        raise ValueError("bad case")\n'
    '    bins = []\n',
)


@pytest.mark.parametrize("code", [SUBSTITUTE, FAIL_ON_CASE])
def test_one_bad_case_discards_all_credit_in_every_position(monkeypatch, code):
    bad = EXAMPLES[1]
    good = (EXAMPLES[2], EXAMPLES[3])
    # Establish that the candidate only fails on the targeted case.
    assert evaluate_on(monkeypatch, code, good) == expected_score(good)
    for examples in permutations((good[0], good[1], bad)):
        assert evaluate_on(monkeypatch, code, examples) == INVALID


def test_substitution_preserves_weight_and_capacity_but_changes_multiplicity(monkeypatch):
    original, capacity, _ = EXAMPLES[1]
    replacement = ((3, 3), (3, 3))
    assert sum(original) == sum(map(sum, replacement))
    assert all(sum(bin_items) <= capacity for bin_items in replacement)
    assert Counter(original) != Counter(item for bin_items in replacement for item in bin_items)
    assert evaluate_on(monkeypatch, SUBSTITUTE, (EXAMPLES[1],)) == INVALID
