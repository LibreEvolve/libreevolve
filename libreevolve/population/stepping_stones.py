"""Opt-in stepping-stone resurfacing over the phylogeny graph.

A *stepping stone* is an older program whose own score was unremarkable but
whose descendants later improved substantially. Archives that keep only the
best program per cell tend to evict such programs. This policy brings them
back as parents or inspirations.

The policy is **off by default**. A disabled :class:`SteppingStoneResurfacer`
returns an empty decision without drawing from its random state, so callers
that leave it off select exactly as before.

When enabled, :meth:`SteppingStoneResurfacer.select`:

1. scores every candidate in a :class:`~libreevolve.population.lineage.PhylogenyGraph`:
   ``improvement = best valid descendant fitness - baseline``, where the
   baseline is the program's own fitness (or, for an invalid program the
   policy explicitly allows, its nearest valid ancestor's fitness);
2. keeps candidates at least ``min_age_generations`` old, with improvement
   at least ``min_improvement`` and, when set, own fitness at most
   ``max_own_fitness``;
3. ranks them by improvement (rounded, see ``lineage.SCORE_DIGITS``), then
   older generation, then program id;
4. takes the top ``k`` (``selection="rank"``) or draws ``k`` without
   replacement from the top ``pool_size`` with its own seeded random state
   (``selection="sample"``).

Eligibility follows #641: invalid programs, programs that failed the
pre-admission gate and logged failures are never resurfaced unless
``allow_invalid`` is set, and ids the caller passes as ``ineligible_ids``
(for example ``ProgramDatabase.sampling_ineligible_ids()``) are never
resurfaced at all. Valid programs that MAP-Elites retention evicted stay
eligible: revisiting them is the point.

The resurfacer's state (random state, per-program counts, decision count)
round-trips through :meth:`SteppingStoneResurfacer.snapshot` and
:meth:`SteppingStoneResurfacer.restore`. Every record here is a new,
versioned record; no existing run artifact format changes.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import hashlib
import json
import math
import random
from typing import Literal, get_args

from libreevolve.population.lineage import (
    SCORE_TOLERANCE,
    PhylogenyGraph,
    score_key,
)

STEPPING_STONE_POLICY_SCHEMA = "libreevolve.stepping_stone_policy.v1"
STEPPING_STONE_STATE_SCHEMA = "libreevolve.stepping_stone_state.v1"
STEPPING_STONE_DECISION_SCHEMA = "libreevolve.stepping_stone_decision.v1"

ResurfaceRole = Literal["parent", "inspiration"]
SelectionMode = Literal["rank", "sample"]
RESURFACE_ROLES: tuple[str, ...] = get_args(ResurfaceRole)
SELECTION_MODES: tuple[str, ...] = get_args(SelectionMode)

MAX_STEPPING_STONE_COUNT = 64
_MT19937_STATE_LENGTH = 625
_POLICY_FIELDS = frozenset(
    {
        "enabled",
        "seed",
        "rate",
        "roles",
        "min_improvement",
        "max_own_fitness",
        "min_age_generations",
        "include_inspiration_descendants",
        "selection",
        "pool_size",
        "max_resurfaces_per_program",
        "allow_invalid",
    }
)


class SteppingStoneError(ValueError):
    """A stepping-stone policy, state snapshot or request is malformed."""


@dataclass(frozen=True)
class SteppingStonePolicy:
    """Declared stepping-stone policy (see module docstring)."""

    enabled: bool = False
    seed: int = 0
    rate: float = 1.0
    roles: tuple[str, ...] = ("inspiration",)
    min_improvement: float = 0.1
    max_own_fitness: float | None = None
    min_age_generations: int = 1
    include_inspiration_descendants: bool = False
    selection: str = "sample"
    pool_size: int = 4
    max_resurfaces_per_program: int | None = None
    allow_invalid: bool = False

    def __post_init__(self) -> None:
        for name in ("enabled", "include_inspiration_descendants", "allow_invalid"):
            if not isinstance(getattr(self, name), bool):
                raise SteppingStoneError(f"stepping-stone {name} must be boolean")
        _require_int(self.seed, "seed", minimum=0)
        _require_int(self.min_age_generations, "min_age_generations", minimum=0)
        _require_int(self.pool_size, "pool_size", minimum=1)
        if self.pool_size > MAX_STEPPING_STONE_COUNT:
            raise SteppingStoneError(
                f"stepping-stone pool_size must be at most {MAX_STEPPING_STONE_COUNT}"
            )
        if self.max_resurfaces_per_program is not None:
            _require_int(self.max_resurfaces_per_program, "max_resurfaces_per_program", minimum=1)
        rate = _require_finite(self.rate, "rate")
        if not 0.0 <= rate <= 1.0:
            raise SteppingStoneError("stepping-stone rate must be in [0, 1]")
        if _require_finite(self.min_improvement, "min_improvement") < 0.0:
            raise SteppingStoneError("stepping-stone min_improvement must be non-negative")
        if self.max_own_fitness is not None:
            _require_finite(self.max_own_fitness, "max_own_fitness")
        if (
            not isinstance(self.roles, tuple)
            or not self.roles
            or any(not isinstance(role, str) or role not in RESURFACE_ROLES for role in self.roles)
            or len(set(self.roles)) != len(self.roles)
        ):
            raise SteppingStoneError(
                f"stepping-stone roles must be a non-empty subset of {list(RESURFACE_ROLES)}"
            )
        if not isinstance(self.selection, str) or self.selection not in SELECTION_MODES:
            raise SteppingStoneError(
                f"stepping-stone selection must be one of {list(SELECTION_MODES)}"
            )

    @property
    def is_default(self) -> bool:
        return self == SteppingStonePolicy()

    def to_record(self) -> dict:
        return {
            "schema": STEPPING_STONE_POLICY_SCHEMA,
            "enabled": self.enabled,
            "seed": self.seed,
            "rate": float(self.rate),
            "roles": list(self.roles),
            "min_improvement": float(self.min_improvement),
            "max_own_fitness": (
                None if self.max_own_fitness is None else float(self.max_own_fitness)
            ),
            "min_age_generations": self.min_age_generations,
            "include_inspiration_descendants": self.include_inspiration_descendants,
            "selection": self.selection,
            "pool_size": self.pool_size,
            "max_resurfaces_per_program": self.max_resurfaces_per_program,
            "allow_invalid": self.allow_invalid,
        }

    @classmethod
    def from_record(cls, record: object) -> SteppingStonePolicy:
        if not isinstance(record, Mapping):
            raise SteppingStoneError("stepping-stone policy record must be a mapping")
        if record.get("schema") != STEPPING_STONE_POLICY_SCHEMA:
            raise SteppingStoneError(
                f"stepping-stone policy schema must be {STEPPING_STONE_POLICY_SCHEMA!r}"
            )
        fields = dict(record)
        fields.pop("schema")
        return cls.from_mapping(fields)

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, object] | None) -> SteppingStonePolicy:
        """Build a policy from config-style keys; ``None`` means the default (off)."""
        if mapping is None:
            return cls()
        if not isinstance(mapping, Mapping):
            raise SteppingStoneError("stepping-stone policy must be a mapping")
        if any(not isinstance(key, str) for key in mapping):
            raise SteppingStoneError("stepping-stone policy keys must be strings")
        unknown = set(mapping) - _POLICY_FIELDS
        if unknown:
            raise SteppingStoneError(
                f"unknown stepping-stone policy keys: {sorted(unknown)}"
            )
        values = dict(mapping)
        if "roles" in values:
            roles = values["roles"]
            if isinstance(roles, str) or not isinstance(roles, (list, tuple)):
                raise SteppingStoneError("stepping-stone roles must be a list")
            values["roles"] = tuple(roles)
        return cls(**values)


@dataclass(frozen=True)
class SteppingStoneCandidate:
    """One scored stepping stone."""

    program_id: str
    generation: int
    valid: bool
    own_fitness: float | None
    baseline_fitness: float
    best_descendant_id: str
    best_descendant_fitness: float
    improvement: float
    resurfaced_before: int

    def rank_key(self) -> tuple:
        return (-score_key(self.improvement), self.generation, self.program_id)

    def to_record(self) -> dict:
        return {
            "program_id": self.program_id,
            "generation": self.generation,
            "valid": self.valid,
            "own_fitness": self.own_fitness,
            "baseline_fitness": self.baseline_fitness,
            "best_descendant_id": self.best_descendant_id,
            "best_descendant_fitness": self.best_descendant_fitness,
            "improvement": self.improvement,
            "resurfaced_before": self.resurfaced_before,
        }


@dataclass(frozen=True)
class SteppingStoneDecision:
    """What one :meth:`SteppingStoneResurfacer.select` call did, and why."""

    role: str
    current_generation: int
    requested: int
    triggered: bool
    reason: str
    candidates: tuple[SteppingStoneCandidate, ...] = ()
    selected_ids: tuple[str, ...] = ()
    decision_index: int | None = None
    rng_state_sha256_before: str | None = None
    rng_state_sha256_after: str | None = None
    policy: dict = field(default_factory=dict)

    def to_record(self) -> dict:
        return {
            "schema": STEPPING_STONE_DECISION_SCHEMA,
            "role": self.role,
            "current_generation": self.current_generation,
            "requested": self.requested,
            "triggered": self.triggered,
            "reason": self.reason,
            "candidates": [candidate.to_record() for candidate in self.candidates],
            "selected_ids": list(self.selected_ids),
            "decision_index": self.decision_index,
            "rng_state_sha256_before": self.rng_state_sha256_before,
            "rng_state_sha256_after": self.rng_state_sha256_after,
            "policy": dict(self.policy),
        }


def score_stepping_stones(
    graph: PhylogenyGraph,
    policy: SteppingStonePolicy,
    *,
    current_generation: int,
    exclude_ids: Iterable[str] = (),
    ineligible_ids: Iterable[str] = (),
    resurfaced_counts: Mapping[str, int] | None = None,
) -> list[SteppingStoneCandidate]:
    """Every qualifying stepping stone in rank order (pure; no random state)."""
    _require_int(current_generation, "current_generation", minimum=0)
    excluded = frozenset(exclude_ids) | frozenset(ineligible_ids)
    counts = resurfaced_counts or {}
    best = graph.best_descendants(include_inspirations=policy.include_inspiration_descendants)
    candidates: list[SteppingStoneCandidate] = []
    for node in graph:
        if node.program_id in excluded or node.program_id not in best:
            continue
        if current_generation - node.generation < policy.min_age_generations:
            continue
        if not node.resurfacing_eligible and not policy.allow_invalid:
            continue
        used = counts.get(node.program_id, 0)
        if (
            policy.max_resurfaces_per_program is not None
            and used >= policy.max_resurfaces_per_program
        ):
            continue
        own = node.fitness if node.valid else None
        if own is not None and policy.max_own_fitness is not None:
            if own > policy.max_own_fitness + SCORE_TOLERANCE:
                continue
        baseline = own if own is not None else _nearest_valid_ancestor_fitness(graph, node.program_id)
        if baseline is None:
            continue
        best_id, best_fitness = best[node.program_id]
        improvement = best_fitness - baseline
        if improvement < policy.min_improvement - SCORE_TOLERANCE:
            continue
        candidates.append(
            SteppingStoneCandidate(
                program_id=node.program_id,
                generation=node.generation,
                valid=node.valid,
                own_fitness=own,
                baseline_fitness=baseline,
                best_descendant_id=best_id,
                best_descendant_fitness=best_fitness,
                improvement=improvement,
                resurfaced_before=used,
            )
        )
    candidates.sort(key=SteppingStoneCandidate.rank_key)
    return candidates


class SteppingStoneResurfacer:
    """Seeded, snapshot-restorable stepping-stone selection."""

    def __init__(self, policy: SteppingStonePolicy | None = None) -> None:
        self._policy = policy if policy is not None else SteppingStonePolicy()
        if not isinstance(self._policy, SteppingStonePolicy):
            raise SteppingStoneError("policy must be a SteppingStonePolicy")
        self._rng = random.Random(self._policy.seed)
        self._counts: dict[str, int] = {}
        self._decision_count = 0

    @property
    def policy(self) -> SteppingStonePolicy:
        return self._policy

    @property
    def enabled(self) -> bool:
        return self._policy.enabled

    @property
    def decision_count(self) -> int:
        return self._decision_count

    def resurfaced_counts(self) -> dict[str, int]:
        return dict(sorted(self._counts.items()))

    def select(
        self,
        graph: PhylogenyGraph,
        *,
        current_generation: int,
        k: int = 1,
        role: str = "inspiration",
        exclude_ids: Iterable[str] = (),
        ineligible_ids: Iterable[str] = (),
    ) -> SteppingStoneDecision:
        """Choose up to ``k`` stepping stones for ``role``."""
        _require_int(k, "k", minimum=0)
        if k > MAX_STEPPING_STONE_COUNT:
            raise SteppingStoneError(
                f"stepping-stone k must be at most {MAX_STEPPING_STONE_COUNT}"
            )
        if role not in RESURFACE_ROLES:
            raise SteppingStoneError(f"stepping-stone role must be one of {list(RESURFACE_ROLES)}")
        _require_int(current_generation, "current_generation", minimum=0)
        base = {
            "role": role,
            "current_generation": current_generation,
            "requested": k,
            "policy": self._policy.to_record(),
        }
        if not self._policy.enabled:
            # No random draw: a disabled policy leaves selection untouched.
            return SteppingStoneDecision(triggered=False, reason="disabled", **base)
        if role not in self._policy.roles:
            return SteppingStoneDecision(triggered=False, reason="role_not_enabled", **base)
        if k == 0:
            return SteppingStoneDecision(triggered=False, reason="zero_requested", **base)
        before = _rng_sha256(self._rng)
        index = self._decision_count
        self._decision_count += 1
        if self._policy.rate < 1.0 and not self._rng.random() < self._policy.rate:
            return SteppingStoneDecision(
                triggered=False,
                reason="rate_not_triggered",
                decision_index=index,
                rng_state_sha256_before=before,
                rng_state_sha256_after=_rng_sha256(self._rng),
                **base,
            )
        candidates = score_stepping_stones(
            graph,
            self._policy,
            current_generation=current_generation,
            exclude_ids=exclude_ids,
            ineligible_ids=ineligible_ids,
            resurfaced_counts=self._counts,
        )
        if not candidates:
            return SteppingStoneDecision(
                triggered=True,
                reason="no_candidates",
                decision_index=index,
                rng_state_sha256_before=before,
                rng_state_sha256_after=_rng_sha256(self._rng),
                **base,
            )
        if self._policy.selection == "rank":
            chosen = candidates[:k]
        else:
            pool = candidates[: max(self._policy.pool_size, 1)]
            picks = sorted(self._rng.sample(range(len(pool)), min(k, len(pool))))
            chosen = [pool[i] for i in picks]
        selected = tuple(candidate.program_id for candidate in chosen)
        for program_id in selected:
            self._counts[program_id] = self._counts.get(program_id, 0) + 1
        return SteppingStoneDecision(
            triggered=True,
            reason="selected",
            candidates=tuple(candidates[:MAX_STEPPING_STONE_COUNT]),
            selected_ids=selected,
            decision_index=index,
            rng_state_sha256_before=before,
            rng_state_sha256_after=_rng_sha256(self._rng),
            **base,
        )

    def snapshot(self) -> dict:
        """Restorable state; pass it back to :meth:`restore` with the same policy."""
        version, internal, gauss = self._rng.getstate()
        rng_state = {
            "version": version,
            "internal_state": list(internal),
            "gauss_next": gauss,
        }
        state = {
            "schema": STEPPING_STONE_STATE_SCHEMA,
            "policy": self._policy.to_record(),
            "rng_state": rng_state,
            "resurfaced_counts": self.resurfaced_counts(),
            "decision_count": self._decision_count,
        }
        return {**state, "sha256": _sha256_json(state)}

    @classmethod
    def restore(
        cls, snapshot: object, policy: SteppingStonePolicy | None = None
    ) -> SteppingStoneResurfacer:
        """Rebuild a resurfacer; ``policy`` must equal the one the snapshot recorded."""
        if not isinstance(snapshot, Mapping):
            raise SteppingStoneError("stepping-stone snapshot must be a mapping")
        expected_keys = {
            "schema",
            "policy",
            "rng_state",
            "resurfaced_counts",
            "decision_count",
            "sha256",
        }
        if set(snapshot) != expected_keys:
            raise SteppingStoneError("stepping-stone snapshot has unexpected keys")
        if snapshot["schema"] != STEPPING_STONE_STATE_SCHEMA:
            raise SteppingStoneError(
                f"stepping-stone snapshot schema must be {STEPPING_STONE_STATE_SCHEMA!r}"
            )
        body = {key: snapshot[key] for key in expected_keys - {"sha256"}}
        if snapshot["sha256"] != _sha256_json(body):
            raise SteppingStoneError("stepping-stone snapshot digest does not match its content")
        recorded = SteppingStonePolicy.from_record(snapshot["policy"])
        policy = recorded if policy is None else policy
        if policy.to_record() != recorded.to_record():
            raise SteppingStoneError(
                "stepping-stone snapshot was written under a different policy"
            )
        restored = cls(policy)
        restored._rng.setstate(_rng_state_tuple(snapshot["rng_state"]))
        counts = snapshot["resurfaced_counts"]
        if not isinstance(counts, Mapping):
            raise SteppingStoneError("stepping-stone resurfaced_counts must be a mapping")
        for program_id, count in counts.items():
            if not isinstance(program_id, str) or not program_id:
                raise SteppingStoneError("stepping-stone resurfaced_counts keys must be ids")
            _require_int(count, "resurfaced count", minimum=1)
        restored._counts = dict(counts)
        restored._decision_count = _require_int(
            snapshot["decision_count"], "decision_count", minimum=0
        )
        return restored


def _nearest_valid_ancestor_fitness(graph: PhylogenyGraph, program_id: str) -> float | None:
    for ancestor in graph.ancestors(program_id):
        node = graph.node(ancestor)
        if node.valid and node.fitness is not None:
            return node.fitness
    return None


def _rng_state_tuple(record: object) -> tuple:
    if not isinstance(record, Mapping) or set(record) != {
        "version",
        "internal_state",
        "gauss_next",
    }:
        raise SteppingStoneError("stepping-stone rng_state is malformed")
    version = _require_int(record["version"], "rng version", minimum=0)
    internal = record["internal_state"]
    if not isinstance(internal, list) or len(internal) != _MT19937_STATE_LENGTH:
        raise SteppingStoneError(
            f"stepping-stone rng internal state must list {_MT19937_STATE_LENGTH} integers"
        )
    for item in internal:
        if isinstance(item, bool) or not isinstance(item, int) or not 0 <= item < 2**32:
            raise SteppingStoneError("stepping-stone rng internal state value is out of range")
    if internal[-1] > _MT19937_STATE_LENGTH - 1:
        raise SteppingStoneError("stepping-stone rng position is out of range")
    gauss = record["gauss_next"]
    if gauss is not None:
        gauss = _require_finite(gauss, "rng gauss_next")
    return (version, tuple(internal), gauss)


def _rng_sha256(rng: random.Random) -> str:
    version, internal, gauss = rng.getstate()
    return _sha256_json([version, list(internal), gauss])


def _sha256_json(value: object) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _require_int(value: object, name: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise SteppingStoneError(f"stepping-stone {name} must be an integer >= {minimum}")
    return value


def _require_finite(value: object, name: str) -> float:
    message = f"stepping-stone {name} must be a finite number"
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SteppingStoneError(message)
    try:
        number = float(value)
    except OverflowError as exc:
        raise SteppingStoneError(message) from exc
    if not math.isfinite(number):
        raise SteppingStoneError(message)
    return number
