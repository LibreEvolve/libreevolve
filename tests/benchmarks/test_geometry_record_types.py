"""Construction record version typing and JSON round trips."""
from __future__ import annotations

from fractions import Fraction
import json

import pytest

from libreevolve.problems.benchmarks import combinatorial_geometry as cg
from libreevolve.problems.benchmarks.combinatorial_geometry import (
    UNIT_SQUARE,
    baseline_heilbronn,
    baseline_polygon_points,
    baseline_spherical_code,
    construction_record,
    verify_construction_record,
)


def _valid_cases() -> list[tuple[dict[str, object], Fraction, Fraction, tuple[int, ...]]]:
    return [
        (
            construction_record(
                "heilbronn", baseline_heilbronn(3, "triangle"), domain="triangle",
                claimed_bound=Fraction(1, 16),
            ),
            Fraction(1, 8),
            Fraction(1, 16),
            (0, 1, 2),
        ),
        (
            construction_record(
                "spherical_code", baseline_spherical_code(2, 2), dimension=2,
                claimed_bound=Fraction(-1, 2),
            ),
            Fraction(-1),
            Fraction(-1, 2),
            (0, 1),
        ),
        (
            construction_record(
                "distance_ratio", [(0, 0), (1, 0)], dimension=2,
                claimed_bound=Fraction(3, 2),
            ),
            Fraction(1),
            Fraction(3, 2),
            (0, 1),
        ),
        (
            construction_record(
                "polygon_separation", baseline_polygon_points(2), polygon=UNIT_SQUARE,
                claimed_bound=Fraction(1, 2),
            ),
            Fraction(1),
            Fraction(1, 2),
            (0, 1),
        ),
    ]


def _verifier(problem: object):
    return {
        "heilbronn": cg.verify_heilbronn,
        "spherical_code": cg.verify_spherical_code,
        "distance_ratio": cg.verify_distance_ratio,
        "polygon_separation": cg.verify_polygon_separation,
    }[problem]


@pytest.mark.parametrize(
    "version",
    [True, False, 1.0, 0.0, "1", None, ..., [], {}, 2],
    ids=[
        "true", "false", "float-one", "float-zero", "string", "null",
        "missing", "list", "mapping", "wrong-integer",
    ],
)
@pytest.mark.parametrize("case", _valid_cases(), ids=lambda case: str(case[0]["problem"]))
def test_invalid_version_fails_before_geometry_verification(case, version, monkeypatch) -> None:
    record, _, _, _ = case
    malformed = dict(record)
    if version is ...:
        malformed.pop("version")
    else:
        malformed["version"] = version

    verifier_name = _verifier(record["problem"]).__name__
    monkeypatch.setattr(
        cg,
        verifier_name,
        lambda *args, **kwargs: pytest.fail("geometry verifier was dispatched"),
    )

    result = verify_construction_record(malformed)

    assert not result.valid
    shown_version = None if version is ... else version
    assert result.issues == (f"unsupported version {shown_version!r}",)
    assert result.exact_value is None
    assert result.approx_value is None
    assert result.witness == ()
    assert result.claimed_bound is None
    json.dumps(result.to_record(), allow_nan=False)


@pytest.mark.parametrize("case", _valid_cases(), ids=lambda case: str(case[0]["problem"]))
def test_valid_records_round_trip_exact_claims_and_witness_indices(case) -> None:
    record, expected_exact, expected_claim, expected_witness = case
    loaded = json.loads(json.dumps(record))

    result = verify_construction_record(loaded)

    assert result.valid, result.issues
    assert result.claimed_bound == expected_claim
    assert result.witness == expected_witness
    assert all(type(index) is int and 0 <= index < result.n for index in result.witness)
    summary = json.loads(json.dumps(result.to_record(), allow_nan=False))
    assert summary["witness"] == list(result.witness)
    assert Fraction(summary["claimed_bound"]) == result.claimed_bound
    assert Fraction(summary["exact_value"]) == result.exact_value == expected_exact
