"""Exact arithmetic checks for the public graceful-labeling cases."""

from __future__ import annotations

from collections.abc import Callable
from typing import TypedDict


class Graph(TypedDict):
    vertices: int
    edges: list[list[int]]


def training_cases() -> list[Graph]:
    """Fresh public paths, stars and caterpillars for each evaluation."""
    return [
        {"vertices": 2, "edges": [[0, 1]]},
        {"vertices": 5, "edges": [[i, i + 1] for i in range(4)]},
        {"vertices": 6, "edges": [[3, i] for i in range(6) if i != 3]},
        {
            "vertices": 8,
            "edges": [[4, 2], [2, 7], [7, 1], [4, 0], [2, 3], [7, 5], [1, 6]],
        },
        {
            "vertices": 9,
            "edges": [[4, 2], [4, 0], [4, 3], [4, 1], [1, 7], [7, 8], [7, 5], [8, 6]],
        },
    ]


def check_labeling(graph: Graph, labels: object) -> tuple[str | None, int]:
    """Return the failure reason and the count of distinct edge differences."""
    if type(labels) is not list or len(labels) != graph["vertices"]:
        return "wrong_label_shape", 0
    edge_count = len(graph["edges"])
    if any(type(value) is not int or not 0 <= value <= edge_count for value in labels):
        return "invalid_vertex_label", 0
    if len(set(labels)) != len(labels):
        return "duplicate_vertex_label", 0
    weights = {abs(labels[u] - labels[v]) for u, v in graph["edges"]}
    if len(weights) != edge_count:
        return "duplicate_edge_difference", len(weights)
    return None, len(weights)


def _invalid(reason: str) -> dict:
    return {
        "is_valid": False,
        "exact_graceful": 0,
        "distinct_weight_fraction": 0.0,
        "outputs": {"reason": reason, "failures": []},
    }


def score_labelings(cases: list[Graph], outputs: list[object]) -> dict:
    """Score corresponding graphs and candidate labels without running code."""
    if not cases or len(outputs) != len(cases):
        return _invalid("wrong_case_count")
    fractions = []
    failures = []
    structurally_valid = True
    for index, (case, labels) in enumerate(zip(cases, outputs, strict=True)):
        reason, distinct = check_labeling(case, labels)
        edge_count = len(case["edges"])
        fractions.append(distinct / edge_count if edge_count else float(reason is None))
        if reason is not None:
            failures.append({"case": index, "reason": reason})
            structurally_valid &= reason == "duplicate_edge_difference"
    return {
        "is_valid": structurally_valid,
        "exact_graceful": int(not failures),
        "distinct_weight_fraction": sum(fractions) / len(fractions),
        "outputs": {"reason": failures[0]["reason"] if failures else None, "failures": failures},
    }


def score_solver(solve: Callable[[Graph], object], cases: list[Graph]) -> dict:
    """Run the solver on fresh inputs and score snapshots against the original graphs."""
    outputs = []
    for case in cases:
        try:
            result = solve(
                {"vertices": case["vertices"], "edges": [edge.copy() for edge in case["edges"]]}
            )
        except BaseException as error:
            return _invalid(f"candidate_raised:{type(error).__name__}")
        # Snapshot plain lists before the next call can mutate them.
        outputs.append(result.copy() if type(result) is list else None)
    return score_labelings(cases, outputs)


def evaluate(code: str) -> dict:
    """Cascade entry point for the training graphs only."""
    namespace: dict = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
    except BaseException as error:
        return _invalid(f"candidate_load_failed:{type(error).__name__}")
    solve = namespace.get("solve")
    if not callable(solve):
        return _invalid("missing_solve")
    return score_solver(solve, training_cases())


def reference_cases(root: str) -> list[Graph]:
    """Reference-bundle input consists only of the public graphs."""
    del root
    return training_cases()


def _matches_json_structure(value: object, expected: object) -> bool:
    """Compare canonical JSON values without Python's cross-type equality."""
    if type(value) is not type(expected):
        return False
    if type(expected) is dict:
        return all(type(key) is str for key in value) and value.keys() == expected.keys() and all(
            _matches_json_structure(value[key], item) for key, item in expected.items()
        )
    if type(expected) is list:
        return len(value) == len(expected) and all(
            _matches_json_structure(actual, canonical)
            for actual, canonical in zip(value, expected, strict=True)
        )
    return value == expected


def reference_score(root: str, cases: list[Graph], outputs: list[object]) -> dict:
    """Reference CLI acceptance requires exact graceful labeling on every case."""
    del root
    verdict = (
        score_labelings(cases, outputs)
        if _matches_json_structure(cases, training_cases()) and type(outputs) is list
        else _invalid("unexpected_reference_cases_or_outputs")
    )
    return {
        "is_valid": verdict["is_valid"],
        "score": float(verdict["exact_graceful"]),
        "reason": verdict["outputs"]["reason"],
        "distinct_weight_fraction": verdict["distinct_weight_fraction"],
    }
