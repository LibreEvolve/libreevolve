import json
from dataclasses import FrozenInstanceError

import pytest

from libreevolve.tools.release_claims import read_release_claims


def record(status="cited_observation"):
    evidence = [{"id": "paper", "kind": "cited_observation", "reference": "paper:1", "actor": "author"}]
    if status in {"local_measurement", "independent_reproduction"}:
        evidence.append({"id": "local", "kind": "local_measurement", "reference": "run:1", "actor": "author"})
    if status == "independent_reproduction":
        evidence.append({"id": "reproduction", "kind": "independent_reproduction", "reference": "report:1", "actor": "other"})
    return {"schema": "libreevolve.release_claims.v1", "license": {"identifier": "MIT", "statement_reference": "license:1"},
            "claim": {"identifier": "claim-1", "statement": "Fictional result", "original_author": "author", "status": status,
                      "evidence": evidence}}


def read(data):
    return read_release_claims(json.dumps(data))


@pytest.mark.parametrize("status", ["cited_observation", "local_measurement", "independent_reproduction"])
def test_valid_and_stable_round_trip(status):
    obj = read(record(status))
    assert read_release_claims(obj.to_json()) == obj
    assert read_release_claims(obj.to_json()).to_json() == obj.to_json()
    with pytest.raises(FrozenInstanceError):
        obj.claim.status = "other"
    assert isinstance(obj.claim.evidence, tuple)


def test_order_is_deterministic():
    data = record("independent_reproduction")
    a = read(data).to_json()
    data["claim"]["evidence"].reverse()
    assert read(data).to_json() == a


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(extra=True),
    lambda d: d["license"].update(rights_review="approved"),
    lambda d: d["license"].pop("statement_reference"),
    lambda d: d["claim"].update(identifier=" claim-1"),
    lambda d: d["claim"].update(original_author=""),
    lambda d: d["claim"].update(status="verified"),
    lambda d: d["claim"].update(evidence=[]),
    lambda d: d["claim"]["evidence"][0].pop("reference"),
    lambda d: d["claim"]["evidence"][0].update(kind="other"),
    lambda d: d["claim"]["evidence"][0].update(extra="x"),
    lambda d: d["claim"]["evidence"].append(d["claim"]["evidence"][0].copy()),
    lambda d: d["claim"].update(status="local_measurement"),
    lambda d: d["claim"].update(status="independent_reproduction"),
])
def test_invalid_records(mutate):
    data = record()
    mutate(data)
    with pytest.raises(ValueError):
        read(data)


def test_independence_needs_distinct_actor_and_reference():
    data = record("independent_reproduction")
    data["claim"]["evidence"][-1]["actor"] = "author"
    with pytest.raises(ValueError):
        read(data)
    data["claim"]["evidence"][-1]["actor"] = "other"
    data["claim"]["evidence"][-1]["reference"] = "paper:1"
    with pytest.raises(ValueError):
        read(data)
    data["claim"]["evidence"][-1]["reference"] = "run:1"
    with pytest.raises(ValueError):
        read(data)


@pytest.mark.parametrize("status", ["cited_observation", "local_measurement", "independent_reproduction"])
@pytest.mark.parametrize("actor,reference", [
    ("author", "new:1"),
    ("other", "paper:1"),
    ("other", "run:1"),
])
def test_each_reproduction_row_must_be_independent(status, actor, reference):
    data = record(status)
    evidence = data["claim"]["evidence"]
    if status == "cited_observation":
        evidence.append({"id": "local", "kind": "local_measurement", "reference": "run:1", "actor": "author"})
    evidence.append({"id": "bad", "kind": "independent_reproduction", "reference": reference, "actor": actor})
    with pytest.raises(ValueError, match="independent reproduction"):
        read(data)


@pytest.mark.parametrize("status", ["cited_observation", "local_measurement"])
def test_valid_reproduction_on_lower_status(status):
    data = record(status)
    data["claim"]["evidence"].append(
        {"id": "reproduction", "kind": "independent_reproduction", "reference": "report:1", "actor": "other"}
    )
    assert read_release_claims(read(data).to_json()) == read(data)


def test_reproduction_row_requires_citation_even_at_lower_status():
    data = record("local_measurement")
    data["claim"]["evidence"] = [
        {"id": "local", "kind": "local_measurement", "reference": "run:1", "actor": "author"},
        {"id": "reproduction", "kind": "independent_reproduction", "reference": "report:1", "actor": "other"},
    ]
    with pytest.raises(ValueError, match="independent reproduction"):
        read(data)


@pytest.mark.parametrize("raw", ['{"schema":1,"schema":2}',
    '{"schema":"libreevolve.release_claims.v1","license":{"identifier":"MIT","identifier":"X"}}',
    '[]', 'not json'])
def test_bad_json_and_duplicate_keys(raw):
    with pytest.raises(ValueError):
        read_release_claims(raw)
