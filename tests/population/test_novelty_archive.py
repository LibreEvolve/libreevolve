import math
import sys

import pytest

from libreevolve.population.novelty_archive import NoveltyArchive
from libreevolve.population.novelty_archive import _score_structural_cohort
from libreevolve.population.program import Program


def point(x, y=0):
    return {"x": x, "y": y}


def archive(**kwargs):
    return NoveltyArchive(descriptor_names=("x", "y"), **kwargs)


def structural_program(program_id, code, *, files=None):
    return Program(
        id=program_id,
        code=code,
        fitness=1.0,
        metadata={"archive_admission": {
            "program_id": program_id,
            "reason": "empty_cell",
            "evaluation_is_valid": True,
        }},
        evaluation={"is_valid": True},
        files=files or {"main.py": code},
    )


STRUCTURAL_AXES = (
    "nesting", "branches", "loops", "comprehensions", "recursion", "vocabulary"
)


def test_hand_computed_distances_and_cold_start():
    a = archive(k=2, rho_min=100)
    assert a.score_and_insert({"alone": point(0)}) == {"alone": 0.0}
    scores = a.score_and_insert({"a": point(0), "b": point(3, 4), "c": point(0, 4)})
    assert scores == {"a": 4.5, "b": 4.0, "c": 3.5}
    assert a.entries == {}
    assert archive(k=15).score_and_insert({"a": point(0), "b": point(3, 4)}) == {"a": 5, "b": 5}


def test_snapshot_ties_reordering_threshold_and_eviction():
    cohort = {"c": point(0), "b": point(2), "a": point(-2)}
    a, b = archive(k=1, max_size=2, rho_min=1), archive(k=1, max_size=2, rho_min=1)
    assert a.score_and_insert(cohort) == b.score_and_insert(dict(reversed(list(cohort.items()))))
    assert list(a.entries) == list(b.entries) == ["b", "c"]
    assert a.score_and_insert({"d": point(1)}) == {"d": 1.0}
    assert list(a.entries) == ["b", "c"]  # equality does not insert
    assert a.score_and_insert({"e": point(10)}) == {"e": 8.0}
    assert list(a.entries) == ["c", "e"]


def test_mean_equal_to_threshold_is_not_admitted():
    a = archive(rho_min=7)
    scores = a.score_and_insert({
        "origin": point(0), "a": point(1), "b": point(1),
        "c": point(11), "d": point(11), "e": point(11),
    })
    assert scores["origin"] == 7.0
    assert "origin" not in a.entries


def test_mean_of_maximum_finite_distances_is_finite():
    a = archive()
    maximum = sys.float_info.max
    scores = a.score_and_insert({
        "origin": point(0), "a": point(maximum),
        "b": point(maximum), "c": point(maximum),
    })
    assert scores["origin"] == maximum


def test_identity_dedup_and_conflicts_are_atomic():
    a = archive(k=2, rho_min=0)
    a.score_and_insert({"a": point(0), "b": point(2)})
    assert a.score_and_insert({"a": point(0), "c": point(4)}) == {"a": 3.0, "c": 3.0}
    before = a.entries
    with pytest.raises(ValueError):
        a.score_and_insert({"a": point(100), "d": point(20)})
    assert a.entries == before
    before.clear()
    assert a.entries  # returned state is a copy


def test_clusters_and_distinct_equal_vectors():
    a = archive(k=2, rho_min=100)
    scores = a.score_and_insert({"a": point(0), "b": point(0), "c": point(0), "far": point(10)})
    assert scores == {"a": 0, "b": 0, "c": 0, "far": 10}


@pytest.mark.parametrize("kwargs", [
    {"k": 0}, {"k": True}, {"max_size": 0}, {"max_size": 1.5},
    {"rho_min": -1}, {"rho_min": math.inf}, {"rho_min": True},
])
def test_invalid_limits(kwargs):
    with pytest.raises(ValueError):
        archive(**kwargs)


@pytest.mark.parametrize("names", [(), ("x", "x"), ("held_out_score",), ("HoldOutAccuracy",), ("",), (1,)])
def test_invalid_names(names):
    with pytest.raises(ValueError):
        NoveltyArchive(descriptor_names=names)


@pytest.mark.parametrize("bad", [
    {"x": 1}, {"x": 1, "y": 2, "z": 3}, {"x": math.nan, "y": 2},
    {"x": math.inf, "y": 2}, {"x": True, "y": 2}, {"x": "1", "y": 2},
])
def test_invalid_cohort_does_not_mutate(bad):
    a = archive()
    a.score_and_insert({"a": point(0), "b": point(1)})
    before = a.entries
    with pytest.raises(ValueError):
        a.score_and_insert({"c": point(3), "d": bad})
    assert a.entries == before


def test_distance_overflow_is_atomic():
    a = archive()
    with pytest.raises(ValueError):
        a.score_and_insert({"a": point(1e308), "b": point(-1e308)})
    assert a.entries == {}


def test_existing_id_does_not_reenter_after_eviction_in_same_batch():
    a = archive(k=1, max_size=2)
    a.score_and_insert({"y": point(0), "z": point(2)})
    a.score_and_insert({"a": point(10), "b": point(20), "z": point(2)})
    assert list(a.entries) == ["a", "b"]


def test_structural_cohort_scores_clones_and_vocabulary_novelty_order_independently():
    programs = [
        structural_program("pass-a", "pass\n"),
        structural_program("pass-b", "pass\n"),
        structural_program("literal", "42\n"),
    ]
    first = NoveltyArchive(STRUCTURAL_AXES, k=1)
    second = NoveltyArchive(STRUCTURAL_AXES, k=1)

    scores = _score_structural_cohort(first, programs)
    reversed_scores = _score_structural_cohort(second, list(reversed(programs)))

    assert scores == reversed_scores == {
        "literal": 1 / 64,
        "pass-a": 0.0,
        "pass-b": 0.0,
    }
    assert first.entries == second.entries == {"literal": (0, 0, 0, 0, 0, 1 / 64)}


def test_structural_cohort_filters_failed_sources_before_parsing():
    archive = NoveltyArchive(STRUCTURAL_AXES, k=1)
    programs = [
        structural_program("ok", "pass\n"),
        structural_program("failed", "this is not valid python !!!\n"),
    ]

    assert _score_structural_cohort(archive, programs, {"failed"}) == {"ok": 0.0}
    assert archive.entries == {}


def test_structural_cohort_parse_failure_is_atomic_and_validates_inputs():
    structural_archive = NoveltyArchive(STRUCTURAL_AXES, k=1)
    _score_structural_cohort(
        structural_archive,
        [structural_program("seed", "seed_name = 1\n")],
    )
    before = structural_archive.entries

    with pytest.raises(SyntaxError):
        _score_structural_cohort(
            structural_archive,
            [
                structural_program("candidate", "candidate_name = 2\n"),
                structural_program("invalid", "def broken(:\n"),
            ],
        )
    assert structural_archive.entries == before

    with pytest.raises(ValueError, match="axes"):
        _score_structural_cohort(NoveltyArchive(("wrong",)), [])

    with pytest.raises(ValueError, match="single-file"):
        _score_structural_cohort(
            structural_archive,
            [structural_program("multi", "pass\n", files={"main.py": "pass\n", "b.py": "pass\n"})],
        )

    duplicate = structural_program("duplicate", "pass\n")
    with pytest.raises(ValueError, match="identities"):
        _score_structural_cohort(structural_archive, [duplicate, duplicate])


def test_huge_threshold_is_rejected():
    with pytest.raises(ValueError):
        archive(rho_min=10**1000)
