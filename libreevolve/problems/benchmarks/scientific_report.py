"""Comparator fairness audit with effect sizes and run-to-run variability.

A scientific comparison between two search configurations ("arms", for
example an evolutionary run against a repeated-sampling baseline, or a full
system against an ablation) is only meaningful when both arms ran under the
same conditions. This module audits a set of per-replicate run records and
refuses the comparison, with typed reasons, when the arms differ in:

* the seeds they were replicated over (the design is paired by seed),
* the model identifier or request parameters,
* the evaluator identity, version or configuration,
* the held-out split used for the final score,
* the target metric or its direction, or
* the declared compute budget (LLM calls, evaluations, wall-clock), or when
  a run exceeded a declared limit or did not report usage for it.

Only a fair comparison gets statistics: the mean paired difference with a
percentile bootstrap confidence interval drawn from a run-local
``random.Random(bootstrap_seed)``, a paired standardized effect (Cohen's
``d_z``), Hedges' ``g_av``, the exact Cliff's delta, win/tie/loss counts and,
for up to :data:`EXACT_PERMUTATION_MAX_PAIRS` pairs, an exact two-sided
sign-flip permutation p-value. Each arm also gets its run-to-run variability
(sample standard deviation, standard error, range, coefficient of variation).

Everything here is offline and deterministic: it reads run records and makes
no model or evaluator calls. The report is a description of the records it
was given. It is not evidence that a published result was reproduced, and a
fair, significant difference on synthetic records says nothing about real
workloads.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import itertools
import math
import random
import statistics

SCIENTIFIC_COMPARISON_SCHEMA = "libreevolve.scientific_report.comparison.v1"
ARM_RUN_SCHEMA = "libreevolve.scientific_report.arm_run.v1"

METRIC_DIRECTIONS: tuple[str, ...] = ("maximize", "minimize")
DEFAULT_CONFIDENCE_LEVEL = 0.95
DEFAULT_BOOTSTRAP_RESAMPLES = 2_000
MAX_BOOTSTRAP_RESAMPLES = 200_000
DEFAULT_MIN_REPLICATES = 3
EXACT_PERMUTATION_MAX_PAIRS = 16
"""Largest paired design whose 2**n sign flips are enumerated exactly."""

EVIDENCE_SCOPE = "offline_run_records"
"""Every report describes only the records passed in; nothing is re-run."""

# Typed refusal codes ---------------------------------------------------------

SEED_MISMATCH = "seed_mismatch"
MODEL_MISMATCH = "model_mismatch"
REQUEST_PARAMETERS_MISMATCH = "request_parameters_mismatch"
EVALUATOR_MISMATCH = "evaluator_mismatch"
EVALUATOR_VERSION_MISMATCH = "evaluator_version_mismatch"
EVALUATOR_CONFIG_MISMATCH = "evaluator_config_mismatch"
HELDOUT_SPLIT_MISMATCH = "heldout_split_mismatch"
METRIC_MISMATCH = "metric_mismatch"
COMPUTE_BUDGET_MISMATCH = "compute_budget_mismatch"
BUDGET_OVERRUN = "budget_overrun"
INCONSISTENT_ARM = "inconsistent_arm"
DUPLICATE_SEED = "duplicate_seed"
INSUFFICIENT_REPLICATES = "insufficient_replicates"
EMPTY_ARM = "empty_arm"
SAME_ARM = "same_arm"

FAIRNESS_CODES: tuple[str, ...] = (
    SEED_MISMATCH,
    MODEL_MISMATCH,
    REQUEST_PARAMETERS_MISMATCH,
    EVALUATOR_MISMATCH,
    EVALUATOR_VERSION_MISMATCH,
    EVALUATOR_CONFIG_MISMATCH,
    HELDOUT_SPLIT_MISMATCH,
    METRIC_MISMATCH,
    COMPUTE_BUDGET_MISMATCH,
    BUDGET_OVERRUN,
    INCONSISTENT_ARM,
    DUPLICATE_SEED,
    INSUFFICIENT_REPLICATES,
    EMPTY_ARM,
    SAME_ARM,
)

MATCHED_FIELDS: Mapping[str, str] = {
    "model_id": MODEL_MISMATCH,
    "request_parameters_sha256": REQUEST_PARAMETERS_MISMATCH,
    "evaluator_id": EVALUATOR_MISMATCH,
    "evaluator_version": EVALUATOR_VERSION_MISMATCH,
    "evaluator_config_sha256": EVALUATOR_CONFIG_MISMATCH,
    "heldout_split_sha256": HELDOUT_SPLIT_MISMATCH,
    "metric": METRIC_MISMATCH,
    "metric_direction": METRIC_MISMATCH,
    "compute_budget": COMPUTE_BUDGET_MISMATCH,
}
"""Run-record field that must be equal across both arms, with its code."""

_SHA256_HEX = frozenset("0123456789abcdef")
_MAX_SEED = 2**63 - 1


class ScientificReportError(ValueError):
    """Malformed run record or comparison specification."""


class UnfairComparisonError(ScientificReportError):
    """Raised by :func:`require_fair_comparison` when the audit refuses."""

    def __init__(self, issues: Sequence["FairnessIssue"]) -> None:
        self.issues: tuple[FairnessIssue, ...] = tuple(issues)
        codes = ", ".join(sorted({issue.code for issue in self.issues}))
        super().__init__(f"comparison is not scientifically valid: {codes}")

    @property
    def codes(self) -> frozenset[str]:
        return frozenset(issue.code for issue in self.issues)


# Validation helpers ----------------------------------------------------------


def _require_str(name: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ScientificReportError(f"{name} must be a non-empty, trimmed string")
    return value


def _require_sha256(name: str, value: object) -> str:
    if not (
        isinstance(value, str)
        and len(value) == 64
        and all(char in _SHA256_HEX for char in value)
    ):
        raise ScientificReportError(f"{name} must be a lowercase SHA-256 hex digest")
    return value


def _require_int(name: str, value: object, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ScientificReportError(f"{name} must be an integer")
    if not minimum <= value <= maximum:
        raise ScientificReportError(f"{name} must be in [{minimum}, {maximum}]")
    return value


def _require_finite(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ScientificReportError(f"{name} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ScientificReportError(f"{name} must be a finite number")
    return number


def _optional_nonnegative(name: str, value: object) -> float | None:
    if value is None:
        return None
    number = _require_finite(name, value)
    if number < 0:
        raise ScientificReportError(f"{name} must be non-negative")
    return number


# Records ---------------------------------------------------------------------


@dataclass(frozen=True)
class ComputeBudget:
    """Declared compute limits for one run; ``None`` means not limited."""

    llm_calls: int | None = None
    evaluations: int | None = None
    wall_clock_seconds: float | None = None

    def __post_init__(self) -> None:
        for name in ("llm_calls", "evaluations"):
            value = getattr(self, name)
            if value is not None:
                _require_int(f"compute_budget.{name}", value, minimum=0, maximum=_MAX_SEED)
        seconds = _optional_nonnegative(
            "compute_budget.wall_clock_seconds", self.wall_clock_seconds
        )
        object.__setattr__(self, "wall_clock_seconds", seconds)
        if self.llm_calls is None and self.evaluations is None and seconds is None:
            raise ScientificReportError(
                "compute_budget must declare at least one limit"
            )

    def to_record(self) -> dict[str, object]:
        return {
            "llm_calls": self.llm_calls,
            "evaluations": self.evaluations,
            "wall_clock_seconds": self.wall_clock_seconds,
        }

    @classmethod
    def from_record(cls, record: object) -> "ComputeBudget":
        if not isinstance(record, Mapping):
            raise ScientificReportError("compute_budget must be an object")
        extra = sorted(set(record) - {"llm_calls", "evaluations", "wall_clock_seconds"})
        if extra:
            raise ScientificReportError(f"compute_budget has unknown fields: {extra}")
        return cls(
            llm_calls=record.get("llm_calls"),  # type: ignore[arg-type]
            evaluations=record.get("evaluations"),  # type: ignore[arg-type]
            wall_clock_seconds=record.get("wall_clock_seconds"),  # type: ignore[arg-type]
        )


@dataclass(frozen=True)
class ComputeUsage:
    """Compute a run actually consumed. ``None`` means usage was unreported."""

    llm_calls: int | None = None
    evaluations: int | None = None
    wall_clock_seconds: float | None = None

    def __post_init__(self) -> None:
        for name in ("llm_calls", "evaluations"):
            value = getattr(self, name)
            if value is not None:
                _require_int(f"compute_usage.{name}", value, minimum=0, maximum=_MAX_SEED)
        object.__setattr__(
            self,
            "wall_clock_seconds",
            _optional_nonnegative("compute_usage.wall_clock_seconds", self.wall_clock_seconds),
        )

    def to_record(self) -> dict[str, object]:
        return {
            "llm_calls": self.llm_calls,
            "evaluations": self.evaluations,
            "wall_clock_seconds": self.wall_clock_seconds,
        }

    @classmethod
    def from_record(cls, record: object) -> "ComputeUsage":
        if not isinstance(record, Mapping):
            raise ScientificReportError("compute_usage must be an object")
        extra = sorted(set(record) - {"llm_calls", "evaluations", "wall_clock_seconds"})
        if extra:
            raise ScientificReportError(f"compute_usage has unknown fields: {extra}")
        return cls(
            llm_calls=record.get("llm_calls"),  # type: ignore[arg-type]
            evaluations=record.get("evaluations"),  # type: ignore[arg-type]
            wall_clock_seconds=record.get("wall_clock_seconds"),  # type: ignore[arg-type]
        )

    def overruns(self, budget: ComputeBudget) -> tuple[str, ...]:
        """Return exceeded dimensions and limited dimensions with unreported usage."""
        violations: list[str] = []
        for name in ("llm_calls", "evaluations", "wall_clock_seconds"):
            limit = getattr(budget, name)
            if limit is None:
                continue
            usage = getattr(self, name)
            if usage is None:
                violations.append(f"{name}_unreported")
            elif usage > limit:
                violations.append(name)
        return tuple(violations)


_ARM_RUN_FIELDS: tuple[str, ...] = (
    "arm",
    "seed",
    "model_id",
    "request_parameters_sha256",
    "evaluator_id",
    "evaluator_version",
    "evaluator_config_sha256",
    "heldout_split_sha256",
    "metric",
    "metric_direction",
    "score",
    "compute_budget",
    "compute_usage",
)


@dataclass(frozen=True)
class ArmRunRecord:
    """One replicate run of one arm, scored on the held-out split.

    ``score`` is the raw final metric value on the held-out split named by
    ``heldout_split_sha256``; ``metric_direction`` says how to orient it.
    """

    arm: str
    seed: int
    model_id: str
    request_parameters_sha256: str
    evaluator_id: str
    evaluator_version: str
    evaluator_config_sha256: str
    heldout_split_sha256: str
    metric: str
    metric_direction: str
    score: float
    compute_budget: ComputeBudget
    compute_usage: ComputeUsage = field(default_factory=ComputeUsage)

    def __post_init__(self) -> None:
        _require_str("arm", self.arm)
        _require_int("seed", self.seed, minimum=0, maximum=_MAX_SEED)
        _require_str("model_id", self.model_id)
        _require_sha256("request_parameters_sha256", self.request_parameters_sha256)
        _require_str("evaluator_id", self.evaluator_id)
        _require_str("evaluator_version", self.evaluator_version)
        _require_sha256("evaluator_config_sha256", self.evaluator_config_sha256)
        _require_sha256("heldout_split_sha256", self.heldout_split_sha256)
        _require_str("metric", self.metric)
        if self.metric_direction not in METRIC_DIRECTIONS:
            raise ScientificReportError(
                "metric_direction must be exactly 'maximize' or 'minimize'"
            )
        object.__setattr__(self, "score", _require_finite("score", self.score))
        if not isinstance(self.compute_budget, ComputeBudget):
            raise ScientificReportError("compute_budget must be a ComputeBudget")
        if not isinstance(self.compute_usage, ComputeUsage):
            raise ScientificReportError("compute_usage must be a ComputeUsage")

    @property
    def oriented_score(self) -> float:
        """Score on a higher-is-better axis (``minimize`` negates)."""
        return -self.score if self.metric_direction == "minimize" else self.score

    def to_record(self) -> dict[str, object]:
        record: dict[str, object] = {"schema": ARM_RUN_SCHEMA}
        for name in _ARM_RUN_FIELDS:
            value = getattr(self, name)
            if isinstance(value, (ComputeBudget, ComputeUsage)):
                value = value.to_record()
            record[name] = value
        return record

    @classmethod
    def from_record(cls, record: object) -> "ArmRunRecord":
        if not isinstance(record, Mapping):
            raise ScientificReportError("arm run record must be an object")
        if record.get("schema") != ARM_RUN_SCHEMA:
            raise ScientificReportError("unsupported arm run record schema")
        extra = sorted(set(record) - set(_ARM_RUN_FIELDS) - {"schema"})
        if extra:
            raise ScientificReportError(f"arm run record has unknown fields: {extra}")
        missing = sorted(set(_ARM_RUN_FIELDS) - {"compute_usage"} - set(record))
        if missing:
            raise ScientificReportError(f"arm run record is missing fields: {missing}")
        values = {name: record[name] for name in _ARM_RUN_FIELDS if name in record}
        values["compute_budget"] = ComputeBudget.from_record(record["compute_budget"])
        values["compute_usage"] = ComputeUsage.from_record(record.get("compute_usage", {}))
        return cls(**values)  # type: ignore[arg-type]


# Specification and issues ----------------------------------------------------


@dataclass(frozen=True)
class ComparisonSpec:
    """Which arms to compare and how to summarise the difference."""

    baseline_arm: str
    treatment_arm: str
    confidence_level: float = DEFAULT_CONFIDENCE_LEVEL
    bootstrap_resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES
    bootstrap_seed: int = 0
    min_replicates: int = DEFAULT_MIN_REPLICATES

    def __post_init__(self) -> None:
        _require_str("baseline_arm", self.baseline_arm)
        _require_str("treatment_arm", self.treatment_arm)
        level = _require_finite("confidence_level", self.confidence_level)
        if not 0.5 <= level < 1.0:
            raise ScientificReportError("confidence_level must be in [0.5, 1)")
        object.__setattr__(self, "confidence_level", level)
        _require_int(
            "bootstrap_resamples",
            self.bootstrap_resamples,
            minimum=100,
            maximum=MAX_BOOTSTRAP_RESAMPLES,
        )
        _require_int("bootstrap_seed", self.bootstrap_seed, minimum=0, maximum=_MAX_SEED)
        _require_int("min_replicates", self.min_replicates, minimum=2, maximum=1_000_000)

    def to_record(self) -> dict[str, object]:
        return {
            "baseline_arm": self.baseline_arm,
            "treatment_arm": self.treatment_arm,
            "confidence_level": self.confidence_level,
            "bootstrap_resamples": self.bootstrap_resamples,
            "bootstrap_seed": self.bootstrap_seed,
            "min_replicates": self.min_replicates,
        }


@dataclass(frozen=True)
class FairnessIssue:
    """One typed reason the comparison is not scientifically valid."""

    code: str
    field: str
    detail: str

    def __post_init__(self) -> None:
        if self.code not in FAIRNESS_CODES:
            raise ScientificReportError(f"unknown fairness code: {self.code!r}")

    def to_record(self) -> dict[str, str]:
        return {"code": self.code, "field": self.field, "detail": self.detail}


# Statistics ------------------------------------------------------------------


@dataclass(frozen=True)
class ArmVariability:
    """Run-to-run variability of one arm's oriented held-out scores."""

    arm: str
    replicates: int
    mean: float
    median: float
    sample_std: float
    standard_error: float
    minimum: float
    maximum: float
    range: float
    coefficient_of_variation: float | None

    def to_record(self) -> dict[str, object]:
        return {
            "arm": self.arm,
            "replicates": self.replicates,
            "mean": self.mean,
            "median": self.median,
            "sample_std": self.sample_std,
            "standard_error": self.standard_error,
            "minimum": self.minimum,
            "maximum": self.maximum,
            "range": self.range,
            "coefficient_of_variation": self.coefficient_of_variation,
        }


