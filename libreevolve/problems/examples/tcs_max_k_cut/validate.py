"""Check weighted gadgets for two-label inequality by exact enumeration."""

from __future__ import annotations

from collections.abc import Callable
from fractions import Fraction
from pathlib import Path
import re
from runpy import run_path
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from libreevolve.problems.benchmarks.tcs_hardness.gadget_verifier import GadgetVerification

_AUXILIARY_COUNTS = (2, 4)
_HELPER = "gadget_verifier.py"
_MAX_WEIGHT_COMPONENT = 999_999_999
_WEIGHT = re.compile(r"[0-9]{1,9}(?:/[0-9]{1,9})?")


class CaseGap(TypedDict):
    auxiliary: int
    completeness: str
    soundness: str
    gap: str
    relative_gap: str


class Details(TypedDict):
    reason: str | None
    gaps: list[CaseGap]


class Verdict(TypedDict):
    is_valid: bool
    score: float
    outputs: Details


def _invalid(reason: str) -> Verdict:
    return {"is_valid": False, "score": 0.0, "outputs": {"reason": reason, "gaps": []}}


def _valid_edge(edge: object) -> bool:
    if (type(edge) is not list and type(edge) is not tuple) or len(edge) not in (2, 3):
        return False
    if type(edge[0]) is not int or type(edge[1]) is not int:
        return False
    if len(edge) == 2:
        return True
    weight = edge[2]
    if type(weight) is int:
        return 0 < weight <= _MAX_WEIGHT_COMPONENT
    return type(weight) is str and _WEIGHT.fullmatch(weight) is not None


def _score(outputs: object, helper: Path) -> Verdict:
    if type(outputs) is not list or len(outputs) != len(_AUXILIARY_COUNTS):
        return _invalid("wrong_case_count")
    module = run_path(str(helper))
    verify: Callable[[int, int, int, list[list[int]], object], GadgetVerification] = module[
        "verify_max_k_cut_gadget"
    ]
    max_edges: int = module["MAX_EDGES"]
    relative_gaps: list[Fraction] = []
    details: list[CaseGap] = []
    for auxiliary, edges in zip(_AUXILIARY_COUNTS, outputs, strict=True):
        if (
            (type(edges) is not list and type(edges) is not tuple)
            or not 1 <= len(edges) <= max_edges
            or not all(_valid_edge(edge) for edge in edges)
        ):
            return _invalid(f"auxiliary={auxiliary}: expected bounded integer or rational edge rows")
        # The candidate chooses edges and weights, not the instance or truth table.
        gadget = verify(2, 2, auxiliary, [[0, 1], [1, 0]], edges)
        if not gadget.valid:
            return _invalid(f"auxiliary={auxiliary}: {'; '.join(gadget.issues)}")
        assert gadget.gap is not None and gadget.total_weight is not None
        relative_gap = gadget.gap / gadget.total_weight
        relative_gaps.append(relative_gap)
        details.append({
            "auxiliary": auxiliary,
            "completeness": str(gadget.completeness),
            "soundness": str(gadget.soundness),
            "gap": str(gadget.gap),
            "relative_gap": str(relative_gap),
        })
    return {
        "is_valid": True,
        "score": float(min(relative_gaps)),
        "outputs": {"reason": None, "gaps": details},
    }


def evaluate(code: str) -> Verdict:
    """Score the editable program on the two public auxiliary budgets."""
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
        outputs = [solve(auxiliary) for auxiliary in _AUXILIARY_COUNTS]
    except BaseException as error:
        return _invalid(f"candidate_raised:{type(error).__name__}")
    return _score(outputs, helper)


def reference_cases(root: str) -> list[int]:
    """Publish auxiliary budgets only."""
    return list(_AUXILIARY_COUNTS)


def reference_score(root: str, cases: object, outputs: object) -> Verdict:
    if (
        type(cases) is not list
        or any(type(count) is not int for count in cases)
        or tuple(cases) != _AUXILIARY_COUNTS
    ):
        return _invalid("unexpected_reference_cases")
    return _score(outputs, Path(root) / _HELPER)
