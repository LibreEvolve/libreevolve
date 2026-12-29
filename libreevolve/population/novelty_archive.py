"""Standalone behavioral k-NN novelty for fixed, named training descriptors.

This archive is independent of code-token novelty and database selection. Callers
must supply descriptors from training evidence; name checks cannot prove provenance.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import math
import statistics

from libreevolve.core.evidence_partition import is_held_out_metric_name
from libreevolve.population.descriptors import ast_structural_descriptor
from libreevolve.population.program import Program
from libreevolve.population.resurfacing import eligible_programs

_STRUCTURAL_DESCRIPTOR_NAMES = (
    "nesting",
    "branches",
    "loops",
    "comprehensions",
    "recursion",
    "vocabulary",
)


def _score_structural_cohort(
    archive: NoveltyArchive,
    programs: Sequence[Program],
    failed_program_ids: Iterable[str] = (),
) -> dict[str, float]:
    """Score eligible single-file programs using fixed AST structure features."""
    if archive.descriptor_names != _STRUCTURAL_DESCRIPTOR_NAMES:
        raise ValueError("archive axes must match the fixed structural descriptor")

    eligible = eligible_programs(
        programs,
        failed_program_ids=failed_program_ids,
    )
    identities = [program.id for program in eligible]
    if len(identities) != len(set(identities)):
        raise ValueError("eligible program identities must be unique")

    cohort: dict[str, dict[str, float]] = {}
    for program in eligible:
        if len(program.files) > 1:
            raise ValueError("structural descriptors require single-file programs")
        cohort[program.id] = ast_structural_descriptor(program.code)

    return archive.score_and_insert(cohort)


class NoveltyArchive:
    """Score cohorts against a snapshot, then retain scores strictly above rho_min.

Each ID has one immutable vector. Repeated IDs across cohort and archive are
counted once; a conflicting vector is rejected. Distinct IDs with equal vectors
are distinct neighbors. Zero neighbors give score 0; fewer than k use all of
those available. Newly accepted IDs are inserted in lexical order and the
oldest entries are evicted first. Existing IDs do not refresh their age.

This in-memory object is intended for serial use. A call either validates and
scores its entire cohort or leaves the archive unchanged.
"""

    def __init__(
        self,
        descriptor_names: Sequence[str],
        k: int = 15,
        max_size: int = 1000,
        rho_min: float = 0.0,
    ) -> None:
        for name, value in (("k", k), ("max_size", max_size)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        try:
            threshold = float(rho_min)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("rho_min must be a finite non-negative number") from exc
        if (
            isinstance(rho_min, bool)
            or not isinstance(rho_min, (int, float))
            or not math.isfinite(threshold)
            or threshold < 0
        ):
            raise ValueError("rho_min must be a finite non-negative number")
        if (
            isinstance(descriptor_names, (str, bytes))
            or not isinstance(descriptor_names, Sequence)
            or not descriptor_names
            or any(
                not isinstance(name, str)
                or not name.strip()
                or is_held_out_metric_name(name)
                for name in descriptor_names
            )
            or len(set(descriptor_names)) != len(descriptor_names)
        ):
            raise ValueError("descriptor names must be unique non-empty training names")
        self.descriptor_names = tuple(descriptor_names)
        self.k = k
        self.max_size = max_size
        self.rho_min = threshold
        self._entries: dict[str, tuple[float, ...]] = {}

    @property
    def entries(self) -> dict[str, tuple[float, ...]]:
        """Return an insertion-ordered copy of retained identities and vectors."""
        return self._entries.copy()

    def _vector(self, values: Mapping[str, float]) -> tuple[float, ...]:
        if not isinstance(values, Mapping) or set(values) != set(self.descriptor_names):
            raise ValueError("descriptor names must match the archive dimensions")
        vector = []
        for name in self.descriptor_names:
            value = values[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("descriptor coordinates must be finite numbers")
            try:
                coordinate = float(value)
            except OverflowError as exc:
                raise ValueError("descriptor coordinates must be finite numbers") from exc
            if not math.isfinite(coordinate):
                raise ValueError("descriptor coordinates must be finite numbers")
            vector.append(coordinate)
        return tuple(vector)

    def score_and_insert(self, cohort: Mapping[str, Mapping[str, float]]) -> dict[str, float]:
        """Score all cohort IDs against the same archive and cohort snapshot."""
        if not isinstance(cohort, Mapping):
            raise ValueError("cohort must map identities to descriptors")
        vectors: dict[str, tuple[float, ...]] = {}
        for identity, descriptors in cohort.items():
            if not isinstance(identity, str) or not identity.strip():
                raise ValueError("identities must be non-empty strings")
            vector = self._vector(descriptors)
            if identity in self._entries and self._entries[identity] != vector:
                raise ValueError("an identity cannot have conflicting descriptors")
            vectors[identity] = vector
        original_ids = set(self._entries)
        neighbors = self._entries | vectors
        scores: dict[str, float] = {}
        for identity in sorted(vectors):
            distances = []
            for other_id, other in neighbors.items():
                if other_id != identity:
                    distance = math.dist(vectors[identity], other)
                    if not math.isfinite(distance):
                        raise ValueError("descriptor distance is not finite")
                    distances.append((distance, other_id))
            nearest = sorted(distances)[: self.k]
            scores[identity] = statistics.mean(d for d, _ in nearest) if nearest else 0.0
        for identity in scores:
            if scores[identity] > self.rho_min and identity not in original_ids:
                self._entries[identity] = vectors[identity]
                if len(self._entries) > self.max_size:
                    del self._entries[next(iter(self._entries))]
        return scores