def summarize_variability(arm: str, values: Sequence[float]) -> ArmVariability:
    """Summarise replicate scores; needs at least two finite values."""
    numbers = [_require_finite(f"{arm} score", value) for value in values]
    if len(numbers) < 2:
        raise ScientificReportError("variability needs at least two replicates")
    mean = statistics.fmean(numbers)
    std = statistics.stdev(numbers)
    low, high = min(numbers), max(numbers)
    cv = None if mean == 0 else std / abs(mean)
    return ArmVariability(
        arm=arm,
        replicates=len(numbers),
        mean=mean,
        median=statistics.median(numbers),
        sample_std=std,
        standard_error=std / math.sqrt(len(numbers)),
        minimum=low,
        maximum=high,
        range=high - low,
        coefficient_of_variation=cv,
    )


def percentile(sorted_values: Sequence[float], fraction: float) -> float:
    """Linear-interpolation percentile (Hyndman-Fan type 7) of sorted data."""
    if not sorted_values:
        raise ScientificReportError("percentile of an empty sequence")
    if not 0.0 <= fraction <= 1.0:
        raise ScientificReportError("percentile fraction must be in [0, 1]")
    position = fraction * (len(sorted_values) - 1)
    lower = math.floor(position)
    upper = min(lower + 1, len(sorted_values) - 1)
    weight = position - lower
    return sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * weight


