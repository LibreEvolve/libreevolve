"""Check fixed-size cubic graph constructions with the exact TCS verifier."""

from __future__ import annotations

from collections.abc import Callable
from fractions import Fraction
from pathlib import Path
from runpy import run_path
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from libreevolve.problems.benchmarks.tcs_hardness.ramanujan_verifier import (
        RamanujanVerification,
    )

_SIZES = (10, 14)
_DEGREE = 3
_HELPER = "ramanujan_verifier.py"


class Details(TypedDict):
    reason: str | None
    spectral_gap_lower_bounds: list[str]


class Verdict(TypedDict):
    is_valid: bool
    score: float
    outputs: Details


def _invalid(reason: str) -> Verdict:
    return {
        "is_valid": False,
        "score": 0.0,
        "outputs": {"reason": reason, "spectral_gap_lower_bounds": []},
    }


def _score(outputs: object, helper: Path) -> Verdict:
    if type(outputs) is not list or len(outputs) != len(_SIZES):
        return _invalid("wrong_case_count")
    verify: Callable[[int, object], RamanujanVerification] = run_path(str(helper))[
        "verify_ramanujan_graph"
    ]
    gaps: list[Fraction] = []
    for n, edges in zip(_SIZES, outputs, strict=True):
        expected_edges = n * _DEGREE // 2
        if (type(edges) is not list and type(edges) is not tuple) or len(edges) != expected_edges:
            return _invalid(f"n={n}: expected {expected_edges} integer edge pairs")
        if any(
            (type(edge) is not list and type(edge) is not tuple)
            or len(edge) != 2
            or any(type(v) is not int for v in edge)
            for edge in edges
        ):
            return _invalid(f"n={n}: expected integer edge pairs")
        graph = verify(n, edges)
        if not graph.valid:
            return _invalid(f"n={n}: {'; '.join(graph.issues)}")
        if graph.degree != _DEGREE or graph.nontrivial_lambda_upper is None:
            return _invalid(f"n={n}: expected a cubic graph with a verified spectrum")
        gaps.append(_DEGREE - graph.nontrivial_lambda_upper)
    return {
        "is_valid": True,
        "score": float(min(gaps)),
        "outputs": {
            "reason": None,
            "spectral_gap_lower_bounds": [str(gap) for gap in gaps],
        },
    }


def evaluate(code: str) -> Verdict:
    """Score the editable program on the two public sizes."""
    validator = Path(__file__).resolve()
    helper = validator.with_name(_HELPER)
    if not helper.is_file():
        # Direct evaluation from the bundled example directory, before init.
        helper = validator.parents[2] / "benchmarks" / "tcs_hardness" / _HELPER
    namespace: dict[str, object] = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
        solve = namespace.get("solve")
        if not callable(solve):
            return _invalid("missing_solve")
        outputs = [solve(n) for n in _SIZES]
    except BaseException as error:
        return _invalid(f"candidate_raised:{type(error).__name__}")
    return _score(outputs, helper)


def reference_cases(root: str) -> list[int]:
    """Publish sizes only; the seed and the verifier are not candidate inputs."""
    return list(_SIZES)


def reference_score(root: str, cases: object, outputs: object) -> Verdict:
    if type(cases) is not list or any(type(n) is not int for n in cases) or tuple(cases) != _SIZES:
        return _invalid("unexpected_reference_cases")
    return _score(outputs, Path(root) / _HELPER)
