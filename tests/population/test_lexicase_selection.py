import random

import pytest

from libreevolve.population.lexicase import (
    _select_lexicase_parent,
    select_lexicase_parent,
)
from libreevolve.population.program import Program


def program(name, metrics=None, cases=None, score=0.0):
    p = Program(id=name, fitness=score, metadata={"selection_score": score})
    if metrics is not None:
        p.metadata["normalized_metrics"] = metrics
    if cases is not None:
        p.evaluation["metadata"] = {"case_scores": cases}
    return p


def test_specialists_and_replay_without_global_random_changes():
    pool = [program("a", {"x": 1, "y": 0}), program("b", {"x": 0, "y": 1})]
    before = random.getstate()
    rng = random.Random(42)
    choices = [select_lexicase_parent(pool, ["x", "y"], rng, 0).id for _ in range(50)]
    replay = random.Random(42)
    assert choices == [select_lexicase_parent(pool[::-1], ["x", "y"], replay, 0).id for _ in range(50)]
    assert set(choices) == {"a", "b"}
    assert random.getstate() == before


def test_fixed_and_adaptive_epsilon():
    pool = [program("a", {"x": 1}, score=0), program("b", {"x": 0.8}, score=2), program("c", {"x": 0.6}, score=1)]
    assert select_lexicase_parent(pool, ["x"], random.Random(1), 0).id == "a"
    assert select_lexicase_parent(pool, ["x"], random.Random(1), 0.21).id == "b"
    assert select_lexicase_parent(pool, ["x"], random.Random(1)).id == "b"


@pytest.mark.parametrize("scale", [1, 16])
def test_adaptive_epsilon_scales_with_survivors_mad(scale, monkeypatch):
    pool = [
        program("a", {"x": 1, "y": 10 * scale}),
        program("b", {"x": 1, "y": 9 * scale}, score=1),
        program("c", {"x": 1, "y": 8 * scale}, score=2),
        program("d", {"x": 0, "y": 9 * scale}),
        program("e", {"x": 0, "y": 9 * scale}),
    ]
    rng = random.Random(0)
    monkeypatch.setattr(rng, "shuffle", lambda cases: None)  # x before y

    # x has MAD 0, leaving a, b, c. Their y deviations are (1, 0, 1) * scale,
    # so b survives at the boundary and wins the tie. Full-pool y MAD is 0.
    assert select_lexicase_parent(pool, ["x", "y"], rng, epsilon=None).id == "b"
    assert select_lexicase_parent(pool, ["x", "y"], rng, epsilon=0).id == "a"


def test_case_scores_and_stable_tie_break():
    pool = [program("z", cases={"first": 1, "second": 0}, score=1), program("a", cases={"first": 0, "second": 1}, score=1)]
    rng = random.Random(42)
    assert {select_lexicase_parent(pool, [], rng, 0).id for _ in range(50)} == {"a", "z"}
    tied = [program("z", cases=[1, 1]), program("a", cases=[1, 1])]
    assert select_lexicase_parent(tied, [], random.Random(2), 0).id == "a"
    assert select_lexicase_parent(tied[::-1], [], random.Random(2), 0).id == "a"


def test_explicit_case_sources_and_automatic_precedence():
    pool = [
        program("a", {"train": 1}, {"train": 0}),
        program("b", {"train": 0}, {"train": 1}),
    ]
    assert _select_lexicase_parent(
        pool, ["train"], random.Random(0), 0, source="metrics"
    ).id == "a"
    assert _select_lexicase_parent(
        pool, ["train"], random.Random(0), 0, source="case_scores"
    ).id == "b"
    assert select_lexicase_parent(pool, ["train"], random.Random(0), 0).id == "b"


class UnreadableMapping(dict):
    def __getitem__(self, key):
        raise AssertionError(f"unexpected value read: {key}")


def test_explicit_metrics_does_not_read_case_scores():
    pool = [program("a", {"train": 1}), program("b", {"train": 0})]
    for p in pool:
        p.evaluation["metadata"] = UnreadableMapping(case_scores={"train": 999})
    assert _select_lexicase_parent(
        pool, ["train"], random.Random(0), 0, source="metrics"
    ).id == "a"


def test_explicit_case_scores_does_not_read_normalized_metrics():
    pool = [program("a", cases={"train": 0}), program("b", cases={"train": 1})]
    for p in pool:
        p.metadata["normalized_metrics"] = UnreadableMapping(train=999)
    assert _select_lexicase_parent(
        pool, ["train"], random.Random(0), 0, source="case_scores"
    ).id == "b"


def test_explicit_case_scores_screen_held_out_before_reading_values():
    pool = [
        program("a", cases=ProtectedDict(train=0, held_out_case=999)),
        program("b", cases=ProtectedDict(train=1, held_out_case=999)),
    ]
    assert _select_lexicase_parent(
        pool, [], random.Random(0), 0, source="case_scores"
    ).id == "b"


@pytest.mark.parametrize("source", ["other", "case", ""])
def test_unknown_source_does_not_consume_rng(source):
    rng = random.Random(3)
    state = rng.getstate()
    with pytest.raises(ValueError):
        _select_lexicase_parent(
            [program("a", {"x": 1})], ["x"], rng, 0, source=source
        )
    assert rng.getstate() == state


