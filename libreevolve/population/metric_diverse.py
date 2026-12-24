"""Multi-metric niche-diverse inspiration selection (AlphaEvolve Section 2.4).

The ``metric_diverse`` inspiration strategy fills the inspiration slate in
three tiers so a multi-objective prompt never collapses onto one metric:

1. **Metric leaders** - for every declared objective, the retained program
   with the best value in that objective's direction. Programs that lead
   several objectives count once. If there are more distinct leaders than
   slots, the slots are a uniform sample without replacement of the leaders.
2. **Pareto frontier** - non-dominated programs that are not leaders. If the
   frontier has more members than the remaining slots, the slots are a
   uniform sample without replacement of the frontier.
3. **Selection fill** - the best remaining programs by selection score, used
   only once every leader and frontier member is already in the slate.

At most one random draw happens per decision, so the exact inclusion
probability of every candidate is a simple fraction, and the whole plan is
replayable from the recorded pool, sample size and RNG state (see
:func:`replay_metric_diverse_plan`).

Objective comparisons use :class:`ObjectiveScoreVector` raw values in
maximization orientation, so they are lossless and respect each objective's
declared direction. Fewer than two declared objectives fall back to the
deterministic ``selection`` ordering and say so.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
import random

from libreevolve.population.map_elites import _selection_key
from libreevolve.population.program import ObjectiveScoreVector, Program

METRIC_DIVERSE_STRATEGY = "metric_diverse"
METRIC_DIVERSE_PROBABILITY_MODEL = "metric_niche_leaders_then_frontier_sample"
METRIC_DIVERSE_PLAN_SCHEMA = "libreevolve.metric_diverse_inspiration_plan.v1"

ROLE_METRIC_LEADER = "metric_leader"
ROLE_PARETO_FRONTIER = "pareto_frontier"
ROLE_SELECTION_FILL = "selection_fill"
INSPIRATION_ROLES = (ROLE_METRIC_LEADER, ROLE_PARETO_FRONTIER, ROLE_SELECTION_FILL)

_SAMPLED_POOL_LEADERS = "metric_leaders"
_SAMPLED_POOL_FRONTIER = "pareto_frontier"
_FALLBACK_TOO_FEW_METRICS = "fewer_than_two_comparable_objectives"

ObjectiveVectorFn = Callable[[Program], "ObjectiveScoreVector | None"]


@dataclass(frozen=True)
class MetricDiversePlan:
    """The outcome of one ``metric_diverse`` selection and its exact odds."""

    selected: tuple[Program, ...]
    roles: tuple[dict, ...]
    probabilities: Mapping[str, Fraction]
    selected_probability: Fraction
    draws: tuple[dict, ...]
    metric_order: tuple[str, ...]
    leader_entries: tuple[tuple[str, str], ...]
    frontier_ids: tuple[str, ...]
    deterministic_prefix_ids: tuple[str, ...]
    sample_pool: str | None
    sample_pool_ids: tuple[str, ...]
    sample_size: int
    deterministic_suffix_ids: tuple[str, ...]
    fallback_reason: str | None = None
    excluded_from_objectives: tuple[str, ...] = field(default_factory=tuple)

    @property
    def selected_ids(self) -> list[str]:
        return [program.id for program in self.selected]

    @property
    def distinct_metric_niches_covered(self) -> list[str]:
        return distinct_metric_niches(self.roles, self.metric_order)

    def plan_record(self) -> dict:
        """The replay record stored on the sampling decision."""
        return {
            "schema": METRIC_DIVERSE_PLAN_SCHEMA,
            "metric_order": list(self.metric_order),
            "metric_leaders": [
                {"metric": metric, "program_id": program_id}
                for metric, program_id in self.leader_entries
            ],
            "frontier_program_ids": list(self.frontier_ids),
            "deterministic_prefix_ids": list(self.deterministic_prefix_ids),
            "sample_pool": self.sample_pool,
            "sample_pool_ids": list(self.sample_pool_ids),
            "sample_size": self.sample_size,
            "deterministic_suffix_ids": list(self.deterministic_suffix_ids),
            "fallback_reason": self.fallback_reason,
            "programs_without_objective_vector": list(self.excluded_from_objectives),
        }

    def policy_metadata(self, requested_count: int, excluded_count: int) -> dict:
        """Island-style sample metadata, including prompt provenance fields."""
        metadata: dict[str, object] = {
            "strategy": METRIC_DIVERSE_STRATEGY,
            "sample_kind": "diverse",
            "requested_count": requested_count,
            "selected_count": len(self.selected),
            "selected_program_ids": self.selected_ids,
            "excluded_count": excluded_count,
            "metric_order": list(self.metric_order),
            "target_metrics": [
                {"metric": metric, "program_id": program_id}
                for metric, program_id in self.leader_entries
                if program_id in set(self.selected_ids)
            ],
            "frontier_size": len(self.frontier_ids),
            "selected_inspiration_roles": [dict(role) for role in self.roles],
            "available_metric_niches": list(self.metric_order),
            "distinct_metric_niches_covered": self.distinct_metric_niches_covered,
        }
        if self.fallback_reason is not None:
            metadata["fallback_strategy"] = "selection"
            metadata["fallback_reason"] = self.fallback_reason
        return metadata


def plan_metric_diverse_inspirations(
    candidates: Sequence[Program],
    k: int,
    objective_vector: ObjectiveVectorFn,
    rng: random.Random,
) -> MetricDiversePlan:
    """Select up to ``k`` inspirations covering distinct metric niches.

    ``candidates`` is the de-duplicated retained pool in a stable order.
    ``objective_vector`` returns a program's complete objective vector, or
    ``None`` when it cannot be compared (such programs can still fill slots).
    ``rng`` is consumed only when a tier overflows its slots.
    """
    if isinstance(k, bool) or not isinstance(k, int) or k < 0:
        raise ValueError("metric_diverse sample count must be a non-negative integer")
    pool = _unique(candidates)
    by_id = {program.id: program for program in pool}
    vectors: dict[str, ObjectiveScoreVector] = {}
    missing: list[str] = []
    for program in pool:
        vector = objective_vector(program)
        if vector is None:
            missing.append(program.id)
        else:
            vectors[program.id] = vector
    metric_order = _comparable_metric_order(vectors.values())
    ranked = sorted(pool, key=_ranking_key, reverse=True)

    if len(metric_order) < 2:
        selected = ranked[:k]
        return MetricDiversePlan(
            selected=tuple(selected),
            roles=tuple(
                _role(program, index, ROLE_SELECTION_FILL, ())
                for index, program in enumerate(selected)
            ),
            probabilities={program.id: Fraction(1) for program in selected},
            selected_probability=Fraction(1),
            draws=(),
            metric_order=tuple(metric_order),
            leader_entries=(),
            frontier_ids=(),
            deterministic_prefix_ids=tuple(program.id for program in selected),
            sample_pool=None,
            sample_pool_ids=(),
            sample_size=0,
            deterministic_suffix_ids=(),
            fallback_reason=_FALLBACK_TOO_FEW_METRICS,
            excluded_from_objectives=tuple(missing),
        )

    compared = [program for program in pool if program.id in vectors]
    frontier_set = {
        program.id
        for program in compared
        if not any(
            other.id != program.id and vectors[other.id].dominates(vectors[program.id])
            for other in compared
        )
    }
    leader_entries: list[tuple[str, str]] = []
    for index, metric in enumerate(metric_order):
        leader = max(
            compared,
            key=lambda program: (
                vectors[program.id].scores[index].oriented,
                program.id in frontier_set,
                *_ranking_key(program),
            ),
        )
        leader_entries.append((metric, leader.id))
    leader_metrics: dict[str, list[str]] = {}
    for metric, program_id in leader_entries:
        leader_metrics.setdefault(program_id, []).append(metric)
    leader_ids = list(leader_metrics)
    frontier_ids = [
        program.id
        for program in ranked
        if program.id in frontier_set and program.id not in leader_metrics
    ]

    prefix: list[str] = []
    sample_pool: str | None = None
    sample_pool_ids: list[str] = []
    sample_size = 0
    suffix: list[str] = []
    if len(leader_ids) > k:
        sample_pool = _SAMPLED_POOL_LEADERS
        sample_pool_ids = leader_ids
        sample_size = k
    else:
        prefix = list(leader_ids)
        remaining = k - len(prefix)
        if len(frontier_ids) > remaining:
            sample_pool = _SAMPLED_POOL_FRONTIER
            sample_pool_ids = frontier_ids
            sample_size = remaining
        else:
            prefix.extend(frontier_ids)
            taken = set(prefix)
            suffix = [
                program.id for program in ranked if program.id not in taken
            ][: k - len(prefix)]

    sampled: list[str] = []
    draws: list[dict] = []
    if sample_size > 0:
        sampled = rng.sample(sample_pool_ids, sample_size)
        draws.append(
            {
                "method": "random.sample",
                "population_size": len(sample_pool_ids),
                "sample_size": sample_size,
                "pool": sample_pool,
            }
        )
    selected_ids = prefix + sampled + suffix
    probabilities: dict[str, Fraction] = {
        program_id: Fraction(1) for program_id in prefix + suffix
    }
    selected_probability = Fraction(1)
    if sample_size > 0:
        inclusion = Fraction(sample_size, len(sample_pool_ids))
        for program_id in sample_pool_ids:
            probabilities[program_id] = inclusion
        for offset in range(sample_size):
            selected_probability /= len(sample_pool_ids) - offset

    roles = []
    for index, program_id in enumerate(selected_ids):
        if program_id in leader_metrics:
            role = ROLE_METRIC_LEADER
        elif program_id in frontier_set:
            role = ROLE_PARETO_FRONTIER
        else:
            role = ROLE_SELECTION_FILL
        roles.append(
            _role(
                by_id[program_id],
                index,
                role,
                tuple(leader_metrics.get(program_id, ())),
            )
        )
    return MetricDiversePlan(
        selected=tuple(by_id[program_id] for program_id in selected_ids),
        roles=tuple(roles),
        probabilities=probabilities,
        selected_probability=selected_probability,
        draws=tuple(draws),
        metric_order=tuple(metric_order),
        leader_entries=tuple(leader_entries),
        frontier_ids=tuple(
            program.id for program in ranked if program.id in frontier_set
        ),
        deterministic_prefix_ids=tuple(prefix),
        sample_pool=sample_pool,
        sample_pool_ids=tuple(sample_pool_ids),
        sample_size=sample_size,
        deterministic_suffix_ids=tuple(suffix),
        excluded_from_objectives=tuple(missing),
    )


def replay_metric_diverse_plan(plan: Mapping[str, object], rng: random.Random) -> list[str]:
    """Re-execute a recorded plan's draw and return the selected ids in order."""
    if not isinstance(plan, Mapping) or plan.get("schema") != METRIC_DIVERSE_PLAN_SCHEMA:
        raise ValueError("metric_diverse decision is missing its plan record")
    prefix = _id_list(plan.get("deterministic_prefix_ids"), "deterministic_prefix_ids")
    pool_ids = _id_list(plan.get("sample_pool_ids"), "sample_pool_ids")
    suffix = _id_list(plan.get("deterministic_suffix_ids"), "deterministic_suffix_ids")
    sample_size = plan.get("sample_size")
    if (
        isinstance(sample_size, bool)
        or not isinstance(sample_size, int)
        or not 0 <= sample_size <= len(pool_ids)
    ):
        raise ValueError("metric_diverse plan sample_size is invalid")
    sampled = rng.sample(pool_ids, sample_size) if sample_size > 0 else []
    return prefix + sampled + suffix


