"""CodeEvolve-style semantic crossover between two archive parents.

CodeEvolve (arXiv:2506.13131, section 2.2) adds a crossover operator to the
usual point mutation: the model receives two parents from different regions
of the archive and is asked to combine their complementary mechanisms into
one child. This module holds the pieces that decide *whether* to cross over
and *with whom*. The evolution loop chooses a plan for each proposal and
records the effective operator after prompt packing.

- :class:`CrossoverPolicy` holds the configured ``crossover_probability`` as
  integer basis points plus the partner constraints.
- :class:`SemanticCrossoverSampler` picks the second parent. Candidates must
  be valid, finite and (by default) sit in a different MAP-Elites cell or
  island than the primary parent, as recorded in their
  ``metadata["archive_admission"]``. Among those, a seeded tournament
  prefers the partner whose code is furthest from the primary's.
- :class:`MutationPlan` is the result: ``crossover`` with a secondary parent,
  or ``point_mutation`` with a typed :class:`CrossoverFallbackReason`.

Determinism: each decision draws from its own ``random.Random`` seeded from
SHA-256 of the run seed, generation, proposal index and primary parent id, so
the same inputs give the same plan in any call order and nothing reseeds the
process-global generator. Distances are integers (basis points and cell
steps) and fitness tie-breaks use integer micro-units, so no raw float is
compared exactly.

Lineage: a crossover child records its second parent in the optional
``metadata["secondary_parent_ids"]`` key. ``Program`` and the frozen
``libreevolve.history.program.v1`` record keep their field sets, and programs
made with crossover disabled are written byte-for-byte as before. The loop
also lists the second parent as an inspiration with role
:data:`SECONDARY_PARENT_ROLE`, so :class:`~libreevolve.population.lineage.PhylogenyGraph`
draws the dual-parent edge without a new edge kind.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import Enum
import hashlib
import math
import random
import re
from numbers import Real
from typing import Any

from libreevolve.population.lineage import EDGE_INSPIRATION, PhylogenyEdge
from libreevolve.population.program import Program

CROSSOVER_DECISION_SCHEMA = "libreevolve.crossover_decision.v1"
CROSSOVER_POLICY_SCHEMA = "libreevolve.crossover_policy.v1"
SECONDARY_PARENT_IDS_METADATA_KEY = "secondary_parent_ids"
CROSSOVER_DECISION_METADATA_KEY = "crossover_decision"
#: Inspiration role for the second parent in the proposal lineage.
SECONDARY_PARENT_ROLE = "secondary_parent"

MUTATION_KIND_CROSSOVER = "crossover"
MUTATION_KIND_POINT = "point_mutation"
MUTATION_KINDS = (MUTATION_KIND_POINT, MUTATION_KIND_CROSSOVER)

BASIS_POINTS = 10_000
#: Fitness tie-breaks compare ``round(fitness * FITNESS_KEY_SCALE)`` integers.
FITNESS_KEY_SCALE = 1_000_000
DEFAULT_TOURNAMENT_SIZE = 4
DEFAULT_MIN_STRUCTURAL_DISTANCE_BP = 1
#: At most this many secondary parents per program (CodeEvolve uses one).
MAX_SECONDARY_PARENTS = 4

_PROGRAM_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


class CrossoverFallbackReason(str, Enum):
    """Why a proposal fell back to point mutation instead of crossover."""

    DISABLED = "crossover_disabled"
    NOT_DRAWN = "crossover_not_drawn"
    NO_CANDIDATES = "no_candidate_partners"
    NO_DISTINCT_NICHE = "no_distinct_niche_partner"
    NO_STRUCTURAL_DISTANCE = "no_structurally_distinct_partner"
    PARTNER_NOT_RENDERED = "crossover_partner_not_rendered"


class CrossoverError(ValueError):
    """A crossover policy, plan or lineage record is malformed."""


# ---------------------------------------------------------------- policy


def probability_to_basis_points(value: object, name: str = "crossover_probability") -> int:
    """Convert a probability in ``[0, 1]`` to integer basis points."""
    if isinstance(value, bool) or not isinstance(value, Real):
        raise CrossoverError(f"{name} must be a number between 0 and 1")
    number = float(value)
    if not math.isfinite(number) or number < 0.0 or number > 1.0:
        raise CrossoverError(f"{name} must be a number between 0 and 1")
    return int(round(number * BASIS_POINTS))


def _require_int(name: str, value: object, *, minimum: int, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CrossoverError(f"{name} must be an integer")
    if value < minimum or (maximum is not None and value > maximum):
        upper = "" if maximum is None else f" and <= {maximum}"
        raise CrossoverError(f"{name} must be >= {minimum}{upper}")
    return value


@dataclass(frozen=True)
class CrossoverPolicy:
    """When to attempt crossover and which partners qualify.

    ``probability_bp`` is the chance, in basis points, that a proposal tries
    crossover. Zero (the default) disables the operator entirely: no draw is
    made and no metadata is added.
    """

    probability_bp: int = 0
    min_structural_distance_bp: int = DEFAULT_MIN_STRUCTURAL_DISTANCE_BP
    tournament_size: int = DEFAULT_TOURNAMENT_SIZE
    require_distinct_niche: bool = True

    def __post_init__(self) -> None:
        _require_int("probability_bp", self.probability_bp, minimum=0, maximum=BASIS_POINTS)
        _require_int(
            "min_structural_distance_bp",
            self.min_structural_distance_bp,
            minimum=1,
            maximum=BASIS_POINTS,
        )
        _require_int("tournament_size", self.tournament_size, minimum=1)
        if not isinstance(self.require_distinct_niche, bool):
            raise CrossoverError("require_distinct_niche must be boolean")

    @classmethod
    def from_probability(cls, probability: object, **kwargs: Any) -> CrossoverPolicy:
        return cls(probability_bp=probability_to_basis_points(probability), **kwargs)

    @classmethod
    def from_config(cls, config: object) -> CrossoverPolicy:
        """Read ``config.crossover_probability`` (absent means disabled)."""
        return cls.from_probability(getattr(config, "crossover_probability", 0.0))

    @property
    def enabled(self) -> bool:
        return self.probability_bp > 0

    def to_record(self) -> dict:
        return {
            "schema": CROSSOVER_POLICY_SCHEMA,
            "probability_bp": self.probability_bp,
            "min_structural_distance_bp": self.min_structural_distance_bp,
            "tournament_size": self.tournament_size,
            "require_distinct_niche": self.require_distinct_niche,
        }


# ------------------------------------------------------------- distances


@dataclass(frozen=True)
class NicheLocation:
    """Where the archive placed a program: its island and MAP-Elites cell."""

    island_id: int | None = None
    cell: tuple[int, ...] | None = None

    @property
    def known(self) -> bool:
        return self.island_id is not None or self.cell is not None

    def to_record(self) -> dict:
        return {
            "island_id": self.island_id,
            "cell": None if self.cell is None else list(self.cell),
        }


def _int_or_none(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _cell_or_none(value: object) -> tuple[int, ...] | None:
    if not isinstance(value, (list, tuple)) or not value:
        return None
    coords: list[int] = []
    for item in value:
        number = _int_or_none(item)
        if number is None:
            return None
        coords.append(number)
    return tuple(coords)


def niche_location(program: Program) -> NicheLocation:
    """Read the island and cell from ``metadata["archive_admission"]``.

    Falls back to a top-level ``metadata["island_id"]``. Missing or malformed
    values read as unknown rather than raising.
    """
    metadata = program.metadata if isinstance(program.metadata, Mapping) else {}
    admission = metadata.get("archive_admission")
    admission = admission if isinstance(admission, Mapping) else {}
    island = _int_or_none(admission.get("island_id"))
    if island is None:
        island = _int_or_none(metadata.get("island_id"))
    return NicheLocation(island_id=island, cell=_cell_or_none(admission.get("cell")))


def niche_distance(left: NicheLocation, right: NicheLocation) -> tuple[int, bool, bool]:
    """Integer behavioural distance between two archive locations.

    Returns ``(distance, island_differs, cell_differs)``. The distance is the
    L1 cell distance (a dimension mismatch counts every coordinate as one
    step) plus one when the islands differ. Unknown components never differ.
    """
    island_differs = (
        left.island_id is not None
        and right.island_id is not None
        and left.island_id != right.island_id
    )
    cell_steps = 0
    if left.cell is not None and right.cell is not None:
        if len(left.cell) == len(right.cell):
            cell_steps = sum(abs(a - b) for a, b in zip(left.cell, right.cell))
        else:
            cell_steps = max(len(left.cell), len(right.cell))
    return cell_steps + (1 if island_differs else 0), island_differs, cell_steps > 0


def _code_shingles(program: Program) -> frozenset[tuple[str, str]]:
    shingles: set[tuple[str, str]] = set()
    for path, text in sorted(program.workspace().files.items()):
        for line in str(text).replace("\r\n", "\n").split("\n"):
            stripped = " ".join(line.split())
            if stripped:
                shingles.add((path, stripped))
    return frozenset(shingles)


def structural_distance_bp(left: Program, right: Program) -> int:
    """Jaccard distance of normalized non-blank code lines, in basis points.

    Lines are compared per file path with whitespace collapsed and line
    endings normalized. Two empty workspaces are at distance zero.
    """
    a = _code_shingles(left)
    b = _code_shingles(right)
    union = len(a | b)
    if union == 0:
        return 0
    return (union - len(a & b)) * BASIS_POINTS // union


def fitness_key(fitness: object) -> int | None:
    """Fitness as integer micro-units, or ``None`` when it is not finite."""
    if isinstance(fitness, bool) or not isinstance(fitness, Real):
        return None
    number = float(fitness)
    if not math.isfinite(number):
        return None
    scaled = number * FITNESS_KEY_SCALE
    if math.isfinite(scaled):
        return round(scaled)
    # Floats large enough to overflow this scale are already integral.
    return int(number) * FITNESS_KEY_SCALE


# --------------------------------------------------------------- sampler


@dataclass(frozen=True)
class PartnerCandidate:
    """One possible second parent with its integer distances."""

    program_id: str
    structural_distance_bp: int
    niche_distance: int
    island_differs: bool
    cell_differs: bool
    fitness_key: int

    @property
    def niche_distinct(self) -> bool:
        return self.island_differs or self.cell_differs

    def rank_key(self) -> tuple[int, int, int, str]:
        """Higher is preferred; the id makes the order total."""
        return (
            self.structural_distance_bp,
            self.niche_distance,
            self.fitness_key,
            self.program_id,
        )

    def to_record(self) -> dict:
        return {
            "program_id": self.program_id,
            "structural_distance_bp": self.structural_distance_bp,
            "niche_distance": self.niche_distance,
            "island_differs": self.island_differs,
            "cell_differs": self.cell_differs,
            "fitness_key": self.fitness_key,
        }


@dataclass(frozen=True)
class MutationPlan:
    """The operator chosen for one proposal."""

    kind: str
    primary_parent_id: str
    policy: CrossoverPolicy
    secondary_parent_id: str | None = None
    reason: CrossoverFallbackReason | None = None
    draw_bp: int | None = None
    partner: PartnerCandidate | None = None
    candidate_count: int = 0
    eligible_count: int = 0
    tournament_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.kind not in MUTATION_KINDS:
            raise CrossoverError(f"mutation plan kind must be one of {list(MUTATION_KINDS)}")
        if self.kind == MUTATION_KIND_CROSSOVER:
            if self.secondary_parent_id is None or self.partner is None:
                raise CrossoverError("a crossover plan needs a secondary parent")
            if self.reason is not None:
                raise CrossoverError("a crossover plan has no fallback reason")
            if self.secondary_parent_id == self.primary_parent_id:
                raise CrossoverError("a crossover plan needs two distinct parents")
        else:
            if self.secondary_parent_id is not None:
                raise CrossoverError("a point-mutation plan has no secondary parent")
            if not isinstance(self.reason, CrossoverFallbackReason):
                raise CrossoverError("a point-mutation plan needs a typed fallback reason")

    @property
    def is_crossover(self) -> bool:
        return self.kind == MUTATION_KIND_CROSSOVER

    @property
    def secondary_parent_ids(self) -> tuple[str, ...]:
        return () if self.secondary_parent_id is None else (self.secondary_parent_id,)

    def to_record(self) -> dict:
        return {
            "schema": CROSSOVER_DECISION_SCHEMA,
            "kind": self.kind,
            "primary_parent_id": self.primary_parent_id,
            "secondary_parent_id": self.secondary_parent_id,
            "fallback_reason": None if self.reason is None else self.reason.value,
            "draw_bp": self.draw_bp,
            "partner": None if self.partner is None else self.partner.to_record(),
            "candidate_count": self.candidate_count,
            "eligible_count": self.eligible_count,
            "tournament_ids": list(self.tournament_ids),
            "policy": self.policy.to_record(),
        }

    def lineage_metadata(self) -> dict:
        """Optional metadata keys for the child program.

        Empty when the policy is disabled, so default runs write exactly the
        same records as before. When enabled, the decision record is kept and
        a crossover child also lists its ``secondary_parent_ids``.
        """
        if not self.policy.enabled:
            return {}
        metadata: dict = {CROSSOVER_DECISION_METADATA_KEY: self.to_record()}
        if self.is_crossover:
            metadata[SECONDARY_PARENT_IDS_METADATA_KEY] = list(self.secondary_parent_ids)
        return metadata


def record_crossover_lineage(
    plan: MutationPlan, selection: dict[str, Any], diagnostics: dict[str, Any]
) -> dict[str, object]:
    """Join a rendered partner to proposal lineage, not the ordinary sampling draw."""
    if not plan.is_crossover:
        return plan.lineage_metadata()
    context = diagnostics["crossover_context"]
    if not context["rendered"]:
        # The template, context policy or prompt cap omitted the section. A
        # named partner here would give trace readers a false dependency.
        del diagnostics["crossover_context"]
        return replace(
            plan, kind=MUTATION_KIND_POINT, secondary_parent_id=None, partner=None,
            reason=CrossoverFallbackReason.PARTNER_NOT_RENDERED,
        ).lineage_metadata()

    # Do not mutate the island sampler's shared ID list. The extra parent
    # does not consume an ordinary inspiration slot, even when k == 0.
    selected = [*selection["selected_program_ids"], plan.secondary_parent_id]
    selection["selected_program_ids"] = selected
    selection["selected_count"] = len(selected)
    provenance = diagnostics["inspiration_provenance"]
    roles = provenance["selected_inspiration_roles"]
    roles.append({
        "program_id": plan.secondary_parent_id,
        "visible_index": len(roles),
        "role": SECONDARY_PARENT_ROLE,
        "role_source": CROSSOVER_DECISION_METADATA_KEY,
        "metric_niches": [],
    })
    provenance["visible_count"] = len(roles)
    return plan.lineage_metadata()


def decision_seed(seed: int, generation: int, proposal_index: int, primary_id: str) -> int:
    """Stable 64-bit seed for one decision, independent of call order."""
    material = f"{CROSSOVER_DECISION_SCHEMA}|{seed}|{generation}|{proposal_index}|{primary_id}"
    return int.from_bytes(hashlib.sha256(material.encode("utf-8")).digest()[:8], "big")


def _is_partner_eligible(program: Program) -> bool:
    if fitness_key(program.fitness) is None:
        return False
    evaluation = program.evaluation if isinstance(program.evaluation, Mapping) else {}
    if evaluation.get("is_valid") is not True:
        return False
    metadata = program.metadata if isinstance(program.metadata, Mapping) else {}
    admission = metadata.get("archive_admission")
    if isinstance(admission, Mapping) and admission.get("sampling_eligible") is False:
        return False
    return True


class SemanticCrossoverSampler:
    """Pick a structurally and behaviourally distant second parent.

    The sampler only reads programs; it never changes them or the archive.
    """

    def __init__(self, policy: CrossoverPolicy, *, seed: int) -> None:
        if not isinstance(policy, CrossoverPolicy):
            raise CrossoverError("policy must be a CrossoverPolicy")
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise CrossoverError("seed must be an integer")
        self.policy = policy
        self.seed = seed

    def candidates(
        self, primary: Program, archive: Iterable[Program]
    ) -> tuple[PartnerCandidate, ...]:
        """Every valid partner other than ``primary``, sorted by id."""
        here = niche_location(primary)
        seen: dict[str, PartnerCandidate] = {}
        for program in archive:
            if not isinstance(program, Program):
                raise CrossoverError("archive entries must be Program instances")
            if program.id == primary.id or program.id in seen:
                continue
            if not _is_partner_eligible(program):
                continue
            distance, island_differs, cell_differs = niche_distance(
                here, niche_location(program)
            )
            key = fitness_key(program.fitness)
            assert key is not None
            seen[program.id] = PartnerCandidate(
                program_id=program.id,
                structural_distance_bp=structural_distance_bp(primary, program),
                niche_distance=distance,
                island_differs=island_differs,
                cell_differs=cell_differs,
                fitness_key=key,
            )
        return tuple(seen[pid] for pid in sorted(seen))

    def plan(
        self,
        primary: Program,
        archive: Iterable[Program],
        *,
        generation: int,
        proposal_index: int = 0,
    ) -> MutationPlan:
        """Decide between crossover and point mutation for one proposal."""
        if not isinstance(primary, Program):
            raise CrossoverError("primary must be a Program")
        _require_int("generation", generation, minimum=0)
        _require_int("proposal_index", proposal_index, minimum=0)
        policy = self.policy
        if not policy.enabled:
            return MutationPlan(
                kind=MUTATION_KIND_POINT,
                primary_parent_id=primary.id,
                policy=policy,
                reason=CrossoverFallbackReason.DISABLED,
            )
        rng = random.Random(decision_seed(self.seed, generation, proposal_index, primary.id))
        draw = rng.randrange(BASIS_POINTS)
        if draw >= policy.probability_bp:
            return MutationPlan(
                kind=MUTATION_KIND_POINT,
                primary_parent_id=primary.id,
                policy=policy,
                reason=CrossoverFallbackReason.NOT_DRAWN,
                draw_bp=draw,
            )
        candidates = self.candidates(primary, archive)
        fallback = dict(
            kind=MUTATION_KIND_POINT,
            primary_parent_id=primary.id,
            policy=policy,
            draw_bp=draw,
            candidate_count=len(candidates),
        )
        if not candidates:
            return MutationPlan(reason=CrossoverFallbackReason.NO_CANDIDATES, **fallback)
        pool: Sequence[PartnerCandidate] = candidates
        if policy.require_distinct_niche:
            pool = [c for c in pool if c.niche_distinct]
            if not pool:
                return MutationPlan(reason=CrossoverFallbackReason.NO_DISTINCT_NICHE, **fallback)
        pool = [
            c for c in pool if c.structural_distance_bp >= policy.min_structural_distance_bp
        ]
        if not pool:
            return MutationPlan(
                reason=CrossoverFallbackReason.NO_STRUCTURAL_DISTANCE, **fallback
            )
        size = min(policy.tournament_size, len(pool))
        entrants = rng.sample(list(pool), size)
        winner = max(entrants, key=PartnerCandidate.rank_key)
        return MutationPlan(
            kind=MUTATION_KIND_CROSSOVER,
            primary_parent_id=primary.id,
            policy=policy,
            secondary_parent_id=winner.program_id,
            draw_bp=draw,
            partner=winner,
            candidate_count=len(candidates),
            eligible_count=len(pool),
            tournament_ids=tuple(sorted(c.program_id for c in entrants)),
        )


# --------------------------------------------------------------- lineage


def validate_secondary_parent_ids(
    value: object,
    *,
    program_id: str | None = None,
    parent_id: str | None = None,
) -> tuple[str, ...]:
    """Check a ``secondary_parent_ids`` value and return it as a tuple."""
    if not isinstance(value, (list, tuple)):
        raise CrossoverError("secondary_parent_ids must be a list of program ids")
    if not value:
        raise CrossoverError("secondary_parent_ids must not be empty when present")
    if len(value) > MAX_SECONDARY_PARENTS:
        raise CrossoverError(f"secondary_parent_ids allows at most {MAX_SECONDARY_PARENTS} ids")
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or _PROGRAM_ID_RE.fullmatch(item) is None:
            raise CrossoverError("secondary_parent_ids entries must be manifest-safe ids")
        if item in seen:
            raise CrossoverError("secondary_parent_ids must not repeat an id")
        if program_id is not None and item == program_id:
            raise CrossoverError("secondary_parent_ids must not contain the program id")
        if parent_id is not None and item == parent_id:
            raise CrossoverError("secondary_parent_ids must not repeat the primary parent")
        seen.add(item)
    return tuple(value)


def secondary_parent_ids(program: Program) -> tuple[str, ...]:
    """The program's secondary parents; empty for point-mutation children."""
    return secondary_parent_ids_from_record(
        {"id": program.id, "parent_id": program.parent_id, "metadata": program.metadata}
    )


