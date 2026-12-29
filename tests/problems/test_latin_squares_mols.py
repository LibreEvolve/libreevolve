from itertools import permutations
from pathlib import Path

import numpy as np
import pytest

from libreevolve.cli_benchmarks import scaffold_problem
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.benchmarks.combinatorial_designs import verify_mols
from libreevolve.problems.examples.latin_squares_mols import validate
from libreevolve.problems.examples.latin_squares_mols.initial_programs.seed import solve
from libreevolve.problems.loader import load_problem


def affine_five():
    return [
        [[(row + slope * column) % 5 for column in range(5)] for row in range(5)]
        for slope in range(1, 5)
    ]


def order_four():
    # Addition and multiplication in GF(4), represented by two-bit integers.
    def multiply(a, b):
        result = 0
        for _ in range(2):
            if b & 1:
                result ^= a
            b >>= 1
            a <<= 1
            if a & 4:
                a ^= 7
        return result

    return [
        [[row ^ multiply(slope, column) for column in range(4)] for row in range(4)]
        for slope in range(1, 4)
    ]


@pytest.mark.parametrize('squares, order, pair_count', [(affine_five(), 5, 6), (order_four(), 4, 3)])
def test_known_complete_sets(squares, order, pair_count):
    result = verify_mols(squares, order)
    assert result.valid
    assert result.pair_coverage == 1
    assert len(result.pair_counts) == pair_count
    assert all(count == order * order for _, _, count in result.pair_counts)
    assert result.issues == ()


def test_one_based_square_and_complete_set_are_valid():
    assert verify_mols([[[1, 2], [2, 1]]], 2).valid
    squares = [[[value + 1 for value in row] for row in square] for square in order_four()]
    result = verify_mols(squares, 4)
    assert result.valid
    assert result.pair_coverage == 1
    assert all(count == 16 for _, _, count in result.pair_counts)


def test_independent_integer_alphabets_preserve_orthogonality():
    alphabets = [(-10, 7, 100, 200), (50, -4, 9, 0), (8, 20, -30, 400)]
    squares = [
        [[alphabet[value] for value in row] for row in square]
        for square, alphabet in zip(order_four(), alphabets)
    ]
    result = verify_mols(squares, 4)
    assert result.valid
    assert result.pair_counts == ((0, 1, 16), (0, 2, 16), (1, 2, 16))
    assert result.pair_coverage == 1


def test_distinct_rows_must_use_the_same_alphabet():
    result = verify_mols([[[1, 2], [3, 4]]], 2)
    assert not result.valid
    assert result.pair_counts == ()
    assert result.pair_coverage is None


def test_one_bad_pair_invalidates_all_and_score_is_order_independent():
    a, b, c, _ = affine_five()
    squares = [a, b, c, a]
    for ordering in permutations(squares):
        result = verify_mols(ordering, 5)
        assert not result.valid
        assert result.pair_coverage == pytest.approx(130 / 150)
        assert sorted(count for _, _, count in result.pair_counts) == [5, 25, 25, 25, 25, 25]


def test_duplicate_pair():
    a = affine_five()[0]
    result = verify_mols([a, a], 5)
    assert not result.valid
    assert result.pair_counts == ((0, 1, 5),)
    assert result.pair_coverage == pytest.approx(0.2)


def test_single_latin_square_is_vacuously_valid_without_pair_score():
    result = verify_mols([affine_five()[0]], 5)
    assert result.valid
    assert result.pair_counts == ()
    assert result.pair_coverage is None


def test_numpy_integer_arrays_are_supported():
    assert verify_mols(np.array(order_four(), dtype=np.int64), np.int64(4)).valid
    assert verify_mols(np.array([[[0]]], dtype=np.uint64), np.uint64(1)).valid


@pytest.mark.parametrize('squares', [range(10**30), [range(10**30)], [[range(10**30)]]])
def test_oversized_inputs_are_rejected_without_materializing(squares):
    result = verify_mols(squares, 1)
    assert not result.valid
    assert result.issues
    assert result.pair_counts == ()
    assert result.pair_coverage is None


def test_extra_rows_and_symbols_are_not_consumed_beyond_the_first_extra():
    def bounded(items):
        yield from items
        raise AssertionError('consumed beyond the first extra item')

    for squares in ([bounded([[0], [0]])], [[bounded([0, 1])]]):
        result = verify_mols(squares, 1)
        assert not result.valid
        assert result.issues
        assert result.pair_counts == ()
        assert result.pair_coverage is None


def test_valid_single_pass_iterators():
    squares = (iter(map(iter, square)) for square in order_four())
    result = verify_mols(squares, 4)
    assert result.valid
    assert result.pair_coverage == 1


@pytest.mark.parametrize('squares, order', [
    ({((0, 1), (1, 0)): 'ignored'}, 2),
    ({((0, 1), (1, 0))}, 2),
    (frozenset({((0, 1), (1, 0))}), 2),
    ([{(0, 1): 'ignored', (1, 0): 'ignored'}], 2),
    ([{(0, 1), (1, 0)}], 2),
    ([frozenset({(0, 1), (1, 0)})], 2),
    ([[{0: 9, 1: 9}, {1: 9, 0: 9}]], 2),
    ([[{0}]], 1),
    ([[frozenset({0})]], 1),
])
def test_unordered_containers_are_rejected_at_every_level(squares, order):
    result = verify_mols(squares, order)
    assert not result.valid
    assert result.issues
    assert result.pair_counts == ()
    assert result.pair_coverage is None


