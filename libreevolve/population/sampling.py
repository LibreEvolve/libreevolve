from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
import hashlib
import math
import random
import re
import sys
from typing import TYPE_CHECKING, Literal

from libreevolve.core.redaction import redact_sensitive_text

if TYPE_CHECKING:
    from libreevolve.population.program import Program

# map_elites imports this module for its validators, so the ShinkaEvolve
# helpers below import their population dependencies lazily.

_PROGRAM_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


def validate_sample_count(k: object, label: str = "sample count") -> int:
    if isinstance(k, bool) or not isinstance(k, int) or k < 0:
        raise ValueError(f"{label} must be a non-negative integer")
    return k


def validate_exclude_ids(
    exclude_ids: object, label: str = "exclude_ids"
) -> frozenset[str]:
    if exclude_ids is None:
        return frozenset()
    if not isinstance(exclude_ids, (set, frozenset, list, tuple)):
        raise ValueError(f"{label} must be a collection of manifest-safe program ids")
    normalized: set[str] = set()
    for index, program_id in enumerate(exclude_ids):
        if not isinstance(program_id, str):
            raise ValueError(f"{label}[{index}] must be a manifest-safe program id")
        if redact_sensitive_text(program_id) != program_id:
            raise ValueError(f"{label}[{index}] must be a manifest-safe program id")
        if _PROGRAM_ID_RE.fullmatch(program_id) is None:
            raise ValueError(f"{label}[{index}] must be a manifest-safe program id")
        normalized.add(program_id)
    return frozenset(normalized)


# -- ShinkaEvolve-style visit-balanced parent sampling ----------------------
#
# Re-implemented from the idea in ShinkaEvolve (arXiv:2506.13131, Section
# 2.4): a parent's chance of being picked grows with its fitness rank and
# shrinks with the number of offspring it has already produced, so search
# does not keep hammering the single best program.
#
#     weight(p) = (rank(p) + 1) ** -rank_exponent
#                 * (1 + offspring_count(p)) ** -offspring_alpha
#
# ``rank`` is the 0-based competition rank of ``p`` by selection key (ties
# share a rank). Every weight is a binary float, converted exactly to a
# ``Fraction``; the selection probability is ``weight / sum(weights)`` and one
# ``random.random()`` draw picks the parent, so the decision replays exactly
# from its recorded plan (see :func:`replay_visit_balanced_plan`).

VISIT_BALANCED_STRATEGY = "visit_balanced"
VISIT_BALANCED_PROBABILITY_MODEL = "power_law_rank_times_offspring_penalty"
VISIT_BALANCED_PLAN_SCHEMA = "libreevolve.visit_balanced_parent_plan.v1"
_MAX_VISIT_BALANCED_EXPONENT = 8.0


def _validate_exponent(value: object, label: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or not 0.0 <= float(value) <= _MAX_VISIT_BALANCED_EXPONENT
    ):
        raise ValueError(
            f"{label} must be a finite number in [0, {_MAX_VISIT_BALANCED_EXPONENT:g}]"
        )
    return float(value)


@dataclass(frozen=True)
class VisitBalancedPolicy:
    """Exponents of the power-law rank term and the offspring penalty."""

    offspring_alpha: float = 1.0
    rank_exponent: float = 1.0

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "offspring_alpha",
            _validate_exponent(self.offspring_alpha, "visit_balanced offspring_alpha"),
        )
        object.__setattr__(
            self,
            "rank_exponent",
            _validate_exponent(self.rank_exponent, "visit_balanced rank_exponent"),
        )

    def to_record(self) -> dict:
        return {
            "offspring_alpha": self.offspring_alpha,
            "rank_exponent": self.rank_exponent,
        }

    @classmethod
    def from_record(cls, record: object) -> "VisitBalancedPolicy":
        if not isinstance(record, Mapping) or set(record) != {
            "offspring_alpha",
            "rank_exponent",
        }:
            raise ValueError("visit_balanced policy record is malformed")
        return cls(
            offspring_alpha=record["offspring_alpha"],  # type: ignore[arg-type]
            rank_exponent=record["rank_exponent"],  # type: ignore[arg-type]
        )


