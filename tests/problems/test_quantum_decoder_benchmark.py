"""Offline tests for exact single-component quantum recovery checking."""

from itertools import combinations
from pathlib import Path
import random

import pytest

from libreevolve.core.evaluator import CascadeEvaluator, preflight_evaluator_contracts
from libreevolve.problems.examples.quantum_syndrome_decoder import validate
from libreevolve.problems.examples.quantum_syndrome_decoder import quantum_checks
from libreevolve.problems.loader import load_problem
from libreevolve.problems.benchmarks import quantum_decoder
from libreevolve.problems.benchmarks.quantum_decoder import (
    make_code,
    sample_pauli_errors,
    syndrome,
    verify_recovery,
)


def test_public_checker_is_a_package_facade_for_the_companion_implementation():
    assert Path(quantum_decoder.__file__).name == "__init__.py"
    assert set(quantum_decoder.__all__) == {
        "BinaryCode", "RecoveryResult", "make_code", "sample_pauli_errors",
        "syndrome", "verify_recovery",
    }
    for name in quantum_decoder.__all__:
        assert getattr(quantum_decoder, name) is getattr(quantum_checks, name)


@pytest.mark.parametrize("family,distance", [("repetition", 3), ("repetition", 5),
                                               ("repetition", 7), ("surface", 3),
                                               ("surface", 5)])
def test_zero_single_flips_and_logical_flip(family, distance):
    code = make_code(family, distance)
    n = distance if family == "repetition" else distance**2
    zero = [0] * n
    assert syndrome(code, zero) == (0,) * len(code.parity_matrix)
    assert verify_recovery(code, zero, zero).valid
    assert not verify_recovery(code, zero, zero).logical_failure
    for index in range(n):
        error = zero.copy()
        error[index] = 1
        result = verify_recovery(code, error, error)
        assert result.valid and not result.logical_failure
        assert any(syndrome(code, error))
    logical_x = [1] * n if family == "repetition" else [1] * distance + [0] * (n - distance)
    assert not any(syndrome(code, logical_x))
    result = verify_recovery(code, zero, logical_x)
    assert result.valid and result.logical_failure


def test_surface_geometry_and_equivalent_recovery():
    code = make_code("surface", 3)
    assert code.parity_matrix == (
        (1, 1, 0, 1, 1, 0, 0, 0, 0),
        (0, 0, 0, 0, 1, 1, 0, 1, 1),
        (0, 1, 1, 0, 0, 0, 0, 0, 0),
        (0, 0, 0, 0, 0, 0, 1, 1, 0),
    )
    assert code.logical_observable == (1, 0, 0, 1, 0, 0, 1, 0, 0)
    # An X stabilizer at the left edge changes the physical recovery, not its class.
    stabilizer = [1, 0, 0, 1, 0, 0, 0, 0, 0]
    error = [0] * 9
    assert verify_recovery(code, error, stabilizer).valid
    assert not verify_recovery(code, error, stabilizer).logical_failure


@pytest.mark.parametrize("distance", [3, 5])
def test_surface_distance_and_x_stabilizer_commutation(distance):
    code = make_code("surface", distance)
    n = distance * distance
    # All smaller X errors with zero syndrome have trivial logical parity.
    for weight in range(1, distance):
        for indices in combinations(range(n), weight):
            error = [int(i in indices) for i in range(n)]
            if not any(syndrome(code, error)):
                assert not verify_recovery(code, [0] * n, error).logical_failure
    # Every interior X plaquette and its left/right boundary checks commutes with Z checks.
    supports = []
    for r in range(distance - 1):
        for c in range(distance - 1):
            if (r + c) % 2:
                supports.append([r*distance+c, r*distance+c+1,
                                 (r+1)*distance+c, (r+1)*distance+c+1])
    for r in range(distance - 1):
        if r % 2 == 0:
            supports.append([r*distance, (r+1)*distance])
        else:
            supports.append([r*distance+distance-1, (r+1)*distance+distance-1])
    for support in supports:
        x = [int(i in support) for i in range(n)]
        result = verify_recovery(code, [0] * n, x)
        assert result.valid and not result.logical_failure


def test_syndrome_validity_and_logical_failure_are_independent():
    code = make_code("repetition", 3)
    result = verify_recovery(code, [1, 0, 0], [0, 0, 0])
    assert not result.valid and result.logical_failure
    result = verify_recovery(code, [0, 1, 0], [0, 0, 0])
    assert not result.valid and not result.logical_failure


