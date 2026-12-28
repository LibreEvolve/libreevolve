"""Invented records for matrix reporting contracts; no result is certified."""

from copy import deepcopy
from pathlib import Path

import pytest

from libreevolve.problems.benchmarks import matrix_results as mr


def field(label="Z", modulus=None):
    return {"schema": mr.MATRIX_SCALAR_FIELD_SCHEMA, "label": label, "modulus": modulus}


def sweep():
    return {"schema": mr.MATRIX_SWEEP_SPACE_SCHEMA, "axes": {"n": [1, 2], "m": [2], "p": [3]},
            "rank_min": 1, "rank_max": 12, "fields": [field(), field("Q(i)"), field("F_p", 5)]}


def diagnostic():
    return {"schema": mr.MATRIX_NEAR_INTEGRALITY_SCHEMA, "shape": [2, 2, 3], "rank": 2,
            "field": field("Q(i)"), "precision": 3, "tolerance": "0.010",
            "max_distance": "0.100", "coefficient_count": 32, "near_count": 31}


def test_round_trips_and_digests():
    for record, reader in ((field("F_p", 5), mr.scalar_field_from_record),
                           (sweep(), mr.sweep_space_from_record),
                           (diagnostic(), mr.near_integrality_from_record)):
        obj = reader(record)
        assert obj.to_record() == record
        assert reader(obj.to_record()).digest() == obj.digest()
    assert mr.scalar_field_from_record(field("Q(i)")).certification_field == "C"
    assert mr.scalar_field_from_record(field("F_p", 5)).certification_field == "F5"
    assert mr.near_integrality_from_record(diagnostic()).digest() != mr.near_integrality_from_record(
        {**diagnostic(), "field": field()}).digest()
    assert mr.sweep_space_from_record(sweep()).digest() != mr.sweep_space_from_record(
        {**sweep(), "fields": [field()]}).digest()


@pytest.mark.parametrize("bad", [field("F_p", 4), field("F_p", 1), field("F_p", True),
                                  field("Q(i)", 3), field("F5"), field("Q")])
def test_invalid_field(bad):
    with pytest.raises(ValueError):
        mr.scalar_field_from_record(bad)


@pytest.mark.parametrize("change", [
    {"axes": {"n": [1, 1], "m": [2], "p": [3]}},
    {"axes": {"n": [], "m": [2], "p": [3]}},
    {"axes": {"n": [2, 1], "m": [2], "p": [3]}},
    {"axes": {"n": [True], "m": [2], "p": [3]}},
    {"axes": {"n": [17], "m": [2], "p": [3]}},
    {"axes": {"n": [1], "m": [2]}},
    {"rank_min": 0}, {"rank_max": 4097}, {"rank_min": 13},
    {"fields": [field(), field()]}, {"fields": []}, {"extra": 1},
])
def test_invalid_sweep(change):
    with pytest.raises(ValueError):
        mr.sweep_space_from_record({**sweep(), **change})


@pytest.mark.parametrize("change", [
    {"coefficient_count": 31}, {"near_count": 33}, {"near_count": -1},
    {"near_count": 32}, {"rank": True}, {"shape": [1, 2]},
    {"tolerance": "NaN"}, {"max_distance": "Infinity"},
    {"tolerance": "0.01"}, {"max_distance": "-0.100"},
    {"max_distance": "0.501"}, {"precision": 13}, {"certified": True},
])
def test_invalid_diagnostics(change):
    with pytest.raises(ValueError):
        mr.near_integrality_from_record({**diagnostic(), **change})


def test_readers_do_not_mutate_input():
    record = sweep()
    before = deepcopy(record)
    mr.sweep_space_from_record(record)
    assert record == before


def test_roadmap_retains_matrix_readers_and_witness_export():
    roadmap = (Path(__file__).resolve().parents[2] / "docs" / "roadmap.md").read_text(encoding="utf-8")
    benchmarks = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("### 8.", 1)[0]
    assert "problems/benchmarks/matrix_results.py" in benchmarks
    assert "tools.witness_export.export_witness" in benchmarks
    assert not any(marker in benchmarks for marker in ("<<<<<<<", "=======", ">>>>>>>"))
