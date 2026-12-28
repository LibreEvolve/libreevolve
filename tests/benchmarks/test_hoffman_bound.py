"""Exact Hoffman certificates for verified regular graphs."""

from fractions import Fraction

import numpy as np
import pytest

from libreevolve.problems.benchmarks.hoffman_bound import score_hoffman_bound


def complete(n):
    return [[j for j in range(n) if j != i] for i in range(n)]


def bipartite(n):
    return [list(range(n, 2 * n)) for _ in range(n)] + [list(range(n)) for _ in range(n)]


def petersen():
    return [[1, 4, 5], [0, 2, 6], [1, 3, 7], [2, 4, 8], [0, 3, 9],
            [0, 7, 8], [1, 8, 9], [2, 5, 9], [3, 5, 6], [4, 6, 7]]


def test_complete_exact_and_conservative():
    exact = score_hoffman_bound(complete(4), 3, "-1")
    assert exact.spectral_lower_bound == -1
    assert exact.spectral_kind == "exact"
    assert exact.hoffman_bound == Fraction(1, 4)
    assert exact.verification.kind == "exact"
    assert exact.margin == 0
    conservative = score_hoffman_bound(complete(4), 3, Fraction(-2))
    assert conservative.spectral_kind == "lower_bound"
    assert conservative.hoffman_bound == Fraction(2, 5)
    assert conservative.margin == Fraction(3, 20)


def test_bipartite_singular_certificate():
    result = score_hoffman_bound(bipartite(3), 3, -3, min_girth=4)
    assert result.spectral_kind == "exact"
    assert result.hoffman_bound == result.verification.fraction == Fraction(1, 2)
    assert result.margin == 0


@pytest.mark.parametrize("integer", [int, np.int64])
def test_bipartite_rejects_bound_just_above_least_eigenvalue(integer):
    # K3,3 has least eigenvalue -3. Fixed-width products can overflow during elimination.
    bound = Fraction(integer(-29989), integer(10000))
    with pytest.raises(ValueError, match="positive semidefinite"):
        score_hoffman_bound(bipartite(3), 3, bound)


def test_row_membership_override_cannot_change_certified_graph():
    class MisleadingRow(list):
        def __contains__(self, item):
            return False

    graph = [MisleadingRow(row) for row in bipartite(3)]
    with pytest.raises(ValueError, match="positive semidefinite"):
        score_hoffman_bound(graph, 3, -1)
    result = score_hoffman_bound(graph, 3, -3)
    assert result.spectral_kind == "exact"
    assert result.hoffman_bound == result.verification.fraction == Fraction(1, 2)


def test_petersen_spectrum():
    result = score_hoffman_bound(petersen(), 3, "-2", min_girth=5)
    assert result.spectral_kind == "exact"
    assert result.hoffman_bound == result.verification.fraction == Fraction(2, 5)
    assert result.margin == 0


class MisleadingList(list):
    def __len__(self):
        return 30


class MisleadingTuple(tuple):
    def __len__(self):
        return 1


@pytest.mark.parametrize("witness", [[0, 1], MisleadingList([0, 1]), MisleadingTuple([0, 1])])
def test_witness_lower_bound_is_preserved(witness):
    # Five disjoint copies of K3,3 exceed the exact-search cutoff.
    graph = [[6*k + v for v in row] for k in range(5) for row in bipartite(3)]
    result = score_hoffman_bound(graph, 3, -3, witness=witness)
    assert result.verification.kind == "lower_bound"
    assert result.verification.fraction == Fraction(1, 15)
    assert result.margin == Fraction(13, 30)
    assert result.spectral_kind == "exact"


@pytest.mark.parametrize("bound", ["-4/3", 0, 1])
def test_overoptimistic_claim_rejected(bound):
    with pytest.raises(ValueError, match="positive semidefinite"):
        score_hoffman_bound(petersen(), 3, bound)


@pytest.mark.parametrize("bound", ["bad", "1/0", 0.5, True, None, (1, 2)])
def test_malformed_rational_rejected(bound):
    with pytest.raises(ValueError, match="rational"):
        score_hoffman_bound(complete(4), 3, bound)


def test_invalid_graph_and_witness_rejected():
    with pytest.raises(ValueError, match="adjacent"):
        score_hoffman_bound(complete(4), 3, -1, witness=[0, 1])
    with pytest.raises(ValueError, match="girth"):
        score_hoffman_bound(complete(4), 3, -1, min_girth=4)
    graph = complete(4)
    graph[0].pop()
    with pytest.raises(ValueError, match="degree"):
        score_hoffman_bound(graph, 3, -1)