@pytest.mark.parametrize("bad", [None, "000", [0, 0], [0, 0, 0, 0],
                                 [False, 0, 0], [0., 0, 0], [2, 0, 0], [-1, 0, 0]])
def test_strict_recovery_and_error_validation(bad):
    code = make_code("repetition", 3)
    result = verify_recovery(code, [0, 0, 0], bad)
    assert not result.valid and result.logical_failure is None
    with pytest.raises(ValueError):
        syndrome(code, bad)
    with pytest.raises(ValueError):
        verify_recovery(code, bad, [0, 0, 0])


@pytest.mark.parametrize("bad", [memoryview(bytes(6)).cast("B", shape=(3, 2)),
                                 range(2**100)])
def test_unreadable_sequences_are_rejected(bad):
    code = make_code("repetition", 3)
    assert verify_recovery(code, [0, 0, 0], bad).logical_failure is None
    assert not verify_recovery(code, [0, 0, 0], bad).valid
    with pytest.raises(ValueError):
        syndrome(code, bad)
    with pytest.raises(ValueError):
        verify_recovery(code, bad, [0, 0, 0])


def test_each_sequence_is_captured_once_and_validated():
    class Changing(list):
        def __init__(self, first, later):
            super().__init__(first)
            self.first, self.later = first, later
            self.calls = 0

        def __iter__(self):
            self.calls += 1
            return iter(self.first if self.calls == 1 else self.later)

    code = make_code("repetition", 3)
    error = Changing([1, 1, 1], [0, 0, 0])
    recovery = Changing([0, 0, 0], [1, 1, 1])
    result = verify_recovery(code, error, recovery)
    assert result.valid and result.logical_failure
    assert error.calls == recovery.calls == 1
    class ThirdReadChanges(list):
        def __init__(self):
            super().__init__([1, 1, 1])
            self.calls = 0

        def __iter__(self):
            self.calls += 1
            return iter([1, 1, 1] if self.calls <= 2 else [0, 0, 0])

    result = verify_recovery(code, ThirdReadChanges(), [0, 0, 0])
    assert result.valid and result.logical_failure
    bad = Changing([0, 0, 2], [0, 0, 0])
    assert verify_recovery(code, [0, 0, 0], bad).logical_failure is None


@pytest.mark.parametrize("items", [[0, 0], [0, 0, 0, 0]])
def test_captured_length_is_checked_even_if_reported_length_matches(items):
    class Misreported(list):
        def __len__(self):
            return 3

    code = make_code("repetition", 3)
    bad = Misreported(items)
    assert verify_recovery(code, [0, 0, 0], bad).logical_failure is None
    with pytest.raises(ValueError):
        syndrome(code, bad)


def test_seeded_depolarizing_noise():
    code = make_code("surface", 3)
    shots = sample_pauli_errors(code, 1.0, 100, seed=19)
    assert shots == sample_pauli_errors(code, 1.0, 100, seed=19)
    assert shots != sample_pauli_errors(code, 1.0, 100, seed=20)
    assert set(p for shot in shots for p in shot) == {"X", "Y", "Z"}
    assert sample_pauli_errors(code, 0.0, 2, seed=19) == (("I",) * 9,) * 2
    for shot in shots:
        detectable = [int(p in ("X", "Y")) for p in shot]
        assert len(syndrome(code, detectable)) == 4


@pytest.mark.parametrize("family,distance", [("surface", 7), ("surface", 4),
                                               ("repetition", 1), ("repetition", True),
                                               ("unknown", 3)])
def test_invalid_code(family, distance):
    with pytest.raises(ValueError):
        make_code(family, distance)


@pytest.mark.parametrize("probability,shots,seed", [(-0.1, 1, 0), (1.1, 1, 0),
    (float("nan"), 1, 0), (True, 1, 0), (0.2, -1, 0), (0.2, True, 0),
    (0.2, 1, True)])
def test_invalid_noise_arguments(probability, shots, seed):
    with pytest.raises(ValueError):
        sample_pauli_errors(make_code("repetition", 3), probability, shots, seed=seed)


EXAMPLE = Path(validate.__file__).parent
SEED = (EXAMPLE / "initial_programs/seed.py").read_text(encoding="utf-8")