def visit_balanced_weight(
    rank: int, offspring_count: int, policy: VisitBalancedPolicy
) -> Fraction:
    """Return the exact (float-valued) unnormalized weight of one candidate."""
    if isinstance(rank, bool) or not isinstance(rank, int) or rank < 0:
        raise ValueError("visit_balanced rank must be a non-negative integer")
    if (
        isinstance(offspring_count, bool)
        or not isinstance(offspring_count, int)
        or offspring_count < 0
    ):
        raise ValueError("visit_balanced offspring count must be a non-negative integer")
    weight = math.pow(rank + 1, -policy.rank_exponent) * math.pow(
        1 + offspring_count, -policy.offspring_alpha
    )
    # Bounded exponents keep this far from underflow for realistic archives;
    # the floor only guarantees every retained candidate stays reachable.
    return Fraction(max(weight, sys.float_info.min))


def competition_ranks(ordered: Sequence[Program]) -> list[int]:
    """0-based competition ranks of programs already sorted best-first."""
    from libreevolve.population.map_elites import _selection_key

    ranks: list[int] = []
    previous_key: tuple | None = None
    for index, program in enumerate(ordered):
        key = _selection_key(program)
        if previous_key is not None and key == previous_key:
            ranks.append(ranks[-1])
        else:
            ranks.append(index)
        previous_key = key
    return ranks


def _rank_order(pool: Sequence[Program]) -> list[Program]:
    from libreevolve.population.map_elites import _selection_key

    unique: dict[str, Program] = {}
    for program in pool:
        unique.setdefault(program.id, program)
    # Best selection key first; ties broken by program id so the order never
    # depends on archive iteration order.
    return sorted(
        unique.values(),
        key=lambda program: (
            tuple(-value for value in _selection_key(program)),
            program.id,
        ),
    )


@dataclass(frozen=True)
class VisitBalancedPlan:
    """One visit-balanced parent draw and its exact selection odds."""

    selected: Program | None
    ordered_ids: tuple[str, ...]
    ranks: tuple[int, ...]
    offspring_counts: tuple[int, ...]
    weights: tuple[Fraction, ...]
    probabilities: Mapping[str, Fraction]
    draw: float | None
    policy: VisitBalancedPolicy

    @property
    def selected_probability(self) -> Fraction:
        if self.selected is None:
            return Fraction(1)
        return self.probabilities[self.selected.id]

    @property
    def draws(self) -> list[dict]:
        if self.draw is None:
            return []
        return [
            {
                "method": "random.random",
                "value": self.draw,
                "population_size": len(self.ordered_ids),
            }
        ]

    def plan_record(self) -> dict:
        return {
            "schema": VISIT_BALANCED_PLAN_SCHEMA,
            "policy": self.policy.to_record(),
            "ordered_program_ids": list(self.ordered_ids),
            "ranks": list(self.ranks),
            "offspring_counts": list(self.offspring_counts),
            "weights_exact": [_fraction_text(weight) for weight in self.weights],
            "draw": self.draw,
            "selected_program_id": (
                self.selected.id if self.selected is not None else None
            ),
        }

    def policy_metadata(self) -> dict:
        metadata: dict[str, object] = {
            "strategy": VISIT_BALANCED_STRATEGY,
            "selected_program_id": (
                self.selected.id if self.selected is not None else None
            ),
            "visit_balanced_policy": self.policy.to_record(),
            "candidate_count": len(self.ordered_ids),
        }
        if self.selected is not None:
            index = self.ordered_ids.index(self.selected.id)
            metadata["selected_rank"] = self.ranks[index]
            metadata["selected_offspring_count"] = self.offspring_counts[index]
        return metadata


def _select_by_weight(weights: Sequence[Fraction], draw: float) -> int:
    total = sum(weights, Fraction(0))
    target = Fraction(draw) * total
    cumulative = Fraction(0)
    for index, weight in enumerate(weights):
        cumulative += weight
        if target < cumulative:
            return index
    return len(weights) - 1  # unreachable for draw in [0, 1)