def bootstrap_mean_ci(
    values: Sequence[float],
    *,
    confidence_level: float = DEFAULT_CONFIDENCE_LEVEL,
    resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    seed: int = 0,
) -> tuple[float, float]:
    """Percentile bootstrap CI of the mean from a run-local ``Random(seed)``."""
    numbers = [_require_finite("bootstrap value", value) for value in values]
    if len(numbers) < 2:
        raise ScientificReportError("bootstrap needs at least two values")
    rng = random.Random(seed)
    size = len(numbers)
    means = sorted(
        math.fsum(numbers[rng.randrange(size)] for _ in range(size)) / size
        for _ in range(resamples)
    )
    alpha = 1.0 - confidence_level
    return percentile(means, alpha / 2), percentile(means, 1 - alpha / 2)


def cliffs_delta(treatment: Sequence[float], baseline: Sequence[float]) -> float:
    """Exact Cliff's delta: P(treatment > baseline) - P(treatment < baseline)."""
    if not treatment or not baseline:
        raise ScientificReportError("cliffs_delta needs two non-empty samples")
    greater = sum(1 for t in treatment for b in baseline if t > b)
    less = sum(1 for t in treatment for b in baseline if t < b)
    return (greater - less) / (len(treatment) * len(baseline))


def exact_sign_flip_p_value(differences: Sequence[float]) -> float:
    """Exact two-sided paired permutation p-value over all 2**n sign flips."""
    numbers = [_require_finite("difference", value) for value in differences]
    if not numbers:
        raise ScientificReportError("sign-flip test needs at least one pair")
    if len(numbers) > EXACT_PERMUTATION_MAX_PAIRS:
        raise ScientificReportError(
            f"exact sign-flip test is limited to {EXACT_PERMUTATION_MAX_PAIRS} pairs"
        )
    observed = abs(math.fsum(numbers))
    tolerance = 1e-12 * max(1.0, observed)
    extreme = 0
    total = 0
    for signs in itertools.product((1.0, -1.0), repeat=len(numbers)):
        total += 1
        if abs(math.fsum(s * d for s, d in zip(signs, numbers))) >= observed - tolerance:
            extreme += 1
    return extreme / total


