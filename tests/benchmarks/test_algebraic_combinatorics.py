"""Offline examples and independent checks for Bruhat intervals and Rota bases."""

from itertools import permutations, product

import pytest

from libreevolve.problems.benchmarks.algebraic_combinatorics.berczy import (
    count_square_parities,
    verify_rota_basis_exchange,
)
from libreevolve.problems.benchmarks.algebraic_combinatorics.bruhat import (
    WorkLimitExceeded,
    bruhat_leq,
    decode_word,
    interval,
    rank_matrix,
    verify_boolean_interval,
)


def test_reflections_and_rank_matrix():
    assert decode_word(4, [1, 3]) == (2, 1, 4, 3)
    assert decode_word(3, [1, 2]) == (2, 3, 1)
    assert decode_word(3, [2, 1]) == (3, 1, 2)
    assert rank_matrix((2, 3, 1)) == ((0, 1, 1), (0, 1, 2), (1, 2, 3))


def test_order_and_interval():
    assert bruhat_leq((1, 2, 3), (2, 3, 1))
    assert not bruhat_leq((2, 3, 1), (1, 2, 3))
    assert len(interval((1, 2, 3), (2, 3, 1))) == 4
    assert len(interval((1, 2, 3), (3, 2, 1))) == 6
    assert interval((3, 2, 1), (1, 2, 3)) == ()
    assert interval((2, 1), (2, 1)) == ((2, 1),)


def test_cube_and_corrupted_maps():
    bottom = (1, 2, 3, 4)
    top = (2, 1, 4, 3)
    cube = {0: bottom, 1: (2, 1, 3, 4), 2: (1, 2, 4, 3), 3: top}
    assert verify_boolean_interval(bottom, top, cube)
    assert verify_boolean_interval((1,), (1,), {0: (1,)})
    assert not verify_boolean_interval(bottom, top, {**cube, 1: cube[2]})
    assert not verify_boolean_interval(bottom, top, {0: cube[1], 1: bottom, 2: cube[2], 3: top})
    assert not verify_boolean_interval(bottom, top, {0: bottom, 1: cube[1]})
    assert not verify_boolean_interval((1, 2, 3), (3, 2, 1), {i: p for i, p in enumerate(interval((1, 2, 3), (3, 2, 1)))})
    assert not verify_boolean_interval(top, bottom, cube)


@pytest.mark.parametrize("value", [(1, 1), (0, 1), (1, 3), (True, 2), (), (1, 2.0)])
def test_invalid_permutations(value):
    with pytest.raises(ValueError):
        rank_matrix(value)
    with pytest.raises(ValueError):
        bruhat_leq(value, value)


def test_invalid_sizes_and_reflections():
    with pytest.raises(ValueError):
        bruhat_leq((1,), (1, 2))
    with pytest.raises(ValueError):
        interval((1,), (1, 2))
    for n, word in [(0, []), (3, [0]), (3, [3]), (3, [True]), (True, [])]:
        with pytest.raises(ValueError):
            decode_word(n, word)
    with pytest.raises(ValueError):
        verify_boolean_interval((1, 2), (1, 2), {0: (1, 1)})


def test_work_limits():
    with pytest.raises(WorkLimitExceeded):
        interval((1, 2, 3, 4), (4, 3, 2, 1), max_work=1)
    with pytest.raises(WorkLimitExceeded):
        verify_boolean_interval((1, 2, 3, 4), (2, 1, 4, 3), {}, max_work=1)
    cube = {0: (1, 2, 3, 4), 1: (2, 1, 3, 4),
            2: (1, 2, 4, 3), 3: (2, 1, 4, 3)}
    with pytest.raises(WorkLimitExceeded):
        verify_boolean_interval(cube[0], cube[3], cube, max_work=1400)
    assert verify_boolean_interval(cube[0], cube[3], cube, max_work=1616)
    for limit in (0, -1, True, 1.5):
        with pytest.raises(ValueError):
            interval((1,), (1,), max_work=limit)