def plan_visit_balanced_parent(
    pool: Sequence[Program],
    offspring_counts: Mapping[str, int],
    policy: VisitBalancedPolicy,
    rng: random.Random,
) -> VisitBalancedPlan:
    """Pick one parent with probability proportional to its visit-balanced weight.

    Exactly one ``rng.random()`` draw is consumed when ``pool`` is non-empty
    and none when it is empty.
    """
    if not isinstance(policy, VisitBalancedPolicy):
        raise TypeError("policy must be a VisitBalancedPolicy")
    ordered = _rank_order(pool)
    if not ordered:
        return VisitBalancedPlan(
            selected=None,
            ordered_ids=(),
            ranks=(),
            offspring_counts=(),
            weights=(),
            probabilities={},
            draw=None,
            policy=policy,
        )
    ranks = competition_ranks(ordered)
    counts = [int(offspring_counts.get(program.id, 0)) for program in ordered]
    weights = [
        visit_balanced_weight(rank, count, policy)
        for rank, count in zip(ranks, counts)
    ]
    total = sum(weights, Fraction(0))
    probabilities = {
        program.id: weight / total for program, weight in zip(ordered, weights)
    }
    draw = rng.random()
    selected = ordered[_select_by_weight(weights, draw)]
    return VisitBalancedPlan(
        selected=selected,
        ordered_ids=tuple(program.id for program in ordered),
        ranks=tuple(ranks),
        offspring_counts=tuple(counts),
        weights=tuple(weights),
        probabilities=probabilities,
        draw=draw,
        policy=policy,
    )


def replay_visit_balanced_plan(record: object, rng: random.Random) -> list[str]:
    """Re-execute a recorded visit-balanced draw and return the selected ids.

    The recorded weights must match the ones recomputed from the recorded
    ranks, offspring counts and policy; any inconsistency raises
    ``ValueError``.
    """
    if not isinstance(record, Mapping) or record.get("schema") != VISIT_BALANCED_PLAN_SCHEMA:
        raise ValueError("visit_balanced plan record is missing or malformed")
    policy = VisitBalancedPolicy.from_record(record.get("policy"))
    ordered_ids = record.get("ordered_program_ids")
    ranks = record.get("ranks")
    counts = record.get("offspring_counts")
    weights_text = record.get("weights_exact")
    if not all(isinstance(value, list) for value in (ordered_ids, ranks, counts, weights_text)):
        raise ValueError("visit_balanced plan record is missing or malformed")
    assert isinstance(ordered_ids, list) and isinstance(ranks, list)
    assert isinstance(counts, list) and isinstance(weights_text, list)
    if not len(ordered_ids) == len(ranks) == len(counts) == len(weights_text):
        raise ValueError("visit_balanced plan record lists differ in length")
    if len(set(ordered_ids)) != len(ordered_ids):
        raise ValueError("visit_balanced plan record repeats a program id")
    weights = [visit_balanced_weight(r, c, policy) for r, c in zip(ranks, counts)]
    if [_fraction_text(weight) for weight in weights] != weights_text:
        raise ValueError("visit_balanced plan weights do not match its ranks and counts")
    if not ordered_ids:
        return []
    draw = rng.random()
    return [ordered_ids[_select_by_weight(weights, draw)]]


def _fraction_text(value: Fraction) -> str:
    return f"{value.numerator}/{value.denominator}"


# -- Pre-evaluation code-novelty rejection ----------------------------------
#
# Before a candidate is evaluated, compare it with the retained archive and
# flag it when it is (nearly) identical to an existing program. Similarity is
# the exact Jaccard index of token shingles over each file's position-free
# AST dump (the same canonicalization the duplicate-work cache uses), or over
# whitespace-split text when a file does not parse as Python. It is a cheap
# deterministic stand-in for ShinkaEvolve's embedding-plus-judge filter: no
# model is called.

NOVELTY_CHECK_SCHEMA = "libreevolve.novelty_check.v1"
NOVELTY_MODE_OFF = "off"
NOVELTY_MODE_WARN = "warn"
NOVELTY_MODE_REJECT = "reject"
NOVELTY_MODES = (NOVELTY_MODE_OFF, NOVELTY_MODE_WARN, NOVELTY_MODE_REJECT)