@dataclass(frozen=True)
class EffectSize:
    """Paired treatment-minus-baseline effect on oriented held-out scores."""

    pairs: int
    mean_difference: float
    ci_low: float
    ci_high: float
    confidence_level: float
    bootstrap_resamples: int
    bootstrap_seed: int
    difference_std: float
    cohens_dz: float | None
    hedges_g_av: float | None
    cliffs_delta: float
    wins: int
    ties: int
    losses: int
    exact_sign_flip_p_value: float | None

    @property
    def ci_excludes_zero(self) -> bool:
        return self.ci_low > 0.0 or self.ci_high < 0.0

    def to_record(self) -> dict[str, object]:
        return {
            "pairs": self.pairs,
            "mean_difference": self.mean_difference,
            "ci_low": self.ci_low,
            "ci_high": self.ci_high,
            "ci_method": "percentile_bootstrap",
            "confidence_level": self.confidence_level,
            "bootstrap_resamples": self.bootstrap_resamples,
            "bootstrap_seed": self.bootstrap_seed,
            "ci_excludes_zero": self.ci_excludes_zero,
            "difference_std": self.difference_std,
            "cohens_dz": self.cohens_dz,
            "hedges_g_av": self.hedges_g_av,
            "cliffs_delta": self.cliffs_delta,
            "wins": self.wins,
            "ties": self.ties,
            "losses": self.losses,
            "exact_sign_flip_p_value": self.exact_sign_flip_p_value,
        }


