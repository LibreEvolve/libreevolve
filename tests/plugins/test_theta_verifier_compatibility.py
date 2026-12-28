"""Exercise declaration comparison only; no verifier or candidate is run."""

import copy
import json
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pytest

CASES = Path(__file__).resolve().parents[2] / "docs/research/thetaevolve/verifier-cases.json"
FIELDS = {
    "source": ("paper_id", "version", "pdf_sha256", "locator"),
    "evaluator": ("identifier", "revision"),
    "objective": ("convention", "direction", "tolerance"),
    "input": ("identifier", "sha256"),
    "output": ("claim_id", "producer", "artifact_sha256"),
}
CONVENTIONS = {
    "circle-strict": ("maximize", Decimal("0")),
    "circle-tolerant": ("maximize", Decimal("0.000001")),
    "c3-earlier": ("minimize", Decimal("0")),
    "c3-corrected": ("minimize", Decimal("0")),
}


def valid(declaration):
    if not isinstance(declaration, dict) or declaration.get("schema") != "libreevolve.verifier_declaration.v1":
        return False
    for section, fields in FIELDS.items():
        obj = declaration.get(section)
        if not isinstance(obj, dict):
            return False
        for field in fields:
            if not isinstance(obj.get(field), str) or not obj[field].strip():
                return False
    for section, field in (("source", "pdf_sha256"), ("input", "sha256"), ("output", "artifact_sha256")):
        digest = declaration[section][field]
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            return False
    objective = declaration["objective"]
    try:
        tolerance = Decimal(objective["tolerance"])
    except InvalidOperation:
        return False
    if not tolerance.is_finite() or tolerance < 0:
        return False
    return CONVENTIONS.get(objective["convention"]) == (objective["direction"], tolerance)


def compatible(left, right):
    if not valid(left) or not valid(right):
        return False
    # Provenance describes each claim; different output artifacts can be compared.
    return all(left[section][key] == right[section][key]
               for section in ("source", "evaluator", "input") for key in FIELDS[section]) and (
        left["objective"]["convention"] == right["objective"]["convention"]
        and left["objective"]["direction"] == right["objective"]["direction"]
        and Decimal(left["objective"]["tolerance"]) == Decimal(right["objective"]["tolerance"])
    )


def cases():
    return json.loads(CASES.read_text(encoding="utf-8"))["cases"]


def test_fictional_pairs():
    items = cases()
    assert {item["name"] for item in items} == {
        "strict-match", "tolerant-match", "c3-earlier-match", "c3-corrected-match",
        "circle-convention-mismatch", "c3-convention-mismatch", "tolerance-mismatch",
        "missing-evaluator", "missing-input", "missing-provenance",
    }
    for item in items:
        assert compatible(item["left"], item["right"]) is item["compatible"], item["name"]


@pytest.mark.parametrize("section,field", [(s, f) for s, fields in FIELDS.items() for f in fields])
def test_missing_fields_are_never_compatible(section, field):
    left = cases()[0]["left"]
    right = copy.deepcopy(left)
    del right[section][field]
    assert not compatible(left, right)
    assert not compatible(right, left)


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-1", "not-a-number", ""])
def test_invalid_tolerance(value):
    left = cases()[0]["left"]
    right = copy.deepcopy(left)
    right["objective"]["tolerance"] = value
    assert not compatible(left, right)


def test_identity_changes_and_claim_provenance():
    left = cases()[0]["left"]
    for section, field in (("source", "version"), ("source", "locator"), ("evaluator", "revision"), ("input", "identifier")):
        right = copy.deepcopy(left)
        right[section][field] += "-different"
        assert not compatible(left, right)
    right = copy.deepcopy(left)
    right["output"]["claim_id"] = "another-fictional-claim"
    assert compatible(left, right)
    right["output"]["artifact_sha256"] = "invalid"
    assert not compatible(left, right)


def test_schema_and_numeric_tolerance():
    left = cases()[0]["left"]
    right = copy.deepcopy(left)
    right["objective"]["tolerance"] = "0.0"
    assert compatible(left, right)
    right["schema"] = "unknown"
    assert not compatible(left, right)
