"""Momentum-based stagnation detection and backtracking of parent sampling (#355).

The controller feeds every evaluated attempt to :class:`MomentumBacktracker`
(:meth:`~MomentumBacktracker.observe`) and asks it for a parent directive before
each proposal (:meth:`~MomentumBacktracker.next_directive`). The backtracker
keeps, per scope key (the whole run, or each island), the best valid score, an
exponentially weighted mean of best-score improvements ("momentum") and the
number of consecutive attempts that did not improve the best score.

A scope stagnates when, after ``window`` observations, its momentum is at most
``min_momentum`` and ``patience`` consecutive attempts have not improved it.
On stagnation the declared action starts a backtrack that lasts
``cooldown_proposals`` proposals:

* ``restore_elite_pool``: parents are drawn round-robin from an earlier elite
  checkpoint of that scope (the elite pool recorded ``backtrack_depth`` best
  improvements ago), with the stalled best program excluded, so sampling is
  redirected to alternate frontier ancestors.
* ``raise_exploration``: the controller samples with ``exploration_ratio`` as
  its explore probability (or the ``explore`` strategy) instead.

Every backtrack start, skip and completion is recorded as a typed
:data:`MOMENTUM_BACKTRACKING_EVENT_SCHEMA` record. The full state round-trips
through :meth:`~MomentumBacktracker.snapshot` and
:meth:`~MomentumBacktracker.restore` (:data:`MOMENTUM_BACKTRACKING_STATE_SCHEMA`).

Determinism: all arithmetic is plain IEEE-754 double arithmetic in a fixed
order, scores are compared with ``math.isclose`` tolerances (never exact
equality), ties are broken by program id, and the backtracker never draws from
an RNG. It only changes which parent is proposed from; it records nothing into
any budget, so budget accounting is unchanged by backtracking.

The policy is off by default (``enabled=False``); a disabled backtracker never
returns a directive and records no events. These records are new and optional;
none of the frozen #546 record formats change.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
import hashlib
import json
import math
from typing import Any, Mapping

MOMENTUM_BACKTRACKING_POLICY_SCHEMA = "libreevolve.momentum_backtracking_policy.v1"
MOMENTUM_BACKTRACKING_STATE_SCHEMA = "libreevolve.momentum_backtracking_state.v1"
MOMENTUM_BACKTRACKING_EVENT_SCHEMA = "libreevolve.momentum_backtracking_event.v1"

SCOPE_GLOBAL = "global"
SCOPE_ISLAND = "island"
BACKTRACK_SCOPES = (SCOPE_GLOBAL, SCOPE_ISLAND)

ACTION_RESTORE_ELITE_POOL = "restore_elite_pool"
ACTION_RAISE_EXPLORATION = "raise_exploration"
BACKTRACK_ACTIONS = (ACTION_RESTORE_ELITE_POOL, ACTION_RAISE_EXPLORATION)

EVENT_BACKTRACK_STARTED = "backtrack_started"
EVENT_BACKTRACK_SKIPPED = "backtrack_skipped"
EVENT_BACKTRACK_COMPLETED = "backtrack_completed"
BACKTRACK_EVENT_KINDS = (
    EVENT_BACKTRACK_STARTED,
    EVENT_BACKTRACK_SKIPPED,
    EVENT_BACKTRACK_COMPLETED,
)

REASON_STAGNATION_DETECTED = "stagnation_detected"
REASON_NO_ALTERNATE_ANCESTOR = "no_alternate_ancestor"
REASON_COOLDOWN_ELAPSED = "cooldown_elapsed"
BACKTRACK_REASONS = (
    REASON_STAGNATION_DETECTED,
    REASON_NO_ALTERNATE_ANCESTOR,
    REASON_COOLDOWN_ELAPSED,
)

GLOBAL_SCOPE_KEY = "global"


class MomentumBacktrackingError(ValueError):
    """A policy, snapshot or observation is malformed."""


def _is_number(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float))


def _require_int(value: object, label: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise MomentumBacktrackingError(f"{label} must be an integer >= {minimum}")
    return value


def _require_float(
    value: object, label: str, *, minimum: float = 0.0, maximum: float | None = None
) -> float:
    if not _is_number(value) or not math.isfinite(value) or value < minimum:
        raise MomentumBacktrackingError(f"{label} must be a finite number >= {minimum}")
    if maximum is not None and value > maximum:
        raise MomentumBacktrackingError(f"{label} must be <= {maximum}")
    return float(value)


def _require_id(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise MomentumBacktrackingError(f"{label} must be a non-empty string")
    return value


def _require_mapping(value: object, label: str, keys: frozenset[str]) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise MomentumBacktrackingError(f"{label} must be a mapping")
    if set(value) != keys:
        missing = sorted(keys - set(value))
        extra = sorted(set(value) - keys)
        raise MomentumBacktrackingError(
            f"{label} has unexpected fields (missing={missing}, extra={extra})"
        )
    return value


@dataclass(frozen=True)
class MomentumBacktrackingPolicy:
    """Declared stagnation window, threshold, patience and backtracking action.

    ``window`` sets both the warm-up (observations a scope needs before it can
    stagnate) and the momentum smoothing ``alpha = 2 / (window + 1)``.
    ``score_rel_tol`` and ``score_abs_tol`` decide when two scores are the same
    (an improvement within tolerance is not an improvement) and when momentum
    is at the ``min_momentum`` threshold.
    """

    enabled: bool = False
    scope: str = SCOPE_GLOBAL
    window: int = 8
    min_momentum: float = 1e-6
    patience: int = 4
    action: str = ACTION_RESTORE_ELITE_POOL
    elite_pool_size: int = 4
    max_checkpoints: int = 8
    backtrack_depth: int = 1
    cooldown_proposals: int = 4
    exploration_ratio: float = 0.9
    score_rel_tol: float = 1e-9
    score_abs_tol: float = 1e-12

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise MomentumBacktrackingError("enabled must be a boolean")
        if self.scope not in BACKTRACK_SCOPES:
            raise MomentumBacktrackingError(f"scope must be one of {list(BACKTRACK_SCOPES)}")
        if self.action not in BACKTRACK_ACTIONS:
            raise MomentumBacktrackingError(f"action must be one of {list(BACKTRACK_ACTIONS)}")
        for name in (
            "window",
            "patience",
            "elite_pool_size",
            "backtrack_depth",
            "cooldown_proposals",
        ):
            _require_int(getattr(self, name), name, minimum=1)
        _require_int(self.max_checkpoints, "max_checkpoints", minimum=2)
        if self.backtrack_depth >= self.max_checkpoints:
            raise MomentumBacktrackingError("backtrack_depth must be < max_checkpoints")
        for name in ("min_momentum", "score_rel_tol", "score_abs_tol"):
            object.__setattr__(self, name, _require_float(getattr(self, name), name))
        object.__setattr__(
            self,
            "exploration_ratio",
            _require_float(self.exploration_ratio, "exploration_ratio", maximum=1.0),
        )

    @property
    def alpha(self) -> float:
        return 2.0 / (self.window + 1.0)

    def to_record(self) -> dict:
        record: dict[str, Any] = {"schema": MOMENTUM_BACKTRACKING_POLICY_SCHEMA}
        for item in fields(self):
            record[item.name] = getattr(self, item.name)
        return record

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | None) -> "MomentumBacktrackingPolicy":
        """Build a policy from a config mapping; unknown keys are refused.

        ``None`` or an empty mapping is the default (disabled) policy. A
        ``schema`` key, if present, must name this policy's schema.
        """

        if value is None:
            return cls()
        if not isinstance(value, Mapping):
            raise MomentumBacktrackingError("momentum backtracking policy must be a mapping")
        data = dict(value)
        schema = data.pop("schema", MOMENTUM_BACKTRACKING_POLICY_SCHEMA)
        if schema != MOMENTUM_BACKTRACKING_POLICY_SCHEMA:
            raise MomentumBacktrackingError(f"unsupported policy schema: {schema!r}")
        known = {item.name for item in fields(cls)}
        unknown = sorted(set(data) - known)
        if unknown:
            raise MomentumBacktrackingError(f"unknown momentum backtracking keys: {unknown}")
        return cls(**data)


@dataclass(frozen=True)
class EliteEntry:
    """One sampling-eligible program of a scope's elite pool."""

    program_id: str
    score: float
    parent_id: str | None = None

    def to_record(self) -> dict:
        return {"program_id": self.program_id, "score": self.score, "parent_id": self.parent_id}

    @classmethod
    def from_record(cls, record: object, label: str) -> "EliteEntry":
        record = _require_mapping(record, label, frozenset({"program_id", "score", "parent_id"}))
        score = record["score"]
        if not _is_number(score) or not math.isfinite(score):
            raise MomentumBacktrackingError(f"{label}.score must be finite")
        parent_id = record["parent_id"]
        if parent_id is not None:
            _require_id(parent_id, f"{label}.parent_id")
        return cls(
            _require_id(record["program_id"], f"{label}.program_id"), float(score), parent_id
        )


