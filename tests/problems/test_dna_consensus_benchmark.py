"""Offline contracts for synthetic DNA pileups and exact scoring."""

import math
import random
from collections import Counter

import pytest

from libreevolve.problems.benchmarks.dna_consensus import (
    CandidateInputs,
    generate_pileup,
    levenshtein_distance,
    score_prediction,
    training_fixtures,
    holdout_fixtures,
)


@pytest.mark.parametrize(("left", "right", "distance"), [
    ("", "", 0), ("ACGT", "ACGT", 0), ("ACGT", "AGGT", 1),
    ("ACGT", "AGT", 1), ("AGT", "ACGT", 1), ("AAAA", "TT", 4),
    ("ACGT", "TGCA", 4), ("GATTACA", "GCATGCU", 4),
])
def test_edit_distance(left, right, distance):
    assert levenshtein_distance(left, right) == distance
    assert levenshtein_distance(right, left) == distance


def test_score_order_and_bounds():
    perfect = score_prediction("ACGT", "ACGT")
    one = score_prediction("AGGT", "ACGT")
    bad = score_prediction("TTTTTTTTTT", "ACGT")
    assert perfect.distance == 0 and perfect.accuracy == 1 and perfect.phred == 60
    assert one.distance == 1 and one.accuracy == 0.75
    assert perfect.phred > one.phred > bad.phred
    assert bad.accuracy == 0 and bad.phred == 0
    assert all(math.isfinite(s.phred) for s in (perfect, one, bad))


@pytest.mark.parametrize("prediction", [None, 42, "", "acgt", "AC-N", "ACGT\n", ["A"]])
def test_invalid_prediction_is_rejected(prediction):
    with pytest.raises(ValueError):
        score_prediction(prediction, "ACGT")


@pytest.mark.parametrize("reference", ["", "N", None, "acgt"])
def test_invalid_reference_is_rejected(reference):
    with pytest.raises(ValueError):
        score_prediction("A", reference)
    with pytest.raises(ValueError):
        generate_pileup(reference, seed=1)


def test_generator_reproducibility_alignment_and_rng_isolation():
    random.seed(913)
    state = random.getstate()
    pileup = generate_pileup("ACAAAAGTTTGC", seed=23, depth=40)
    assert random.getstate() == state
    assert pileup == generate_pileup("ACAAAAGTTTGC", seed=23, depth=40)
    assert pileup != generate_pileup("ACAAAAGTTTGC", seed=24, depth=40)
    assert isinstance(pileup.inputs, CandidateInputs)
    assert not hasattr(pileup.inputs, "reference")
    reads, qualities = pileup.inputs.aligned_reads, pileup.inputs.base_qualities
    assert len(reads) == len(qualities) == 40
    assert len({len(row) for row in reads}) == 1
    assert all(len(row) == len(q) for row, q in zip(reads, qualities))
    assert all(set(row) <= set("ACGT-") for row in reads)
    assert all((q == 0 if base == "-" else 1 <= q <= 40)
               for row, qs in zip(reads, qualities) for base, q in zip(row, qs))
    # Insertion columns and deletions occur, as do substitution errors.
    assert len(reads[0]) > len(pileup.reference)
    assert any("-" in row for row in reads)
    assert any(q == 5 for qs in qualities for q in qs)


def test_fixture_sets_are_disjoint_and_repeatable():
    train, holdout = training_fixtures(), holdout_fixtures()
    assert train and holdout
    assert {x.reference for x in train}.isdisjoint(x.reference for x in holdout)
    assert train == training_fixtures() and holdout == holdout_fixtures()


def test_quality_weighted_vote_beats_majority_on_homopolymer_skew():
    reference = "CAAAAG"
    reads = ("CAAA-G", "CAAA-G", "CAAA-G", "CAAAAG", "CAAAAG")
    qualities = ((35, 35, 35, 35, 0, 35),) * 3 + ((35, 35, 35, 35, 40, 35),) * 2
    # Gap evidence has a fixed low confidence; base quality is summed.
    majority = "".join(Counter(col).most_common(1)[0][0] for col in zip(*reads)).replace("-", "")
    weighted = ""
    for col, qcol in zip(zip(*reads), zip(*qualities)):
        votes = {base: sum(5 if b == "-" else q for b, q in zip(col, qcol) if b == base)
                 for base in set(col)}
        weighted += max(votes, key=votes.get)
    weighted = weighted.replace("-", "")
    assert score_prediction(weighted, reference).accuracy > score_prediction(majority, reference).accuracy
