import math

import pytest

from libreevolve.core.rubric_evolution import Batch, CriterionPool, PruningPolicy


def batch(name, primary, criteria, partition="training"):
    return Batch(name, tuple(primary), tuple((k, tuple(v)) for k, v in criteria), partition)


def scores(values):
    return tuple(zip("abcd", values))


def example():
    return batch("b", scores([1, 2, 3, 4]), [
        ("useful", scores([1, 2, 3, 4])),
        ("helpful", scores([2, 4, 6, 8])),
        ("constant", scores([1, 1, 1, 1])),
        ("reversed", scores([4, 3, 2, 1])),
        ("noisy", scores([3, 1, 4, 2])),
    ])


def test_pool_prunes_uninformative_reversed_and_noisy():
    pool = CriterionPool(["useful", "helpful", "constant", "reversed", "noisy"])
    pool.add_batch(example())
    result = pool.prune(PruningPolicy(min_observations=4, min_pairs=3,
                                      min_primary_agreement=0.7, min_peer_agreement=0.5))
    assert result.retained == ("helpful", "useful")
    d = {x.criterion: x for x in result.diagnostics}
    assert d["constant"].reason == "low_variance"
    assert d["reversed"].reason == "primary_disagreement"
    assert d["noisy"].reason == "primary_disagreement"
    assert d["useful"].variance == pytest.approx(1.25)
    assert d["useful"].primary_agreement == 1
    assert d["useful"].peer_agreement is not None


def test_single_grader_and_insufficient_evidence_are_retained():
    pool = CriterionPool(["one"])
    pool.add_batch(batch("b", scores([1, 2, 3, 4]), [("one", scores([1, 2, 3, 4]))]))
    result = pool.prune(PruningPolicy(min_observations=4, min_pairs=3))
    assert result.retained == ("one",)
    assert result.diagnostics[0].reason == "insufficient_peer_evidence"
    assert result.diagnostics[0].peer_agreement is None
    empty = CriterionPool(["one"]).prune(PruningPolicy())
    assert empty.retained == ("one",)
    assert empty.diagnostics[0].reason == "insufficient_observations"


def test_primary_is_authoritative_even_if_peers_agree_with_reverse():
    p = CriterionPool(["a", "b", "c"])
    p.add_batch(batch("x", scores([1, 2, 3, 4]), [(n, scores([4, 3, 2, 1])) for n in "abc"]))
    r = p.prune(PruningPolicy(min_observations=4, min_pairs=3))
    assert r.retained == ()
    assert all(d.reason == "primary_disagreement" for d in r.diagnostics)
    assert all(d.peer_agreement == 1 for d in r.diagnostics)


def test_ties_and_leave_one_out_peer_disagreement():
    p = CriterionPool(["a", "b"])
    p.add_batch(batch("x", scores([1, 1, 2, 3]), [
        ("a", scores([1, 1, 2, 3])), ("b", scores([3, 3, 2, 1]))]))
    r = p.prune(PruningPolicy(min_observations=4, min_pairs=3, min_primary_agreement=0,
                              min_peer_agreement=0.5))
    assert r.retained == ()
    assert all(d.peer_agreement == 0 for d in r.diagnostics)
    assert all(d.primary_pairs == 5 and d.peer_pairs == 5 for d in r.diagnostics)


def test_permutations_and_batch_accumulation():
    b = example()
    policy = PruningPolicy(min_observations=4, min_pairs=3)
    results = []
    for cs in (b.criteria, tuple(reversed(b.criteria))):
        p = CriterionPool(reversed([name for name, _ in cs]))
        p.add_batch(Batch(b.batch_id, tuple(reversed(b.primary)),
                          tuple((n, tuple(reversed(s))) for n, s in cs), "training"))
        results.append(p.prune(policy))
    assert results[0] == results[1]
    p = CriterionPool(["x"])
    p.add_batch(batch("a", scores([1, 2, 3, 4]), [("x", scores([1, 2, 3, 4]))]))
    p.add_batch(batch("b", scores([1, 2, 3, 4]), [("x", scores([11, 12, 13, 14]))]))
    d = p.prune(policy).diagnostics[0]
    assert d.observations == 8 and d.variance == pytest.approx(1.25)


@pytest.mark.parametrize("bad", [
    batch("b", [("a", 1), ("a", 2)], [("x", [("a", 1)])]),
    batch("b", [("a", 1)], [("x", [("a", 1), ("a", 2)])]),
    batch("b", [("a", 1)], [("x", [("b", 1)])]),
    batch("b", [("a", 1)], [("x", [("a", 1)]), ("x", [("a", 1)])]),
    batch("b", [("a", math.nan)], [("x", [("a", 1)])]),
    batch("b", [("a", 1)], [("x", [("a", math.inf)])]),
    batch("b", [("a", 1)], [("x", [("a", 1)])], "held_out"),
])
def test_rejected_batches_have_no_effect(bad):
    p = CriterionPool(["x"])
    before = p.prune(PruningPolicy())
    with pytest.raises(ValueError):
        p.add_batch(bad)
    assert p.prune(PruningPolicy()) == before


