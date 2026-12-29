"""Single-round, ideal Z-check measurements under seeded depolarizing noise."""

import json
from pathlib import Path
from typing import NamedTuple, TypedDict

if __package__:
    from .quantum_checks import make_code, sample_pauli_errors, syndrome, verify_recovery
else:  # The evaluator loads validate.py with its directory on the import path.
    from quantum_checks import make_code, sample_pauli_errors, syndrome, verify_recovery


class NoiseCase(NamedTuple):
    family: str
    distance: int
    probability: float
    seed: int


class Metrics(TypedDict):
    is_valid: bool
    logical_accuracy: float
    logical_error_rate: float


SHOTS_PER_CASE = 256
TRAINING = (
    NoiseCase("repetition", 3, 0.06, 3101),
    NoiseCase("repetition", 5, 0.06, 3102),
    NoiseCase("surface", 3, 0.06, 3103),
)


def _evaluate(code: str, cases: tuple[NoiseCase, ...]) -> Metrics:
    invalid: Metrics = {"is_valid": False, "logical_accuracy": 0.0, "logical_error_rate": 1.0}
    namespace: dict[str, object] = {"__name__": "_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
    except (Exception, SystemExit):
        return invalid
    decode = namespace.get("decode_syndrome")
    if not callable(decode):
        return invalid

    failures = total = 0
    for case in cases:
        patch = make_code(case.family, case.distance)
        shots = sample_pauli_errors(patch, case.probability, SHOTS_PER_CASE, seed=case.seed)
        for shot in shots:
            error = tuple(int(pauli in ("X", "Y")) for pauli in shot)
            # Keep the original error and checks independent of candidate mutations.
            observed = list(syndrome(patch, error))
            matrix = [list(row) for row in patch.parity_matrix]
            try:
                recovery = decode(observed, matrix)
            except (Exception, SystemExit):
                return invalid
            if type(recovery) is not list:
                return invalid
            result = verify_recovery(patch, error, recovery)
            if not result.valid:
                return invalid
            failures += int(result.logical_failure is True)
            total += 1
    rate = failures / total
    return {"is_valid": True, "logical_accuracy": 1.0 - rate, "logical_error_rate": rate}


def evaluate(code: str) -> Metrics:
    """Search fitness uses only the smaller training patches."""
    return _evaluate(code, TRAINING)


def evaluate_holdout(code: str) -> Metrics:
    """Explicit post-search report for a frozen candidate, with fresh state."""
    path = Path(__file__).parent / "held_out" / "noise_cases.json"
    rows = json.loads(path.read_text(encoding="utf-8"))
    return _evaluate(code, tuple(NoiseCase(**row) for row in rows))
