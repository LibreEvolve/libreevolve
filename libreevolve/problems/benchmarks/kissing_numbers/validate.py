"""Exact Lemma 1 integral-vector verification and local cascade evaluator."""
from __future__ import annotations

from libreevolve.problems.benchmarks.geometry_validators import (
    MAX_KISSING_DIMENSION,
    MAX_KISSING_POINTS,
    verify_kissing_configuration,
)

DIMENSION = 11
# Python permits decimal conversion up to 640 digits even at its lowest limit.
_HEX_THRESHOLD = 10**640


def verify(points: object, dimension: int = DIMENSION) -> dict:
    """Verify an integral witness and report the exact squared-distance margin.

    At least two vectors are required so the minimum pairwise separation is
    defined. The independent angle verifier checks the directions of centers
    2*x/||x|| without numerically computing square roots or unit vectors.
    """
    result = {
        "is_valid": False,
        "dimension": dimension,
        "count": None,
        "min_squared_separation": None,
        "max_squared_norm": None,
        "margin": None,
        "angle_valid": None,
        "reason": None,
    }

    def reject(reason: str) -> dict:
        result["reason"] = reason
        return result

    if type(dimension) is not int or not 1 <= dimension <= MAX_KISSING_DIMENSION:
        return reject("invalid dimension")
    if type(points) is not list and type(points) is not tuple:
        return reject("points must be a list or tuple")
    # Bound copies before taking snapshots, then validate the snapshots themselves.
    if len(points) > MAX_KISSING_POINTS:
        result["count"] = len(points)
        return reject("point count out of range")
    snapshot = tuple(points)
    result["count"] = len(snapshot)
    if not 2 <= len(snapshot) <= MAX_KISSING_POINTS:
        return reject("point count out of range")
    vectors = []
    for point in snapshot:
        if (type(point) is not list and type(point) is not tuple) or len(point) != dimension:
            return reject("each point must have the requested dimension")
        vector = tuple(point)
        if len(vector) != dimension:
            return reject("each point must have the requested dimension")
        if any(type(value) is not int for value in vector):
            return reject("coordinates must be Python integers")
        if not any(vector):
            return reject("zero vector")
        vectors.append(vector)

    max_norm = max(sum(x * x for x in point) for point in vectors)
    min_distance = min(
        sum((a - b) ** 2 for a, b in zip(vectors[i], vectors[j]))
        for i in range(len(vectors))
        for j in range(i + 1, len(vectors))
    )
    margin = min_distance - max_norm
    result.update(max_squared_norm=max_norm, min_squared_separation=min_distance, margin=margin)
    if margin < 0:
        return reject("minimum squared separation is less than maximum squared norm")
    angle = verify_kissing_configuration(vectors, dimension)
    result["angle_valid"] = angle.valid
    if not angle.valid:
        return reject("independent angle check failed: " + "; ".join(angle.issues))
    result["count"] = len(vectors)
    result["is_valid"] = True
    return result


def evaluate(code: str) -> dict:
    """Run solve(11) and return the witness count as the objective.

    Candidate code runs in the caller's process; this is not a sandbox.
    """
    namespace = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
        solve = namespace.get("solve")
        if not callable(solve):
            raise ValueError("solve is not defined")
        verdict = verify(solve(DIMENSION), DIMENSION)
    except (Exception, SystemExit) as exc:
        verdict = {"is_valid": False, "count": None, "reason": type(exc).__name__}
    for field in ("max_squared_norm", "min_squared_separation", "margin"):
        value = verdict.get(field)
        if value is not None and abs(value) >= _HEX_THRESHOLD:
            verdict[field] = hex(value)
    return {
        "is_valid": verdict["is_valid"],
        "count": verdict["count"] if verdict["is_valid"] else 0,
        "outputs": verdict,
    }