def test_duplicate_identities_and_policy_validation():
    with pytest.raises(ValueError):
        CriterionPool(["x", "x"])
    p = CriterionPool(["x"])
    b = batch("b", scores([1, 2, 3, 4]), [("x", scores([1, 2, 3, 4]))])
    p.add_batch(b)
    before = p.prune(PruningPolicy())
    with pytest.raises(ValueError):
        p.add_batch(b)
    assert p.prune(PruningPolicy()) == before
    for kwargs in ({"min_pairs": 0}, {"min_observations": 1}, {"min_variance": -1},
                   {"min_peer_agreement": math.nan}, {"min_primary_agreement": 1.1}):
        with pytest.raises(ValueError):
            PruningPolicy(**kwargs)


def test_tied_primary_and_peer_votes_are_insufficient():
    p = CriterionPool(["a", "b", "c"])
    p.add_batch(batch("x", scores([1, 1, 1, 1]), [
        ("a", scores([1, 2, 3, 4])), ("b", scores([1, 2, 3, 4])),
        ("c", scores([4, 3, 2, 1]))]))
    r = p.prune(PruningPolicy())
    assert r.retained == ("a", "b", "c")
    assert all(d.reason == "insufficient_primary_evidence" for d in r.diagnostics)
    assert r.diagnostics[0].peer_pairs == 0


def test_threshold_boundaries_and_copy_on_admission():
    primary = [["a", 1], ["b", 2], ["c", 3], ["d", 4]]
    grades = [["a", 1], ["b", 2], ["c", 3], ["d", 4]]
    p = CriterionPool(["x", "y"])
    p.add_batch(Batch("b", primary, [("x", grades), ("y", grades)], "training"))
    primary[0][1] = grades[0][1] = 99
    r = p.prune(PruningPolicy(min_variance=1.25, min_primary_agreement=1,
                              min_peer_agreement=1))
    assert all(d.reason == "low_variance" for d in r.diagnostics)
    r = p.prune(PruningPolicy(min_variance=1.24, min_primary_agreement=1,
                              min_peer_agreement=1))
    assert r.retained == ("x", "y")


def test_primary_agreement_uses_exact_pair_counts_at_rounded_cutoff():
    primary = scores([1, 2, 3, 4])
    swapped = scores([2, 1, 3, 4])
    rows = [("near", swapped), ("peer-a", primary), ("peer-b", primary)]
    cutoff = 5 / 6
    results = []
    for reverse in (False, True):
        p = CriterionPool([name for name, _ in rows])
        p.add_batch(batch("b", tuple(reversed(primary)) if reverse else primary,
                          [(name, tuple(reversed(values)) if reverse else values)
                           for name, values in rows]))
        results.append(p.prune(PruningPolicy(min_observations=4, min_pairs=3,
                                             min_primary_agreement=cutoff)))

    assert results[0] == results[1]
    diagnostic = {d.criterion: d for d in results[0].diagnostics}["near"]
    assert diagnostic.primary_pairs == 6
    assert diagnostic.primary_agreement == cutoff
    assert diagnostic.reason == "primary_disagreement"

    lower = math.nextafter(cutoff, 0)
    p = CriterionPool([name for name, _ in rows])
    p.add_batch(batch("b", primary, rows))
    diagnostic = {d.criterion: d for d in p.prune(PruningPolicy(
        min_observations=4, min_pairs=3, min_primary_agreement=lower
    )).diagnostics}["near"]
    assert diagnostic.reason == "retained"


def test_peer_agreement_uses_exact_pair_counts_and_strict_equality():
    primary = scores([1, 2, 3, 4])
    swapped = scores([2, 1, 3, 4])
    rows = [("target", primary), ("near-a", swapped),
            ("near-b", swapped), ("peer", primary)]
    cutoff = 5 / 6
    p = CriterionPool([name for name, _ in rows])
    p.add_batch(batch("b", primary, rows))
    result = p.prune(PruningPolicy(min_observations=4, min_pairs=3,
                                   min_peer_agreement=cutoff))
    diagnostic = {d.criterion: d for d in result.diagnostics}["target"]
    assert diagnostic.primary_agreement == 1
    assert diagnostic.peer_pairs == 6
    assert diagnostic.peer_agreement == cutoff
    assert diagnostic.reason == "peer_disagreement"

    p = CriterionPool([name for name, _ in rows])
    p.add_batch(batch("b", primary, rows))
    result = p.prune(PruningPolicy(min_observations=4, min_pairs=3,
                                   min_peer_agreement=math.nextafter(cutoff, 0)))
    assert {d.criterion: d.reason for d in result.diagnostics}["target"] == "retained"

    exact_rows = scores([2, 4, 1, 3])
    p = CriterionPool(["a", "b", "c"])
    p.add_batch(batch("b", primary, [(name, exact_rows) for name in ("a", "b", "c")]))
    result = p.prune(PruningPolicy(min_observations=4, min_pairs=3,
                                   min_primary_agreement=0.5, min_peer_agreement=0.5))
    assert all(d.primary_agreement == 0.5 for d in result.diagnostics)
    assert all(d.reason == "retained" for d in result.diagnostics)


