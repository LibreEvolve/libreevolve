"""Independent finite U-set verifier; candidates provide only a witness."""

import base64
import math
from typing import Literal, TypedDict

MAX_WITNESS_SIZE = 512
# Python's minimum nonzero limit for decimal integer conversion is 640 digits.
_FIRST_ENCODED_MAXIMUM = 10**640


class InvalidVerdict(TypedDict):
    is_valid: Literal[False]
    reason: str
    sum_count: None
    difference_count: None
    maximum: None
    theta: None


class _ValidFields(TypedDict):
    is_valid: Literal[True]
    reason: None
    sum_count: int
    difference_count: int
    theta: float


class ValidVerdict(_ValidFields):
    maximum: int


Verdict = ValidVerdict | InvalidVerdict


class EncodedMaximum(TypedDict):
    encoding: Literal["base64-big-endian"]
    value: str


class EncodedVerdict(_ValidFields):
    maximum: EncodedMaximum


class EvaluationResult(TypedDict):
    theta: float
    is_valid: bool
    outputs: Verdict | EncodedVerdict


def _invalid(reason: str) -> InvalidVerdict:
    return {"is_valid": False, "reason": reason, "sum_count": None,
            "difference_count": None, "maximum": None, "theta": None}


def verify(raw: object) -> Verdict:
    """Check arbitrary solve() output for a list or tuple of distinct built-in ints.

    Valid witnesses retain their exact integer maximum, even beyond Python's
    decimal conversion limit. Malformed witnesses return an invalid verdict.
    """
    if type(raw) is not list and type(raw) is not tuple:
        return _invalid("malformed_output")
    if not 2 <= len(raw) <= MAX_WITNESS_SIZE:
        return _invalid("wrong_size")
    # A list can change between the early size check and the snapshot.
    witness = tuple(raw)
    if not 2 <= len(witness) <= MAX_WITNESS_SIZE:
        return _invalid("wrong_size")
    if any(type(value) is not int for value in witness):
        return _invalid("non_integer")
    if any(value < 0 for value in witness) or 0 not in witness:
        return _invalid("not_nonnegative_with_zero")
    if len(set(witness)) != len(witness):
        return _invalid("duplicate")
    maximum = max(witness)
    if maximum <= 0:
        return _invalid("nonpositive_maximum")
    sums = {a + b for a in witness for b in witness}
    differences = {a - b for a in witness for b in witness}
    sum_count, difference_count = len(sums), len(differences)
    # math.log accepts arbitrarily large Python integers without float conversion.
    theta = 1.0 + (math.log(difference_count) - math.log(sum_count)) / math.log(2 * maximum + 1)
    return {"is_valid": True, "reason": None, "sum_count": sum_count,
            "difference_count": difference_count, "maximum": maximum, "theta": theta}


def evaluate(code: str) -> EvaluationResult:
    """Run candidate Python source and return a JSON-safe score and verdict."""
    namespace: dict[str, object] = {"__name__": "_libreevolve_candidate"}
    verdict: Verdict
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
    except BaseException:
        verdict = _invalid("candidate_load_failed")
    else:
        solve = namespace.get("solve")
        if not callable(solve):
            verdict = _invalid("missing_solve")
        else:
            try:
                verdict = verify(solve())
            except BaseException:
                verdict = _invalid("candidate_failed")
    if not verdict["is_valid"]:
        return {"theta": 0.0, "is_valid": False, "outputs": verdict}

    outputs: ValidVerdict | EncodedVerdict = verdict
    maximum = verdict["maximum"]
    if maximum >= _FIRST_ENCODED_MAXIMUM:
        byte_count = (maximum.bit_length() + 7) // 8
        encoded: EncodedMaximum = {
            "encoding": "base64-big-endian",
            "value": base64.b64encode(maximum.to_bytes(byte_count, "big")).decode("ascii"),
        }
        outputs = {**verdict, "maximum": encoded}
    return {"theta": verdict["theta"], "is_valid": True, "outputs": outputs}
