"""Small, synthetic DNA consensus fixtures and exact offline scoring.

Only ``Pileup.inputs`` is intended for candidates; the reference stays with
the scorer. This separation is a convention, not a security sandbox. Reads
are aligned in two columns per reference base: an optional insertion before
that base, followed by the base itself. A hyphen denotes either an absent
insertion or a deletion, with quality zero; it is not a DNA base. Quality
values are synthetic confidence weights, not calibrated sequencing estimates.
"""

from dataclasses import dataclass
import math
import random


@dataclass(frozen=True)
class CandidateInputs:
    aligned_reads: tuple[str, ...]
    base_qualities: tuple[tuple[int, ...], ...]


@dataclass(frozen=True)
class Pileup:
    reference: str
    inputs: CandidateInputs


@dataclass(frozen=True)
class Scores:
    distance: int
    accuracy: float
    phred: float


def _dna(value: object, name: str) -> str:
    if not isinstance(value, str) or not value or any(c not in "ACGT" for c in value):
        raise ValueError(f"{name} must be a nonempty uppercase ACGT string")
    return value


def levenshtein_distance(left: str, right: str) -> int:
    """Exact unit-cost insertion, deletion and substitution distance."""
    if len(left) < len(right):
        left, right = right, left
    previous = list(range(len(right) + 1))
    for i, a in enumerate(left, 1):
        current = [i]
        for j, b in enumerate(right, 1):
            current.append(min(current[-1] + 1, previous[j] + 1,
                               previous[j - 1] + (a != b)))
        previous = current
    return previous[-1]


def score_prediction(prediction: object, reference: object) -> Scores:
    """Score valid DNA with accuracy max(0, 1-distance/reference length).

    The Phred-like score is -10 log10(1-accuracy), capped at 60; a
    perfect match is explicitly assigned 60. It is a bounded synthetic metric,
    not a calibrated probability of sequencing error.
    """
    prediction = _dna(prediction, "prediction")
    reference = _dna(reference, "reference")
    distance = levenshtein_distance(prediction, reference)
    accuracy = max(0.0, 1.0 - distance / len(reference))
    phred = 60.0 if distance == 0 else min(60.0, -10.0 * math.log10(1.0 - accuracy))
    return Scores(distance, accuracy, phred)


def generate_pileup(reference: object, *, seed: int, depth: int = 12) -> Pileup:
    """Create an aligned pileup using only a local seeded random generator.

    Homopolymer positions have higher insertion and deletion probabilities.
    Substitutions and inserted bases have low quality; retained bases have
    high quality. These deliberately simple synthetic errors are not reads.
    """
    reference = _dna(reference, "reference")
    if type(depth) is not int or depth < 1:
        raise ValueError("depth must be a positive integer")
    rng = random.Random(seed)
    reads = []
    qualities = []
    for _ in range(depth):
        read = []
        quality = []
        for i, base in enumerate(reference):
            homopolymer = ((i > 0 and reference[i - 1] == base) or
                           (i + 1 < len(reference) and reference[i + 1] == base))
            insertion = rng.random() < (0.20 if homopolymer else 0.02)
            read.append(base if insertion else "-")
            quality.append(5 if insertion else 0)
            if rng.random() < (0.18 if homopolymer else 0.02):
                read.append("-")
                quality.append(0)
            elif rng.random() < 0.08:
                read.append(rng.choice(tuple(b for b in "ACGT" if b != base)))
                quality.append(5)
            else:
                read.append(base)
                quality.append(rng.randint(25, 40))
        reads.append("".join(read))
        qualities.append(tuple(quality))
    return Pileup(reference, CandidateInputs(tuple(reads), tuple(qualities)))


def training_fixtures() -> tuple[Pileup, ...]:
    """Return reproducible training pileups, with truth kept outside inputs."""
    return tuple(generate_pileup(ref, seed=seed) for seed, ref in enumerate(
        ("ACGTACGTAC", "CAAAAGTTCG", "GCTTACGGTA"), 101))


def holdout_fixtures() -> tuple[Pileup, ...]:
    """Return distinct synthetic GC-rich and homopolymer-heavy cases."""
    return tuple(generate_pileup(ref, seed=seed) for seed, ref in enumerate(
        ("GCGGCCGCGC", "TTTTGGGGCA", "CCCCGCGGGT"), 201))