def distinct_metric_niches(
    roles: Sequence[Mapping[str, object]], metric_order: Sequence[str] = ()
) -> list[str]:
    """Metrics led by at least one role entry, in declared order then by name."""
    covered: set[str] = set()
    for role in roles:
        niches = role.get("metric_niches")
        if isinstance(niches, (list, tuple)):
            covered.update(name for name in niches if isinstance(name, str) and name)
    ordered = [name for name in metric_order if name in covered]
    return ordered + sorted(covered - set(ordered))


def _role(
    program: Program, slot_index: int, role: str, metric_niches: tuple[str, ...]
) -> dict:
    return {
        "program_id": program.id,
        "slot_index": slot_index,
        "role": role,
        "metric_niches": list(metric_niches),
    }


def _comparable_metric_order(vectors) -> list[str]:
    signature: list[tuple[str, str]] | None = None
    for vector in vectors:
        current = [(score.name, score.direction) for score in vector.scores]
        if signature is None:
            signature = current
        elif current != signature:
            raise ValueError(
                "metric_diverse candidates must share objectives and directions"
            )
    return [name for name, _ in signature or []]


def _ranking_key(program: Program) -> tuple:
    # Selection score, then fitness, then a stable id tiebreak.
    return (*_selection_key(program), _reverse_text(program.id))


def _reverse_text(value: str) -> tuple[int, ...]:
    # Larger tuples sort first under reverse=True, so negate code points to
    # make lexicographically smaller ids win ties.
    return tuple(-ord(char) for char in value)


def _unique(candidates: Sequence[Program]) -> list[Program]:
    result: list[Program] = []
    seen: set[str] = set()
    for program in candidates:
        if not isinstance(program, Program):
            raise ValueError("metric_diverse candidates must be Program values")
        if program.id in seen:
            continue
        seen.add(program.id)
        result.append(program)
    return result


def _id_list(value: object, name: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"metric_diverse plan {name} must be a list of program ids")
    return list(value)