def secondary_parent_ids_from_record(record: Mapping[str, object]) -> tuple[str, ...]:
    """Read ``secondary_parent_ids`` from a ``history.jsonl`` row."""
    metadata = record.get("metadata")
    if not isinstance(metadata, Mapping) or SECONDARY_PARENT_IDS_METADATA_KEY not in metadata:
        return ()
    program_id = record.get("id")
    parent_id = record.get("parent_id")
    return validate_secondary_parent_ids(
        metadata[SECONDARY_PARENT_IDS_METADATA_KEY],
        program_id=program_id if isinstance(program_id, str) else None,
        parent_id=parent_id if isinstance(parent_id, str) else None,
    )


def with_secondary_parent_ids(
    metadata: Mapping[str, object],
    ids: Sequence[str],
    *,
    program_id: str | None = None,
    parent_id: str | None = None,
) -> dict:
    """A copy of ``metadata`` with ``secondary_parent_ids`` set (or left out when empty)."""
    copied = dict(metadata)
    if not ids:
        copied.pop(SECONDARY_PARENT_IDS_METADATA_KEY, None)
        return copied
    copied[SECONDARY_PARENT_IDS_METADATA_KEY] = list(
        validate_secondary_parent_ids(list(ids), program_id=program_id, parent_id=parent_id)
    )
    return copied


def secondary_parent_edges(programs: Iterable[Program]) -> tuple[PhylogenyEdge, ...]:
    """Dual-parent edges as phylogeny edges, for programs known to the set.

    Each edge has kind ``inspiration`` and role :data:`SECONDARY_PARENT_ROLE`,
    matching what :class:`~libreevolve.population.lineage.PhylogenyGraph`
    builds once the loop records the second parent as an inspiration. Ids
    that are not in ``programs`` are skipped.
    """
    materialized = list(programs)
    known = {program.id for program in materialized}
    edges: list[PhylogenyEdge] = []
    for program in materialized:
        for order, source in enumerate(secondary_parent_ids(program)):
            if source in known:
                edges.append(
                    PhylogenyEdge(source, program.id, EDGE_INSPIRATION, SECONDARY_PARENT_ROLE, order)
                )
    return tuple(edges)