def _elite_sort_key(entry: EliteEntry) -> tuple[float, str]:
    return (-entry.score, entry.program_id)


@dataclass
class ScopeMomentum:
    """Momentum state of one scope key (the run or one island)."""

    observations: int = 0
    best_score: float | None = None
    best_program_id: str | None = None
    momentum: float = 0.0
    non_improving: int = 0
    last_improvement_step: int | None = None
    elite: list[EliteEntry] = field(default_factory=list)
    checkpoints: list[list[EliteEntry]] = field(default_factory=list)

    _FIELDS = frozenset(
        {
            "observations",
            "best_score",
            "best_program_id",
            "momentum",
            "non_improving",
            "last_improvement_step",
            "elite",
            "checkpoints",
        }
    )

    def to_record(self) -> dict:
        return {
            "observations": self.observations,
            "best_score": self.best_score,
            "best_program_id": self.best_program_id,
            "momentum": self.momentum,
            "non_improving": self.non_improving,
            "last_improvement_step": self.last_improvement_step,
            "elite": [entry.to_record() for entry in self.elite],
            "checkpoints": [[entry.to_record() for entry in pool] for pool in self.checkpoints],
        }

    @classmethod
    def from_record(cls, record: object, label: str) -> "ScopeMomentum":
        record = _require_mapping(record, label, cls._FIELDS)
        best_score = record["best_score"]
        if best_score is not None and (not _is_number(best_score) or not math.isfinite(best_score)):
            raise MomentumBacktrackingError(f"{label}.best_score must be finite or null")
        best_id = record["best_program_id"]
        if (best_score is None) != (best_id is None):
            raise MomentumBacktrackingError(f"{label} best score and id must both be set")
        if best_id is not None:
            _require_id(best_id, f"{label}.best_program_id")
        last = record["last_improvement_step"]
        if last is not None:
            _require_int(last, f"{label}.last_improvement_step", minimum=0)
        elite = record["elite"]
        checkpoints = record["checkpoints"]
        if not isinstance(elite, list) or not isinstance(checkpoints, list):
            raise MomentumBacktrackingError(f"{label} elite and checkpoints must be lists")
        return cls(
            observations=_require_int(record["observations"], f"{label}.observations", minimum=0),
            best_score=None if best_score is None else float(best_score),
            best_program_id=best_id,
            momentum=_require_float(record["momentum"], f"{label}.momentum"),
            non_improving=_require_int(
                record["non_improving"], f"{label}.non_improving", minimum=0
            ),
            last_improvement_step=last,
            elite=[
                EliteEntry.from_record(item, f"{label}.elite[{index}]")
                for index, item in enumerate(elite)
            ],
            checkpoints=[
                _elite_pool_from_record(pool, f"{label}.checkpoints[{c}]")
                for c, pool in enumerate(checkpoints)
            ],
        )


