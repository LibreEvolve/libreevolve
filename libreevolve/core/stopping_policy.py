"""Typed wall-clock, target-score and scoped time stopping policies (#356).

This module is stand-alone: nothing in the run loop calls it yet. It gives
the loop and the CLI one typed seam for open-ended runs that stop on a
wall-clock deadline, on attaining a target score, or on a per-phase or
per-island time budget, alone or combined with ``any``/``all`` rules.

Design boundaries, stated plainly:

* **Default off.** :func:`parse_stopping_policy` returns ``None`` for a
  missing or empty mapping, and a :class:`StoppingController` built from
  ``None`` never stops, never reads its clock and writes no record, so runs
  that do not opt in stay byte-identical.
* **Injected clock.** Every time reading goes through a zero-argument
  callable returning monotonic seconds. Tests pass a :class:`ManualClock`;
  production defaults to :func:`time.monotonic`. Elapsed time never
  decreases, even if a clock steps backwards.
* **Resume continues the budget.** :meth:`StoppingController.snapshot`
  carries elapsed run and scope time; :meth:`StoppingController.restore`
  adds it to the new segment instead of restarting the budget. A snapshot
  only restores against the identical policy (fail closed on a fingerprint
  mismatch).
* **Toleranced score comparison.** A target is reached when the best valid
  finite score is within a declared tolerance of the threshold in the
  declared direction; raw floats are never compared for exact equality.
* **Frozen formats untouched.** The typed reasons below are *not* members
  of :data:`libreevolve.core.budget_contract.STOP_REASONS`. Decisions are
  emitted as a new versioned record, ``libreevolve.stopping_decision.v1``;
  :func:`legacy_stop_reason` maps each reason onto an existing frozen label
  for ``runtime.stop_reason``.
* ``stagnation_patience`` is a reserved vocabulary entry shared with the
  stagnation/backtracking work (#355). This module names it but never
  evaluates it; an external signal is passed to
  :meth:`StoppingController.record_external_stop`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
import hashlib
import json
import math
import time
from typing import Union

STOPPING_POLICY_SCHEMA = "libreevolve.stopping_policy.v1"
STOPPING_POLICY_STATE_SCHEMA = "libreevolve.stopping_policy_state.v1"
STOPPING_DECISION_SCHEMA = "libreevolve.stopping_decision.v1"

DEFAULT_ABSOLUTE_TOLERANCE = 1e-9

Clock = Callable[[], float]


class StoppingPolicyError(ValueError):
    """A policy mapping or snapshot is malformed or incompatible."""


class StopReason(str, Enum):
    """Typed stop reasons owned by stopping policies (not budget limits)."""

    WALL_CLOCK_DEADLINE = "wall_clock_deadline"
    TARGET_REACHED = "target_reached"
    SCOPE_TIME_BUDGET = "scope_time_budget"
    # Reserved for the stagnation signal of #355; never evaluated here.
    STAGNATION_PATIENCE = "stagnation_patience"


class ScoreDirection(str, Enum):
    MAXIMIZE = "maximize"
    MINIMIZE = "minimize"


class ScopeKind(str, Enum):
    PHASE = "phase"
    ISLAND = "island"


# Existing frozen ``runtime.stop_reason`` labels for each typed reason.
_LEGACY_STOP_REASONS: dict[StopReason, str] = {
    StopReason.WALL_CLOCK_DEADLINE: "max_runtime_seconds",
    StopReason.TARGET_REACHED: "completed",
    StopReason.SCOPE_TIME_BUDGET: "completed",
    StopReason.STAGNATION_PATIENCE: "completed",
}


def legacy_stop_reason(reason: StopReason) -> str:
    """Return the frozen ``budget_contract.STOP_REASONS`` label for ``reason``."""

    return _LEGACY_STOP_REASONS[StopReason(reason)]


# --------------------------------------------------------------------------
# Policy rules
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class WallClockDeadline:
    """Stop once total run elapsed time (all segments) reaches ``seconds``."""

    seconds: float

    def __post_init__(self) -> None:
        _require_positive_finite("wall_clock_deadline.seconds", self.seconds)

    def to_record(self) -> dict:
        return {"kind": "wall_clock_deadline", "seconds": float(self.seconds)}


@dataclass(frozen=True)
class TargetScore:
    """Stop once the best valid score attains ``threshold`` in ``direction``.

    The effective tolerance is ``max(absolute_tolerance, relative_tolerance *
    abs(threshold))``. For ``maximize`` the target is reached when
    ``best >= threshold - tolerance``; for ``minimize`` when
    ``best <= threshold + tolerance``.
    """

    threshold: float
    direction: ScoreDirection = ScoreDirection.MAXIMIZE
    absolute_tolerance: float = DEFAULT_ABSOLUTE_TOLERANCE
    relative_tolerance: float = 0.0

    def __post_init__(self) -> None:
        _require_finite("target_score.threshold", self.threshold)
        object.__setattr__(self, "direction", ScoreDirection(self.direction))
        _require_non_negative_finite("target_score.absolute_tolerance", self.absolute_tolerance)
        _require_non_negative_finite("target_score.relative_tolerance", self.relative_tolerance)

    @property
    def tolerance(self) -> float:
        return max(float(self.absolute_tolerance), float(self.relative_tolerance) * abs(float(self.threshold)))

    def attained_by(self, score: float | None) -> bool:
        if score is None or not _is_finite_number(score):
            return False
        if self.direction is ScoreDirection.MAXIMIZE:
            return float(score) >= float(self.threshold) - self.tolerance
        return float(score) <= float(self.threshold) + self.tolerance

    def to_record(self) -> dict:
        return {
            "kind": "target_score",
            "threshold": float(self.threshold),
            "direction": self.direction.value,
            "absolute_tolerance": float(self.absolute_tolerance),
            "relative_tolerance": float(self.relative_tolerance),
        }


@dataclass(frozen=True)
class ScopeTimeBudget:
    """Stop once time spent inside one phase or island reaches ``seconds``.

    The decision names the scope; the caller decides whether that ends the
    phase, retires the island or ends the run.
    """

    scope_kind: ScopeKind
    scope: str
    seconds: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "scope_kind", ScopeKind(self.scope_kind))
        if not isinstance(self.scope, str) or not self.scope or len(self.scope) > 128:
            raise StoppingPolicyError("scope_time_budget.scope must be a non-empty label of at most 128 chars")
        _require_positive_finite("scope_time_budget.seconds", self.seconds)

    @property
    def key(self) -> str:
        return _scope_key(self.scope_kind, self.scope)

    def to_record(self) -> dict:
        return {
            "kind": "scope_time_budget",
            "scope_kind": self.scope_kind.value,
            "scope": self.scope,
            "seconds": float(self.seconds),
        }


@dataclass(frozen=True)
class AnyOf:
    """Stop when any child rule fires (first in declaration order wins)."""

    rules: tuple["Rule", ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "rules", _require_rules("any", self.rules))

    def to_record(self) -> dict:
        return {"kind": "any", "rules": [rule.to_record() for rule in self.rules]}


@dataclass(frozen=True)
class AllOf:
    """Stop only when every child rule fires at the same check."""

    rules: tuple["Rule", ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "rules", _require_rules("all", self.rules))

    def to_record(self) -> dict:
        return {"kind": "all", "rules": [rule.to_record() for rule in self.rules]}


Rule = Union[WallClockDeadline, TargetScore, ScopeTimeBudget, AnyOf, AllOf]
_RULE_TYPES = (WallClockDeadline, TargetScore, ScopeTimeBudget, AnyOf, AllOf)


@dataclass(frozen=True)
class StoppingPolicy:
    """A validated rule tree. Use ``None`` (not an empty policy) for off."""

    rule: Rule

    def __post_init__(self) -> None:
        if not isinstance(self.rule, _RULE_TYPES):
            raise StoppingPolicyError("stopping policy rule has an unsupported type")

    def to_record(self) -> dict:
        return {"schema": STOPPING_POLICY_SCHEMA, "rule": self.rule.to_record()}

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(_canonical_json(self.to_record()).encode("utf-8")).hexdigest()

    def target_rules(self) -> tuple[TargetScore, ...]:
        return tuple(rule for rule in _walk(self.rule) if isinstance(rule, TargetScore))

    def scope_rules(self) -> tuple[ScopeTimeBudget, ...]:
        return tuple(rule for rule in _walk(self.rule) if isinstance(rule, ScopeTimeBudget))

    def deadline_seconds(self) -> float | None:
        """Smallest wall-clock deadline that alone can stop the run, if any.

        Only deadlines reachable through ``any`` nodes from the root count,
        because a deadline under ``all`` cannot stop the run by itself.
        """

        found: list[float] = []

        def visit(rule: Rule) -> None:
            if isinstance(rule, WallClockDeadline):
                found.append(float(rule.seconds))
            elif isinstance(rule, AnyOf):
                for child in rule.rules:
                    visit(child)

        visit(self.rule)
        return min(found) if found else None


def parse_stopping_policy(value: object) -> StoppingPolicy | None:
    """Parse a config mapping into a policy; ``None``/``{}`` means off.

    Accepted shapes:

    * a rule mapping with ``kind`` in ``wall_clock_deadline``,
      ``target_score``, ``scope_time_budget``, ``any`` or ``all``;
    * a shorthand mapping with any of ``wall_clock_seconds``, ``target``
      (a target_score mapping without ``kind``), ``scope_budgets`` (a list
      of scope_time_budget mappings without ``kind``) and ``combine``
      (``any``, the default, or ``all``);
    * a full :meth:`StoppingPolicy.to_record` mapping with ``schema``.
    """

    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise StoppingPolicyError("stopping policy must be a mapping or null")
    if not value:
        return None
    if "schema" in value:
        _require_keys("stopping policy", value, required={"schema", "rule"}, optional=set())
        if value["schema"] != STOPPING_POLICY_SCHEMA:
            raise StoppingPolicyError(f"stopping policy schema must be {STOPPING_POLICY_SCHEMA!r}")
        return StoppingPolicy(_parse_rule(value["rule"], path="rule"))
    if "kind" in value:
        return StoppingPolicy(_parse_rule(value, path="rule"))
    return StoppingPolicy(_parse_shorthand(value))


def _parse_shorthand(value: Mapping) -> Rule:
    _require_keys(
        "stopping policy",
        value,
        required=set(),
        optional={"wall_clock_seconds", "target", "scope_budgets", "combine"},
    )
    rules: list[Rule] = []
    if value.get("wall_clock_seconds") is not None:
        rules.append(WallClockDeadline(_number("wall_clock_seconds", value["wall_clock_seconds"])))
    if value.get("target") is not None:
        target = value["target"]
        if not isinstance(target, Mapping):
            raise StoppingPolicyError("target must be a mapping")
        rules.append(_parse_rule({"kind": "target_score", **target}, path="target"))
    budgets = value.get("scope_budgets")
    if budgets is not None:
        if isinstance(budgets, (str, bytes)) or not isinstance(budgets, Sequence):
            raise StoppingPolicyError("scope_budgets must be a list")
        for index, budget in enumerate(budgets):
            if not isinstance(budget, Mapping):
                raise StoppingPolicyError(f"scope_budgets[{index}] must be a mapping")
            rules.append(_parse_rule({"kind": "scope_time_budget", **budget}, path=f"scope_budgets[{index}]"))
    if not rules:
        raise StoppingPolicyError("stopping policy declares no rule; use null to disable it")
    combine = value.get("combine", "any")
    if combine not in ("any", "all"):
        raise StoppingPolicyError("combine must be 'any' or 'all'")
    if len(rules) == 1:
        return rules[0]
    return AnyOf(tuple(rules)) if combine == "any" else AllOf(tuple(rules))


def _parse_rule(value: object, *, path: str) -> Rule:
    if not isinstance(value, Mapping):
        raise StoppingPolicyError(f"{path} must be a mapping")
    kind = value.get("kind")
    try:
        if kind == "wall_clock_deadline":
            _require_keys(path, value, required={"kind", "seconds"}, optional=set())
            return WallClockDeadline(_number(f"{path}.seconds", value["seconds"]))
        if kind == "target_score":
            _require_keys(
                path,
                value,
                required={"kind", "threshold"},
                optional={"direction", "absolute_tolerance", "relative_tolerance"},
            )
            direction = value.get("direction", ScoreDirection.MAXIMIZE.value)
            if direction not in {item.value for item in ScoreDirection}:
                raise StoppingPolicyError(f"{path}.direction must be 'maximize' or 'minimize'")
            return TargetScore(
                threshold=_number(f"{path}.threshold", value["threshold"]),
                direction=ScoreDirection(direction),
                absolute_tolerance=_number(
                    f"{path}.absolute_tolerance", value.get("absolute_tolerance", DEFAULT_ABSOLUTE_TOLERANCE)
                ),
                relative_tolerance=_number(f"{path}.relative_tolerance", value.get("relative_tolerance", 0.0)),
            )
        if kind == "scope_time_budget":
            _require_keys(path, value, required={"kind", "scope_kind", "scope", "seconds"}, optional=set())
            scope_kind = value["scope_kind"]
            if scope_kind not in {item.value for item in ScopeKind}:
                raise StoppingPolicyError(f"{path}.scope_kind must be 'phase' or 'island'")
            return ScopeTimeBudget(
                scope_kind=ScopeKind(scope_kind),
                scope=value["scope"],
                seconds=_number(f"{path}.seconds", value["seconds"]),
            )
        if kind in ("any", "all"):
            _require_keys(path, value, required={"kind", "rules"}, optional=set())
            children = value["rules"]
            if isinstance(children, (str, bytes)) or not isinstance(children, Sequence):
                raise StoppingPolicyError(f"{path}.rules must be a list")
            parsed = tuple(_parse_rule(child, path=f"{path}.rules[{i}]") for i, child in enumerate(children))
            return AnyOf(parsed) if kind == "any" else AllOf(parsed)
    except StoppingPolicyError:
        raise
    except (TypeError, ValueError) as exc:
        raise StoppingPolicyError(f"{path}: {exc}") from exc
    raise StoppingPolicyError(
        f"{path}.kind must be one of wall_clock_deadline, target_score, scope_time_budget, any, all"
    )


# --------------------------------------------------------------------------
# Decisions
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class StopDecision:
    """Why a policy stopped, as the ``libreevolve.stopping_decision.v1`` record."""

    reason: StopReason
    rule_path: str
    elapsed_seconds: float
    contributing_reasons: tuple[StopReason, ...] = ()
    scope_kind: ScopeKind | None = None
    scope: str | None = None
    scope_elapsed_seconds: float | None = None
    threshold: float | None = None
    direction: ScoreDirection | None = None
    tolerance: float | None = None
    best_score: float | None = None
    deadline_seconds: float | None = None
    detail: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason", StopReason(self.reason))
        reasons = tuple(StopReason(item) for item in self.contributing_reasons)
        object.__setattr__(self, "contributing_reasons", reasons or (self.reason,))

    @property
    def legacy_stop_reason(self) -> str:
        return legacy_stop_reason(self.reason)

    def to_record(self) -> dict:
        record: dict = {
            "schema": STOPPING_DECISION_SCHEMA,
            "reason": self.reason.value,
            "legacy_stop_reason": self.legacy_stop_reason,
            "rule_path": self.rule_path,
            "elapsed_seconds": float(self.elapsed_seconds),
            "contributing_reasons": [item.value for item in self.contributing_reasons],
        }
        optional = {
            "scope_kind": self.scope_kind.value if self.scope_kind is not None else None,
            "scope": self.scope,
            "scope_elapsed_seconds": self.scope_elapsed_seconds,
            "threshold": self.threshold,
            "direction": self.direction.value if self.direction is not None else None,
            "tolerance": self.tolerance,
            "best_score": self.best_score,
            "deadline_seconds": self.deadline_seconds,
            "detail": self.detail,
        }
        record.update({key: val for key, val in optional.items() if val is not None})
        return record

    @classmethod
    def from_record(cls, record: object) -> "StopDecision":
        if not isinstance(record, Mapping) or record.get("schema") != STOPPING_DECISION_SCHEMA:
            raise StoppingPolicyError(f"stop decision must be a {STOPPING_DECISION_SCHEMA!r} record")
        _require_keys(
            "stop decision",
            record,
            required={"schema", "reason", "legacy_stop_reason", "rule_path", "elapsed_seconds", "contributing_reasons"},
            optional={
                "scope_kind",
                "scope",
                "scope_elapsed_seconds",
                "threshold",
                "direction",
                "tolerance",
                "best_score",
                "deadline_seconds",
                "detail",
            },
        )
        try:
            reason = StopReason(record["reason"])
            path = record["rule_path"]
            if not isinstance(path, str) or not path:
                raise StoppingPolicyError("stop decision rule_path must be a non-empty string")
            raw_reasons = record["contributing_reasons"]
            if isinstance(raw_reasons, (str, bytes)) or not isinstance(raw_reasons, Sequence) or not raw_reasons:
                raise StoppingPolicyError("stop decision contributing_reasons must be a non-empty sequence")
            contributing = tuple(StopReason(item) for item in raw_reasons)
            if contributing[0] != reason:
                raise StoppingPolicyError("stop decision first contributing reason must match its reason")
            decision = cls(
                reason=reason,
                rule_path=path,
                elapsed_seconds=_non_negative("elapsed_seconds", record["elapsed_seconds"]),
                contributing_reasons=contributing,
                scope_kind=ScopeKind(record["scope_kind"]) if "scope_kind" in record else None,
                scope=record.get("scope"),
                scope_elapsed_seconds=_optional_non_negative("scope_elapsed_seconds", record.get("scope_elapsed_seconds")),
                threshold=_optional_number(record.get("threshold")),
                direction=ScoreDirection(record["direction"]) if "direction" in record else None,
                tolerance=_optional_non_negative("tolerance", record.get("tolerance")),
                best_score=_optional_number(record.get("best_score")),
                deadline_seconds=_optional_number(record.get("deadline_seconds")),
                detail=record.get("detail"),
            )
        except (TypeError, ValueError) as exc:
            raise StoppingPolicyError(f"stop decision invalid: {exc}") from exc
        if record["legacy_stop_reason"] != decision.legacy_stop_reason:
            raise StoppingPolicyError("stop decision legacy_stop_reason does not match its reason")
        return decision


# --------------------------------------------------------------------------
# Controller
# --------------------------------------------------------------------------


class ManualClock:
    """Deterministic clock for tests and replays; advanced explicitly."""

    def __init__(self, start: float = 0.0) -> None:
        self._now = float(start)

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        _require_non_negative_finite("advance seconds", seconds)
        self._now += float(seconds)


class StoppingController:
    """Evaluates a :class:`StoppingPolicy` against an injected clock.

    Lifecycle: construct (or :meth:`restore`), :meth:`start` once per run
    segment, feed :meth:`observe_score` after each admission, bracket phases
    and islands with :meth:`enter_scope`/:meth:`exit_scope`, and call
    :meth:`check` at loop stop points. The first decision latches.
    """

    def __init__(
        self,
        policy: StoppingPolicy | None,
        *,
        clock: Clock | None = None,
        prior_elapsed_seconds: float = 0.0,
        prior_scope_elapsed_seconds: Mapping[str, float] | None = None,
        best_maximize: float | None = None,
        best_minimize: float | None = None,
        decision: StopDecision | None = None,
    ) -> None:
        if policy is not None and not isinstance(policy, StoppingPolicy):
            raise StoppingPolicyError("policy must be a StoppingPolicy or None")
        self._policy = policy
        self._clock: Clock = clock if clock is not None else time.monotonic
        self._prior_elapsed = _non_negative("prior_elapsed_seconds", prior_elapsed_seconds)
        self._scope_elapsed: dict[str, float] = {
            str(key): _non_negative(f"scope {key}", val) for key, val in (prior_scope_elapsed_seconds or {}).items()
        }
        self._best_max = _optional_number(best_maximize)
        self._best_min = _optional_number(best_minimize)
        self._decision = decision
        self._segment_start: float | None = None
        self._last_now: float | None = None
        self._active_scopes: dict[str, float] = {}

    # ----------------------------------------------------------- properties

    @property
    def enabled(self) -> bool:
        return self._policy is not None

    @property
    def policy(self) -> StoppingPolicy | None:
        return self._policy

    @property
    def decision(self) -> StopDecision | None:
        return self._decision

    # ------------------------------------------------------------- clocking

    def _now(self) -> float:
        raw = float(self._clock())
        if not math.isfinite(raw):
            raise StoppingPolicyError("stopping clock returned a non-finite value")
        # Never let elapsed time decrease if the clock steps backwards.
        if self._last_now is not None and raw < self._last_now:
            raw = self._last_now
        self._last_now = raw
        return raw

    def start(self) -> None:
        """Mark the start of this run segment. No-op when disabled."""

        if not self.enabled or self._segment_start is not None:
            return
        self._segment_start = self._now()

    def elapsed_seconds(self) -> float:
        """Total elapsed run time across all segments (0 before start)."""

        if not self.enabled or self._segment_start is None:
            return self._prior_elapsed
        return self._prior_elapsed + max(0.0, self._now() - self._segment_start)

    def remaining_seconds(self) -> float | None:
        """Seconds left before the root wall-clock deadline, if one applies."""

        if not self.enabled:
            return None
        deadline = self._policy.deadline_seconds()  # type: ignore[union-attr]
        if deadline is None:
            return None
        return max(0.0, deadline - self.elapsed_seconds())

    def enter_scope(self, scope_kind: ScopeKind | str, scope: str) -> None:
        if not self.enabled:
            return
        key = _scope_key(ScopeKind(scope_kind), scope)
        if key in self._active_scopes:
            raise StoppingPolicyError(f"scope {key} is already active")
        self._active_scopes[key] = self._now()

    def exit_scope(self, scope_kind: ScopeKind | str, scope: str) -> None:
        if not self.enabled:
            return
        key = _scope_key(ScopeKind(scope_kind), scope)
        started = self._active_scopes.pop(key, None)
        if started is None:
            raise StoppingPolicyError(f"scope {key} is not active")
        self._scope_elapsed[key] = self._scope_elapsed.get(key, 0.0) + max(0.0, self._now() - started)

    def scope_elapsed_seconds(self, scope_kind: ScopeKind | str, scope: str) -> float:
        key = _scope_key(ScopeKind(scope_kind), scope)
        total = self._scope_elapsed.get(key, 0.0)
        started = self._active_scopes.get(key)
        if started is not None:
            total += max(0.0, self._now() - started)
        return total

    # --------------------------------------------------------------- scores

    def observe_score(self, score: float | None, *, valid: bool = True) -> None:
        """Record one admitted candidate score; invalid or non-finite is ignored."""

        if not self.enabled or not valid or score is None or not _is_finite_number(score):
            return
        value = float(score)
        if self._best_max is None or value > self._best_max:
            self._best_max = value
        if self._best_min is None or value < self._best_min:
            self._best_min = value

    def best_score(self, direction: ScoreDirection | str) -> float | None:
        return self._best_max if ScoreDirection(direction) is ScoreDirection.MAXIMIZE else self._best_min

    # ---------------------------------------------------------------- check

    def check(self) -> StopDecision | None:
        """Return the latched stop decision, evaluating the policy if needed."""

        if not self.enabled:
            return None
        if self._decision is not None:
            return self._decision
        elapsed = self.elapsed_seconds()
        decision = self._evaluate(self._policy.rule, "rule", elapsed)  # type: ignore[union-attr]
        if decision is not None:
            self._decision = decision
        return decision

    def record_external_stop(self, reason: StopReason, *, detail: str | None = None) -> StopDecision | None:
        """Latch a stop raised elsewhere (for example ``stagnation_patience``)."""

        if not self.enabled:
            return None
        if self._decision is None:
            self._decision = StopDecision(
                reason=StopReason(reason),
                rule_path="external",
                elapsed_seconds=self.elapsed_seconds(),
                detail=detail,
            )
        return self._decision

    def _evaluate(self, rule: Rule, path: str, elapsed: float) -> StopDecision | None:
        if isinstance(rule, WallClockDeadline):
            if elapsed >= float(rule.seconds):
                return StopDecision(
                    reason=StopReason.WALL_CLOCK_DEADLINE,
                    rule_path=path,
                    elapsed_seconds=elapsed,
                    deadline_seconds=float(rule.seconds),
                )
            return None
        if isinstance(rule, TargetScore):
            best = self.best_score(rule.direction)
            if rule.attained_by(best):
                return StopDecision(
                    reason=StopReason.TARGET_REACHED,
                    rule_path=path,
                    elapsed_seconds=elapsed,
                    threshold=float(rule.threshold),
                    direction=rule.direction,
                    tolerance=rule.tolerance,
                    best_score=best,
                )
            return None
        if isinstance(rule, ScopeTimeBudget):
            spent = self.scope_elapsed_seconds(rule.scope_kind, rule.scope)
            if spent >= float(rule.seconds):
                return StopDecision(
                    reason=StopReason.SCOPE_TIME_BUDGET,
                    rule_path=path,
                    elapsed_seconds=elapsed,
                    scope_kind=rule.scope_kind,
                    scope=rule.scope,
                    scope_elapsed_seconds=spent,
                    deadline_seconds=float(rule.seconds),
                )
            return None
        if isinstance(rule, AnyOf):
            for index, child in enumerate(rule.rules):
                found = self._evaluate(child, f"{path}.any[{index}]", elapsed)
                if found is not None:
                    return found
            return None
        if isinstance(rule, AllOf):
            fired: list[StopDecision] = []
            for index, child in enumerate(rule.rules):
                found = self._evaluate(child, f"{path}.all[{index}]", elapsed)
                if found is None:
                    return None
                fired.append(found)
            first = fired[0]
            contributing: list[StopReason] = []
            for item in fired:
                contributing.extend(item.contributing_reasons)
            return StopDecision(
                reason=first.reason,
                rule_path=path,
                elapsed_seconds=elapsed,
                contributing_reasons=tuple(contributing),
                scope_kind=first.scope_kind,
                scope=first.scope,
                scope_elapsed_seconds=first.scope_elapsed_seconds,
                threshold=first.threshold,
                direction=first.direction,
                tolerance=first.tolerance,
                best_score=first.best_score,
                deadline_seconds=first.deadline_seconds,
            )
        raise StoppingPolicyError("stopping policy rule has an unsupported type")

    # ------------------------------------------------------ snapshot/resume

    def snapshot(self) -> dict | None:
        """Return the resumable state record, or ``None`` when disabled.

        Active scopes are folded in up to now; after :meth:`restore` the
        caller re-enters the scopes it resumes in.
        """

        if not self.enabled:
            return None
        scopes = {key: self._scope_elapsed.get(key, 0.0) for key in self._scope_elapsed}
        for key, started in self._active_scopes.items():
            scopes[key] = scopes.get(key, 0.0) + max(0.0, self._now() - started)
        return {
            "schema": STOPPING_POLICY_STATE_SCHEMA,
            "policy": self._policy.to_record(),  # type: ignore[union-attr]
            "policy_sha256": self._policy.fingerprint,  # type: ignore[union-attr]
            "elapsed_seconds": self.elapsed_seconds(),
            "scope_elapsed_seconds": {key: scopes[key] for key in sorted(scopes)},
            "best_maximize": self._best_max,
            "best_minimize": self._best_min,
            "decision": self._decision.to_record() if self._decision is not None else None,
        }

    @classmethod
    def restore(
        cls,
        snapshot: Mapping | None,
        policy: StoppingPolicy | None,
        *,
        clock: Clock | None = None,
    ) -> "StoppingController":
        """Rebuild a controller whose budget continues from ``snapshot``.

        A ``None`` snapshot with a ``None`` policy restores the off state. A
        snapshot only restores against the policy it was taken with.
        """

        if snapshot is None:
            if policy is not None:
                raise StoppingPolicyError(
                    "cannot resume an enabled stopping policy without its saved state"
                )
            return cls(None, clock=clock)
        if policy is None:
            raise StoppingPolicyError("saved stopping-policy state exists but the resumed run disables it")
        if not isinstance(snapshot, Mapping):
            raise StoppingPolicyError("stopping-policy state must be a mapping")
        _require_keys(
            "stopping-policy state",
            snapshot,
            required={
                "schema",
                "policy",
                "policy_sha256",
                "elapsed_seconds",
                "scope_elapsed_seconds",
                "best_maximize",
                "best_minimize",
                "decision",
            },
            optional=set(),
        )
        if snapshot["schema"] != STOPPING_POLICY_STATE_SCHEMA:
            raise StoppingPolicyError(f"stopping-policy state schema must be {STOPPING_POLICY_STATE_SCHEMA!r}")
        saved_policy = parse_stopping_policy(snapshot["policy"])
        if saved_policy is None or saved_policy.fingerprint != snapshot["policy_sha256"]:
            raise StoppingPolicyError("stopping-policy state is tampered: policy_sha256 does not match its policy")
        if saved_policy.fingerprint != policy.fingerprint:
            raise StoppingPolicyError("resumed stopping policy differs from the saved policy")
        scopes = snapshot["scope_elapsed_seconds"]
        if not isinstance(scopes, Mapping) or not all(isinstance(key, str) for key in scopes):
            raise StoppingPolicyError("scope_elapsed_seconds must map scope keys to seconds")
        elapsed = _non_negative("elapsed_seconds", snapshot["elapsed_seconds"])
        decision = StopDecision.from_record(snapshot["decision"]) if snapshot["decision"] is not None else None
        if decision is not None and decision.elapsed_seconds > elapsed:
            raise StoppingPolicyError("stop decision elapsed_seconds exceeds the saved elapsed time")
        return cls(
            policy,
            clock=clock,
            prior_elapsed_seconds=elapsed,
            prior_scope_elapsed_seconds={key: _non_negative(key, val) for key, val in scopes.items()},
            best_maximize=_optional_number(snapshot["best_maximize"]),
            best_minimize=_optional_number(snapshot["best_minimize"]),
            decision=decision,
        )


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _scope_key(scope_kind: ScopeKind, scope: str) -> str:
    if not isinstance(scope, str) or not scope:
        raise StoppingPolicyError("scope must be a non-empty label")
    return f"{ScopeKind(scope_kind).value}:{scope}"


def _walk(rule: Rule):
    yield rule
    if isinstance(rule, (AnyOf, AllOf)):
        for child in rule.rules:
            yield from _walk(child)


def _require_rules(kind: str, rules: object) -> tuple:
    if isinstance(rules, (str, bytes)) or not isinstance(rules, Sequence):
        raise StoppingPolicyError(f"{kind}.rules must be a sequence")
    items = tuple(rules)
    if not items:
        raise StoppingPolicyError(f"{kind}.rules must not be empty")
    if not all(isinstance(item, _RULE_TYPES) for item in items):
        raise StoppingPolicyError(f"{kind}.rules contains an unsupported rule")
    return items


def _require_keys(where: str, value: Mapping, *, required: set[str], optional: set[str]) -> None:
    keys = set(value)
    missing = required - keys
    if missing:
        raise StoppingPolicyError(f"{where} missing fields: {sorted(missing)}")
    unknown = keys - required - optional
    if unknown:
        raise StoppingPolicyError(f"{where} has unsupported fields: {sorted(map(str, unknown))}")


def _is_finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _number(name: str, value: object) -> float:
    if not _is_finite_number(value):
        raise StoppingPolicyError(f"{name} must be a finite number")
    return float(value)  # type: ignore[arg-type]


def _optional_number(value: object) -> float | None:
    if value is None:
        return None
    return _number("value", value)


def _non_negative(name: str, value: object) -> float:
    number = _number(name, value)
    if number < 0:
        raise StoppingPolicyError(f"{name} must be non-negative")
    return number


def _optional_non_negative(name: str, value: object) -> float | None:
    return None if value is None else _non_negative(name, value)


def _require_finite(name: str, value: object) -> None:
    _number(name, value)


def _require_positive_finite(name: str, value: object) -> None:
    if _number(name, value) <= 0:
        raise StoppingPolicyError(f"{name} must be positive")


def _require_non_negative_finite(name: str, value: object) -> None:
    _non_negative(name, value)


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


__all__ = [
    "AllOf",
    "AnyOf",
    "Clock",
    "DEFAULT_ABSOLUTE_TOLERANCE",
    "ManualClock",
    "STOPPING_DECISION_SCHEMA",
    "STOPPING_POLICY_SCHEMA",
    "STOPPING_POLICY_STATE_SCHEMA",
    "ScopeKind",
    "ScopeTimeBudget",
    "ScoreDirection",
    "StopDecision",
    "StopReason",
    "StoppingController",
    "StoppingPolicy",
    "StoppingPolicyError",
    "TargetScore",
    "WallClockDeadline",
    "legacy_stop_reason",
    "parse_stopping_policy",
]
