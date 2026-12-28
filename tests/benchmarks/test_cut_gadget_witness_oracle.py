"""Cross-check gadget scores and witnesses with a small, exact oracle."""

from fractions import Fraction
from itertools import product

import pytest

from libreevolve.problems.benchmarks.tcs_hardness.gadget_verifier import verify_max_k_cut_gadget


F = Fraction


def edge_score(labels, edges):
    return sum((F(weight) for u, v, weight in edges if labels[u] != labels[v]), F(0))


def oracle(k, primary, auxiliary, accepting, edges):
    """Optimize each primary row independently, breaking ties lexicographically."""
    best = {}
    for x in product(range(k), repeat=primary):
        candidates = [(edge_score(x + y, edges), x + y) for y in product(range(k), repeat=auxiliary)]
        score = max(value for value, _ in candidates)
        best[x] = (score, min(labels for value, labels in candidates if value == score))
    accepted = [x for x in best if x in accepting]
    rejected = [x for x in best if x not in accepting]
    completeness = min(best[x][0] for x in accepted)
    soundness = max(best[x][0] for x in rejected)
    c_witness = min(best[x][1] for x in accepted if best[x][0] == completeness)
    s_witness = min(best[x][1] for x in rejected if best[x][0] == soundness)
    return completeness, soundness, c_witness, s_witness, len({best[x][0] for x in accepted}) == 1


CASES = [
    pytest.param(
        2, 2, 2, {(0, 1), (1, 0)},
        [(0, 2, F(1, 2)), (2, 3, F(2, 3)), (3, 1, F(3, 4))],
        True, True, id="binary-weighted-path",
    ),
    pytest.param(
        3, 3, 2,
        {x for x in product(range(3), repeat=3) if x[0] != x[1] or x[0] != x[2]},
        [(0, 1, F(1, 3)), (0, 2, F(1, 2)), (3, 4, F(2, 5))],
        True, False, id="ternary-nonuniform",
    ),
    pytest.param(
        2, 2, 2, {(0, 1), (1, 0)},
        [(0, 2, F(1, 2)), (2, 3, F(2, 3))],
        False, True, id="no-positive-gap",
    ),
]


@pytest.mark.parametrize("k,primary,auxiliary,accepting,edges,valid,uniform", CASES)
def test_exact_scores_and_witnesses(k, primary, auxiliary, accepting, edges, valid, uniform):
    c, s, c_witness, s_witness, expected_uniform = oracle(
        k, primary, auxiliary, accepting, edges
    )
    result = verify_max_k_cut_gadget(k, primary, auxiliary, sorted(accepting), edges)
    assert result.valid is valid
    if not valid:
        assert any("no gap" in issue for issue in result.issues)
    assert (result.completeness, result.soundness, result.gap) == (c, s, c - s)
    assert result.ratio == (s / c if c else None)
    assert result.uniform_completeness is expected_uniform is uniform
    assert result.assignments_checked == k ** (primary + auxiliary)
    assert (result.completeness_witness, result.soundness_witness) == (c_witness, s_witness)
    for witness, score, is_accepted in (
        (result.completeness_witness, c, True),
        (result.soundness_witness, s, False),
    ):
        assert len(witness) == primary + auxiliary
        assert all(0 <= label < k for label in witness)
        assert (witness[:primary] in accepting) is is_accepted
        assert edge_score(witness, edges) == score
    # Input ordering must not change the lexicographically first optimum.
    again = verify_max_k_cut_gadget(k, primary, auxiliary, sorted(accepting, reverse=True), list(reversed(edges)))
    assert (again.completeness_witness, again.soundness_witness) == (c_witness, s_witness)


@pytest.mark.parametrize("claim", ["claimed_completeness", "claimed_soundness"])
def test_overstated_gap_claim_is_rejected(claim):
    k, primary, auxiliary = 2, 2, 2
    accepting = {(0, 1), (1, 0)}
    edges = [(0, 2, F(1, 2)), (2, 3, F(2, 3)), (3, 1, F(3, 4))]
    c, s, _, _, _ = oracle(k, primary, auxiliary, accepting, edges)
    assert c > s
    exact = verify_max_k_cut_gadget(
        k, primary, auxiliary, sorted(accepting), edges,
        claimed_completeness=c, claimed_soundness=s,
    )
    assert exact.valid
    exaggerated = c + F(1, 10) if claim == "claimed_completeness" else s - F(1, 10)
    result = verify_max_k_cut_gadget(
        k, primary, auxiliary, sorted(accepting), edges, **{claim: exaggerated}
    )
    assert not result.valid
    assert any(claim in issue for issue in result.issues)
    assert (result.completeness, result.soundness, result.gap) == (c, s, c - s)


def test_ternary_ties_choose_first_primary_and_auxiliary():
    k, primary, auxiliary = 3, 3, 2
    accepting = {x for x in product(range(k), repeat=primary) if x[0] != x[1] or x[0] != x[2]}
    edges = [(0, 1, F(1, 3)), (0, 2, F(1, 2)), (3, 4, F(2, 5))]
    result = verify_max_k_cut_gadget(k, primary, auxiliary, sorted(accepting), edges)
    # Label permutation yields multiple optimal primary rows, and the detached
    # auxiliary edge has multiple maximizing assignments for every row.
    for witness, value, rows in (
        (result.completeness_witness, result.completeness, accepting),
        (result.soundness_witness, result.soundness, set(product(range(k), repeat=primary)) - accepting),
    ):
        optimal_rows = []
        for x in sorted(rows):
            auxiliary_scores = [(edge_score(x + y, edges), y) for y in product(range(k), repeat=auxiliary)]
            if max(score for score, _ in auxiliary_scores) == value:
                optimal_rows.append(x)
        assert len(optimal_rows) > 1
        x = witness[:primary]
        tied_aux = [y for y in product(range(k), repeat=auxiliary) if edge_score(x + y, edges) == value]
        assert len(tied_aux) > 1
        assert x == min(optimal_rows)
        assert witness[primary:] == min(tied_aux)
