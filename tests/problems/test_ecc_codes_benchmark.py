from fractions import Fraction
from itertools import combinations

import pytest

from libreevolve.problems.benchmarks.ecc_codes import (
    MAX_CODEWORDS,
    MAX_WORD_WIDTH,
    verify_codebook,
)


def hamming_code():
    # The seven nonzero parity-check columns identify the bit positions.
    return [word for word in range(128) if not _syndrome(word)]


def _syndrome(word):
    result = 0
    for bit in range(7):
        if word & (1 << bit):
            result ^= bit + 1
    return result


def test_hamming_and_distance_two_perturbation():
    words = hamming_code()
    result = verify_codebook(words, n=7, d=3)
    assert len(words) == 16
    assert result.valid and result.minimum_distance == 3
    assert result.failing_pair is None and result.score == 16
    bad = verify_codebook([0, 3, 127], n=7, d=3)
    assert not bad.valid and bad.minimum_distance == 2
    assert bad.failing_pair == (0, 1) and bad.score is None


def test_structural_rejections():
    for words, n, d, w in [([1, 1], 3, 1, None), ([1, 3], 3, 1, 1),
                            ([8], 3, 1, None), ([-1], 3, 1, None),
                            ([True], 3, 1, None), ([1.0], 3, 1, None),
                            ([0] * (MAX_CODEWORDS + 1), 3, 1, None)]:
        result = verify_codebook(words, n=n, d=d, weight=w)
        assert not result.valid and result.score is None and result.issue


@pytest.mark.parametrize('n,d,weight', [(0, 1, None), (MAX_WORD_WIDTH + 1, 1, None),
    (True, 1, None), (3, -1, None), (3, 4, None), (3, True, None),
    (3, 1, -1), (3, 1, 4), (3, 1, True)])
def test_bad_parameters(n, d, weight):
    assert not verify_codebook([], n=n, d=d, weight=weight).valid


def test_empty_singleton_and_scoring():
    empty = verify_codebook([], n=4, d=2)
    single = verify_codebook([0], n=4, d=2)
    assert empty.valid and empty.minimum_distance is None and empty.score == 0
    assert single.valid and single.minimum_distance is None and single.score == 1
    low = verify_codebook([0, 3], n=4, d=2)
    high = verify_codebook([0, 15], n=4, d=2)
    more = verify_codebook([0, 3, 12], n=4, d=2)
    assert low.score == 2 and high.score == 2 + Fraction(2, 5)
    assert low.score < high.score < more.score


def test_matches_bit_string_oracle():
    for n in range(1, 5):
        for size in range(4):
            for words in combinations(range(1 << n), size):
                pairs = [(sum(a != b for a, b in zip(f'{x:0{n}b}', f'{y:0{n}b}')), i, j)
                         for i, x in enumerate(words) for j, y in enumerate(words) if i < j]
                expected = min((p[0] for p in pairs), default=None)
                for d in range(n + 1):
                    result = verify_codebook(words, n=n, d=d)
                    assert result.minimum_distance == expected
                    assert result.valid == (expected is None or expected >= d)
                    failing = next(((i, j) for dist, i, j in pairs if dist < d), None)
                    assert result.failing_pair == failing


def test_weight_and_deterministic_diagnostics():
    result = verify_codebook([3, 5, 6], n=3, d=2, weight=2)
    assert result.valid and result.minimum_distance == 2
    duplicate = verify_codebook([1, 2, 1], n=3, d=0)
    assert not duplicate.valid and duplicate.failing_pair == (0, 2)
    # The first failing pair need not be a pair at the global minimum.
    bad = verify_codebook([0, 7, 3, 1], n=3, d=3)
    assert bad.minimum_distance == 1 and bad.failing_pair == (0, 2)
