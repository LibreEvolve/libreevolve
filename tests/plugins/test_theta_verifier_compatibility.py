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
    # This examples-only checker accepts only the documented fictional label
    # and lowercase SHA-256 revision form; branch aliases are not pins.
    revision = declaration["evaluator"]["revision"]
    if revision != "fictional-revision-1" and (
        len(revision) != 64 or any(c not in "0123456789abcdef" for c in revision)
    ):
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


def strict_loads(raw):
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key: {key}")
            result[key] = value
        return result

    def reject_constant(value):
        raise ValueError(f"non-standard JSON constant: {value}")

    return json.loads(raw, object_pairs_hook=unique_object, parse_constant=reject_constant)


def cases():
    return strict_loads(CASES.read_text(encoding="utf-8"))["cases"]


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


def test_immutable_evaluator_pin_examples():
    left = copy.deepcopy(cases()[0]["left"])
    right = copy.deepcopy(left)

    # The existing fictional revision convention and the contract's lowercase
    # 64-character digest form are both accepted as immutable revision claims.
    assert left["evaluator"]["revision"] == "fictional-revision-1"
    assert compatible(left, right)
    left["evaluator"]["revision"] = "a" * 64
    right["evaluator"]["revision"] = "a" * 64
    assert compatible(left, right)

    # Equal moving aliases do not become a pin through string equality.
    for alias in ("main", "develop", "release"):
        left["evaluator"]["revision"] = alias
        right["evaluator"]["revision"] = alias
        assert not compatible(left, right)

    # Two well-formed but distinct digest pins are a mismatch.
    left["evaluator"]["revision"] = "a" * 64
    right["evaluator"]["revision"] = "b" * 64
    assert not compatible(left, right)


def duplicate_key_raw(declaration, key, earlier_value, escaped_key=False):
    raw = json.dumps(declaration)
    target = json.dumps(key) + ":"
    encoded_key = target
    if escaped_key:
        encoded_key = encoded_key.replace("i", r"\u0069")
    head, tail = raw.split(target, 1)
    return head + encoded_key + json.dumps(earlier_value) + "," + target + tail


@pytest.mark.parametrize("side", ["left", "right"])
@pytest.mark.parametrize(
    "key,earlier_value,escaped_key",
    [
        ("revision", "mismatch", False),
        ("revision", "mismatch", True),
        ("claim_id", "mismatch", False),
        ("schema", "unknown", False),
    ],
    ids=["repeated-key", "escaped-equivalent-key", "output-provenance", "schema"],
)
def test_raw_duplicate_keys_are_rejected_before_comparison(
    side, key, earlier_value, escaped_key
):
    left = cases()[0]["left"]
    right = copy.deepcopy(left)
    duplicate = duplicate_key_raw(left, key, earlier_value, escaped_key)
    left_raw, right_raw = json.dumps(left), json.dumps(right)
    if side == "left":
        left_raw = duplicate
    else:
        right_raw = duplicate

    with pytest.raises(ValueError):
        compatible(strict_loads(left_raw), strict_loads(right_raw))


@pytest.mark.parametrize("constant", ["NaN", "Infinity"])
def test_raw_nonstandard_constants_are_rejected_before_comparison(constant):
    declaration = json.dumps(cases()[0]["left"])
    malformed = declaration[:-1] + f',"extra":{constant}' + "}"
    with pytest.raises(ValueError):
        compatible(strict_loads(malformed), strict_loads(json.dumps(cases()[0]["right"])))


def test_raw_truncated_json_is_rejected_before_comparison():
    raw = json.dumps(cases()[0]["left"])[:-1]
    with pytest.raises(ValueError):
        compatible(strict_loads(raw), strict_loads(json.dumps(cases()[0]["right"])))


def test_strict_loader_accepts_distinct_objects_and_equivalent_tolerances():
    left = cases()[0]["left"]
    right = copy.deepcopy(left)
    right["output"]["claim_id"] = "separate-claim"
    right["output"]["producer"] = "separate-producer"
    right["objective"]["tolerance"] = "0.0"
    left_raw = json.dumps(left)
    right_raw = json.dumps(right)
    # The field name `identifier` occurs in both evaluator and input objects.
    assert left_raw.count('"identifier"') == 2
    assert compatible(strict_loads(left_raw), strict_loads(right_raw))