NOVELTY_ACTION_ACCEPT = "accept"
NOVELTY_ACTION_WARN = "warn"
NOVELTY_ACTION_REJECT = "reject"

NoveltyReason = Literal[
    "novelty_check_disabled",
    "empty_archive",
    "novel",
    "near_duplicate",
    "exact_canonical_duplicate",
]
NOVELTY_REASONS: tuple[str, ...] = (
    "novelty_check_disabled",
    "empty_archive",
    "novel",
    "near_duplicate",
    "exact_canonical_duplicate",
)
NOVELTY_DIFF_ERROR = "novelty_near_duplicate"
_MAX_NOVELTY_COMPARISONS = 4096
_MAX_NOVELTY_TOKENS = 200_000
_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\d+|\S")


@dataclass(frozen=True)
class NoveltyPolicy:
    """How the pre-evaluation novelty filter decides and how much work it does."""

    mode: str = NOVELTY_MODE_OFF
    similarity_threshold: float = 0.95
    max_comparisons: int = 64
    shingle_size: int = 4
    max_tokens_per_file: int = 20_000

    def __post_init__(self) -> None:
        if self.mode not in NOVELTY_MODES:
            raise ValueError(f"novelty mode must be one of {list(NOVELTY_MODES)}")
        threshold = self.similarity_threshold
        if (
            isinstance(threshold, bool)
            or not isinstance(threshold, (int, float))
            or not math.isfinite(float(threshold))
            or not 0.0 < float(threshold) <= 1.0
        ):
            raise ValueError("novelty similarity_threshold must be in (0, 1]")
        object.__setattr__(self, "similarity_threshold", float(threshold))
        for label, value, upper in (
            ("max_comparisons", self.max_comparisons, _MAX_NOVELTY_COMPARISONS),
            ("shingle_size", self.shingle_size, 32),
            ("max_tokens_per_file", self.max_tokens_per_file, _MAX_NOVELTY_TOKENS),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= upper:
                raise ValueError(f"novelty {label} must be an integer in [1, {upper}]")

    @property
    def enabled(self) -> bool:
        return self.mode != NOVELTY_MODE_OFF

    def to_record(self) -> dict:
        return {
            "mode": self.mode,
            "similarity_threshold": self.similarity_threshold,
            "max_comparisons": self.max_comparisons,
            "shingle_size": self.shingle_size,
            "max_tokens_per_file": self.max_tokens_per_file,
        }


@dataclass(frozen=True)
class NoveltyVerdict:
    """The typed outcome of one pre-evaluation novelty check."""

    action: str
    reason: NoveltyReason
    policy: NoveltyPolicy
    max_similarity: Fraction | None
    nearest_program_id: str | None
    comparisons: int
    reference_pool_size: int

    @property
    def rejected(self) -> bool:
        return self.action == NOVELTY_ACTION_REJECT

    @property
    def near_duplicate(self) -> bool:
        return self.reason in {"near_duplicate", "exact_canonical_duplicate"}

    def to_record(self) -> dict:
        return {
            "schema": NOVELTY_CHECK_SCHEMA,
            "action": self.action,
            "reason": self.reason,
            "policy": self.policy.to_record(),
            "max_similarity": (
                float(self.max_similarity) if self.max_similarity is not None else None
            ),
            "max_similarity_exact": (
                _fraction_text(self.max_similarity)
                if self.max_similarity is not None
                else None
            ),
            "nearest_program_id": self.nearest_program_id,
            "comparisons": self.comparisons,
            "reference_pool_size": self.reference_pool_size,
            "comparisons_truncated": self.comparisons < self.reference_pool_size,
        }


@dataclass(frozen=True)
class _WorkspaceSignature:
    canonical_digests: tuple[tuple[str, str], ...]
    shingles: frozenset[tuple[str, ...]]


def _file_tokens(path: str, text: str, max_tokens: int) -> tuple[str, list[str]]:
    from libreevolve.population.dedup_cache import canonical_python_source

    canonical = canonical_python_source(text) if path.endswith(".py") else None
    basis = canonical if canonical is not None else " ".join(text.split())
    tokens = _TOKEN_RE.findall(basis)[:max_tokens]
    digest = hashlib.sha256(basis.encode("utf-8", "surrogatepass")).hexdigest()
    return digest, tokens


def workspace_signature(
    files: Mapping[str, str], policy: NoveltyPolicy
) -> _WorkspaceSignature:
    """Canonical per-file digests and path-scoped token shingles of a workspace."""
    if not isinstance(files, Mapping) or not files:
        raise ValueError("novelty check needs a non-empty mapping of file texts")
    digests: list[tuple[str, str]] = []
    shingles: set[tuple[str, ...]] = set()
    size = policy.shingle_size
    for path in sorted(files):
        text = files[path]
        if not isinstance(path, str) or not isinstance(text, str):
            raise ValueError("novelty check file paths and texts must be strings")
        digest, tokens = _file_tokens(path, text, policy.max_tokens_per_file)
        digests.append((path, digest))
        if len(tokens) < size:
            shingles.add((path, *tokens))
            continue
        for start in range(len(tokens) - size + 1):
            shingles.add((path, *tokens[start : start + size]))
    return _WorkspaceSignature(tuple(digests), frozenset(shingles))


def _program_files(program: Program) -> dict[str, str]:
    if program.files:
        return dict(program.files)
    return {program.primary_file: program.code}


def _jaccard(left: frozenset, right: frozenset) -> Fraction:
    union = len(left | right)
    if union == 0:
        return Fraction(1)
    return Fraction(len(left & right), union)


def check_candidate_novelty(
    candidate_files: Mapping[str, str],
    reference_pool: Sequence[Program],
    policy: NoveltyPolicy,
) -> NoveltyVerdict:
    """Compare a candidate workspace with at most ``max_comparisons`` archive programs.

    References are the best programs by selection key (ties by id), so the
    bounded comparison set is deterministic. The verdict is ``reject`` (or
    ``warn`` in warn mode) when the highest similarity reaches the threshold.
    """
    if not isinstance(policy, NoveltyPolicy):
        raise TypeError("policy must be a NoveltyPolicy")
    if not policy.enabled:
        return NoveltyVerdict(
            action=NOVELTY_ACTION_ACCEPT,
            reason="novelty_check_disabled",
            policy=policy,
            max_similarity=None,
            nearest_program_id=None,
            comparisons=0,
            reference_pool_size=0,
        )
    ordered = _rank_order(reference_pool)
    if not ordered:
        return NoveltyVerdict(
            action=NOVELTY_ACTION_ACCEPT,
            reason="empty_archive",
            policy=policy,
            max_similarity=None,
            nearest_program_id=None,
            comparisons=0,
            reference_pool_size=0,
        )
    candidate = workspace_signature(candidate_files, policy)
    compared = ordered[: policy.max_comparisons]
    best_similarity = Fraction(-1)
    nearest: str | None = None
    exact = False
    comparisons = 0
    for program in compared:
        comparisons += 1
        reference = workspace_signature(_program_files(program), policy)
        if reference.canonical_digests == candidate.canonical_digests:
            # An exact canonical match is the strongest possible verdict.
            best_similarity, nearest, exact = Fraction(1), program.id, True
            break
        similarity = _jaccard(candidate.shingles, reference.shingles)
        if similarity > best_similarity:
            best_similarity, nearest = similarity, program.id
    threshold = Fraction(policy.similarity_threshold)
    if best_similarity >= threshold:
        reason: NoveltyReason = "exact_canonical_duplicate" if exact else "near_duplicate"
        action = (
            NOVELTY_ACTION_REJECT
            if policy.mode == NOVELTY_MODE_REJECT
            else NOVELTY_ACTION_WARN
        )
    else:
        reason, action = "novel", NOVELTY_ACTION_ACCEPT
    return NoveltyVerdict(
        action=action,
        reason=reason,
        policy=policy,
        max_similarity=best_similarity,
        nearest_program_id=nearest,
        comparisons=comparisons,
        reference_pool_size=len(ordered),
    )
