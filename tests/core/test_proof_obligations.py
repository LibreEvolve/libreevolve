"""Offline checks for the declarative finite-domain verifier."""

from collections import UserList
import itertools
import json
import sys

import pytest

from libreevolve.core.proof_obligations import ProofObligation, verify_obligations


def obligation(name, coefficients, op, bound=0, constant=0):
    return ProofObligation(name, coefficients, op, bound, constant)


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
