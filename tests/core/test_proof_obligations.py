"""Offline checks for the declarative finite-domain verifier."""

from collections import UserList
import itertools
import json
import sys
import builtins

import pytest

from libreevolve.core.proof_obligations import (
    ProofObligation,
    _verify_obligations_z3,
    verify_obligations,
)


def obligation(name, coefficients, op, bound=0, constant=0):
    return ProofObligation(name, coefficients, op, bound, constant)


_OPERATORS_FOR_TEST = {
    "<=": lambda value, bound: value <= bound,
    "<": lambda value, bound: value < bound,
    ">=": lambda value, bound: value >= bound,
    ">": lambda value, bound: value > bound,
    "==": lambda value, bound: value == bound,
    "!=": lambda value, bound: value != bound,
}


def test_conservation_and_named_counterexamples():
    domain = {"used": (0, 2), "remaining": (0, 2)}
    items = [
        obligation("conservation", {"used": 1, "remaining": 1}, "<=", 4),
        obligation("budget_overshoot", {"used": 1, "remaining": 1}, "<=", 2),
        obligation("threshold_inversion", {"used": 1, "remaining": -1}, "<=", 0),
        obligation("non_monotone_penalty", {"used": -1, "remaining": 1}, ">=", 0),
    ]
    report = verify_obligations(domain, items, max_assignments=20)
    assert report["schema"] == "libreevolve.proof_obligation_report.v1"
    assert [r["status"] for r in report["obligations"]] == [
        "proved", "disproved", "disproved", "disproved"
    ]
    for item, result in zip(items[1:], report["obligations"][1:]):
        assignment = result["counterexample"]
        assert all(lo <= assignment[k] <= hi for k, (lo, hi) in domain.items())
        value = item.constant + sum(c * assignment[k] for k, c in item.coefficients.items())
        assert not {"<=": value <= item.bound, ">=": value >= item.bound}[item.op]
    assert json.loads(json.dumps(report)) == report


def test_limits_order_empty_and_unsupported():
    domain = {"z": (0, 2), "a": (0, 2)}
    item = obligation("ordered", {"a": 1, "z": 1}, "!=", 2)
    assert verify_obligations(domain, [item], max_assignments=2)["obligations"][0]["status"] == "inconclusive"
    result = verify_obligations(domain, [item], max_assignments=3)["obligations"][0]
    assert result["counterexample"] == {"a": 0, "z": 2}
    assert result["assignments_checked"] == 3
    assert verify_obligations({"x": (1, 0)}, [obligation("empty", {"x": 1}, "<=")], max_assignments=0)["obligations"][0]["status"] == "proved"
    unsupported = obligation("unknown", {}, "nonlinear")
    assert verify_obligations({}, [unsupported], max_assignments=10)["obligations"][0]["status"] == "inconclusive"
    assert verify_obligations({}, [obligation("unit", {}, "==", 0)], max_assignments=0)["obligations"][0]["status"] == "proved"


@pytest.mark.parametrize("domain,limit", [({"x": (0, True)}, 1), ({"x": (0, 1.0)}, 1), ({"": (0, 1)}, 1), ({"x": (0,)}, 1), ({"x": (0, 1)}, True), ({"x": (0, 1)}, -1)])
def test_invalid_domain_and_limit(domain, limit):
    with pytest.raises(ValueError):
        verify_obligations(domain, [], max_assignments=limit)


@pytest.mark.parametrize("item", [obligation("x", {"missing": 1}, "=="), obligation("x", {"x": True}, "=="), obligation("x", {}, "==", 1.0), obligation("", {}, "==")])
def test_invalid_obligation(item):
    with pytest.raises(ValueError):
        verify_obligations({"x": (0, 1)}, [item], max_assignments=2)


def test_crosscheck_against_independent_enumeration():
    domain = {"x": (-2, 2), "y": (-1, 2)}
    comparisons = {"<=": lambda v, b: v <= b, "<": lambda v, b: v < b,
                   ">=": lambda v, b: v >= b, ">": lambda v, b: v > b,
                   "==": lambda v, b: v == b, "!=": lambda v, b: v != b}
    for a, b, threshold, op in itertools.product(range(-2, 3), range(-2, 3), range(-2, 3), comparisons):
        item = obligation("case", {"x": a, "y": b}, op, threshold, 1)
        expected = all(comparisons[op](a*x + b*y + 1, threshold) for x in range(-2, 3) for y in range(-1, 3))
        result = verify_obligations(domain, [item], max_assignments=20)["obligations"][0]
        assert (result["status"] == "proved") == expected
        if not expected:
            assignment = result["counterexample"]
            assert not comparisons[op](a*assignment["x"] + b*assignment["y"] + 1, threshold)


