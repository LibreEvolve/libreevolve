"""Deterministic validator for the ``sorting`` quickstart example (#257).

The candidate defines ``sort_list(lst)`` and returns a new ascending list.
:func:`evaluate` calls it once per fixed case with a fresh copy of the case
and recomputes ``accuracy`` (the fraction of exact matches with
``sorted(case)``) from the returned lists. Nothing the candidate reports about
its own score is read.

Validity: the candidate must define ``sort_list`` and every call must return a
plain ``list`` without raising. A well-formed but wrong result is valid and
lowers ``accuracy``; each such case gets a typed reason in ``outputs``. A
candidate that fails to load, lacks ``sort_list``, raises or returns a
non-list is invalid with ``accuracy`` 0.0 and one typed :class:`Rejection`.

The cases are generated with a run-local ``random.Random(SEED)``; the module
never reseeds the process-global generator.

Two entry points share one checker. :func:`evaluate` is the cascade validator,
run by the engine's local validator subprocess under the evaluator timeout
(``eval_timeout_sec``). :func:`reference_cases` and :func:`reference_score`
let this file be the verifier of a hash-pinned reference bundle
(``libreevolve.core.reference_verifier``): the candidate then runs in its own
``python -I`` process and this file sees only its JSON outputs.

Honesty boundary: stdlib-only so it runs under ``python -I -B``. Direct
``evaluate`` calls execute candidate code in the caller's process. Neither
path is a security sandbox.
"""

from __future__ import annotations

from enum import Enum
import random

SEED = 257
VERIFIER_SCHEMA = "libreevolve.examples.sorting.verdict.v1"


class Rejection(str, Enum):
    """Typed reasons a whole candidate is invalid."""

    CANDIDATE_LOAD_FAILED = "candidate_load_failed"
    MISSING_SORT_LIST = "missing_sort_list"
    CANDIDATE_RAISED = "candidate_raised"
    MALFORMED_OUTPUT = "malformed_output"


class CaseFailure(str, Enum):
    """Typed reasons one well-formed result does not match ``sorted(case)``."""

    WRONG_LENGTH = "wrong_length"
    NON_INTEGER_ELEMENT = "non_integer_element"
    NOT_A_PERMUTATION = "not_a_permutation"
    UNSORTED = "unsorted"


def build_cases() -> list[list[int]]:
    """The fixed, deterministic test cases."""
    rng = random.Random(SEED)
    cases: list[list[int]] = [
        [],
        [7],
        [3, 1, 2],
        [5, 3, 1, 4, 2],
        [-3, 0, 5, -1, 2],
        [1, 1, 1, 2, 1],
        [2, 2, 2, 2],
        list(range(10)),
        list(range(10, 0, -1)),
        [0, -1, 1, -2, 2, -3, 3],
    ]
    for length in (20, 57, 200):
        cases.append([rng.randint(-1000, 1000) for _ in range(length)])
    return cases


CASES: tuple[tuple[int, ...], ...] = tuple(tuple(case) for case in build_cases())


def classify(case: list[int] | tuple[int, ...], result: list) -> CaseFailure | None:
    """``None`` when ``result`` equals ``sorted(case)``, else the typed failure."""
    expected = sorted(case)
    if len(result) != len(expected):
        return CaseFailure.WRONG_LENGTH
    if any(type(value) is not int for value in result):
        return CaseFailure.NON_INTEGER_ELEMENT
    if sorted(result) != expected:
        return CaseFailure.NOT_A_PERMUTATION
    if result != expected:
        return CaseFailure.UNSORTED
    return None


def score_results(results: list) -> dict:
    """Verdict for one plain ``list`` result per case in :data:`CASES`."""
    passed = 0
    failures = []
    for index, (case, result) in enumerate(zip(CASES, results)):
        failure = classify(case, result)
        if failure is None:
            passed += 1
        else:
            failures.append({"case": index, "reason": failure.value})
    return _verdict(passed / len(CASES), None, None, failures)


def _verdict(accuracy: float, reason: Rejection | None, detail: str | None, failures: list) -> dict:
    return {
        "schema": VERIFIER_SCHEMA,
        "is_valid": reason is None,
        "accuracy": accuracy if reason is None else 0.0,
        "reason": reason.value if reason is not None else None,
        "detail": detail,
        "case_count": len(CASES),
        "failures": failures,
    }


def _invalid(reason: Rejection, detail: str) -> dict:
    return _verdict(0.0, reason, detail, [])


def _metrics(verdict: dict) -> dict:
    return {"accuracy": verdict["accuracy"], "is_valid": verdict["is_valid"], "outputs": verdict}


def evaluate(code: str) -> dict:
    """Cascade entry point: run ``sort_list`` on every case and score it."""
    namespace: dict = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
    except BaseException as exc:  # includes candidate SystemExit
        return _metrics(_invalid(Rejection.CANDIDATE_LOAD_FAILED, type(exc).__name__))
    sort_list = namespace.get("sort_list")
    if not callable(sort_list):
        return _metrics(_invalid(Rejection.MISSING_SORT_LIST, "sort_list is not defined"))
    results = []
    for index, case in enumerate(CASES):
        try:
            result = sort_list(list(case))
        except BaseException as exc:
            return _metrics(_invalid(Rejection.CANDIDATE_RAISED, f"case {index}: {type(exc).__name__}"))
        if type(result) is not list:
            return _metrics(
                _invalid(
                    Rejection.MALFORMED_OUTPUT,
                    f"case {index}: sort_list must return a list, got {type(result).__name__}",
                )
            )
        # Snapshot so later mutation by the candidate cannot change the verdict.
        results.append(list(result))
    try:
        return _metrics(score_results(results))
    except BaseException as exc:  # a hostile element can raise while compared
        return _metrics(_invalid(Rejection.MALFORMED_OUTPUT, type(exc).__name__))


def reference_cases(root: str) -> list:
    """Reference-bundle phase 1: the fixed cases as JSON lists."""
    del root
    return [list(case) for case in CASES]


def reference_score(root: str, cases: list, outputs: list) -> dict:
    """Reference-bundle phase 2: score the candidate's JSON outputs."""
    del root
    if (
        type(cases) is not list
        or any(
            type(case) is not list or any(type(value) is not int for value in case)
            for case in cases
        )
        or cases != [list(case) for case in CASES]
        or type(outputs) is not list
        or len(outputs) != len(CASES)
    ):
        verdict = _invalid(Rejection.MALFORMED_OUTPUT, "expected one output per case")
    elif any(type(output) is not list for output in outputs):
        verdict = _invalid(Rejection.MALFORMED_OUTPUT, "every output must be a list")
    else:
        verdict = score_results(outputs)
    return {"is_valid": verdict["is_valid"], "score": verdict["accuracy"], "reason": verdict["reason"]}
