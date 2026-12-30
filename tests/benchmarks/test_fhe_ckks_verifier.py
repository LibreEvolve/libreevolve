import pytest

from libreevolve.problems.benchmarks.fhe_ntt_scheduling import ckks_verifier


def test_multilimb_negacyclic_products_use_exact_convolution():
    # x = [1, 2, 3, 4], y = [2, 0, 1, 1].
    # Their negacyclic product is [-3, -3, 3, 11] before reduction.
    a = [[1, 2, 3, 4], [1, 2, 3, 4]]
    b = [[2, 0, 1, 1], [2, 0, 1, 1]]
    result = [[14, 14, 3, 11], [16, 16, 3, 11]]
    assert ckks_verifier.verify_product(a, b, result, [17, 19])


def test_product_rejects_single_corrupted_limb():
    a = [[1, 2, 3, 4], [1, 2, 3, 4]]
    b = [[2, 0, 1, 1], [2, 0, 1, 1]]
    result = [[14, 14, 3, 11], [16, 16, 3, 11]]
    result[1][2] = 4
    assert not ckks_verifier.verify_product(a, b, result, [17, 19])


def test_automorphism_identity_and_signed_wraparound():
    values = [[1, 2, 3, 4], [4, 3, 2, 1]]
    assert ckks_verifier.verify_automorphism(values, values, 1, 4, [17, 19])
    # For g=3 modulo 2N=8, exponent 2 wraps across N and changes sign.
    expected = [[1, 4, 14, 2], [4, 1, 17, 3]]
    assert ckks_verifier.verify_automorphism(values, expected, 3, 4, [17, 19])


@pytest.mark.parametrize(
    'args',
    [
        ([[1, 2]], [[1, 2]], [[1]], [17]),  # unequal polynomial dimensions
        ([[1, 2]], [[1, 2]], [[1, 1]], [17, 19]),  # unequal limb count
        ([[1, 17]], [[1, 1]], [[1, 1]], [17]),  # noncanonical operand
        ([[1, 1]], [[1, 1]], [[1, 19]], [17]),  # noncanonical supplied result
        ([[1, 1]], [[1, 1]], [[1, 1]], [17, 17]),  # inconsistent moduli
        ([[1, 1]], [[1, 1]], [[1, 1]], [1]),  # invalid modulus
        ([], [], [], [17]),  # empty polynomial
        ([[1, 1], [1, 1]], [[1, 1], [1, 1]], [[1, 1], [1, 1]], [17, 17]),  # non-coprime moduli
    ],
)
def test_product_rejects_malformed_inputs_before_scoring(args):
    with pytest.raises(ValueError):
        ckks_verifier.verify_product(*args)


@pytest.mark.parametrize('permutation', [0, 2, 8, -1, True])
def test_automorphism_rejects_invalid_permutation(permutation):
    with pytest.raises(ValueError):
        ckks_verifier.verify_automorphism([[1, 2, 3, 4]], [[1, 2, 3, 4]], permutation, 4, [17])


def test_automorphism_rejects_malformed_shapes_and_residues():
    with pytest.raises(ValueError):
        ckks_verifier.verify_automorphism([[1, 2, 3]], [[1, 2, 3]], 1, 4, [17])
    with pytest.raises(ValueError):
        ckks_verifier.verify_automorphism([[1, 17, 3, 4]], [[1, 2, 3, 4]], 1, 4, [17])


def test_cost_breakdown_is_reproducible_and_distinguishes_tile_work():
    small = ckks_verifier.cost_breakdown(16, 3, 4, 4)
    assert small == ckks_verifier.cost_breakdown(16, 3, 4, 4)
    large_register = ckks_verifier.cost_breakdown(16, 3, 8, 8)
    assert small != large_register
    assert small['register_pressure'] == 16
    assert small['matrix_cycles'] == 192
    assert small['vector_cycles'] == 48
    assert small['spill_cycles'] == 0
    assert small['simulated_cycles'] == 240
    assert large_register['register_pressure'] == 64
    assert large_register['matrix_cycles'] == 192
    assert large_register['vector_cycles'] == 24
    assert large_register['spill_cycles'] == 768
    assert large_register['simulated_cycles'] == 984


def test_cost_accounts_for_partial_edge_tiles():
    cost = ckks_verifier.cost_breakdown(5, 2, 3, 5)
    assert cost['register_pressure'] == 15
    assert cost['matrix_cycles'] == 32
    assert cost['vector_cycles'] == 8
    assert cost['spill_cycles'] == 0
    assert cost['simulated_cycles'] == 40


def test_scored_verification_assigns_credit_only_after_both_checks_pass():
    a = [[1, 2, 3, 4], [1, 2, 3, 4]]
    b = [[2, 0, 1, 1], [2, 0, 1, 1]]
    product = [[14, 14, 3, 11], [16, 16, 3, 11]]
    coefficients = [[1, 2, 3, 4], [4, 3, 2, 1]]
    automorphism = [[1, 4, 14, 2], [4, 1, 17, 3]]
    valid = ckks_verifier.verify_and_score(
        a, b, product, coefficients, automorphism, [17, 19], 3, 4, 4)
    assert valid['is_valid']
    assert valid['quality'] > 0
    assert valid['cost'] is not None
    assert valid['cost']['simulated_cycles'] > 0

    product[0][0] = 13
    invalid = ckks_verifier.verify_and_score(
        a, b, product, coefficients, automorphism, [17, 19], 3, 4, 4)
    assert invalid == {'is_valid': False, 'quality': 0.0, 'simulated_cycles': 0, 'cost': None}

    product[0][0] = 14
    automorphism[1][1] = 2
    invalid = ckks_verifier.verify_and_score(
        a, b, product, coefficients, automorphism, [17, 19], 3, 4, 4)
    assert invalid == {'is_valid': False, 'quality': 0.0, 'simulated_cycles': 0, 'cost': None}


@pytest.mark.parametrize('vector_tile,register_tile', [(0, 4), (33, 4), (4, 0), (4, 17)])
def test_scoring_rejects_out_of_range_tiles_without_credit(vector_tile, register_tile):
    with pytest.raises(ValueError):
        ckks_verifier.verify_and_score(
            [[1]], [[1]], [[1]], [[1]], [[1]], [17], 1,
            vector_tile, register_tile)


def test_scoring_rejects_mismatched_product_and_automorphism_dimensions():
    with pytest.raises(ValueError):
        ckks_verifier.verify_and_score(
            [[1, 2, 3, 4]], [[1, 1, 1, 1]], [[1, 2, 3, 4]],
            [[1, 2, 3]], [[1, 2, 3]], [17], 1, 4, 4)