def _elite_pool_from_record(pool: object, label: str) -> list[EliteEntry]:
    if not isinstance(pool, list):
        raise MomentumBacktrackingError(f"{label} must be a list")
    return [EliteEntry.from_record(item, f"{label}[{index}]") for index, item in enumerate(pool)]


@dataclass(frozen=True)
class ParentDirective:
    """What the controller should sample from for one proposal.

    Exactly one of ``program_id`` (sample this earlier elite) and
    ``exploration_ratio`` (sample with this explore probability) is set.
    """

    backtrack_index: int
    scope_key: str
    action: str
    program_id: str | None = None
    exploration_ratio: float | None = None


@dataclass
class _ActiveBacktrack:
    index: int
    scope_key: str
    action: str
    pool: list[str]
    proposals_used: int = 0

    _FIELDS = frozenset({"index", "scope_key", "action", "pool", "proposals_used"})

    def to_record(self) -> dict:
        return {
            "index": self.index,
            "scope_key": self.scope_key,
            "action": self.action,
            "pool": list(self.pool),
            "proposals_used": self.proposals_used,
        }

    @classmethod
    def from_record(cls, record: object, label: str) -> "_ActiveBacktrack":
        record = _require_mapping(record, label, cls._FIELDS)
        if record["action"] not in BACKTRACK_ACTIONS:
            raise MomentumBacktrackingError(f"{label}.action is not supported")
        pool = record["pool"]
        if not isinstance(pool, list):
            raise MomentumBacktrackingError(f"{label}.pool must be a list")
        return cls(
            index=_require_int(record["index"], f"{label}.index", minimum=0),
            scope_key=_require_id(record["scope_key"], f"{label}.scope_key"),
            action=record["action"],
            pool=[_require_id(item, f"{label}.pool[]") for item in pool],
            proposals_used=_require_int(
                record["proposals_used"], f"{label}.proposals_used", minimum=0
            ),
        )


