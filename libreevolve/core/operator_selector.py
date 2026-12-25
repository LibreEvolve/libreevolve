"""Adaptive mutation-operator family selection (#365, Part 1).

AlphaEvolve (arXiv:2506.13131, Section 2.3) asks the LLM for either
SEARCH/REPLACE diffs or full rewrites. EvoTrace (arXiv:2605.20086) suggests
choosing among edit-operator families per lineage and search phase, based on
how each family has actually performed. This module is the selector for that
choice. It is a standalone building block: ``core/loop.py`` does not call it
yet (wiring it in is Part 2).

Operator families
    ``diff``, ``full``, ``block_targeted``, ``crossover`` and ``topology``.
    Today the loop can apply only ``diff`` and ``full``. The other families
    must be enabled explicitly by a caller that can execute them, and
    ``crossover`` also needs ``crossover_enabled=True`` (see #359). A
    partner counts as available when the caller passes a
    :class:`~libreevolve.core.mutation_operators.MutationPlan` with
    ``is_crossover`` set. Otherwise the plan's typed
    :class:`~libreevolve.core.mutation_operators.CrossoverFallbackReason` is
    recorded as ``crossover_fallback_reason``.

Strategies
    ``static_heuristic`` (the default) delegates to
    :func:`libreevolve.core.mutation_mode_selection.select_mutation_mode`, so
    it reproduces the current diff/full decision and its selection record
    exactly. ``adaptive`` uses the selector's own outcome counters. Until any
    outcome has been recorded, it falls back to the static heuristic. After
    that it tries operators that are untried in the current scope, then picks
    epsilon-greedily on the mean integer reward. Ties are broken by a seeded
    SHA-256 counter stream.

Tracking
    The selector keeps integer counters per operator at four scopes: global,
    per phase, per lineage and per parent. It counts attempts, parse
    failures, diff-application failures, invalid evaluations, valid
    evaluations, fitness improvements and the summed reward. Rates are
    reported in basis points (1/10000). Under ``adaptive``, once a parent's
    diff operator reaches ``diff_failure_switch_threshold`` parse or
    application failures, that parent switches from ``diff`` to
    ``diff_failure_fallback`` (``full`` or ``block_targeted``).

The whole state, including the RNG draw counter and pending selections, goes
into :meth:`OperatorSelector.snapshot`. :meth:`OperatorSelector.restore`
checks it and raises :class:`OperatorSelectorStateError` with a reason code.
A restored selector makes the same next selection as the original.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
import hashlib
from typing import Literal

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.mutation_mode_selection import (
    AdaptiveMutationSettings,
    select_mutation_mode,
)
from libreevolve.core.mutation_operators import CrossoverFallbackReason, MutationPlan

OPERATOR_SELECTOR_POLICY_SCHEMA = "libreevolve.operator_selector_policy.v1"
OPERATOR_SELECTOR_STATE_SCHEMA = "libreevolve.operator_selector_state.v1"
OPERATOR_SELECTION_SCHEMA = "libreevolve.operator_selection.v1"
OPERATOR_TELEMETRY_SCHEMA = "libreevolve.operator_telemetry.v1"
OPERATOR_RNG_POLICY = "sha256_counter_uniform_v1"

BASIS_POINTS = 10_000
DEFAULT_PHASE = "default"
MAX_KEY_CHARS = 256
MAX_DIFF_FAILURE_SWITCH_THRESHOLD = 1_000
MAX_TRACKED_KEYS = 100_000
_RNG_DOMAIN = "libreevolve.operator_selector_rng.v1"

StrategyName = Literal["static_heuristic", "adaptive"]
STRATEGIES: tuple[str, ...] = ("static_heuristic", "adaptive")
StatsScope = Literal["global", "phase", "lineage"]


class OperatorFamily(str, Enum):
    """Mutation operator families, in canonical (tie-break input) order."""

    DIFF = "diff"
    FULL = "full"
    BLOCK_TARGETED = "block_targeted"
    CROSSOVER = "crossover"
    TOPOLOGY = "topology"


OPERATOR_ORDER: tuple[OperatorFamily, ...] = tuple(OperatorFamily)
# Families the current loop can apply through apply_workspace_mutation().
LOOP_EDIT_MODE_OPERATORS = frozenset({OperatorFamily.DIFF, OperatorFamily.FULL})
DIFF_FAILURE_FALLBACKS = frozenset({OperatorFamily.FULL, OperatorFamily.BLOCK_TARGETED})


class OperatorOutcome(str, Enum):
    """What happened to one proposal made with the effective operator."""

    PARSE_FAILURE = "parse_failure"
    APPLICATION_FAILURE = "application_failure"
    INVALID_EVALUATION = "invalid_evaluation"
    VALID_NO_IMPROVEMENT = "valid_no_improvement"
    IMPROVEMENT = "improvement"


class OperatorSelectorError(ValueError):
    """Base class for operator-selector errors."""


class OperatorSelectorConfigError(OperatorSelectorError):
    """The selector policy is invalid."""


class OperatorSelectorStateError(OperatorSelectorError):
    """A snapshot or telemetry record cannot be restored.

    ``reason`` is one of ``schema_mismatch``, ``policy_mismatch``,
    ``malformed`` or ``counter_inconsistent``.
    """

    REASONS = frozenset({"schema_mismatch", "policy_mismatch", "malformed", "counter_inconsistent"})

    def __init__(self, reason: str, message: str) -> None:
        if reason not in self.REASONS:
            raise ValueError(f"unknown operator selector state error reason {reason!r}")
        super().__init__(f"{reason}: {message}")
        self.reason = reason


def _require_int(value: object, name: str, low: int, high: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < low or (
        high is not None and value > high
    ):
        bound = f"[{low}, {high}]" if high is not None else f">= {low}"
        raise OperatorSelectorConfigError(f"{name} must be an integer {bound}")
    return value


def _require_key(value: object, name: str) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_KEY_CHARS:
        raise OperatorSelectorConfigError(
            f"{name} must be a non-empty string of at most {MAX_KEY_CHARS} characters"
        )
    return value


def _operator(value: object, name: str) -> OperatorFamily:
    try:
        return OperatorFamily(value)
    except ValueError:
        raise OperatorSelectorConfigError(
            f"{name} must be one of {[op.value for op in OPERATOR_ORDER]}"
        ) from None


def _rate_bps(numerator: int, denominator: int) -> int | None:
    return None if denominator == 0 else numerator * BASIS_POINTS // denominator


@dataclass(frozen=True)
class OperatorSelectorPolicy:
    """Configuration for :class:`OperatorSelector`.

    The default reproduces the static diff/full heuristic exactly.
    ``operators`` lists the non-crossover families the caller can execute;
    ``crossover`` is added only when ``crossover_enabled`` is true.
    """

    strategy: StrategyName = "static_heuristic"
    operators: tuple[OperatorFamily, ...] = (OperatorFamily.DIFF, OperatorFamily.FULL)
    crossover_enabled: bool = False
    diff_failure_switch_threshold: int = 2
    diff_failure_fallback: OperatorFamily = OperatorFamily.FULL
    exploration_bps: int = 1_000
    valid_reward_bps: int = 2_500
    improvement_reward_bps: int = BASIS_POINTS
    min_scope_attempts: int = 4
    max_tracked_keys: int = 4_096
    seed: int = 0

    def __post_init__(self) -> None:
        if self.strategy not in STRATEGIES:
            raise OperatorSelectorConfigError(f"strategy must be one of {list(STRATEGIES)}")
        if isinstance(self.operators, (str, bytes)) or not isinstance(self.operators, Iterable):
            raise OperatorSelectorConfigError("operators must be a sequence of operator families")
        operators = tuple(_operator(op, "operators entry") for op in self.operators)
        if len(set(operators)) != len(operators):
            raise OperatorSelectorConfigError("operators must not repeat a family")
        if OperatorFamily.CROSSOVER in operators:
            raise OperatorSelectorConfigError(
                "enable crossover with crossover_enabled=True, not in operators"
            )
        if not {OperatorFamily.DIFF, OperatorFamily.FULL} <= set(operators):
            raise OperatorSelectorConfigError(
                "operators must include diff and full (the static heuristic needs both)"
            )
        object.__setattr__(
            self, "operators", tuple(op for op in OPERATOR_ORDER if op in operators)
        )
        if not isinstance(self.crossover_enabled, bool):
            raise OperatorSelectorConfigError("crossover_enabled must be a bool")
        _require_int(
            self.diff_failure_switch_threshold,
            "diff_failure_switch_threshold",
            1,
            MAX_DIFF_FAILURE_SWITCH_THRESHOLD,
        )
        fallback = _operator(self.diff_failure_fallback, "diff_failure_fallback")
        if fallback not in DIFF_FAILURE_FALLBACKS:
            raise OperatorSelectorConfigError("diff_failure_fallback must be full or block_targeted")
        if fallback not in operators:
            raise OperatorSelectorConfigError("diff_failure_fallback must be an enabled operator")
        object.__setattr__(self, "diff_failure_fallback", fallback)
        _require_int(self.exploration_bps, "exploration_bps", 0, BASIS_POINTS)
        _require_int(self.valid_reward_bps, "valid_reward_bps", 0, BASIS_POINTS)
        _require_int(self.improvement_reward_bps, "improvement_reward_bps", 0, BASIS_POINTS)
        if self.valid_reward_bps > self.improvement_reward_bps:
            raise OperatorSelectorConfigError("valid_reward_bps must not exceed improvement_reward_bps")
        _require_int(self.min_scope_attempts, "min_scope_attempts", 1, MAX_TRACKED_KEYS)
        _require_int(self.max_tracked_keys, "max_tracked_keys", 1, MAX_TRACKED_KEYS)
        _require_int(self.seed, "seed", 0)

    @property
    def enabled_operators(self) -> tuple[OperatorFamily, ...]:
        enabled = set(self.operators)
        if self.crossover_enabled:
            enabled.add(OperatorFamily.CROSSOVER)
        return tuple(op for op in OPERATOR_ORDER if op in enabled)

    def reward_bps(self, outcome: OperatorOutcome) -> int:
        if outcome is OperatorOutcome.IMPROVEMENT:
            return self.improvement_reward_bps
        if outcome is OperatorOutcome.VALID_NO_IMPROVEMENT:
            return self.valid_reward_bps
        return 0

    def to_record(self) -> dict:
        return {
            "schema": OPERATOR_SELECTOR_POLICY_SCHEMA,
            "strategy": self.strategy,
            "operators": [op.value for op in self.operators],
            "crossover_enabled": self.crossover_enabled,
            "diff_failure_switch_threshold": self.diff_failure_switch_threshold,
            "diff_failure_fallback": self.diff_failure_fallback.value,
            "exploration_bps": self.exploration_bps,
            "valid_reward_bps": self.valid_reward_bps,
            "improvement_reward_bps": self.improvement_reward_bps,
            "min_scope_attempts": self.min_scope_attempts,
            "max_tracked_keys": self.max_tracked_keys,
            "seed": self.seed,
        }

    @classmethod
    def from_record(cls, record: object) -> OperatorSelectorPolicy:
        if not isinstance(record, Mapping):
            raise OperatorSelectorStateError("malformed", "policy record must be a mapping")
        if record.get("schema") != OPERATOR_SELECTOR_POLICY_SCHEMA:
            raise OperatorSelectorStateError("schema_mismatch", "policy record schema is unsupported")
        expected = set(cls().to_record())
        if set(record) != expected:
            raise OperatorSelectorStateError("malformed", "policy record fields are invalid")
        values = {key: value for key, value in record.items() if key != "schema"}
        operators = values.get("operators")
        if not isinstance(operators, list):
            raise OperatorSelectorStateError("malformed", "policy operators must be a list")
        values["operators"] = tuple(operators)
        try:
            return cls(**values)
        except OperatorSelectorConfigError as exc:
            raise OperatorSelectorStateError("malformed", str(exc)) from exc


class _OperatorRng:
    """Seeded uniform stream whose whole state is ``(seed, draws)``.

    Same construction as ``bandit_policies.CounterRng`` with its own domain,
    so operator draws never mirror the ensemble scheduler's draws.
    """

    def __init__(self, seed: int, draws: int = 0) -> None:
        self.seed = seed
        self.draws = draws

    def below_bps(self, threshold_bps: int) -> bool:
        return self._next_int() % BASIS_POINTS < threshold_bps

    def choice_index(self, count: int) -> int:
        return self._next_int() % count

    def _next_int(self) -> int:
        digest = hashlib.sha256(f"{_RNG_DOMAIN}:{self.seed}:{self.draws}".encode("ascii")).digest()
        self.draws += 1
        return int.from_bytes(digest[:8], "big")

    def to_record(self) -> dict:
        return {"policy": OPERATOR_RNG_POLICY, "seed": self.seed, "draws": self.draws}


@dataclass
class OperatorCounts:
    """Integer outcome counters for one operator within one scope."""

    attempts: int = 0
    parse_failures: int = 0
    application_failures: int = 0
    invalid_evaluations: int = 0
    valid_evaluations: int = 0
    improvements: int = 0
    reward_bps_total: int = 0

    FIELDS = (
        "attempts",
        "parse_failures",
        "application_failures",
        "invalid_evaluations",
        "valid_evaluations",
        "improvements",
        "reward_bps_total",
    )

    def add(self, outcome: OperatorOutcome, reward_bps: int) -> None:
        self.attempts += 1
        self.reward_bps_total += reward_bps
        if outcome is OperatorOutcome.PARSE_FAILURE:
            self.parse_failures += 1
        elif outcome is OperatorOutcome.APPLICATION_FAILURE:
            self.application_failures += 1
        elif outcome is OperatorOutcome.INVALID_EVALUATION:
            self.invalid_evaluations += 1
        else:
            self.valid_evaluations += 1
            if outcome is OperatorOutcome.IMPROVEMENT:
                self.improvements += 1

    @property
    def format_failures(self) -> int:
        return self.parse_failures + self.application_failures

    @property
    def mean_reward_bps(self) -> int | None:
        return None if self.attempts == 0 else self.reward_bps_total // self.attempts

    def rates_bps(self) -> dict[str, int | None]:
        return {
            "parse_success_rate_bps": _rate_bps(self.attempts - self.parse_failures, self.attempts),
            "application_success_rate_bps": _rate_bps(
                self.attempts - self.format_failures, self.attempts - self.parse_failures
            ),
            "valid_evaluation_rate_bps": _rate_bps(self.valid_evaluations, self.attempts),
            "improvement_rate_bps": _rate_bps(self.improvements, self.attempts),
            "mean_reward_bps": self.mean_reward_bps,
        }

    def to_record(self) -> dict[str, int]:
        return {name: getattr(self, name) for name in self.FIELDS}

    @classmethod
    def from_record(cls, record: object, policy: OperatorSelectorPolicy) -> OperatorCounts:
        if not isinstance(record, Mapping) or set(record) != set(cls.FIELDS):
            raise OperatorSelectorStateError("malformed", "operator counts fields are invalid")
        for name in cls.FIELDS:
            value = record[name]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise OperatorSelectorStateError(
                    "malformed", f"operator count {name} must be a non-negative integer"
                )
        counts = cls(**{name: record[name] for name in cls.FIELDS})
        outcomes = (
            counts.parse_failures
            + counts.application_failures
            + counts.invalid_evaluations
            + counts.valid_evaluations
        )
        expected_reward = (
            counts.improvements * policy.improvement_reward_bps
            + (counts.valid_evaluations - counts.improvements) * policy.valid_reward_bps
        )
        if (
            outcomes != counts.attempts
            or counts.improvements > counts.valid_evaluations
            or counts.reward_bps_total != expected_reward
        ):
            raise OperatorSelectorStateError(
                "counter_inconsistent", "operator counts do not add up to their attempts and rewards"
            )
        return counts


_ScopeTable = dict[OperatorFamily, OperatorCounts]


def _scope_total(table: Mapping[OperatorFamily, OperatorCounts] | None) -> int:
    return 0 if not table else sum(counts.attempts for counts in table.values())


@dataclass(frozen=True)
class OperatorSelection:
    """One selection: what the policy chose and what the caller must run.

    ``selected_operator`` is the policy's choice before guards, and
    ``effective_operator`` is the one left after guards (the diff-failure
    switch, an unavailable crossover partner). ``mutation_mode`` is the
    loop's current ``diff``/``full`` edit mode when the effective operator
    has one, otherwise ``None``.
    """

    selection_index: int
    parent_id: str
    lineage_id: str
    phase: str
    strategy: str
    selected_operator: OperatorFamily
    effective_operator: OperatorFamily
    selection_reason: str
    effective_reason: str
    stats_scope: str
    scores_bps: Mapping[str, int | None] = field(default_factory=dict)
    mutation_mode_selection: Mapping[str, object] | None = None
    crossover_fallback_reason: str | None = None

    @property
    def mutation_mode(self) -> str | None:
        if self.effective_operator in LOOP_EDIT_MODE_OPERATORS:
            return self.effective_operator.value
        return None

    def to_record(self) -> dict:
        return {
            "schema": OPERATOR_SELECTION_SCHEMA,
            "selection_index": self.selection_index,
            "parent_id": self.parent_id,
            "lineage_id": self.lineage_id,
            "phase": self.phase,
            "strategy": self.strategy,
            "selected_operator": self.selected_operator.value,
            "effective_operator": self.effective_operator.value,
            "selection_reason": self.selection_reason,
            "effective_reason": self.effective_reason,
            "stats_scope": self.stats_scope,
            "scores_bps": dict(self.scores_bps),
            "mutation_mode_selection": (
                None if self.mutation_mode_selection is None else dict(self.mutation_mode_selection)
            ),
            "crossover_fallback_reason": self.crossover_fallback_reason,
        }


_TELEMETRY_FIELDS = (
    "schema",
    "selection_index",
    "parent_id",
    "lineage_id",
    "phase",
    "strategy",
    "selected_operator",
    "effective_operator",
    "selection_reason",
    "effective_reason",
    "outcome",
    "operator_reward",
)


@dataclass(frozen=True)
class OperatorTelemetryRecord:
    """Versioned ``selected_operator``/``effective_operator``/``operator_reward`` record.

    Ready to be written to ``history.jsonl`` by the loop (Part 2).
    ``operator_reward`` is an integer in basis points.
    """

    selection_index: int
    parent_id: str
    lineage_id: str
    phase: str
    strategy: str
    selected_operator: OperatorFamily
    effective_operator: OperatorFamily
    selection_reason: str
    effective_reason: str
    outcome: OperatorOutcome
    operator_reward: int
    schema: str = OPERATOR_TELEMETRY_SCHEMA

    def to_record(self) -> dict:
        return {
            "schema": self.schema,
            "selection_index": self.selection_index,
            "parent_id": self.parent_id,
            "lineage_id": self.lineage_id,
            "phase": self.phase,
            "strategy": self.strategy,
            "selected_operator": self.selected_operator.value,
            "effective_operator": self.effective_operator.value,
            "selection_reason": self.selection_reason,
            "effective_reason": self.effective_reason,
            "outcome": self.outcome.value,
            "operator_reward": self.operator_reward,
        }

    @classmethod
    def from_record(cls, record: object) -> OperatorTelemetryRecord:
        if not isinstance(record, Mapping):
            raise OperatorSelectorStateError("malformed", "telemetry record must be a mapping")
        if record.get("schema") != OPERATOR_TELEMETRY_SCHEMA:
            raise OperatorSelectorStateError("schema_mismatch", "telemetry record schema is unsupported")
        if set(record) != set(_TELEMETRY_FIELDS):
            raise OperatorSelectorStateError("malformed", "telemetry record fields are invalid")
        try:
            index = _require_int(record["selection_index"], "selection_index", 0)
            reward = _require_int(record["operator_reward"], "operator_reward", 0, BASIS_POINTS)
            for name in ("parent_id", "lineage_id", "phase", "selection_reason", "effective_reason"):
                _require_key(record[name], name)
            if record["strategy"] not in STRATEGIES:
                raise OperatorSelectorConfigError("strategy is unsupported")
            outcome = OperatorOutcome(record["outcome"])
            return cls(
                selection_index=index,
                parent_id=record["parent_id"],
                lineage_id=record["lineage_id"],
                phase=record["phase"],
                strategy=record["strategy"],
                selected_operator=_operator(record["selected_operator"], "selected_operator"),
                effective_operator=_operator(record["effective_operator"], "effective_operator"),
                selection_reason=record["selection_reason"],
                effective_reason=record["effective_reason"],
                outcome=outcome,
                operator_reward=reward,
            )
        except (OperatorSelectorConfigError, ValueError) as exc:
            if isinstance(exc, OperatorSelectorStateError):
                raise
            raise OperatorSelectorStateError("malformed", str(exc)) from exc


class OperatorSelector:
    """Choose a mutation operator family per proposal and learn from outcomes."""

    def __init__(self, policy: OperatorSelectorPolicy | None = None) -> None:
        self.policy = policy if policy is not None else OperatorSelectorPolicy()
        self._rng = _OperatorRng(self.policy.seed)
        self._next_index = 0
        self._pending: OrderedDict[int, OperatorSelection] = OrderedDict()
        self._global: _ScopeTable = {}
        self._phases: OrderedDict[str, _ScopeTable] = OrderedDict()
        self._lineages: OrderedDict[str, _ScopeTable] = OrderedDict()
        self._parents: OrderedDict[str, _ScopeTable] = OrderedDict()

    # Selection -----------------------------------------------------------

    def select(
        self,
        settings: AdaptiveMutationSettings,
        workspace: CandidateWorkspace,
        parent_id: str,
        recent_failures: Sequence[Mapping[str, object]] = (),
        *,
        lineage_id: str | None = None,
        phase: str = DEFAULT_PHASE,
        crossover_partner_available: bool = False,
        crossover_plan: MutationPlan | None = None,
    ) -> OperatorSelection:
        """Return the operator for one proposal from ``parent_id``.

        ``settings``, ``workspace`` and ``recent_failures`` are the inputs
        of the static heuristic. ``lineage_id`` defaults to ``parent_id``.
        Pass either ``crossover_partner_available`` or a ``crossover_plan``
        from ``SemanticCrossoverSampler.plan()``, not both. When the selector
        owns the crossover decision, give the sampler ``probability_bp``
        10000, so ``crossover_not_drawn`` does not gate it a second time.
        """
        crossover_fallback_reason: str | None = None
        if crossover_plan is not None:
            if not isinstance(crossover_plan, MutationPlan):
                raise OperatorSelectorError("crossover_plan must be a MutationPlan")
            if crossover_partner_available:
                raise OperatorSelectorError(
                    "pass crossover_partner_available or crossover_plan, not both"
                )
            crossover_partner_available = crossover_plan.is_crossover
            if crossover_plan.reason is not None:
                crossover_fallback_reason = CrossoverFallbackReason(crossover_plan.reason).value
        if not isinstance(crossover_partner_available, bool):
            raise OperatorSelectorError("crossover_partner_available must be a bool")
        parent_id = _require_key(parent_id, "parent_id")
        lineage_id = _require_key(parent_id if lineage_id is None else lineage_id, "lineage_id")
        phase = _require_key(phase, "phase")
        static_mode, static_record = select_mutation_mode(
            settings, workspace, parent_id, recent_failures
        )
        static_operator = OperatorFamily(static_mode)
        if self.policy.strategy == "static_heuristic":
            reason = str(static_record["selection_reason"])
            selection = OperatorSelection(
                selection_index=self._next_index,
                parent_id=parent_id,
                lineage_id=lineage_id,
                phase=phase,
                strategy=self.policy.strategy,
                selected_operator=static_operator,
                effective_operator=static_operator,
                selection_reason=reason,
                effective_reason=reason,
                stats_scope="global",
                mutation_mode_selection=static_record,
            )
        else:
            selection = self._select_adaptive(
                parent_id,
                lineage_id,
                phase,
                static_operator,
                static_record,
                crossover_partner_available=crossover_partner_available,
            )
        if (
            crossover_fallback_reason is not None
            and OperatorFamily.CROSSOVER in self.policy.enabled_operators
        ):
            selection = replace(selection, crossover_fallback_reason=crossover_fallback_reason)
        self._next_index += 1
        self._pending[selection.selection_index] = selection
        while len(self._pending) > self.policy.max_tracked_keys:
            self._pending.popitem(last=False)
        return selection

    def _select_adaptive(
        self,
        parent_id: str,
        lineage_id: str,
        phase: str,
        static_operator: OperatorFamily,
        static_record: Mapping[str, object],
        *,
        crossover_partner_available: bool,
    ) -> OperatorSelection:
        enabled = self.policy.enabled_operators
        scope_name, table = self._stats_scope(phase, lineage_id)
        scores = {
            op.value: (table[op].mean_reward_bps if op in table else None) for op in enabled
        }
        selected, selection_reason = self._choose(enabled, table, static_operator)

        blocked: set[OperatorFamily] = set()
        diff_counts = self._parents.get(parent_id, {}).get(OperatorFamily.DIFF)
        if (
            diff_counts is not None
            and diff_counts.format_failures >= self.policy.diff_failure_switch_threshold
        ):
            blocked.add(OperatorFamily.DIFF)
        if OperatorFamily.CROSSOVER in enabled and not crossover_partner_available:
            blocked.add(OperatorFamily.CROSSOVER)

        effective, effective_reason = selected, selection_reason
        if selected is OperatorFamily.DIFF and OperatorFamily.DIFF in blocked:
            effective = self.policy.diff_failure_fallback
            effective_reason = "parent_diff_failure_threshold_switch"
        elif selected in blocked:
            remaining = tuple(op for op in enabled if op not in blocked)
            effective, _ = self._choose(remaining, table, static_operator)
            effective_reason = "crossover_partner_unavailable"
        return OperatorSelection(
            selection_index=self._next_index,
            parent_id=parent_id,
            lineage_id=lineage_id,
            phase=phase,
            strategy=self.policy.strategy,
            selected_operator=selected,
            effective_operator=effective,
            selection_reason=selection_reason,
            effective_reason=effective_reason,
            stats_scope=scope_name,
            scores_bps=scores,
            mutation_mode_selection=static_record,
        )

    def _stats_scope(self, phase: str, lineage_id: str) -> tuple[StatsScope, _ScopeTable]:
        lineage = self._lineages.get(lineage_id)
        if _scope_total(lineage) >= self.policy.min_scope_attempts:
            return "lineage", lineage  # type: ignore[return-value]
        phase_table = self._phases.get(phase)
        if _scope_total(phase_table) >= self.policy.min_scope_attempts:
            return "phase", phase_table  # type: ignore[return-value]
        return "global", self._global

    def _choose(
        self,
        candidates: Sequence[OperatorFamily],
        table: Mapping[OperatorFamily, OperatorCounts],
        static_operator: OperatorFamily,
    ) -> tuple[OperatorFamily, str]:
        if _scope_total(self._global) == 0:
            if static_operator in candidates:
                return static_operator, "cold_start_static_heuristic"
            return self._tie_break(list(candidates)), "cold_start_static_unavailable"
        untried = [op for op in candidates if op not in table or table[op].attempts == 0]
        if untried:
            return self._tie_break(untried), "untried_in_scope"
        if self.policy.exploration_bps and self._rng.below_bps(self.policy.exploration_bps):
            return self._tie_break(list(candidates)), "exploration"
        best = max(table[op].reward_bps_total // table[op].attempts for op in candidates)
        leaders = [
            op for op in candidates if table[op].reward_bps_total // table[op].attempts == best
        ]
        return self._tie_break(leaders), "highest_mean_reward"

    def _tie_break(self, options: list[OperatorFamily]) -> OperatorFamily:
        if len(options) == 1:
            return options[0]
        ordered = [op for op in OPERATOR_ORDER if op in options]
        return ordered[self._rng.choice_index(len(ordered))]

    # Outcomes ------------------------------------------------------------

    def record_outcome(
        self, selection: OperatorSelection, outcome: OperatorOutcome | str
    ) -> OperatorTelemetryRecord:
        """Count the outcome for the selection's effective operator."""
        try:
            outcome = OperatorOutcome(outcome)
        except ValueError:
            raise OperatorSelectorError(f"unknown operator outcome {outcome!r}") from None
        pending = self._pending.get(selection.selection_index)
        if pending is None or pending != selection:
            raise OperatorSelectorError(
                f"selection {selection.selection_index} is not pending (unknown, evicted or already recorded)"
            )
        del self._pending[selection.selection_index]
        reward = self.policy.reward_bps(outcome)
        op = selection.effective_operator
        self._count(self._global, op, outcome, reward)
        for scopes, key in (
            (self._phases, selection.phase),
            (self._lineages, selection.lineage_id),
            (self._parents, selection.parent_id),
        ):
            table = scopes.get(key)
            if table is None:
                table = scopes[key] = {}
            scopes.move_to_end(key)
            self._count(table, op, outcome, reward)
            while len(scopes) > self.policy.max_tracked_keys:
                scopes.popitem(last=False)
        return OperatorTelemetryRecord(
            selection_index=selection.selection_index,
            parent_id=selection.parent_id,
            lineage_id=selection.lineage_id,
            phase=selection.phase,
            strategy=selection.strategy,
            selected_operator=selection.selected_operator,
            effective_operator=op,
            selection_reason=selection.selection_reason,
            effective_reason=selection.effective_reason,
            outcome=outcome,
            operator_reward=reward,
        )

    def discard(self, selection: OperatorSelection) -> None:
        """Drop a pending selection that produced no operator outcome (an LLM call failure)."""
        if self._pending.get(selection.selection_index) == selection:
            del self._pending[selection.selection_index]

    @staticmethod
    def _count(table: _ScopeTable, op: OperatorFamily, outcome: OperatorOutcome, reward: int) -> None:
        counts = table.get(op)
        if counts is None:
            counts = table[op] = OperatorCounts()
        counts.add(outcome, reward)

    # Inspection ----------------------------------------------------------

    def counts(
        self,
        operator: OperatorFamily | str,
        *,
        parent_id: str | None = None,
        lineage_id: str | None = None,
        phase: str | None = None,
    ) -> OperatorCounts:
        """Return a copy of the counters for ``operator`` in one scope (default global)."""
        op = _operator(operator, "operator")
        given = [(n, k) for n, k in (("parent", parent_id), ("lineage", lineage_id), ("phase", phase)) if k is not None]
        if len(given) > 1:
            raise OperatorSelectorError("pass at most one of parent_id, lineage_id, phase")
        if not given:
            table: Mapping[OperatorFamily, OperatorCounts] = self._global
        else:
            scope, key = given[0]
            scopes = {"parent": self._parents, "lineage": self._lineages, "phase": self._phases}[scope]
            table = scopes.get(key, {})
        found = table.get(op)
        return OperatorCounts(**found.to_record()) if found is not None else OperatorCounts()

    # Snapshot / restore --------------------------------------------------

    def snapshot(self) -> dict:
        def tables(scopes: Mapping[str, _ScopeTable]) -> list:
            return [[key, _table_record(table)] for key, table in scopes.items()]

        return {
            "schema": OPERATOR_SELECTOR_STATE_SCHEMA,
            "policy": self.policy.to_record(),
            "rng": self._rng.to_record(),
            "next_selection_index": self._next_index,
            "pending": [selection.to_record() for selection in self._pending.values()],
            "global": _table_record(self._global),
            "phases": tables(self._phases),
            "lineages": tables(self._lineages),
            "parents": tables(self._parents),
        }

    @classmethod
    def restore(
        cls, snapshot: object, policy: OperatorSelectorPolicy | None = None
    ) -> OperatorSelector:
        """Rebuild a selector from :meth:`snapshot` output.

        When ``policy`` is given it must equal the saved policy, so a resumed
        run cannot silently change the selection rules.
        """
        if not isinstance(snapshot, Mapping):
            raise OperatorSelectorStateError("malformed", "operator selector state must be a mapping")
        if snapshot.get("schema") != OPERATOR_SELECTOR_STATE_SCHEMA:
            raise OperatorSelectorStateError("schema_mismatch", "operator selector state schema is unsupported")
        expected = {
            "schema", "policy", "rng", "next_selection_index", "pending",
            "global", "phases", "lineages", "parents",
        }
        if set(snapshot) != expected:
            raise OperatorSelectorStateError("malformed", "operator selector state fields are invalid")
        saved = OperatorSelectorPolicy.from_record(snapshot["policy"])
        if policy is not None and policy != saved:
            raise OperatorSelectorStateError(
                "policy_mismatch", "saved operator selector policy differs from the configured policy"
            )
        selector = cls(saved)
        rng = snapshot["rng"]
        if (
            not isinstance(rng, Mapping)
            or set(rng) != {"policy", "seed", "draws"}
            or rng["policy"] != OPERATOR_RNG_POLICY
            or rng["seed"] != saved.seed
            or isinstance(rng["draws"], bool)
            or not isinstance(rng["draws"], int)
            or rng["draws"] < 0
        ):
            raise OperatorSelectorStateError("malformed", "operator selector rng state is invalid")
        selector._rng = _OperatorRng(saved.seed, rng["draws"])
        next_index = snapshot["next_selection_index"]
        if isinstance(next_index, bool) or not isinstance(next_index, int) or next_index < 0:
            raise OperatorSelectorStateError("malformed", "next_selection_index is invalid")
        selector._next_index = next_index
        selector._global = _table_from_record(snapshot["global"], saved)
        for name in ("phases", "lineages", "parents"):
            raw = snapshot[name]
            if not isinstance(raw, list) or len(raw) > saved.max_tracked_keys:
                raise OperatorSelectorStateError("malformed", f"{name} must be a bounded list")
            scopes: OrderedDict[str, _ScopeTable] = OrderedDict()
            for entry in raw:
                if not isinstance(entry, list) or len(entry) != 2:
                    raise OperatorSelectorStateError("malformed", f"{name} entry is invalid")
                key, table = entry
                try:
                    _require_key(key, f"{name} key")
                except OperatorSelectorConfigError as exc:
                    raise OperatorSelectorStateError("malformed", str(exc)) from exc
                if key in scopes:
                    raise OperatorSelectorStateError("malformed", f"{name} key {key!r} repeats")
                scopes[key] = _table_from_record(table, saved)
            setattr(selector, f"_{name}", scopes)
        for name in ("phases", "lineages", "parents"):
            total = sum(_scope_total(t) for t in getattr(selector, f"_{name}").values())
            if total > _scope_total(selector._global):
                raise OperatorSelectorStateError(
                    "counter_inconsistent", f"{name} attempts exceed global attempts"
                )
        pending = snapshot["pending"]
        if not isinstance(pending, list) or len(pending) > saved.max_tracked_keys:
            raise OperatorSelectorStateError("malformed", "pending must be a bounded list")
        for raw in pending:
            selection = _selection_from_record(raw, saved)
            if selection.selection_index >= next_index or selection.selection_index in selector._pending:
                raise OperatorSelectorStateError("counter_inconsistent", "pending selection index is invalid")
            selector._pending[selection.selection_index] = selection
        return selector


