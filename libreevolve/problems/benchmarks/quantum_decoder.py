"""Exact binary X-component recovery checks for small CSS codes.

Repetition data qubits are indexed 0..d-1; Z checks join consecutive
qubits and logical Z is qubit 0. The rotated planar patch has d*d data
qubits indexed row-major, i = r*d+c. Its Z checks are the four corners of
each interior square with even r+c, plus pairs on the top at odd c and
on the bottom at even c. Logical Z is the leftmost column. These choices
specify the boundaries as well as the logical observable; they describe one
encoded qubit. The checker handles the X component of Pauli errors only:
X and Y are detectable by Z checks, while I and Z are not.

This module neither runs candidate code nor chooses training or held-out
noise schedules. Callers own those boundaries.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import islice
from random import Random


@dataclass(frozen=True)
class BinaryCode:
    """A fixed parity matrix and logical Z observable, in data-qubit order."""

    family: str
    distance: int
    parity_matrix: tuple[tuple[int, ...], ...]
    logical_observable: tuple[int, ...]


@dataclass(frozen=True)
class RecoveryResult:
    """Syndrome validity and logical parity of the residual X error.

    Malformed recoveries have no defined logical parity. A well-formed but
    syndrome-inconsistent recovery still has a separately measured parity;
    it does not represent a successful recovery to the code space.
    """

    valid: bool
    logical_failure: bool | None


def make_code(family: str, distance: int) -> BinaryCode:
    """Construct one of the supported repetition or rotated planar codes."""
    if type(distance) is not int or not (
        (family == "repetition" and distance in (3, 5, 7))
        or (family == "surface" and distance in (3, 5))
    ):
        raise ValueError("unsupported code family or distance")
    n = distance if family == "repetition" else distance * distance
    supports: list[list[int]] = []
    if family == "repetition":
        supports = [[i, i + 1] for i in range(distance - 1)]
        logical = [0]
    else:
        for r in range(distance - 1):
            for c in range(distance - 1):
                if (r + c) % 2 == 0:
                    supports.append([r * distance + c, r * distance + c + 1,
                                     (r + 1) * distance + c, (r + 1) * distance + c + 1])
        supports.extend([[c, c + 1] for c in range(1, distance - 1, 2)])
        supports.extend([[(distance - 1) * distance + c,
                          (distance - 1) * distance + c + 1]
                         for c in range(0, distance - 1, 2)])
        logical = [r * distance for r in range(distance)]

    def row(indices: list[int]) -> tuple[int, ...]:
        return tuple(int(i in indices) for i in range(n))

    return BinaryCode(family, distance, tuple(row(s) for s in supports), row(logical))


def _binary_vector(value: object, n: int) -> tuple[int, ...] | None:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return None
    try:
        if isinstance(value, memoryview) and value.ndim != 1:
            return None
        if len(value) != n:
            return None
        vector = tuple(islice(iter(value), n + 1))
    except Exception:
        return None
    if len(vector) != n or any(type(bit) is not int or bit not in (0, 1) for bit in vector):
        return None
    return vector


def _syndrome(code: BinaryCode, vector: tuple[int, ...]) -> tuple[int, ...]:
    return tuple(sum(a * b for a, b in zip(row, vector)) % 2
                 for row in code.parity_matrix)


def syndrome(code: BinaryCode, error: object) -> tuple[int, ...]:
    """Compute H times an X-component error over F_2; reject malformed input."""
    vector = _binary_vector(error, len(code.logical_observable))
    if vector is None:
        raise ValueError("error must be a binary vector of the code's length")
    return _syndrome(code, vector)


def verify_recovery(code: BinaryCode, error: object, recovery: object) -> RecoveryResult:
    """Check Hc=He and measure logical Z on the residual error e+c."""
    error_vector = _binary_vector(error, len(code.logical_observable))
    if error_vector is None:
        raise ValueError("error must be a binary vector of the code's length")
    vector = _binary_vector(recovery, len(code.logical_observable))
    if vector is None:
        return RecoveryResult(False, None)
    residual = tuple(a ^ b for a, b in zip(error_vector, vector))
    logical = bool(sum(a * b for a, b in zip(code.logical_observable, residual)) % 2)
    return RecoveryResult(_syndrome(code, vector) == _syndrome(code, error_vector), logical)


def sample_pauli_errors(code: BinaryCode, probability: float, shots: int, *,
                        seed: int) -> tuple[tuple[str, ...], ...]:
    """Sample independent I/X/Y/Z errors: P(I)=1-p, P(X/Y/Z)=p/3.

    A local PRNG ensures deterministic replay without mutating global state.
    Convert each shot to binary via ``int(pauli in ('X', 'Y'))`` before
    computing its syndrome or checking a recovery.
    """
    if (type(probability) not in (int, float) or not 0 <= probability <= 1
            or type(shots) is not int or shots < 0 or type(seed) is not int):
        raise ValueError("invalid noise probability, shot count, or seed")
    rng = Random(seed)
    n = len(code.logical_observable)
    return tuple(tuple(rng.choice(('X', 'Y', 'Z')) if rng.random() < probability else 'I'
                       for _ in range(n)) for _ in range(shots))