def test_rank_order_against_subwords_in_s4():
    # Independent subword property: for a reduced expression of v, the
    # products of its subwords are precisely the permutations below v.
    identity = (1, 2, 3, 4)
    words = {identity: ()}
    queue = [identity]
    for vertex in queue:
        for reflection in range(1, 4):
            word = words[vertex] + (reflection,)
            neighbor = decode_word(4, word)
            if neighbor not in words:
                words[neighbor] = word
                queue.append(neighbor)
    for upper in permutations(range(1, 5)):
        word = words[upper]
        below = {decode_word(4, [s for i, s in enumerate(word) if mask & (1 << i)]) for mask in range(1 << len(word))}
        assert {lower for lower in permutations(range(1, 5)) if bruhat_leq(lower, upper)} == below


@pytest.mark.parametrize("n", [4, 6])
def test_rota_cyclic_rearrangement_of_standard_bases(n):
    # With identical standard bases, independent columns correspond exactly
    # to the Latin-square column condition.
    basis = [[int(i == j) for j in range(n)] for i in range(n)]
    cyclic = [[(i + j) % n for j in range(n)] for i in range(n)]
    assert count_square_parities([cyclic], n, 1) == (1, 0)
    assert verify_rota_basis_exchange([basis] * n, cyclic)
    cyclic[-1][-2], cyclic[-1][-1] = cyclic[-1][-1], cyclic[-1][-2]
    assert not verify_rota_basis_exchange([basis] * n, cyclic)


def test_rota_distinct_bases_against_cofactor_oracle():
    def determinant(u, v, w):
        return (
            u[0] * (v[1] * w[2] - v[2] * w[1])
            - u[1] * (v[0] * w[2] - v[2] * w[0])
            + u[2] * (v[0] * w[1] - v[1] * w[0])
        )

    bases = (
        ((0, 2, 0), (0, 0, 3), (-4, 1, 2)),
        ((1, 0, 1), (0, 2, 0), (1, 0, 0)),
        ((1, 0, 0), (0, 1, 0), (0, 0, 1)),
    )
    outcomes = set()
    for witness in product(permutations(range(3)), repeat=3):
        rows = [[basis[index] for index in order] for basis, order in zip(bases, witness)]
        expected = all(determinant(*column) != 0 for column in zip(*rows))
        outcomes.add(expected)
        assert verify_rota_basis_exchange(bases, witness) is expected
    assert outcomes == {True, False}


def test_rota_exact_near_dependence_and_repeated_column_indices():
    m = 2**100
    # Determinant one despite the large, nearly equal coordinates.
    u, v = (m, m - 1), (m + 1, m)
    witness = ((0, 1), (0, 1))
    assert verify_rota_basis_exchange(((u, v), (v, u)), witness)
    # The first column is still independent, but the last is proportional.
    second_basis = ((1, 0), (2 * (m + 1), 2 * m))
    assert not verify_rota_basis_exchange(((u, v), second_basis), witness)


@pytest.mark.parametrize("bad_row", [(0, 0), (0, 2), (-1, 0), (False, 1), (0, 1.0), (0,), None])
def test_rota_requires_permutations(bad_row):
    basis = ((1, 0), (0, 1))
    with pytest.raises(ValueError):
        verify_rota_basis_exchange([basis, basis], [(0, 1), bad_row])


def test_rota_rejects_invalid_instances_even_if_columns_would_span():
    basis = ((1, 0), (0, 1))
    identity = ((0, 1), (0, 1))
    for invalid in [
        ((1, 1), (2, 2)),  # Both output columns span, but this row does not.
        ((0, 1),),
        ((0,), (1, 0)),
        ((0, True), (1, 0)),
        ((0, 1.0), (1, 0)),
    ]:
        with pytest.raises(ValueError):
            verify_rota_basis_exchange((basis, invalid), identity)
    with pytest.raises(ValueError):
        verify_rota_basis_exchange([], [])
    with pytest.raises(ValueError):
        verify_rota_basis_exchange((basis, basis), identity[:1])