def test_exact_limit_can_complete_enumeration_and_large_domain_is_lazy():
    item = obligation("even", {"x": 2}, "!=", 1)
    result = verify_obligations({"x": (0, 2)}, [item], max_assignments=3)["obligations"][0]
    assert (result["status"], result["method"], result["assignments_checked"]) == ("proved", "enumeration", 3)
    result = verify_obligations({"x": (0, 2)}, [item], max_assignments=2)["obligations"][0]
    assert (result["status"], result["reason"]) == ("inconclusive", "work_limit")
    result = verify_obligations({"x": (0, 10**30)}, [item], max_assignments=1)["obligations"][0]
    assert result["status"] == "inconclusive"


def test_validation_precedes_empty_domain_or_easy_proofs():
    with pytest.raises(ValueError):
        verify_obligations({"x": (2, 1)}, [obligation("bad", {"absent": 1}, "<=")])
    with pytest.raises(ValueError):
        verify_obligations({}, [obligation("same", {}, "=="), obligation("same", {}, "==")])
    assert verify_obligations({"x": (2, 1)}, [obligation("unknown", {}, "unsupported")])["obligations"][0]["status"] == "inconclusive"


def test_obligations_accept_user_list_and_snapshot_once():
    class ReadOnce(UserList):
        def __iter__(self):
            assert not getattr(self, "read", False)
            self.read = True
            return super().__iter__()

    items = [obligation("unit", {}, "==")]
    expected = verify_obligations({}, items)
    assert verify_obligations({}, UserList(items)) == expected
    assert verify_obligations({}, ReadOnce(items)) == expected


@pytest.mark.parametrize("items", ["", b"", bytearray(), memoryview(b""), iter([])])
def test_reject_text_binary_and_non_sequences(items):
    with pytest.raises(ValueError, match="sequence"):
        verify_obligations({}, items)


def test_domain_endpoints_must_fit_json_integers():
    limit = 10**4300
    item = obligation("positive", {"x": 1}, "<=")
    for interval in [(limit, limit), (0, limit), (-limit, 0)]:
        with pytest.raises(ValueError, match="digits"):
            verify_obligations({"x": interval}, [item])
    limit = 10**min(4300, sys.get_int_max_str_digits() or 4300)
    for x in (limit - 1, 1 - limit):
        report = verify_obligations({"x": (x, x)}, [obligation("zero", {"x": 1}, "==")])
        assert json.loads(json.dumps(report))["obligations"][0]["counterexample"] == {"x": x}


def test_lower_json_conversion_limit(monkeypatch):
    monkeypatch.setattr(sys, "get_int_max_str_digits", lambda: 640)
    with pytest.raises(ValueError, match="640 decimal digits"):
        verify_obligations({"x": (0, 10**640)}, [])


def test_z3_absence_returns_exact_stdlib_report(monkeypatch):
    domain = {"x": (-2, 2)}
    items = [obligation("counterexample", {"x": 1}, "==", 3)]
    expected = verify_obligations(domain, items, max_assignments=20)
    original_import = builtins.__import__

    def import_without_z3(name, *args, **kwargs):
        if name == "z3":
            raise ImportError("simulated missing optional dependency")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_z3)
    assert _verify_obligations_z3(domain, items, max_assignments=20) == expected