@pytest.mark.parametrize("distance", [3, 5])
def test_surface_lookup_beats_greedy_on_independent_calibration_shots(distance):
    # Look up correctable physical X events on just this patch. No shots from
    # either evaluation split are used to construct or compare the decoders.
    patch = make_code("surface", distance)
    n = distance**2
    lookup = {}
    for weight in range((distance - 1) // 2 + 1):
        for flipped in combinations(range(n), weight):
            error = [int(i in flipped) for i in range(n)]
            lookup.setdefault(syndrome(patch, error), error)
    candidate = SEED + f"\nlookup = {lookup!r}\n" + '''
_greedy = decode_syndrome

def decode_syndrome(syndrome, parity_matrix):
    if tuple(syndrome) in lookup:
        return lookup[tuple(syndrome)]
    return _greedy(syndrome, parity_matrix)
'''
    cases = (validate.NoiseCase("surface", distance, 0.08, 7450 + distance),)
    greedy = validate._evaluate(SEED, cases)
    matched = validate._evaluate(candidate, cases)
    assert greedy["is_valid"] and matched["is_valid"]
    assert matched["logical_accuracy"] > greedy["logical_accuracy"]


def test_logical_score_counts_x_and_y_but_not_z(monkeypatch):
    # The greedy decoder never flips the last chain qubit. Its X and Y faults
    # therefore leave logical X, even though their recoveries pass the checks.
    shots = (tuple("IIX"), tuple("IIY"), tuple("IIZ"), tuple("XII"), tuple("III"))
    monkeypatch.setattr(validate, "sample_pauli_errors", lambda *args, **kwargs: shots)
    actual = validate._evaluate(SEED, (validate.NoiseCase("repetition", 3, 0.1, 1),))
    assert actual == {"is_valid": True, "logical_accuracy": 0.6, "logical_error_rate": 0.4}


@pytest.mark.parametrize("bad", [
    "pass",
    "not valid Python",
    "def decode_syndrome(s, h): raise ValueError()",
    SEED + "\noriginal = decode_syndrome\ndef decode_syndrome(s, h): return tuple(original(s, h))",
    "def decode_syndrome(s, h): return [True] * len(h[0])",
    # Even after many good shots, overwriting inputs cannot make an
    # inconsistent recovery valid or preserve a partial score.
    SEED + '''
original = decode_syndrome

def decode_syndrome(s, h):
    if len(h[0]) != 9 or not any(s):
        return original(s, h)
    s[:] = [0] * len(s)
    h.clear()
    return [0] * 9
''',
])
def test_candidate_errors_invalidate_the_full_training_score(bad):
    assert validate.evaluate(bad) == {
        "is_valid": False, "logical_accuracy": 0.0, "logical_error_rate": 1.0,
    }


def test_training_and_post_search_shots_are_isolated(monkeypatch):
    observed = []

    def record(patch, probability, shots, *, seed):
        observed.append((patch.family, patch.distance, probability, seed))
        return sample_pauli_errors(patch, probability, shots, seed=seed)

    monkeypatch.setattr(validate, "sample_pauli_errors", record)
    state = random.getstate()
    training = validate.evaluate(SEED)
    assert training["is_valid"]
    assert observed == list(validate.TRAINING)
    assert [(family, d) for family, d, _, _ in observed] == [
        ("repetition", 3), ("repetition", 5), ("surface", 3),
    ]
    observed.clear()
    report = validate.evaluate_holdout(SEED)
    assert report["is_valid"]
    assert report["logical_accuracy"] == 1 - report["logical_error_rate"]
    assert [(family, d) for family, d, _, _ in observed] == [("repetition", 7), ("surface", 5)]
    assert min(p for _, _, p, _ in observed) > max(c.probability for c in validate.TRAINING)
    assert {seed for _, _, _, seed in observed}.isdisjoint(c.seed for c in validate.TRAINING)
    assert validate.evaluate(SEED) == training
    assert random.getstate() == state


def test_problem_loads_and_search_subprocess_never_needs_held_out_data():
    problem = load_problem(EXAMPLE)
    assert problem.primary_metric == "logical_accuracy"
    assert problem.held_out is not None
    material = str(problem.prompt_material())
    assert all(token not in material for token in ("noise_cases.json", "82017", "82018"))
    preflight_evaluator_contracts(problem)
    result = CascadeEvaluator(problem).evaluate(SEED, None)
    assert result.is_valid, (result.error, result.stderr)
    training = validate.evaluate(SEED)
    assert result.metrics == training
    assert result.fitness == training["logical_accuracy"]