def paired_effect_size(
    treatment: Sequence[float],
    baseline: Sequence[float],
    *,
    confidence_level: float = DEFAULT_CONFIDENCE_LEVEL,
    resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    seed: int = 0,
) -> EffectSize:
    """Effect of ``treatment`` over ``baseline`` for scores paired by index."""
    if len(treatment) != len(baseline):
        raise ScientificReportError("paired samples must have equal length")
    if len(treatment) < 2:
        raise ScientificReportError("paired effect needs at least two pairs")
    t_values = [_require_finite("treatment score", value) for value in treatment]
    b_values = [_require_finite("baseline score", value) for value in baseline]
    diffs = [t - b for t, b in zip(t_values, b_values)]
    mean_diff = statistics.fmean(diffs)
    diff_std = statistics.stdev(diffs)
    ci_low, ci_high = bootstrap_mean_ci(
        diffs, confidence_level=confidence_level, resamples=resamples, seed=seed
    )
    n = len(diffs)
    cohens_dz = None if diff_std == 0 else mean_diff / diff_std
    sd_av = (statistics.stdev(t_values) + statistics.stdev(b_values)) / 2
    hedges = None
    if sd_av > 0:
        # Small-sample bias correction with df = n - 1 (Lakens 2013, g_av).
        correction = 1 - 3 / (4 * (n - 1) - 1)
        hedges = (mean_diff / sd_av) * correction
    p_value = exact_sign_flip_p_value(diffs) if n <= EXACT_PERMUTATION_MAX_PAIRS else None
    return EffectSize(
        pairs=n,
        mean_difference=mean_diff,
        ci_low=ci_low,
        ci_high=ci_high,
        confidence_level=confidence_level,
        bootstrap_resamples=resamples,
        bootstrap_seed=seed,
        difference_std=diff_std,
        cohens_dz=cohens_dz,
        hedges_g_av=hedges,
        cliffs_delta=cliffs_delta(t_values, b_values),
        wins=sum(1 for d in diffs if d > 0),
        ties=sum(1 for d in diffs if d == 0),
        losses=sum(1 for d in diffs if d < 0),
        exact_sign_flip_p_value=p_value,
    )