def test_agreement_counts_pool_across_batches():
    primary = scores([1, 2, 3, 4])
    swapped = scores([2, 1, 3, 4])
    p = CriterionPool(["x", "peer"])
    p.add_batch(batch("a", primary, [("x", swapped), ("peer", primary)]))
    p.add_batch(batch("b", primary, [("x", swapped), ("peer", primary)]))
    diagnostic = {d.criterion: d for d in p.prune(PruningPolicy(
        min_observations=4, min_pairs=3, min_primary_agreement=5 / 6
    )).diagnostics}["x"]
    assert diagnostic.primary_pairs == 12
    assert diagnostic.primary_agreement == 5 / 6
    assert diagnostic.reason == "primary_disagreement"


def test_single_candidate_batches_do_not_prove_zero_variance():
    p = CriterionPool(["x"])
    for i in range(4):
        p.add_batch(batch(str(i), [("a", i)], [("x", [("a", i)])]))
    result = p.prune(PruningPolicy())
    assert result.retained == ("x",)
    assert result.diagnostics[0].reason == "insufficient_observations"
    assert result.diagnostics[0].variance is None


def test_unequal_batches_at_variance_cutoff():
    pool = CriterionPool(["x", "y"])
    for name, values in [("small", [0, 2]), ("large", [0] * 5 + [10] * 5)]:
        rows = tuple((str(i), value) for i, value in enumerate(values))
        pool.add_batch(batch(name, rows, [("x", rows), ("y", rows)]))
    result = pool.prune(PruningPolicy(min_variance=21))
    assert result.retained == ()
    for diagnostic in result.diagnostics:
        assert diagnostic.variance == 21
        assert diagnostic.reason == "low_variance"


def test_unrepresentable_variance_rejected_before_admission():
    pool = CriterionPool(["x", "y"])
    rows = scores([1, 2, 3, 4])
    extreme = scores([0.0, 1e200] * 2)
    pool.add_batch(batch("first", rows, [("x", rows), ("y", rows)]))
    before = pool.prune(PruningPolicy())
    with pytest.raises(ValueError, match="variance"):
        pool.add_batch(batch("next", rows, [("x", rows), ("y", extreme)]))
    assert pool.prune(PruningPolicy()) == before
    pool.add_batch(batch("next", rows, [("x", rows), ("y", rows)]))


def test_large_finite_variance_survives_weighting():
    pool = CriterionPool(["x"])
    rows = scores([-1e154, 1e154] * 2)
    pool.add_batch(batch("large", rows, [("x", rows)]))
    diagnostic = pool.prune(PruningPolicy()).diagnostics[0]
    assert diagnostic.variance == pytest.approx(1e308)


def test_adjacent_large_integers_keep_their_order():
    pool = CriterionPool(["x", "y"])
    rows = scores([2**53, 2**53 + 1] * 2)
    pool.add_batch(batch("large", rows, [("x", rows), ("y", rows)]))
    result = pool.prune(PruningPolicy())
    assert result.retained == ("x", "y")
    for diagnostic in result.diagnostics:
        assert diagnostic.variance == 0.25
        assert diagnostic.primary_pairs == diagnostic.peer_pairs == 4
        assert diagnostic.primary_agreement == diagnostic.peer_agreement == 1


@pytest.mark.parametrize("values, cutoff, rounded, pairs", [
    ([-(2**27), 2**27, 1 - 2**27, 1 + 2**27], 2**54, 2**54, 6),
    ([0, 1e-200, 0, 1e-200], 0, 0.0, 4),
])
def test_exact_variance_above_cutoff_is_retained(values, cutoff, rounded, pairs):
    pool = CriterionPool(["x", "y"])
    rows = scores(values)
    pool.add_batch(batch("b", rows, [("x", rows), ("y", rows)]))
    result = pool.prune(PruningPolicy(min_variance=cutoff))
    assert result.retained == ("x", "y")
    for diagnostic in result.diagnostics:
        assert diagnostic.variance == rounded
        assert diagnostic.reason == "retained"
        assert diagnostic.primary_pairs == diagnostic.peer_pairs == pairs
        assert diagnostic.primary_agreement == diagnostic.peer_agreement == 1