def test_explicit_case_scores_requires_complete_data_without_fallback():
    pool = [program("a", cases={"x": 1}), program("b", {"x": 0})]
    rng = random.Random(3)
    state = rng.getstate()
    with pytest.raises(ValueError):
        _select_lexicase_parent(pool, ["x"], rng, 0, source="case_scores")
    assert rng.getstate() == state


class ProtectedDict(dict):
    def __getitem__(self, key):
        if "held" in str(key).lower():
            raise AssertionError("held-out value accessed")
        return super().__getitem__(key)


def test_held_out_names_screened_before_value_access():
    pool = [program("a", {"train": 1}), program("b", {"train": 0})]
    for p in pool:
        p.metadata["normalized_metrics"] = ProtectedDict(p.metadata["normalized_metrics"], held_out_score=999)
    assert select_lexicase_parent(pool, ["held_out_score", "train"], random.Random(0), 0).id == "a"
    for p in pool:
        p.evaluation["metadata"] = {"case_scores": ProtectedDict(train=p.metadata["normalized_metrics"]["train"], held_out_case=999)}
    assert select_lexicase_parent(pool, [], random.Random(0), 0).id == "a"


@pytest.mark.parametrize("epsilon", [-1, float("nan"), float("inf"), True, "0"])
def test_invalid_epsilon_does_not_consume_rng(epsilon):
    rng = random.Random(3)
    state = rng.getstate()
    with pytest.raises(ValueError):
        select_lexicase_parent([program("a", {"x": 1})], ["x"], rng, epsilon)
    assert rng.getstate() == state


@pytest.mark.parametrize("pool, order", [
    ([], ["x"]),
    ([program("a", {"x": 1})], ["held_out"]),
    ([program("a", {"x": 1}), program("b", {})], ["x"]),
    ([program("a", {"x": float("nan")})], ["x"]),
    ([program("a", cases=[1]), program("b", cases=[1, 2])], []),
    ([program("a", cases={"x": 1}), program("b", cases={"y": 1})], []),
    ([program("a", cases=[float("inf")])], []),
    ([program("a", cases=[1]), program("b", {"x": 1})], ["x"]),
    ([program("a", {"x": 1}), program("a", {"x": 0})], ["x"]),
])
def test_invalid_comparisons_rejected_before_rng(pool, order):
    rng = random.Random(4)
    state = rng.getstate()
    with pytest.raises(ValueError):
        select_lexicase_parent(pool, order, rng, 0)
    assert rng.getstate() == state


def test_extreme_finite_scores_do_not_overflow_comparisons():
    pool = [program("a", {"x": 1e308}), program("b", {"x": -1e308}, score=1)]
    assert select_lexicase_parent(pool, ["x"], random.Random(0), 1e308).id == "a"
    assert select_lexicase_parent(pool, ["x"], random.Random(0)).id == "a"


@pytest.mark.parametrize("source", ["vector", "mapping", "metrics"])
def test_large_integer_scores_remain_distinct(source):
    low, high = 2**53, 2**53 + 1
    if source == "vector":
        pool = [program("a", cases=[low]), program("b", cases=[high])]
    elif source == "mapping":
        pool = [program("a", cases={"x": low}), program("b", cases={"x": high})]
    else:
        pool = [program("a", {"x": low}), program("b", {"x": high})]
    assert select_lexicase_parent(pool, ["x"], random.Random(0), 0).id == "b"


def test_large_integer_epsilon_remains_exact():
    pool = [program("a", cases=[-1], score=1), program("b", cases=[2**53])]
    assert select_lexicase_parent(pool, [], random.Random(0), 2**53 + 1).id == "a"


def test_explicit_invalid_case_scores_are_not_silently_ignored():
    p = program("a", {"x": 1})
    p.evaluation["metadata"] = {"case_scores": None}
    with pytest.raises(ValueError):
        select_lexicase_parent([p], ["x"], random.Random(0), 0)


@pytest.mark.parametrize("other_cases", [[0, 0], [1, 1], [2, 2]])
@pytest.mark.parametrize("field", ["selection_score", "fitness"])
def test_out_of_range_tie_break_rejected_before_shuffle(other_cases, field):
    candidate = program("a", cases=[1, 1], score=1)
    if field == "selection_score":
        candidate.metadata[field] = 10**400
    else:
        candidate.fitness = -(10**400)
    pool = [candidate, program("b", cases=other_cases, score=1)]
    rng = random.Random(42)
    before = rng.getstate()
    with pytest.raises(ValueError):
        select_lexicase_parent(pool, [], rng, 0)
    assert rng.getstate() == before


def test_sole_survivor_skips_tie_break(mocker):
    key = mocker.patch("libreevolve.population.lexicase._selection_key")
    winner = program("a", cases=[1, 1])
    pool = [winner, program("b", cases=[0, 0])]
    assert select_lexicase_parent(pool, [], random.Random(42), 0) is winner
    key.assert_not_called()