# Audit -----------------------------------------------------------------------


def _field_value(run: ArmRunRecord, name: str) -> object:
    value = getattr(run, name)
    if isinstance(value, ComputeBudget):
        return tuple(sorted(value.to_record().items()))
    return value


def _display(value: object) -> str:
    if isinstance(value, tuple):
        return "{" + ", ".join(f"{k}={v}" for k, v in value) + "}"
    return repr(value)


def audit_fairness(
    runs: Iterable[ArmRunRecord], spec: ComparisonSpec
) -> tuple[FairnessIssue, ...]:
    """Return every typed reason the two arms cannot be compared fairly."""
    issues: list[FairnessIssue] = []
    if spec.baseline_arm == spec.treatment_arm:
        issues.append(
            FairnessIssue(SAME_ARM, "arm", "baseline and treatment name the same arm")
        )
        return tuple(issues)

    grouped: dict[str, list[ArmRunRecord]] = {spec.baseline_arm: [], spec.treatment_arm: []}
    for run in runs:
        if not isinstance(run, ArmRunRecord):
            raise ScientificReportError("runs must be ArmRunRecord instances")
        if run.arm in grouped:
            grouped[run.arm].append(run)

    for arm, arm_runs in grouped.items():
        if not arm_runs:
            issues.append(FairnessIssue(EMPTY_ARM, "arm", f"arm {arm!r} has no runs"))
    if issues:
        return tuple(issues)

    reference: dict[str, dict[str, object]] = {}
    for arm, arm_runs in grouped.items():
        seen: set[int] = set()
        for run in arm_runs:
            if run.seed in seen:
                issues.append(
                    FairnessIssue(
                        DUPLICATE_SEED, "seed", f"arm {arm!r} repeats seed {run.seed}"
                    )
                )
            seen.add(run.seed)
            violations = run.compute_usage.overruns(run.compute_budget)
            if violations:
                exceeded = [name for name in violations if not name.endswith("_unreported")]
                unreported = [name for name in violations if name.endswith("_unreported")]
                details = []
                if exceeded:
                    details.append(f"exceeded {', '.join(exceeded)}")
                if unreported:
                    details.append(f"unreported usage: {', '.join(unreported)}")
                issues.append(
                    FairnessIssue(
                        BUDGET_OVERRUN,
                        "compute_usage",
                        f"arm {arm!r} seed {run.seed} {'; '.join(details)}",
                    )
                )
        if len(seen) < spec.min_replicates:
            issues.append(
                FairnessIssue(
                    INSUFFICIENT_REPLICATES,
                    "seed",
                    f"arm {arm!r} has {len(seen)} distinct seeds; "
                    f"at least {spec.min_replicates} are required",
                )
            )
        first = arm_runs[0]
        reference[arm] = {name: _field_value(first, name) for name in MATCHED_FIELDS}
        for name in MATCHED_FIELDS:
            values = {_field_value(run, name) for run in arm_runs}
            if len(values) > 1:
                issues.append(
                    FairnessIssue(
                        INCONSISTENT_ARM,
                        name,
                        f"arm {arm!r} mixes {len(values)} values of {name}",
                    )
                )

    base, treat = spec.baseline_arm, spec.treatment_arm
    for name, code in MATCHED_FIELDS.items():
        base_value, treat_value = reference[base][name], reference[treat][name]
        if base_value != treat_value:
            issues.append(
                FairnessIssue(
                    code,
                    name,
                    f"{base!r} has {_display(base_value)}, "
                    f"{treat!r} has {_display(treat_value)}",
                )
            )

    base_seeds = {run.seed for run in grouped[base]}
    treat_seeds = {run.seed for run in grouped[treat]}
    if base_seeds != treat_seeds:
        only_base = sorted(base_seeds - treat_seeds)
        only_treat = sorted(treat_seeds - base_seeds)
        issues.append(
            FairnessIssue(
                SEED_MISMATCH,
                "seed",
                f"seeds only in {base!r}: {only_base}; only in {treat!r}: {only_treat}",
            )
        )
    return tuple(issues)


