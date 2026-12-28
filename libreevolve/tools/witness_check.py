"""Portable entry point helpers for exact matrix multiplication witnesses.

The exporter appends this file to the dependency-free tensor verifier source.
"""

import json
from pathlib import Path
import sys
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from libreevolve.problems.benchmarks.tensor_rank_witness import WitnessVerification


def check_bundle(
    data: object, verify: Callable[[Any, Any], "WitnessVerification"]
) -> "WitnessVerification":
    """Check both the witness and the field, shape and rank in its claim."""
    if not isinstance(data, dict) or set(data) != {"claim", "witness"}:
        raise ValueError("bundle must contain claim and witness")
    claim = data["claim"]
    if not isinstance(claim, dict):
        raise ValueError("claim must be an object")
    field = claim.get("field")
    shape = claim.get("expected_shape")
    rank = claim.get("claimed_rank")
    if (not isinstance(field, str) or field not in ("Z", "Q", "R", "C", "F2")
            or not isinstance(shape, list) or len(shape) != 3
            or any(type(x) is not int or x < 1 for x in shape)
            or type(rank) is not int or rank < 1):
        raise ValueError("claim requires a field, positive expected_shape and claimed_rank")
    result = verify(data["witness"], field)
    if not result.valid:
        raise ValueError("witness rejected: " + "; ".join(result.issues))
    if result.shape != tuple(shape) or result.claimed_rank != rank:
        raise ValueError("claim dimensions or rank do not match witness")
    return result


def main(verify: Callable[[Any, Any], "WitnessVerification"]) -> int:
    """Verify witness.json beside the script, independent of the working directory."""
    try:
        data = json.loads((Path(__file__).resolve().parent / "witness.json").read_text(encoding="utf-8"))
        result = check_bundle(data, verify)
    except (ValueError, TypeError, OSError, RecursionError) as exc:
        print(f"Verification failed: {exc}", file=sys.stderr)
        return 1
    n, m, p = result.shape
    print(f"Verified upper bound: rank(<{n},{m},{p}>) <= {result.claimed_rank} over {result.field}")
    return 0