class MomentumBacktracker:
    """Per-scope momentum stagnation detector and backtracking policy.

    Hook API (all deterministic, no RNG, no budget access):

    * :meth:`observe` once per evaluated attempt, in admission order;
    * :meth:`next_directive` once per proposal, before its parent is sampled;
    * :meth:`snapshot` / :meth:`restore` to persist and resume the state;
    * :attr:`events` for the typed backtracking event records.
    """

    def __init__(self, policy: MomentumBacktrackingPolicy | None = None) -> None:
        policy = MomentumBacktrackingPolicy() if policy is None else policy
        if not isinstance(policy, MomentumBacktrackingPolicy):
            raise MomentumBacktrackingError("policy must be a MomentumBacktrackingPolicy")
        self.policy = policy
        self._scopes: dict[str, ScopeMomentum] = {}
        self._active: _ActiveBacktrack | None = None
        self._backtracks_started = 0
        self._events: list[dict] = []

    # ------------------------------------------------------------------ views

    @property
    def enabled(self) -> bool:
        return self.policy.enabled

    @property
    def events(self) -> list[dict]:
        return [dict(event) for event in self._events]

    @property
    def active(self) -> bool:
        return self._active is not None

    def scope_state(self, scope_key: str = GLOBAL_SCOPE_KEY) -> ScopeMomentum | None:
        return self._scopes.get(scope_key)

    def scope_key_for(self, island_id: object) -> str:
        if self.policy.scope == SCOPE_GLOBAL:
            return GLOBAL_SCOPE_KEY
        if island_id is None:
            return GLOBAL_SCOPE_KEY
        if isinstance(island_id, bool) or not isinstance(island_id, (int, str)):
            raise MomentumBacktrackingError("island_id must be an int, str or None")
        return f"island:{island_id}"

    # ----------------------------------------------------------------- scores

    def _same(self, a: float, b: float) -> bool:
        return math.isclose(
            a, b, rel_tol=self.policy.score_rel_tol, abs_tol=self.policy.score_abs_tol
        )

    def _improves(self, score: float, best: float | None) -> bool:
        return best is None or (score > best and not self._same(score, best))

    def _at_or_below_threshold(self, momentum: float) -> bool:
        threshold = self.policy.min_momentum
        return momentum < threshold or self._same(momentum, threshold)

    # ---------------------------------------------------------------- observe

    def observe(
        self,
        *,
        step: int,
        program_id: str,
        score: float | None,
        valid: bool,
        sampling_eligible: bool,
        island_id: object = None,
        parent_id: str | None = None,
    ) -> dict | None:
        """Record one evaluated attempt; return a backtrack event if one starts.

        ``valid`` is the pre-admission validity gate (a valid, finite score);
        only valid scores can improve the best score. ``sampling_eligible`` is
        the archive's admission outcome; only eligible programs enter the elite
        pool a backtrack may sample from. Invalid, failed and ineligible
        attempts still count as non-improving attempts. ``parent_id`` links the
        attempt to its lineage, so a backtrack can tell the stalled branch's
        ancestors from alternate frontier ancestors.
        """

        if not self.enabled:
            return None
        _require_int(step, "step", minimum=-1)
        _require_id(program_id, "program_id")
        if parent_id is not None:
            _require_id(parent_id, "parent_id")
        if not isinstance(valid, bool) or not isinstance(sampling_eligible, bool):
            raise MomentumBacktrackingError("valid and sampling_eligible must be booleans")
        usable = valid and _is_number(score) and math.isfinite(score)
        if sampling_eligible and not usable:
            raise MomentumBacktrackingError("a sampling-eligible attempt must have a valid score")
        key = self.scope_key_for(island_id)
        state = self._scopes.setdefault(key, ScopeMomentum())
        state.observations += 1
        alpha = self.policy.alpha
        improvement = 0.0
        if usable and self._improves(float(score), state.best_score):
            if state.best_score is not None:
                improvement = float(score) - state.best_score
            state.best_score = float(score)
            state.best_program_id = program_id
            state.non_improving = 0
            state.last_improvement_step = max(step, 0)
        else:
            state.non_improving += 1
        state.momentum = (1.0 - alpha) * state.momentum + alpha * improvement
        if sampling_eligible:
            self._add_elite(state, EliteEntry(program_id, float(score), parent_id))
            if state.best_program_id == program_id and state.non_improving == 0:
                self._checkpoint(state)
        return self._maybe_start(key, state, step)

    def _add_elite(self, state: ScopeMomentum, entry: EliteEntry) -> None:
        if any(item.program_id == entry.program_id for item in state.elite):
            return
        state.elite.append(entry)
        state.elite.sort(key=_elite_sort_key)
        del state.elite[self.policy.elite_pool_size :]

    def _checkpoint(self, state: ScopeMomentum) -> None:
        state.checkpoints.append(list(state.elite))
        del state.checkpoints[: max(0, len(state.checkpoints) - self.policy.max_checkpoints)]

    def _stagnated(self, state: ScopeMomentum) -> bool:
        return (
            state.observations >= self.policy.window
            and state.non_improving >= self.policy.patience
            and self._at_or_below_threshold(state.momentum)
        )

    def _maybe_start(self, key: str, state: ScopeMomentum, step: int) -> dict | None:
        if self._active is not None or not self._stagnated(state):
            return None
        index = self._backtracks_started
        self._backtracks_started += 1
        common = {
            "backtrack_index": index,
            "scope_key": key,
            "step": step,
            "action": self.policy.action,
            "best_score": state.best_score,
            "best_program_id": state.best_program_id,
            "momentum": state.momentum,
            "non_improving": state.non_improving,
            "observations": state.observations,
        }
        stalled = state.best_program_id
        if self.policy.action == ACTION_RESTORE_ELITE_POOL:
            pool, checkpoint_offset = self._restore_pool(state, stalled)
            if not pool:
                state.non_improving = 0
                return self._emit(
                    EVENT_BACKTRACK_SKIPPED,
                    REASON_NO_ALTERNATE_ANCESTOR,
                    {**common, "stalled_program_id": stalled, "parent_pool": []},
                )
        else:
            pool, checkpoint_offset = [], None
        self._active = _ActiveBacktrack(index, key, self.policy.action, pool)
        return self._emit(
            EVENT_BACKTRACK_STARTED,
            REASON_STAGNATION_DETECTED,
            {
                **common,
                "stalled_program_id": stalled,
                "parent_pool": list(pool),
                "checkpoint_offset": checkpoint_offset,
                "exploration_ratio": (
                    self.policy.exploration_ratio
                    if self.policy.action == ACTION_RAISE_EXPLORATION
                    else None
                ),
                "cooldown_proposals": self.policy.cooldown_proposals,
            },
        )

    def _restore_pool(
        self, state: ScopeMomentum, stalled: str | None
    ) -> tuple[list[str], int | None]:
        """Earlier elite pool without the stalled best, and its checkpoint offset.

        Alternate frontier ancestors (off the stalled best's known ancestry)
        come first, in elite order; the stalled branch's own ancestors follow,
        so a short cooldown samples alternates before re-entering the branch.
        """

        offset = None
        source: list[EliteEntry] = []
        if state.checkpoints:
            offset = min(self.policy.backtrack_depth, len(state.checkpoints) - 1)
            source = state.checkpoints[len(state.checkpoints) - 1 - offset]
        if not any(entry.program_id != stalled for entry in source):
            # No earlier checkpoint holds an alternate: fall back to the
            # current elite pool, still without the stalled best.
            offset = None
            source = state.elite
        branch = self._stalled_branch(state, stalled)
        candidates = [entry for entry in source if entry.program_id != stalled]
        alternates = [entry.program_id for entry in candidates if entry.program_id not in branch]
        ancestors = [entry.program_id for entry in candidates if entry.program_id in branch]
        return alternates + ancestors, offset

    @staticmethod
    def _stalled_branch(state: ScopeMomentum, stalled: str | None) -> set[str]:
        """The stalled best and its ancestors known to the retained elite records."""

        parents: dict[str, str | None] = {}
        for pool in [state.elite, *state.checkpoints]:
            for entry in pool:
                parents.setdefault(entry.program_id, entry.parent_id)
        branch: set[str] = set()
        current = stalled
        while current is not None and current not in branch:
            branch.add(current)
            current = parents.get(current)
        return branch

    def _emit(self, kind: str, reason: str, payload: Mapping[str, Any]) -> dict:
        event = {
            "schema": MOMENTUM_BACKTRACKING_EVENT_SCHEMA,
            "kind": kind,
            "reason": reason,
            **payload,
        }
        self._events.append(event)
        return dict(event)

    # -------------------------------------------------------------- directive

    def next_directive(self, step: int) -> ParentDirective | None:
        """The parent directive for the proposal at ``step``, if backtracking.

        Each call consumes one proposal of the active backtrack's cooldown;
        the call that consumes the last one also records its completion.
        """

        _require_int(step, "step", minimum=0)
        active = self._active
        if not self.enabled or active is None:
            return None
        if active.action == ACTION_RESTORE_ELITE_POOL:
            directive = ParentDirective(
                backtrack_index=active.index,
                scope_key=active.scope_key,
                action=active.action,
                program_id=active.pool[active.proposals_used % len(active.pool)],
            )
        else:
            directive = ParentDirective(
                backtrack_index=active.index,
                scope_key=active.scope_key,
                action=active.action,
                exploration_ratio=self.policy.exploration_ratio,
            )
        active.proposals_used += 1
        if active.proposals_used >= self.policy.cooldown_proposals:
            self._complete(step)
        return directive

    def _complete(self, step: int) -> None:
        active = self._active
        assert active is not None
        self._active = None
        state = self._scopes.get(active.scope_key)
        if state is not None:
            # Require fresh patience before the same scope can backtrack again.
            state.non_improving = 0
        self._emit(
            EVENT_BACKTRACK_COMPLETED,
            REASON_COOLDOWN_ELAPSED,
            {
                "backtrack_index": active.index,
                "scope_key": active.scope_key,
                "step": step,
                "action": active.action,
                "proposals_used": active.proposals_used,
            },
        )

    # --------------------------------------------------------------- snapshot

    _STATE_FIELDS = frozenset(
        {"schema", "policy", "scopes", "active", "backtracks_started", "events"}
    )

    def snapshot(self) -> dict:
        """JSON-safe state; :meth:`restore` with the same policy resumes it."""

        return {
            "schema": MOMENTUM_BACKTRACKING_STATE_SCHEMA,
            "policy": self.policy.to_record(),
            "scopes": {key: self._scopes[key].to_record() for key in sorted(self._scopes)},
            "active": None if self._active is None else self._active.to_record(),
            "backtracks_started": self._backtracks_started,
            "events": self.events,
        }

    @classmethod
    def restore(
        cls, snapshot: object, policy: MomentumBacktrackingPolicy
    ) -> "MomentumBacktracker":
        """Rebuild a backtracker; a snapshot from a different policy is refused."""

        record = _require_mapping(snapshot, "momentum backtracking state", cls._STATE_FIELDS)
        if record["schema"] != MOMENTUM_BACKTRACKING_STATE_SCHEMA:
            raise MomentumBacktrackingError(
                f"unsupported momentum backtracking state schema: {record['schema']!r}"
            )
        backtracker = cls(policy)
        if record["policy"] != policy.to_record():
            raise MomentumBacktrackingError(
                "momentum backtracking state was written under a different policy"
            )
        scopes = record["scopes"]
        if not isinstance(scopes, Mapping):
            raise MomentumBacktrackingError("scopes must be a mapping")
        backtracker._scopes = {
            _require_id(key, "scope key"): ScopeMomentum.from_record(value, f"scopes[{key}]")
            for key, value in sorted(scopes.items())
        }
        if record["active"] is not None:
            backtracker._active = _ActiveBacktrack.from_record(record["active"], "active")
            if (
                backtracker._active.action == ACTION_RESTORE_ELITE_POOL
                and not backtracker._active.pool
            ):
                raise MomentumBacktrackingError("an active elite-pool backtrack needs a pool")
        backtracker._backtracks_started = _require_int(
            record["backtracks_started"], "backtracks_started", minimum=0
        )
        events = record["events"]
        if not isinstance(events, list) or not all(
            isinstance(event, Mapping)
            and event.get("schema") == MOMENTUM_BACKTRACKING_EVENT_SCHEMA
            and event.get("kind") in BACKTRACK_EVENT_KINDS
            and event.get("reason") in BACKTRACK_REASONS
            for event in events
        ):
            raise MomentumBacktrackingError("events are malformed")
        backtracker._events = [dict(event) for event in events]
        return backtracker