@dataclass(frozen=True)
class ScientificComparisonReport:
    """Fairness verdict and, only when fair, effect size and variability."""

    spec: ComparisonSpec
    issues: tuple[FairnessIssue, ...]
    metric: str | None
    metric_direction: str | None
    seeds: tuple[int, ...]
    baseline_variability: ArmVariability | None
    treatment_variability: ArmVariability | None
    effect: EffectSize | None

    @property
    def valid(self) -> bool:
        return not self.issues

    @property
    def codes(self) -> frozenset[str]:
        return frozenset(issue.code for issue in self.issues)

    def to_record(self) -> dict[str, object]:
        return {
            "schema": SCIENTIFIC_COMPARISON_SCHEMA,
            "evidence_scope": EVIDENCE_SCOPE,
            "published_result_reproduced": False,
            "valid": self.valid,
            "spec": self.spec.to_record(),
            "issues": [issue.to_record() for issue in self.issues],
            "metric": self.metric,
            "metric_direction": self.metric_direction,
            "score_orientation": "higher_is_better",
            "seeds": list(self.seeds),
            "baseline_variability": (
                None
                if self.baseline_variability is None
                else self.baseline_variability.to_record()
            ),
            "treatment_variability": (
                None
                if self.treatment_variability is None
                else self.treatment_variability.to_record()
            ),
            "effect": None if self.effect is None else self.effect.to_record(),
        }