@pytest.mark.parametrize('squares, order', [
    ([[[np.timedelta64(0, 'D')]]], 1),
    ([[[np.timedelta64(0, 'ns')]]], 1),
    ([[[0]]], np.timedelta64(1, 'D')),
    ([[[0]]], np.timedelta64(1, 'ns')),
])
def test_numpy_durations_are_not_integers(squares, order):
    result = verify_mols(squares, order)
    assert not result.valid
    assert result.issues
    assert result.pair_counts == ()
    assert result.pair_coverage is None


@pytest.mark.parametrize('squares, order', [
    ([], 5),
    ([affine_five()[0][:-1]], 5),
    ([[[0, 1], [1]]], 2),
    ([[[0, 1], [0, 1]]], 2),  # Rows are permutations; columns are not.
    ([[[0, 2], [1, 0]]], 2),
    ([[[0, -1], [1, 0]]], 2),
    ([[[0, True], [1, 0]]], 2),
    ([[[0, 1.0], [1, 0]]], 2),
    ([[[0, '1'], [1, 0]]], 2),
    pytest.param([[[0]]], 10**4300, id="order-exceeds-decimal-digit-limit"),
    ([[[0]]], 0),
    ([[[0]]], True),
    ([[[0]]], 1.0),
    (None, 2),
    ([None], 2),
])
def test_malformed_or_non_latin_inputs_do_not_receive_coverage(squares, order):
    result = verify_mols(squares, order)
    assert not result.valid
    assert result.issues
    assert result.pair_coverage is None
    assert result.pair_counts == ()


def order_ten() -> list[list[list[int]]]:
    """Develop (row, column, symbol A, symbol B) tuples modulo 7, fixing 7..9."""
    a = [[-1] * 10 for _ in range(10)]
    b = [[-1] * 10 for _ in range(10)]
    # Each pair of coordinates occurs in opposite directions in two triples.
    # Differences around (0, 1, 3) are 1, 2, 4 mod 7; negating fills 3, 5, 6.
    triples = ((0, 1, 2), (0, 3, 1), (0, 2, 3), (1, 3, 2))
    for shift in range(7):
        a[shift][shift] = b[shift][shift] = shift
        for triple in triples:
            for fixed, scale in enumerate((1, 2, 4), start=7):
                point = [fixed] * 4
                for coord, offset in zip(triple, (0, 1, 3), strict=True):
                    point[coord] = (shift + scale * offset) % 7
                i, j, x, y = point
                a[i][j], b[i][j] = x, y
    # Complete the remaining 3x3 corner with an orthogonal pair modulo 3.
    for i in range(3):
        for j in range(3):
            a[7 + i][7 + j] = 7 + (i + j) % 3
            b[7 + i][7 + j] = 7 + (i + 2 * j) % 3
    return [a, b]


def test_order_ten_witness_completes_all_four_targets():
    witnesses = {4: order_four(), 5: affine_five(), 7: solve(7, 6), 10: order_ten()}
    for n, squares in witnesses.items():
        assert verify_mols(squares, n).valid
    result = validate.evaluate(f'def solve(n, k): return {witnesses!r}[n]')
    assert result['is_valid'] and result['exact_mols'] == 1
    assert result['pair_coverage'] == 1.0


def test_seed_scaffolds_and_runs_in_offline_evaluator(tmp_path: Path):
    task = tmp_path / 'mols'
    report = scaffold_problem('latin_squares_mols', task)
    assert report.seed_count == 1
    problem = load_problem(task)
    result = CascadeEvaluator(problem).evaluate(problem.initial_programs[0], None)
    assert result.is_valid, (result.error, result.stderr)
    assert result.metrics['exact_mols'] == 0
    assert result.metrics['pair_coverage'] == pytest.approx(0.875)
    assert result.fitness == pytest.approx(0.875)
    by_order = result.metadata['program_outputs']['value']['coverage_by_order']
    assert by_order == {'4': 1, '5': 1, '7': 1, '10': 0.5}
    for n, k in ((4, 3), (5, 4), (7, 6), (10, 2)):
        squares = solve(n, k)
        assert len(squares) == k
        assert verify_mols(squares, n).pair_coverage == by_order[str(n)]


def test_one_nonorthogonal_pair_costs_coverage_but_is_not_exact():
    squares = affine_five()
    squares[-1] = squares[-2]
    witnesses = {4: order_four(), 5: squares, 7: solve(7, 6), 10: order_ten()}
    result = validate.evaluate(f'def solve(n, k): return {witnesses!r}[n]')
    assert result['is_valid'] and result['exact_mols'] == 0
    assert result['pair_coverage'] == pytest.approx((3 + 130 / 150) / 4)


@pytest.mark.parametrize('change', [
    'return squares[:1]',
    'return squares + squares',
    'squares[0].pop()',
    'squares[0][0].pop()',
    'squares[0][0][0] = False',
    'squares[0][0][0] = 0.0',
    'squares[0][0][0] = 1',
    'squares[0][0] = squares[0][1]',
    'squares[0] = [[x + 1 for x in row] for row in squares[0]]',
    'raise ValueError()',
])
def test_invalid_last_case_discards_earlier_credit(change: str):
    seed = Path(validate.__file__).parent / 'initial_programs' / 'seed.py'
    code = seed.read_text(encoding='utf-8') + f'''
baseline = solve
def solve(n, k):
    squares = baseline(n, k)
    if n == 10:
        {change}
    return squares
'''
    result = validate.evaluate(code)
    assert not result['is_valid']
    assert result['pair_coverage'] == result['exact_mols'] == 0
    assert 'order 10' in result['outputs']['reason']


@pytest.mark.parametrize('code', ['def solve(', 'solve = None', 'raise RuntimeError()'])
def test_candidate_load_errors_are_invalid(code: str):
    result = validate.evaluate(code)
    assert not result['is_valid']
    assert result['pair_coverage'] == result['exact_mols'] == 0