def _table_record(table: Mapping[OperatorFamily, OperatorCounts]) -> dict:
    return {op.value: table[op].to_record() for op in OPERATOR_ORDER if op in table}


def _table_from_record(raw: object, policy: OperatorSelectorPolicy) -> _ScopeTable:
    if not isinstance(raw, Mapping):
        raise OperatorSelectorStateError("malformed", "operator counts table must be a mapping")
    table: _ScopeTable = {}
    enabled = set(policy.enabled_operators)
    for key, value in raw.items():
        try:
            op = OperatorFamily(key)
        except ValueError:
            raise OperatorSelectorStateError("malformed", f"unknown operator {key!r}") from None
        if op not in enabled:
            raise OperatorSelectorStateError("policy_mismatch", f"operator {key!r} is not enabled")
        table[op] = OperatorCounts.from_record(value, policy)
    return table


def _selection_from_record(raw: object, policy: OperatorSelectorPolicy) -> OperatorSelection:
    fields = set(OperatorSelection(
        0, "p", "p", DEFAULT_PHASE, "static_heuristic", OperatorFamily.DIFF, OperatorFamily.DIFF,
        "r", "r", "global",
    ).to_record())
    if not isinstance(raw, Mapping) or set(raw) != fields or raw.get("schema") != OPERATOR_SELECTION_SCHEMA:
        raise OperatorSelectorStateError("malformed", "pending selection record is invalid")
    try:
        index = _require_int(raw["selection_index"], "selection_index", 0)
        for name in ("parent_id", "lineage_id", "phase", "selection_reason", "effective_reason"):
            _require_key(raw[name], name)
        if raw["strategy"] != policy.strategy or raw["stats_scope"] not in ("global", "phase", "lineage"):
            raise OperatorSelectorConfigError("pending selection strategy or scope is invalid")
        selected = _operator(raw["selected_operator"], "selected_operator")
        effective = _operator(raw["effective_operator"], "effective_operator")
        scores = raw["scores_bps"]
        if not isinstance(scores, Mapping) or any(
            value is not None and (isinstance(value, bool) or not isinstance(value, int))
            for value in scores.values()
        ):
            raise OperatorSelectorConfigError("pending selection scores_bps is invalid")
        record = raw["mutation_mode_selection"]
        if record is not None and not isinstance(record, Mapping):
            raise OperatorSelectorConfigError("pending mutation_mode_selection is invalid")
        fallback_reason = raw["crossover_fallback_reason"]
        if fallback_reason is not None:
            try:
                CrossoverFallbackReason(fallback_reason)
            except ValueError:
                raise OperatorSelectorConfigError(
                    "pending crossover_fallback_reason is invalid"
                ) from None
    except OperatorSelectorConfigError as exc:
        raise OperatorSelectorStateError("malformed", str(exc)) from exc
    enabled = set(policy.enabled_operators)
    if selected not in enabled or effective not in enabled:
        raise OperatorSelectorStateError("policy_mismatch", "pending selection operator is not enabled")
    return OperatorSelection(
        selection_index=index,
        parent_id=raw["parent_id"],
        lineage_id=raw["lineage_id"],
        phase=raw["phase"],
        strategy=raw["strategy"],
        selected_operator=selected,
        effective_operator=effective,
        selection_reason=raw["selection_reason"],
        effective_reason=raw["effective_reason"],
        stats_scope=raw["stats_scope"],
        scores_bps=dict(scores),
        mutation_mode_selection=None if record is None else dict(record),
        crossover_fallback_reason=fallback_reason,
    )


__all__ = [
    "BASIS_POINTS",
    "DEFAULT_PHASE",
    "DIFF_FAILURE_FALLBACKS",
    "LOOP_EDIT_MODE_OPERATORS",
    "OPERATOR_ORDER",
    "OPERATOR_SELECTION_SCHEMA",
    "OPERATOR_SELECTOR_POLICY_SCHEMA",
    "OPERATOR_SELECTOR_STATE_SCHEMA",
    "OPERATOR_TELEMETRY_SCHEMA",
    "OperatorCounts",
    "OperatorFamily",
    "OperatorOutcome",
    "OperatorSelection",
    "OperatorSelector",
    "OperatorSelectorConfigError",
    "OperatorSelectorError",
    "OperatorSelectorPolicy",
    "OperatorSelectorStateError",
    "OperatorTelemetryRecord",
]