def build_scientific_report(
    runs: Iterable[ArmRunRecord], spec: ComparisonSpec
) -> ScientificComparisonReport:
    """Audit fairness and, if fair, report paired effect and variability.

    An unfair comparison yields a report with ``valid == False``, its typed
    issues and no statistics, so callers cannot read an effect size from a
    comparison the audit refused.
    """
    run_list = list(runs)
    issues = audit_fairness(run_list, spec)
    if issues:
        return ScientificComparisonReport(
            spec=spec,
            issues=issues,
            metric=None,
            metric_direction=None,
            seeds=(),
            baseline_variability=None,
            treatment_variability=None,
            effect=None,
        )
    by_seed: dict[str, dict[int, float]] = {spec.baseline_arm: {}, spec.treatment_arm: {}}
    sample: ArmRunRecord | None = None
    for run in run_list:
        if run.arm in by_seed:
            by_seed[run.arm][run.seed] = run.oriented_score
            sample = run
    assert sample is not None  # audit guarantees both arms are non-empty
    seeds = tuple(sorted(by_seed[spec.baseline_arm]))
    baseline = [by_seed[spec.baseline_arm][seed] for seed in seeds]
    treatment = [by_seed[spec.treatment_arm][seed] for seed in seeds]
    return ScientificComparisonReport(
        spec=spec,
        issues=(),
        metric=sample.metric,
        metric_direction=sample.metric_direction,
        seeds=seeds,
        baseline_variability=summarize_variability(spec.baseline_arm, baseline),
        treatment_variability=summarize_variability(spec.treatment_arm, treatment),
        effect=paired_effect_size(
            treatment,
            baseline,
            confidence_level=spec.confidence_level,
            resamples=spec.bootstrap_resamples,
            seed=spec.bootstrap_seed,
        ),
    )


def require_fair_comparison(
    runs: Iterable[ArmRunRecord], spec: ComparisonSpec
) -> ScientificComparisonReport:
    """Like :func:`build_scientific_report` but raise when the audit refuses."""
    report = build_scientific_report(runs, spec)
    if not report.valid:
        raise UnfairComparisonError(report.issues)
    return report