# ------------------------------------------------------------ evolve() glue

MOMENTUM_BACKTRACKING_RUNTIME_SCHEMA = "libreevolve.momentum_backtracking_runtime.v1"
MOMENTUM_BACKTRACKING_PARENT_STRATEGY = "momentum_backtrack"


def momentum_backtracking_run_fingerprint(
    base_fingerprint: str, policy: MomentumBacktrackingPolicy | None
) -> str:
    """Fold an enabled policy into a resume fingerprint; disabled is unchanged.

    A run resumed under a different enabled policy (or with the policy turned
    on or off) then fails the resume fingerprint check.
    """

    if policy is None or not policy.enabled:
        return base_fingerprint
    payload = json.dumps(
        {
            "schema": MOMENTUM_BACKTRACKING_POLICY_SCHEMA,
            "base_run_fingerprint": base_fingerprint,
            "policy": policy.to_record(),
        },
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class EvolveMomentumBacktracking:
    """Binds a :class:`MomentumBacktracker` to ``evolve()``'s serial loop.

    ``evolve()`` calls :meth:`observe_admission` once per evaluated attempt
    (seeds at step ``-1``, then generated candidates at their proposal step),
    right after archive admission, and :meth:`directive` once per proposal
    before its parent is chosen. A resume replays both in journal order, which
    rebuilds the identical state without a new checkpoint field.
    """

    def __init__(self, policy: MomentumBacktrackingPolicy) -> None:
        if not isinstance(policy, MomentumBacktrackingPolicy) or not policy.enabled:
            raise MomentumBacktrackingError("evolve() binds only an enabled policy")
        self.backtracker = MomentumBacktracker(policy)
        self._parents: dict[str, Any] = {}
        self.parent_overrides = 0
        self.parent_override_fallbacks = 0
        self.exploration_overrides = 0

    def observe_admission(
        self,
        step: int,
        program: Any,
        admission: object,
        *,
        status: object,
        threshold: float,
    ) -> dict | None:
        """Feed one evaluated attempt; ``status`` is ``db.candidate_status()``."""

        event = admission if isinstance(admission, Mapping) else {}
        if status is not None:
            valid = bool(getattr(status, "valid"))
            eligible = bool(getattr(status, "sampling_eligible"))
        else:
            eligible = event.get("admitted") is True
            valid = eligible
        score = program.fitness
        finite = (
            not isinstance(score, bool)
            and isinstance(score, (int, float))
            and math.isfinite(score)
        )
        valid = valid and finite and score >= threshold
        eligible = eligible and valid
        if eligible:
            self._parents[program.id] = program
        return self.backtracker.observe(
            step=step,
            program_id=program.id,
            score=float(score) if finite else None,
            valid=valid,
            sampling_eligible=eligible,
            island_id=event.get("island_id"),
            parent_id=program.parent_id,
        )

    def directive(self, step: int) -> ParentDirective | None:
        return self.backtracker.next_directive(step)

    def override_parent(self, directive: ParentDirective | None) -> Any | None:
        """The earlier elite a ``restore_elite_pool`` directive names, if known."""

        if directive is None or directive.program_id is None:
            return None
        parent = self._parents.get(directive.program_id)
        if parent is None:
            self.parent_override_fallbacks += 1
            return None
        self.parent_overrides += 1
        return parent

    def explore_ratio(self, directive: ParentDirective | None, base: float) -> float:
        if directive is None or directive.exploration_ratio is None:
            return base
        self.exploration_overrides += 1
        return max(float(base), directive.exploration_ratio)

    @staticmethod
    def parent_selection_metadata(directive: ParentDirective, sampled_strategy: str) -> dict:
        return {
            "strategy": MOMENTUM_BACKTRACKING_PARENT_STRATEGY,
            "sampled_strategy": sampled_strategy,
            "momentum_backtracking": {
                "backtrack_index": directive.backtrack_index,
                "scope_key": directive.scope_key,
                "action": directive.action,
                "program_id": directive.program_id,
            },
        }

    def runtime_record(self) -> dict:
        """The optional ``runtime.momentum_backtracking`` manifest block."""

        snapshot = self.backtracker.snapshot()
        return {
            "schema": MOMENTUM_BACKTRACKING_RUNTIME_SCHEMA,
            "policy": snapshot["policy"],
            "backtracks_started": snapshot["backtracks_started"],
            "parent_overrides": self.parent_overrides,
            "parent_override_fallbacks": self.parent_override_fallbacks,
            "exploration_overrides": self.exploration_overrides,
            "state": snapshot,
        }


__all__ = [
    "ACTION_RAISE_EXPLORATION",
    "ACTION_RESTORE_ELITE_POOL",
    "BACKTRACK_ACTIONS",
    "BACKTRACK_EVENT_KINDS",
    "BACKTRACK_REASONS",
    "BACKTRACK_SCOPES",
    "EVENT_BACKTRACK_COMPLETED",
    "EVENT_BACKTRACK_SKIPPED",
    "EVENT_BACKTRACK_STARTED",
    "GLOBAL_SCOPE_KEY",
    "MOMENTUM_BACKTRACKING_EVENT_SCHEMA",
    "MOMENTUM_BACKTRACKING_POLICY_SCHEMA",
    "MOMENTUM_BACKTRACKING_STATE_SCHEMA",
    "REASON_COOLDOWN_ELAPSED",
    "REASON_NO_ALTERNATE_ANCESTOR",
    "REASON_STAGNATION_DETECTED",
    "SCOPE_GLOBAL",
    "SCOPE_ISLAND",
    "MOMENTUM_BACKTRACKING_PARENT_STRATEGY",
    "MOMENTUM_BACKTRACKING_RUNTIME_SCHEMA",
    "EliteEntry",
    "EvolveMomentumBacktracking",
    "MomentumBacktracker",
    "MomentumBacktrackingError",
    "MomentumBacktrackingPolicy",
    "ParentDirective",
    "ScopeMomentum",
    "momentum_backtracking_run_fingerprint",
]
