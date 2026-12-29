"""Self-contained integer validator for the pinned van der Waerden bundle."""

from typing import TypedDict


class Case(TypedDict):
    colors: int
    k: int
    target: int


class Evaluation(TypedDict):
    is_valid: bool
    total_length: int
    outputs: dict[str, object]


def reference_cases(root: str) -> list[Case]:
    """Return fresh public inputs for training and reference verification."""
    return [
        {"colors": 2, "k": 4, "target": 34},
        {"colors": 2, "k": 5, "target": 177},
        {"colors": 3, "k": 3, "target": 26},
    ]


def check_coloring(case: Case, coloring: object) -> str | None:
    """Check a submitted prefix against a trusted case, without truncation."""
    if type(coloring) is not list or not 1 <= len(coloring) <= case["target"]:
        return "invalid_prefix"
    if any(type(c) is not int or not 0 <= c < case["colors"] for c in coloring):
        return "invalid_color"

    # The CLI stages only this file. Check each progression by its last index
    # so the bundle needs no imports from the installed project.
    span = case["k"] - 1
    for end in range(span, len(coloring)):
        for step in range(1, end // span + 1):
            start = end - span * step
            if len(set(coloring[start : end + 1 : step])) == 1:
                return "monochromatic_progression"
    return None


def _invalid(reason: str, index: int | None = None) -> Evaluation:
    return {
        "is_valid": False,
        "total_length": 0,
        "outputs": {"reason": reason, "case": index},
    }


def _score(outputs: list[object]) -> Evaluation:
    cases = reference_cases("")
    if type(outputs) is not list or len(outputs) != len(cases):
        return _invalid("wrong_case_count")
    lengths: list[int] = []
    for index, (case, coloring) in enumerate(zip(cases, outputs, strict=True)):
        reason = check_coloring(case, coloring)
        if reason is not None:
            return _invalid(reason, index)
        assert isinstance(coloring, list)
        lengths.append(len(coloring))
    return {
        "is_valid": True,
        "total_length": sum(lengths),
        "outputs": {"reason": None, "lengths": lengths},
    }


def evaluate(code: str) -> Evaluation:
    """Run the training candidate and snapshot each result before the next call."""
    namespace: dict[str, object] = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
        solve = namespace.get("solve")
        if not callable(solve):
            return _invalid("missing_solve")
        outputs: list[object] = []
        for case in reference_cases(""):
            coloring = solve(case)
            outputs.append(coloring.copy() if type(coloring) is list else None)
    except Exception as error:
        return _invalid(f"candidate_raised:{type(error).__name__}")
    return _score(outputs)


def reference_score(root: str, cases: list[Case], outputs: list[object]) -> dict[str, object]:
    """Require the exact ordered JSON cases, including integer (not float) values."""
    if type(cases) is not list or any(
        type(case) is not dict or any(type(v) is not int for v in case.values())
        for case in cases
    ) or cases != reference_cases(root):
        return {"is_valid": False, "score": 0, "reason": "unexpected_cases"}
    result = _score(outputs)
    return {"is_valid": result["is_valid"], "score": result["total_length"], **result["outputs"]}