def test_z3_matches_enumeration_for_all_operators():
    z3 = pytest.importorskip("z3")
    del z3
    domain = {"x": (-2, 2), "y": (-1, 2)}
    predicates = {
        "<=": lambda value, bound: value <= bound,
        "<": lambda value, bound: value < bound,
        ">=": lambda value, bound: value >= bound,
        ">": lambda value, bound: value > bound,
        "==": lambda value, bound: value == bound,
        "!=": lambda value, bound: value != bound,
    }
    items = [
        obligation(f"op_{op}", {"x": 2, "y": -1}, op, 1, 2)
        for op in predicates
    ]
    report = _verify_obligations_z3(domain, items)
    assignments = [
        {"x": x, "y": y}
        for x in range(-2, 3)
        for y in range(-1, 3)
    ]
    assert report["backend"] == "z3"
    assert [result["name"] for result in report["obligations"]] == [
        item.name for item in items
    ]
    for item, result in zip(items, report["obligations"]):
        holds = [
            predicates[item.op](
                item.constant + sum(c * point[name] for name, c in item.coefficients.items()),
                item.bound,
            )
            for point in assignments
        ]
        assert result["status"] == ("proved" if all(holds) else "disproved")
        if not all(holds):
            witness = result["counterexample"]
            assert witness in assignments
            value = item.constant + sum(
                c * witness[name] for name, c in item.coefficients.items()
            )
            assert not predicates[item.op](value, item.bound)


@pytest.mark.parametrize(
    "item",
    [
        obligation("budget_overshoot", {"used": 1, "remaining": 1}, "<=", 2),
        obligation("threshold_inversion", {"used": 1, "remaining": -1}, "<=", 0),
        obligation("non_monotone_penalty", {"used": -1, "remaining": 1}, ">=", 0),
    ],
)
def test_z3_named_counterexamples_match_complete_enumeration(item):
    pytest.importorskip("z3")
    domain = {"used": (0, 2), "remaining": (0, 2)}
    report = _verify_obligations_z3(domain, [item])
    result = report["obligations"][0]
    all_points = [
        {"used": used, "remaining": remaining}
        for used in range(3)
        for remaining in range(3)
    ]
    predicate = _OPERATORS_FOR_TEST[item.op]
    holds = [
        predicate(item.constant + item.coefficients.get("used", 0) * point["used"]
                  + item.coefficients.get("remaining", 0) * point["remaining"], item.bound)
        for point in all_points
    ]
    assert result["status"] == ("proved" if all(holds) else "disproved")
    assert result["status"] == "disproved"
    assert result["counterexample"] in all_points
    witness = result["counterexample"]
    assert not predicate(
        item.constant + item.coefficients.get("used", 0) * witness["used"]
        + item.coefficients.get("remaining", 0) * witness["remaining"],
        item.bound,
    )


def test_z3_even_inequality_and_complete_witness():
    pytest.importorskip("z3")
    proved = _verify_obligations_z3(
        {"x": (0, 4)}, [obligation("odd_gap", {"x": 2}, "!=", 3)]
    )["obligations"][0]
    disproved = _verify_obligations_z3(
        {"x": (0, 4)}, [obligation("hit", {"x": 2}, "!=", 6)]
    )["obligations"][0]
    assert proved["status"] == "proved"
    assert (disproved["status"], disproved["counterexample"]) == (
        "disproved", {"x": 3}
    )


def test_z3_distinguishes_names_containing_nul():
    pytest.importorskip("z3")
    domain = {"x": (0, 1), "x\x00y": (0, 1)}
    item = obligation("distinct", {"x": 1, "x\x00y": -1}, "==")
    result = _verify_obligations_z3(domain, [item])["obligations"][0]
    assert result["status"] == "disproved"
    witness = result["counterexample"]
    assert set(witness) == set(domain)
    assert witness["x"] != witness["x\x00y"]


@pytest.mark.parametrize("position", ["coefficient", "constant", "bound"])
@pytest.mark.parametrize("digits", [640, 4300])
@pytest.mark.parametrize("sign", [-1, 1])
def test_z3_large_integer_falls_back_to_stdlib(position, digits, sign):
    pytest.importorskip("z3")
    old_limit = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(digits)
        large = sign * 10**digits
        item = obligation(
            "large", {"x": large if position == "coefficient" else 1}, "==",
            bound=large if position == "bound" else 0,
            constant=large if position == "constant" else 0,
        )
        domain = {"x": (1, 1)}
        items = [item, obligation("ordinary", {"x": 1}, "==", 1)]
        expected = verify_obligations(domain, items)
        assert expected["obligations"][0]["status"] == "disproved"
        assert _verify_obligations_z3(domain, items) == expected
    finally:
        sys.set_int_max_str_digits(old_limit)
