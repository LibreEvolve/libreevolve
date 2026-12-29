from __future__ import annotations
import base64
import copy
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from collections.abc import Mapping, Sequence
import fnmatch
import hashlib
import math
import os
from pathlib import Path, PurePosixPath
import re
import unicodedata
import yaml
from libreevolve.core.candidate import (
    CandidateWorkspace,
    DEFAULT_MAX_CANDIDATE_STATIC_FILE_BYTES,
    normalize_candidate_path,
    validate_evolve_blocks,
)
from libreevolve.core.evidence_partition import (
    HELD_OUT_DIRNAME,
    HeldOutPartition,
    discover_held_out_partition,
    verify_prompt_material,
    verify_seed_workspaces,
)
from libreevolve.core.candidate_runner import (
    CandidateRunnerConfigError,
    normalize_build_systems,
    normalize_language_runners,
    validate_stage_bindings,
)
from libreevolve.core.redaction import REDACTION_RULES, redact_sensitive_text
from libreevolve.core.path_utils import is_path_link, linked_existing_ancestor
from libreevolve.core.yaml_utils import redacted_yaml_error, safe_load_unique
from libreevolve.problems.abstractions import (
    ArtifactIdentity,
    CandidateAbstractionSpec,
    ConstructorRole,
    bind_problem_seeds,
    workspace_sha256,
)
from libreevolve.problems.context_loader import CONTEXT_DIRNAME, load_context_files
from libreevolve.problems.problem_spec import ProblemSpec

_SEED_POLICY_MANIFEST_NAMES = ("seed_policy.yaml", "seed_policy.yml")
_SEED_POLICY_FIELDS = frozenset(
    {"include", "exclude", "primary_file", "seed_digests", "require_seed_digests"}
)


class SeedDigestFailure(str, Enum):
    """Typed reasons a declared seed digest check fails."""

    MISMATCH = "seed_digest_mismatch"
    UNDECLARED = "seed_digest_undeclared"
    SEED_MISSING = "declared_seed_missing"


class SeedDigestError(ValueError):
    """A loaded seed does not match the digests declared in its seed policy.

    ``code`` is a :class:`SeedDigestFailure`; ``seed`` is the top-level
    ``initial_programs`` entry name the failure concerns.
    """

    def __init__(self, code: SeedDigestFailure, seed: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.seed = seed
_METRICS_YAML_ROOT_FIELDS = frozenset({"metrics", "constraints", "fitness_aggregation"})

PRIMARY_FITNESS_METHOD = "primary"
"""Recorded method when metrics.yaml declares no ``fitness_aggregation``."""

FITNESS_AGGREGATION_METHODS: tuple[str, ...] = (
    "mean",
    "weighted",
    "chebyshev",
    "lexicographic",
)
"""Declarable scalarizations of the normalized objective scores."""

DEFAULT_LEXICOGRAPHIC_RESOLUTION = 1e-3
# Quantized lexicographic keys are packed into one integer; keeping the key
# space at or below 2**52 lets distinct keys map to distinct floats in [0, 1].
LEXICOGRAPHIC_MAX_KEY_SPACE = 2**52
_FITNESS_AGGREGATION_FIELDS = frozenset({"method", "order", "resolution"})
_CONSTRAINT_FIELDS = frozenset({"name", "metric", "min", "max"})


@dataclass(frozen=True)
class FitnessAggregation:
    """An explicit scalarization of normalized ``[0, 1]`` objective scores.

    ``objectives`` lists the metrics that take part, in order: evaluator
    metrics with a positive weight for ``mean``, ``weighted`` and
    ``chebyshev``; the priority order for ``lexicographic``. ``weights``
    aligns with ``objectives``. ``resolution`` is the quantization step of
    each lexicographic level and is ``None`` for the other methods.
    """

    method: str
    objectives: tuple[str, ...]
    weights: tuple[float, ...]
    resolution: float | None = None

    def __post_init__(self) -> None:
        if self.method not in FITNESS_AGGREGATION_METHODS:
            raise ValueError(
                "fitness_aggregation method must be one of "
                f"{list(FITNESS_AGGREGATION_METHODS)}"
            )
        if not self.objectives or len(self.objectives) != len(self.weights):
            raise ValueError("fitness_aggregation needs aligned objectives and weights")
        if len(set(self.objectives)) != len(self.objectives):
            raise ValueError("fitness_aggregation objectives must be unique")
        for weight in self.weights:
            if (
                isinstance(weight, bool)
                or not isinstance(weight, float)
                or not math.isfinite(weight)
                or weight <= 0.0
            ):
                raise ValueError("fitness_aggregation weights must be finite and positive")
        if self.method == "lexicographic":
            levels = lexicographic_levels(self.resolution)
            if (levels + 1) ** len(self.objectives) > LEXICOGRAPHIC_MAX_KEY_SPACE:
                raise ValueError(
                    "lexicographic fitness_aggregation key space exceeds 2**52; "
                    "use fewer objectives or a coarser resolution"
                )
        elif self.resolution is not None:
            raise ValueError("resolution applies only to lexicographic fitness_aggregation")

    def to_record(self) -> dict:
        record: dict = {
            "method": self.method,
            "objectives": list(self.objectives),
            "weights": list(self.weights),
        }
        if self.resolution is not None:
            record["resolution"] = self.resolution
            record["levels"] = lexicographic_levels(self.resolution)
        return record


def lexicographic_levels(resolution: object) -> int:
    """Number of quantization steps a lexicographic ``resolution`` implies.

    ``resolution`` must be finite, in ``(0, 1]`` and divide 1 into a whole
    number of steps (``0.001`` gives 1000 steps), so no level is uneven.
    """
    if (
        isinstance(resolution, bool)
        or not isinstance(resolution, (int, float))
        or not math.isfinite(float(resolution))
        or not 0.0 < float(resolution) <= 1.0
    ):
        raise ValueError("lexicographic resolution must be a finite number in (0, 1]")
    steps = 1.0 / float(resolution)
    levels = int(round(steps))
    if levels < 1 or abs(steps - levels) > 1e-9 * levels:
        raise ValueError("lexicographic resolution must divide 1 into whole steps")
    return levels


@dataclass(frozen=True)
class ConstraintSpec:
    """A hard feasibility bound on one evaluator metric.

    A candidate is feasible only when ``minimum <= value <= maximum`` for each
    declared bound. Constraints never change a feasible candidate's score.
    """

    name: str
    metric: str
    minimum: float | None = None
    maximum: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or _METRIC_NAME_RE.fullmatch(self.name) is None:
            raise ValueError(f"constraint name {self.name!r} must be a safe name")
        if not isinstance(self.metric, str) or not self.metric:
            raise ValueError(f"constraint {self.name!r} needs a metric")
        if self.minimum is None and self.maximum is None:
            raise ValueError(f"constraint {self.name!r} needs a min or max bound")
        for label, bound in (("min", self.minimum), ("max", self.maximum)):
            if bound is None:
                continue
            if (
                isinstance(bound, bool)
                or not isinstance(bound, float)
                or not math.isfinite(bound)
            ):
                raise ValueError(f"constraint {self.name!r} {label} must be a finite number")
        if (
            self.minimum is not None
            and self.maximum is not None
            and self.minimum > self.maximum
        ):
            raise ValueError(f"constraint {self.name!r} min must not exceed max")

    def to_record(self) -> dict:
        record: dict = {"name": self.name, "metric": self.metric}
        if self.minimum is not None:
            record["min"] = self.minimum
        if self.maximum is not None:
            record["max"] = self.maximum
        return record


def _scoring_policy_raw(value: object, empty: object) -> object:
    """Turn typed scoring-policy values back into records for revalidation."""
    if isinstance(value, FitnessAggregation):
        record = value.to_record()
        raw: dict = {"method": record["method"]}
        if value.method == "lexicographic":
            raw["order"] = record["objectives"]
            raw["resolution"] = record["resolution"]
        return raw
    if isinstance(value, tuple) and all(isinstance(item, ConstraintSpec) for item in value):
        return [item.to_record() for item in value] if value else empty
    return value


def _metric_records(metrics: object) -> list[Mapping[str, object]]:
    return [metric for metric in metrics if isinstance(metric, Mapping)]  # type: ignore[union-attr]


def _evaluator_metric_names(metrics: object) -> list[str]:
    return [
        str(metric["name"])
        for metric in _metric_records(metrics)
        if metric.get("source", "evaluator") == "evaluator"
    ]


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def parse_constraints(
    raw: object,
    metrics: object,
    problem_dir: Path,
) -> tuple[ConstraintSpec, ...]:
    """Validate the optional metrics.yaml ``constraints`` list.

    Each entry is ``{metric, min?, max?, name?}``. ``metric`` must be a
    declared evaluator metric (``final_fitness`` metrics are not visible to
    the evaluator); ``name`` defaults to the metric name and must be unique.
    """
    if raw is None:
        return ()
    where = f"metrics.yaml in {problem_dir}"
    if not isinstance(raw, list):
        raise ValueError(f"{where}: 'constraints' must be a list of mappings")
    evaluator_metrics = set(_evaluator_metric_names(metrics))
    all_metrics = {str(metric.get("name")) for metric in _metric_records(metrics)}
    parsed: list[ConstraintSpec] = []
    names: set[str] = set()
    for index, entry in enumerate(raw):
        label = f"constraint #{index + 1}"
        if not isinstance(entry, dict) or not all(isinstance(key, str) for key in entry):
            raise ValueError(f"{where}: {label} must be a mapping with string keys")
        unsupported = sorted(set(entry) - _CONSTRAINT_FIELDS)
        if unsupported:
            raise ValueError(f"{where}: {label} has unsupported fields {unsupported}")
        metric = entry.get("metric")
        if not isinstance(metric, str) or metric not in all_metrics:
            raise ValueError(f"{where}: {label} metric must reference a declared metric")
        if metric not in evaluator_metrics:
            raise ValueError(
                f"{where}: {label} metric {metric!r} must use source 'evaluator'"
            )
        name = entry.get("name", metric)
        if not isinstance(name, str) or _METRIC_NAME_RE.fullmatch(name) is None:
            raise ValueError(f"{where}: {label} name must be a safe name")
        if name in names:
            raise ValueError(f"{where}: duplicate constraint name {name!r}")
        names.add(name)
        bounds: dict[str, float | None] = {}
        for key in ("min", "max"):
            if key not in entry:
                bounds[key] = None
                continue
            number = _finite_number(entry[key])
            if number is None:
                raise ValueError(f"{where}: constraint {name!r} {key} must be a finite number")
            bounds[key] = number
        try:
            parsed.append(
                ConstraintSpec(
                    name=name,
                    metric=metric,
                    minimum=bounds["min"],
                    maximum=bounds["max"],
                )
            )
        except ValueError as exc:
            raise ValueError(f"{where}: {exc}") from exc
    return tuple(parsed)


def parse_fitness_aggregation(
    raw: object,
    metrics: object,
    primary_metric: str,
    problem_dir: Path,
) -> FitnessAggregation | None:
    """Validate the optional metrics.yaml ``fitness_aggregation`` field.

    It is a method name or ``{method, order?, resolution?}``. ``None`` keeps
    the primary-metric fitness every existing problem uses. A metric with
    ``weight: 0`` takes no part in ``mean``, ``weighted`` or ``chebyshev``,
    which lets a metric serve as a constraint or diagnostic only.
    """
    if raw is None:
        return None
    where = f"metrics.yaml in {problem_dir}"
    if isinstance(raw, str):
        record: dict = {"method": raw}
    elif isinstance(raw, dict) and all(isinstance(key, str) for key in raw):
        record = dict(raw)
    else:
        raise ValueError(
            f"{where}: 'fitness_aggregation' must be a method name or a mapping"
        )
    unsupported = sorted(set(record) - _FITNESS_AGGREGATION_FIELDS)
    if unsupported:
        raise ValueError(
            f"{where}: fitness_aggregation has unsupported fields {unsupported}"
        )
    method = record.get("method")
    if method not in FITNESS_AGGREGATION_METHODS:
        raise ValueError(
            f"{where}: fitness_aggregation method must be one of "
            f"{list(FITNESS_AGGREGATION_METHODS)}"
        )
    evaluator_metrics = _evaluator_metric_names(metrics)
    weights_by_name = {
        str(metric["name"]): float(metric.get("weight", 1.0))  # type: ignore[arg-type]
        for metric in _metric_records(metrics)
    }
    if method != "lexicographic":
        for key in ("order", "resolution"):
            if key in record:
                raise ValueError(
                    f"{where}: fitness_aggregation {key} applies only to 'lexicographic'"
                )
        objectives = tuple(name for name in evaluator_metrics if weights_by_name[name] > 0.0)
        if not objectives:
            raise ValueError(
                f"{where}: fitness_aggregation {method!r} needs at least one "
                "evaluator metric with a positive weight"
            )
        weights = tuple(weights_by_name[name] for name in objectives)
        if method == "mean":
            weights = tuple(1.0 for _ in objectives)
        return FitnessAggregation(method=method, objectives=objectives, weights=weights)
    order = record.get("order")
    if order is None:
        order = [primary_metric] + [
            name
            for name in evaluator_metrics
            if name != primary_metric and weights_by_name[name] > 0.0
        ]
    if not isinstance(order, list) or not order:
        raise ValueError(f"{where}: fitness_aggregation order must be a non-empty list")
    for name in order:
        if not isinstance(name, str) or name not in evaluator_metrics:
            raise ValueError(
                f"{where}: fitness_aggregation order entries must be declared "
                "evaluator metrics"
            )
    if len(set(order)) != len(order):
        raise ValueError(f"{where}: fitness_aggregation order must not repeat metrics")
    resolution_raw = record.get("resolution", DEFAULT_LEXICOGRAPHIC_RESOLUTION)
    resolution = _finite_number(resolution_raw)
    if resolution is None:
        raise ValueError(f"{where}: lexicographic resolution must be a finite number in (0, 1]")
    try:
        return FitnessAggregation(
            method="lexicographic",
            objectives=tuple(order),
            weights=tuple(1.0 for _ in order),
            resolution=resolution,
        )
    except ValueError as exc:
        raise ValueError(f"{where}: {exc}") from exc
_METRIC_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*){0,7}")


SEED_VALIDATION_REPORT_SCHEMA = "libreevolve.seed_validation_report.v1"
STRICT_SEED_POLICY = "alphaevolve_strict"
PERMISSIVE_SEED_POLICY = "permissive_baseline"
SEED_VALIDATION_POLICIES: frozenset[str] = frozenset(
    {STRICT_SEED_POLICY, PERMISSIVE_SEED_POLICY}
)


class SeedValidationCode(str, Enum):
    """Typed outcome of checking one initial seed before evolution.

    ``VALID`` is the only passing code. Every other code names one distinct
    reason a seed cannot anchor strict evolution.
    """

    VALID = "seed_valid"
    WORKSPACE_MUTATED = "seed_workspace_mutated"
    NOT_EVALUATED = "seed_not_evaluated"
    EVALUATOR_ERROR = "seed_evaluator_error"
    EVALUATOR_INVALID = "seed_evaluator_invalid"
    MALFORMED_METRICS = "seed_malformed_metrics"
    NON_FINITE_FITNESS = "seed_non_finite_fitness"
    BELOW_VALID_THRESHOLD = "seed_below_valid_threshold"
    MISSING_DECLARED_METRICS = "seed_missing_declared_metrics"

    @property
    def ok(self) -> bool:
        return self is SeedValidationCode.VALID


@dataclass(frozen=True)
class SeedPin:
    """The SHA-256 identity of seed ``index``, pinned before any mutation."""

    index: int
    identity: ArtifactIdentity

    def __post_init__(self) -> None:
        if type(self.index) is not int or self.index < 0:
            raise ValueError("seed pin index must be a nonnegative integer")
        if not isinstance(self.identity, ArtifactIdentity):
            raise ValueError("seed pin identity must be an ArtifactIdentity")
        if self.identity.name != _seed_pin_name(self.index):
            raise ValueError("seed pin identity name must match its seed index")
        if self.identity.role is not ConstructorRole.RAW:
            raise ValueError("seed pin identity must use the raw constructor role")

    @property
    def sha256(self) -> str:
        return self.identity.sha256

    @classmethod
    def from_workspace(cls, index: int, workspace: CandidateWorkspace) -> "SeedPin":
        return cls(
            index,
            ArtifactIdentity.from_workspace(
                _seed_pin_name(index), workspace, ConstructorRole.RAW
            ),
        )

    def matches(self, workspace: CandidateWorkspace) -> bool:
        """Return whether ``workspace`` still has the pinned digest."""
        return workspace_sha256(workspace) == self.sha256

    def to_record(self) -> dict[str, object]:
        return {"seed_index": self.index, "workspace_sha256": self.sha256}


def _seed_pin_name(index: int) -> str:
    return f"seed-{index}"


def pin_seed_workspaces(
    workspaces: Sequence[CandidateWorkspace],
) -> tuple[SeedPin, ...]:
    """Pin the digest of every seed workspace, in seed order."""
    if isinstance(workspaces, (str, bytes)) or not isinstance(workspaces, Sequence):
        raise ValueError("seed workspaces must be a sequence of CandidateWorkspace")
    return tuple(
        SeedPin.from_workspace(index, workspace)
        for index, workspace in enumerate(workspaces)
    )


@dataclass(frozen=True)
class SeedValidation:
    """One seed's typed validation code, tied to its pinned digest."""

    seed_index: int
    code: SeedValidationCode
    pinned_sha256: str
    observed_sha256: str | None = None
    missing_metrics: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if type(self.seed_index) is not int or self.seed_index < 0:
            raise ValueError("seed index must be a nonnegative integer")
        if not isinstance(self.code, SeedValidationCode):
            raise ValueError("seed validation code must be a SeedValidationCode")
        if not isinstance(self.missing_metrics, tuple) or not all(
            isinstance(name, str) for name in self.missing_metrics
        ):
            raise ValueError("missing metrics must be a tuple of metric names")
        if (self.code is SeedValidationCode.MISSING_DECLARED_METRICS) != bool(
            self.missing_metrics
        ):
            raise ValueError(
                "missing metrics are recorded only for seed_missing_declared_metrics"
            )

    @property
    def ok(self) -> bool:
        return self.code.ok

    def to_record(self) -> dict[str, object]:
        return {
            "seed_index": self.seed_index,
            "code": self.code.value,
            "ok": self.ok,
            "pinned_workspace_sha256": self.pinned_sha256,
            "observed_workspace_sha256": self.observed_sha256,
            "missing_metrics": list(self.missing_metrics),
        }


def _finite_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


# Evaluator ``error`` labels that mean the evaluator ran to completion: it
# judged the seed invalid, or returned metrics that failed the schema. Any
# other error label (timeout, subprocess failure, materialization, budget
# exhaustion, held-out isolation) means the seed could not be evaluated.
_EVALUATOR_DOMAIN_INVALID_ERROR = "domain_invalid"
_EVALUATOR_MALFORMED_METRICS_ERROR = "malformed_metrics"


def classify_seed(
    pin: SeedPin,
    *,
    workspaces_after: Sequence[CandidateWorkspace],
    evaluation: Mapping[str, object] | None,
    metrics: Mapping[str, object] | None,
    fitness: object,
    declared_metrics: Sequence[str],
    valid_threshold: float,
) -> SeedValidation:
    """Classify one seed evaluation against the strict initial-seed contract.

    Checks run in a fixed order so each seed gets exactly one code: the pinned
    digest of every workspace the evaluator saw, then whether it was evaluated,
    malformed evaluator metrics, other evaluator errors, evaluator validity, a
    finite fitness at or above the pre-admission threshold, and finally a finite
    value for each declared metric.
    """
    if not isinstance(pin, SeedPin):
        raise ValueError("pin must be a SeedPin")
    if evaluation is not None and not workspaces_after:
        raise ValueError("an evaluated seed needs the workspace it was evaluated from")
    for workspace in workspaces_after:
        if not pin.matches(workspace):
            return SeedValidation(
                pin.index,
                SeedValidationCode.WORKSPACE_MUTATED,
                pin.sha256,
                workspace_sha256(workspace),
            )
    observed = workspace_sha256(workspaces_after[0]) if workspaces_after else None
    if evaluation is None:
        return SeedValidation(
            pin.index, SeedValidationCode.NOT_EVALUATED, pin.sha256, None
        )
    if not isinstance(evaluation, Mapping):
        raise ValueError("seed evaluation must be a mapping or None")
    error = evaluation.get("error")
    if error == _EVALUATOR_MALFORMED_METRICS_ERROR:
        code = SeedValidationCode.MALFORMED_METRICS
    elif error and error != _EVALUATOR_DOMAIN_INVALID_ERROR:
        code = SeedValidationCode.EVALUATOR_ERROR
    elif error or evaluation.get("is_valid") is not True:
        code = SeedValidationCode.EVALUATOR_INVALID
    else:
        number = _finite_float(fitness)
        if number is None:
            code = SeedValidationCode.NON_FINITE_FITNESS
        elif number < valid_threshold:
            code = SeedValidationCode.BELOW_VALID_THRESHOLD
        else:
            present = metrics if isinstance(metrics, Mapping) else {}
            missing = tuple(
                name
                for name in declared_metrics
                if _finite_float(present.get(name)) is None
            )
            if missing:
                return SeedValidation(
                    pin.index,
                    SeedValidationCode.MISSING_DECLARED_METRICS,
                    pin.sha256,
                    observed,
                    missing,
                )
            code = SeedValidationCode.VALID
    return SeedValidation(pin.index, code, pin.sha256, observed)


@dataclass(frozen=True)
class SeedValidationReport:
    """Per-seed codes and the decision whether evolution may start."""

    policy: str
    pins: tuple[SeedPin, ...]
    validations: tuple[SeedValidation, ...]

    def __post_init__(self) -> None:
        if self.policy not in SEED_VALIDATION_POLICIES:
            raise ValueError(
                f"seed validation policy must be one of {sorted(SEED_VALIDATION_POLICIES)}"
            )
        if not all(isinstance(pin, SeedPin) for pin in self.pins):
            raise ValueError("pins must contain SeedPin values")
        if not all(isinstance(item, SeedValidation) for item in self.validations):
            raise ValueError("validations must contain SeedValidation values")
        if [pin.index for pin in self.pins] != list(range(len(self.pins))):
            raise ValueError("seed pins must be contiguous from zero")
        if [item.seed_index for item in self.validations] != list(range(len(self.pins))):
            raise ValueError("every pinned seed needs exactly one validation")
        for pin, item in zip(self.pins, self.validations):
            if item.pinned_sha256 != pin.sha256:
                raise ValueError("seed validation digest must match its pin")

    @property
    def all_valid(self) -> bool:
        return bool(self.validations) and all(item.ok for item in self.validations)

    @property
    def failure_codes(self) -> tuple[SeedValidationCode, ...]:
        return tuple(item.code for item in self.validations if not item.ok)

    @property
    def blocks_evolution(self) -> bool:
        """Strict policy refuses to mutate unless every seed is valid."""
        return self.policy == STRICT_SEED_POLICY and not self.all_valid

    def to_record(self) -> dict[str, object]:
        return {
            "schema": SEED_VALIDATION_REPORT_SCHEMA,
            "policy": self.policy,
            "seed_count": len(self.pins),
            "all_valid": self.all_valid,
            "blocks_evolution": self.blocks_evolution,
            "failure_codes": sorted({code.value for code in self.failure_codes}),
            "pins": [pin.to_record() for pin in self.pins],
            "seeds": [item.to_record() for item in self.validations],
        }


@dataclass
class Problem:
    name:             str
    task_description: str
    metrics:          list[dict] | tuple[Mapping[str, object], ...]
    primary_metric:   str
    primary_bounds:   tuple[float, float]
    validate_path:    Path
    initial_programs: list[str]
    problem_dir:      Path
    context_files:    dict[str, str] = field(default_factory=dict)
    context_sources:  list[dict] = field(default_factory=list)
    context_policy:   dict = field(default_factory=dict)
    initial_workspaces: list[CandidateWorkspace] = field(default_factory=list)
    initial_workspace_sources: list[dict] = field(default_factory=list)
    initial_workspace_skipped: list[dict] = field(default_factory=list)
    initial_workspace_policy: dict = field(default_factory=dict)
    config_source:    dict = field(
        default_factory=lambda: {"path": "config.yaml", "status": "not_loaded"}
    )
    spec:             ProblemSpec | None = None
    # Hashed ``held_out/`` partition; never part of prompts or search-time data.
    held_out:         HeldOutPartition | None = None
    # Seed digests pinned when the problem was loaded, before generation 0.
    seed_pins:        tuple[SeedPin, ...] = ()
    # Hard feasibility constraints, kept apart from the soft objectives.
    constraints:      tuple[ConstraintSpec, ...] = ()
    # Explicit scalarization of the objectives; ``None`` keeps primary-only fitness.
    fitness_aggregation: FitnessAggregation | None = None
    # ``candidate_runner`` declarations from the problem's config.yaml, in the
    # normalized form ``core.candidate_runner`` validates and executes.
    candidate_language_runners: list[dict] = field(default_factory=list)
    candidate_build_systems: list[dict] = field(default_factory=list)
    abstraction_spec: CandidateAbstractionSpec | None = None

    def __post_init__(self) -> None:
        if self.abstraction_spec is not None and not isinstance(
            self.abstraction_spec, CandidateAbstractionSpec
        ):
            raise ValueError("abstraction_spec must be a CandidateAbstractionSpec or None")
        configured_primary_bounds = self.primary_bounds
        metrics, primary_metric, primary_bounds = _normalize_metric_schema(
            self.metrics,
            Path(self.problem_dir),
            primary_metric=self.primary_metric,
        )
        _validate_direct_primary_bounds(configured_primary_bounds, primary_bounds)
        self.metrics = _freeze_metric_schema(metrics)
        self.primary_metric = primary_metric
        self.primary_bounds = primary_bounds
        self.validate_path = Path(self.validate_path)
        self.problem_dir = Path(self.problem_dir)
        self.constraints = parse_constraints(
            _scoring_policy_raw(self.constraints, None),
            self.metrics,
            self.problem_dir,
        )
        self.fitness_aggregation = parse_fitness_aggregation(
            _scoring_policy_raw(self.fitness_aggregation, None),
            self.metrics,
            self.primary_metric,
            self.problem_dir,
        )
        if self.spec is not None:
            _validate_spec_matches_problem(self.spec, self)
        if self.held_out is not None:
            if not isinstance(self.held_out, HeldOutPartition):
                raise ValueError("held_out must be a HeldOutPartition or None")
            verify_prompt_material(self.held_out, self.prompt_material())
        if not isinstance(self.seed_pins, tuple) or not all(
            isinstance(pin, SeedPin) for pin in self.seed_pins
        ):
            raise ValueError("seed_pins must be a tuple of SeedPin values")
        if [pin.index for pin in self.seed_pins] != list(range(len(self.seed_pins))):
            raise ValueError("seed_pins must be contiguous from zero")

    def prompt_material(self) -> dict[str, object]:
        """Problem-sourced text that may reach a model prompt."""
        material: dict[str, object] = {"task_description": self.task_description}
        for name, text in self.context_files.items():
            material[f"context file {name!r}"] = text
        for index, workspace in enumerate(self.initial_workspaces):
            for rel, text in workspace.files.items():
                material[f"seed workspace {index} file {rel!r}"] = text
        if not self.initial_workspaces:
            for index, text in enumerate(self.initial_programs):
                material[f"seed program {index}"] = text
        return material

    def metric(self, name: str) -> Mapping[str, object]:
        for metric in self.metrics:
            if metric.get("name") == name:
                return metric
        raise KeyError(f"Unknown metric {name!r}")

    def metric_bounds(self, name: str) -> tuple[float, float]:
        metric = self.metric(name)
        raw = metric.get("bounds", [0.0, 1.0])
        return (float(raw[0]), float(raw[1]))

    def metric_direction(self, name: str) -> str:
        return str(self.metric(name).get("direction", "maximize"))

    def normalize_metric(self, name: str, value: float) -> float:
        lo, hi = self.metric_bounds(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("metric value must be a finite number")
        try:
            value = float(value)
        except OverflowError as exc:
            raise ValueError("metric value must be a finite number") from exc
        if not math.isfinite(value):
            raise ValueError("metric value must be a finite number")
        rng = hi - lo
        if rng == 0:
            return 0.5
        if self.metric_direction(name) == "minimize":
            normalized = (hi - value) / rng
        else:
            normalized = (value - lo) / rng
        return max(0.0, min(1.0, normalized))

    def fitness_from_metrics(self, metrics: dict) -> float:
        return self.normalize_metric(self.primary_metric, metrics[self.primary_metric])

    def scoring_policy(self) -> dict:
        """Record of how evaluator metrics become feasibility and fitness."""
        aggregation = self.fitness_aggregation
        return {
            "fitness_aggregation": (
                {"method": PRIMARY_FITNESS_METHOD, "metric": self.primary_metric}
                if aggregation is None
                else aggregation.to_record()
            ),
            "constraints": [constraint.to_record() for constraint in self.constraints],
        }

    def objective_schema(self) -> dict:
        return {
            "metrics": [_metric_schema_record(metric) for metric in self.metrics],
            "primary_metric": self.primary_metric,
            "primary_bounds": [self.primary_bounds[0], self.primary_bounds[1]],
            "metric_count": len(self.metrics),
        }

# --- Load-time security preflight -------------------------------------------
#
# ``load_problem`` runs this preflight right after the task description is read
# and before metrics, seeds, held-out evidence or context are parsed.  It fails
# closed with :class:`ProblemLoadError` when a problem directory could leak data
# across the public/held-out boundary or carry a live credential into prompts:
#
# * links (symlinks, Windows junctions and other reparse points) anywhere in
#   ``initial_programs/``, ``context/`` or ``held_out/``;
# * ``task_description.txt`` or ``context/`` text that names a ``held_out/``
#   path or a held-out file, or holds a credential literal the shared redaction
#   grammar (:data:`libreevolve.core.redaction.REDACTION_RULES`) would redact;
# * ``initial_programs/`` paths that ``normalize_candidate_path`` would reject
#   or rewrite.
#
# Diagnostics name the rule, the problem-relative path and, for text findings,
# the line.  A credential value is never echoed: only its rule id is reported.

_PREFLIGHT_LINK_ROOTS = ("initial_programs", CONTEXT_DIRNAME, HELD_OUT_DIRNAME)
_PREFLIGHT_TEXT_SUFFIXES_SKIPPED = frozenset({".pdf"})
_HELD_OUT_PATH_REFERENCE = re.compile(
    r"(?<![A-Za-z0-9_])" + re.escape(HELD_OUT_DIRNAME) + r"\s*[\\/]",
    re.IGNORECASE,
)


class ProblemLoadReason(str, Enum):
    """Machine-readable reason codes of :class:`ProblemLoadError`."""

    LINK = "problem_link"
    CREDENTIAL_LITERAL = "problem_credential_literal"  # pragma: allowlist secret
    HELD_OUT_REFERENCE = "problem_held_out_reference"
    NONCANONICAL_SEED_PATH = "problem_noncanonical_seed_path"
    UNREADABLE = "problem_unreadable"


class ProblemLoadError(ValueError):
    """A problem directory failed the load-time security preflight.

    ``reason`` is a :class:`ProblemLoadReason`; ``path`` is the offending
    problem-relative POSIX path (itself redacted); ``kind`` names the matched
    rule (for credentials, the redaction rule id, never the value); ``line`` is
    the 1-based line of a text finding, or ``None``.
    """

    def __init__(
        self,
        reason: ProblemLoadReason,
        path: str,
        message: str,
        *,
        kind: str | None = None,
        line: int | None = None,
    ) -> None:
        self.reason = ProblemLoadReason(reason)
        self.path = redact_sensitive_text(path)
        self.kind = kind
        self.line = line
        self.message = redact_sensitive_text(message)
        location = self.path if line is None else f"{self.path}:{line}"
        super().__init__(f"{self.reason.value}: {location}: {self.message}")

    def __repr__(self) -> str:
        return (
            f"ProblemLoadError(reason={self.reason.value!r}, path={self.path!r}, "
            f"kind={self.kind!r}, line={self.line!r})"
        )

    def __reduce__(self):  # keep pickling (multiprocessing) message-free
        return (
            _rebuild_problem_load_error,
            (self.reason.value, self.path, self.message, self.kind, self.line),
        )

    def to_record(self) -> dict[str, object]:
        return {
            "reason": self.reason.value,
            "path": self.path,
            "kind": self.kind,
            "line": self.line,
        }


def _rebuild_problem_load_error(
    reason: str, path: str, message: str, kind: str | None, line: int | None
) -> ProblemLoadError:
    return ProblemLoadError(
        ProblemLoadReason(reason), path, message, kind=kind, line=line
    )


def preflight_problem_security(problem_dir: str | Path, task_description: str) -> None:
    """Fail closed on links, held-out references, credentials and seed paths.

    Reads only directory listings, the given task description and ``context/``
    files; nothing is followed through a link and nothing is executed.
    """
    d = Path(problem_dir)
    held_out_files: list[str] = []
    for root_name in _PREFLIGHT_LINK_ROOTS:
        files = _preflight_walk(d, root_name)
        if root_name == HELD_OUT_DIRNAME:
            held_out_files = files
        elif root_name == "initial_programs":
            _preflight_seed_paths(files)
    references = _held_out_reference_patterns(held_out_files)
    _preflight_text("task_description.txt", task_description, references)
    context_root = d / CONTEXT_DIRNAME
    for rel in _preflight_walk(d, CONTEXT_DIRNAME):
        if PurePosixPath(rel).suffix.lower() in _PREFLIGHT_TEXT_SUFFIXES_SKIPPED:
            continue
        path = context_root / PurePosixPath(rel).relative_to(CONTEXT_DIRNAME)
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise ProblemLoadError(
                ProblemLoadReason.UNREADABLE,
                rel,
                f"context file could not be read ({type(exc).__name__})",
            ) from None
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue  # binary context is size/digest-checked by the context loader
        _preflight_text(rel, text, references)


def _preflight_walk(problem_dir: Path, root_name: str) -> list[str]:
    """Problem-relative POSIX paths of the files under ``root_name``.

    Every entry is link-checked with ``lstat`` semantics before the walk can
    descend into it, so a link is reported rather than traversed.
    """
    root = problem_dir / root_name
    if _is_link(root):
        raise ProblemLoadError(
            ProblemLoadReason.LINK, root_name, "directory must not be a link", kind="link"
        )
    try:
        if not root.is_dir():
            return []
    except OSError as exc:
        raise ProblemLoadError(
            ProblemLoadReason.UNREADABLE,
            root_name,
            f"directory could not be inspected ({type(exc).__name__})",
        ) from None

    def _walk_error(exc: OSError) -> None:
        failed = Path(exc.filename) if exc.filename else root
        raise ProblemLoadError(
            ProblemLoadReason.UNREADABLE,
            _preflight_rel(problem_dir, failed),
            f"directory could not be listed ({type(exc).__name__})",
        ) from None

    files: list[str] = []
    for current, dirnames, filenames in os.walk(root, onerror=_walk_error, followlinks=False):
        base = Path(current)
        for name in sorted([*dirnames, *filenames]):
            if _is_link(base / name):
                raise ProblemLoadError(
                    ProblemLoadReason.LINK,
                    _preflight_rel(problem_dir, base / name),
                    "links (symlinks, junctions, reparse points) are not supported",
                    kind="link",
                )
        dirnames.sort()
        files.extend(_preflight_rel(problem_dir, base / name) for name in sorted(filenames))
    return files


def _preflight_rel(problem_dir: Path, path: Path) -> str:
    try:
        return path.relative_to(problem_dir).as_posix()
    except ValueError:
        return path.name


def _preflight_seed_paths(files: list[str]) -> None:
    for rel in files:
        seed_rel = rel.split("/", 1)[1] if "/" in rel else rel
        if seed_rel in _SEED_POLICY_MANIFEST_NAMES or _is_reserved_seed_path(seed_rel):
            continue  # hidden and cache entries are skipped by the seed loader
        try:
            normalized = normalize_candidate_path(seed_rel)
        except ValueError:
            normalized = None
        if normalized != seed_rel:
            raise ProblemLoadError(
                ProblemLoadReason.NONCANONICAL_SEED_PATH,
                rel,
                "initial program path does not conform to normalize_candidate_path",
                kind="candidate_path",
            )


def _held_out_reference_patterns(held_out_files: list[str]) -> list[tuple[str, re.Pattern[str]]]:
    """Boundary-anchored patterns for each held-out relative path and file name."""
    names: dict[str, None] = {}
    for rel in held_out_files:
        inner = rel.split("/", 1)[1] if "/" in rel else rel
        names.setdefault(inner, None)
        names.setdefault(PurePosixPath(inner).name, None)
    patterns: list[tuple[str, re.Pattern[str]]] = []
    for name in sorted(names, key=lambda value: (-len(value), value)):
        if not name:
            continue
        escaped = re.escape(name).replace("/", r"[\\/]")
        patterns.append(
            (
                name,
                re.compile(
                    r"(?<![A-Za-z0-9_.\-])" + escaped + r"(?![A-Za-z0-9_\-]|\.[A-Za-z0-9])",
                    re.IGNORECASE,
                ),
            )
        )
    return patterns


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _preflight_text(
    rel: str, text: str, references: list[tuple[str, re.Pattern[str]]]
) -> None:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    match = _HELD_OUT_PATH_REFERENCE.search(text)
    if match is not None:
        raise ProblemLoadError(
            ProblemLoadReason.HELD_OUT_REFERENCE,
            rel,
            "text references a held_out/ path; held-out evidence must stay out of prompts",
            kind="held_out_path",
            line=_line_of(text, match.start()),
        )
    for name, pattern in references:
        match = pattern.search(text)
        if match is not None:
            raise ProblemLoadError(
                ProblemLoadReason.HELD_OUT_REFERENCE,
                rel,
                f"text names held-out file {name!r}; held-out evidence must stay out of prompts",
                kind="held_out_filename",
                line=_line_of(text, match.start()),
            )
    finding = _credential_finding(text)
    if finding is not None:
        rule_id, offset = finding
        raise ProblemLoadError(
            ProblemLoadReason.CREDENTIAL_LITERAL,
            rel,
            f"text holds an unredacted credential literal ({rule_id}); "
            "replace the value with [REDACTED]",
            kind=rule_id,
            line=_line_of(text, offset),
        )


def _credential_finding(text: str) -> tuple[str, int] | None:
    """First ``(rule_id, offset)`` the shared redaction grammar would rewrite.

    A match whose replacement equals the original (an already redacted
    ``api_key: [REDACTED]``) is not a finding, so redacted examples load.
    """
    found: tuple[int, str] | None = None
    for rule in REDACTION_RULES:
        for match in rule.pattern.finditer(text):
            replacement = rule.replacement
            rewritten = (
                replacement(match) if callable(replacement) else match.expand(replacement)
            )
            if rewritten != match.group(0):
                if found is None or match.start() < found[0]:
                    found = (match.start(), rule.id)
                break
    return None if found is None else (found[1], found[0])


def load_problem(problem_dir: str | Path) -> Problem:
    raw_dir = Path(problem_dir)
    if _is_link(raw_dir):
        raise ValueError(f"Problem directory links are not supported: {raw_dir}")
    # Windows junctions are reparse points that must not be traversed as
    # problem roots.  macOS commonly exposes temporary directories through
    # OS-managed aliases (for example /var -> /private/var); rejecting every
    # linked ancestor would make ordinary temporary problem paths unusable.
    if os.name == "nt":
        linked_ancestor = linked_existing_ancestor(raw_dir)
        if linked_ancestor is not None:
            raise ValueError(
                f"Problem directory links are not supported: {linked_ancestor}"
            )
    # Preserve the caller's absolute spelling.  Windows can expose the same
    # directory through an 8.3 alias and a long path; retaining that spelling
    # keeps diagnostics and Path-based access hooks referring to the caller's
    # path while link checks still reject the root before any read.
    d = raw_dir.absolute()
    if not d.is_dir():
        raise FileNotFoundError(f"Problem directory not found: {d}")
    task_path = d / "task_description.txt"
    _require_problem_file(task_path, "task_description.txt")
    task = _read_problem_text(task_path)
    if not task.strip():
        raise ValueError(f"{task_path} must contain a non-empty task description")
    # Fail closed on links, held-out references, credential literals and
    # non-canonical seed paths before any other problem file is parsed.
    preflight_problem_security(d, task)
    metrics_path = d / "metrics.yaml"
    _require_problem_file(metrics_path, "metrics.yaml")
    raw = _load_metrics_yaml(metrics_path)
    if not isinstance(raw, dict):
        raise ValueError(f"metrics.yaml in {d} must contain a top-level 'metrics' list")
    if not all(isinstance(key, str) for key in raw):
        raise ValueError(f"{metrics_path}: top-level metrics.yaml keys must be strings")
    unsupported_root = sorted(set(raw) - _METRICS_YAML_ROOT_FIELDS)
    if unsupported_root:
        raise ValueError(
            f"{metrics_path}: unsupported top-level metrics.yaml fields {unsupported_root}"
        )
    if "metrics" not in raw:
        raise ValueError(f"metrics.yaml in {d} must contain a top-level 'metrics' list")
    metrics: list[dict] = raw["metrics"]
    if not isinstance(metrics, list) or not metrics:
        raise ValueError(f"metrics.yaml in {d}: 'metrics' must be a non-empty list")
    metrics, primary_metric, primary_bounds = _normalize_metric_schema(metrics, d)
    # Fail closed on the scoring policy before any seed or evaluator is read.
    constraints = parse_constraints(raw.get("constraints"), metrics, d)
    fitness_aggregation = parse_fitness_aggregation(
        raw.get("fitness_aggregation"), metrics, primary_metric, d
    )
    abstraction_spec = _load_abstraction_spec(d)
    validate_path = d / "validate.py"
    problem_config = _problem_config_mapping(d)
    eval_stages = None if problem_config is None else problem_config.get("eval_stages")
    validate_script_present = _problem_file_exists_or_is_invalid(validate_path)
    if validate_script_present:
        _require_problem_file(validate_path, "validate.py")
    elif not _eval_stages_are_embedded_only(eval_stages):
        _require_problem_file(validate_path, "validate.py")
    # Fail closed on the typed task/evaluator/stage/objective schema while the
    # problem is loaded: no configuration is built and no model is called first.
    spec = _build_problem_spec(
        d,
        task=task,
        metrics=metrics,
        primary_metric=primary_metric,
        validate_script_present=validate_script_present,
        eval_stages=eval_stages,
    )
    language_runners, build_systems = _load_candidate_runner_declarations(
        d, problem_config
    )
    # Hash held-out evidence before any seed is read so a leak fails closed.
    held_out = discover_held_out_partition(d)
    seed_dir = d / "initial_programs"
    workspaces, seed_sources, seed_skipped, seed_policy, seed_pins = (
        _load_initial_workspaces(seed_dir)
    )
    verify_seed_workspaces(held_out, seed_dir, workspaces)
    seeds = [workspace.code for workspace in workspaces]
    if not seeds:
        detail = _seed_skipped_error_detail(seed_skipped)
        raise ValueError(
            f"No seed programs (*.py) or configured seed workspaces found in "
            f"{seed_dir}{detail}"
        )
    # Context is read after held-out discovery so copies of held-out evidence
    # are rejected before any of it can reach a prompt.
    context_files, context_sources, context_policy = load_context_files(
        d, held_out=held_out, task_description=task
    )
    problem = Problem(name=d.name, task_description=task, metrics=metrics,
                   primary_metric=primary_metric,
                   primary_bounds=primary_bounds,
                   validate_path=validate_path, initial_programs=seeds,
                   problem_dir=d, context_files=context_files,
                   context_sources=context_sources,
                   context_policy=context_policy,
                   initial_workspaces=workspaces,
                   initial_workspace_sources=seed_sources,
                   initial_workspace_skipped=seed_skipped,
                   initial_workspace_policy=seed_policy,
                   spec=spec,
                   held_out=held_out,
                   seed_pins=seed_pins,
                   constraints=constraints,
                   fitness_aggregation=fitness_aggregation,
                   candidate_language_runners=language_runners,
                   candidate_build_systems=build_systems,
                   abstraction_spec=abstraction_spec,
                   )
    if abstraction_spec is not None:
        try:
            bind_problem_seeds(abstraction_spec, problem)
        except (ValueError, TypeError) as exc:
            detail = redact_sensitive_text(str(exc))[:512]
            raise ValueError(f"abstraction.yaml: seed binding failed: {detail}") from None
    return problem


def _load_abstraction_spec(problem_dir: Path) -> CandidateAbstractionSpec | None:
    path = problem_dir / "abstraction.yaml"
    if not _problem_file_exists_or_is_invalid(path):
        return None
    _require_problem_file(path, "abstraction.yaml")
    text = _read_problem_text(path)
    try:
        raw = safe_load_unique(text)
    except yaml.YAMLError as exc:
        raise ValueError(
            f"abstraction.yaml: invalid YAML: {redacted_yaml_error(exc)[:512]}"
        ) from None
    try:
        return CandidateAbstractionSpec.from_mapping(raw)
    except (ValueError, TypeError) as exc:
        detail = redact_sensitive_text(str(exc))[:512]
        raise ValueError(f"abstraction.yaml: invalid declaration: {detail}") from None


def _build_problem_spec(
    problem_dir: Path,
    *,
    task: str,
    metrics: list[dict],
    primary_metric: str,
    validate_script_present: bool,
    eval_stages: object,
) -> ProblemSpec:
    if eval_stages is not None and not isinstance(eval_stages, list):
        raise ValueError(
            f"{problem_dir / 'config.yaml'}: eval_stages must be a list of mappings"
        )
    try:
        return ProblemSpec.from_records(
            task=task,
            metrics=metrics,
            primary_metric=primary_metric,
            validate_script_present=validate_script_present,
            eval_stages=eval_stages,
        )
    except ValueError as exc:
        raise ValueError(
            f"{problem_dir}: invalid problem spec: {redact_sensitive_text(str(exc))}"
        ) from exc


def _validate_spec_matches_problem(spec: object, problem: Problem) -> None:
    if not isinstance(spec, ProblemSpec):
        raise ValueError("spec must be a ProblemSpec")
    if spec.primary_objective != problem.primary_metric:
        raise ValueError("spec primary objective must match the problem primary metric")
    expected = [
        (
            str(metric["name"]),
            str(metric["direction"]),
            tuple(float(bound) for bound in metric["bounds"]),  # type: ignore[union-attr]
            str(metric["source"]),
            float(metric["weight"]),  # type: ignore[arg-type]
        )
        for metric in problem.metrics
    ]
    actual = [
        (
            objective.name,
            objective.direction,
            objective.bounds,
            objective.source,
            objective.weight,
        )
        for objective in spec.objectives
    ]
    if actual != expected:
        raise ValueError("spec objectives must match the problem metric schema")
    if spec.task != problem.task_description:
        raise ValueError("spec task must match the problem task description")
    # load_problem binds runner stages with core.candidate_runner first; this
    # keeps a directly constructed Problem from carrying a runner stage whose
    # declaration it does not hold.
    languages = {
        str(item.get("language")) for item in problem.candidate_language_runners
    }
    builds = {str(item.get("name")) for item in problem.candidate_build_systems}
    for stage in spec.candidate_runner_stages:
        if stage.language_runner not in languages:
            raise ValueError(
                f"spec {stage.label}.language_runner {stage.language_runner!r} "
                "is not a declared candidate language runner"
            )
        if stage.build_system is not None and stage.build_system not in builds:
            raise ValueError(
                f"spec {stage.label}.build_system {stage.build_system!r} "
                "is not a declared candidate build system"
            )


def _normalize_metric_schema(
    metrics: object,
    problem_dir: Path,
    *,
    primary_metric: str | None = None,
) -> tuple[list[dict], str, tuple[float, float]]:
    if not isinstance(metrics, list) or not metrics:
        raise ValueError(f"metrics.yaml in {problem_dir}: 'metrics' must be a non-empty list")
    normalized: list[dict] = []
    names: set[str] = set()
    primary_names: list[str] = []
    for index, metric in enumerate(metrics):
        if not isinstance(metric, dict):
            raise ValueError(
                f"metrics.yaml in {problem_dir}: metric #{index + 1} must be a mapping"
            )
        if not all(isinstance(key, str) for key in metric):
            raise ValueError(
                f"metrics.yaml in {problem_dir}: metric #{index + 1} keys must be strings"
            )
        unsupported = sorted(
            set(metric) - {"name", "direction", "primary", "bounds", "source", "weight"}
        )
        if unsupported:
            raise ValueError(
                f"metrics.yaml in {problem_dir}: metric #{index + 1} has unsupported "
                f"fields {unsupported}"
            )
        name = metric.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(
                f"metrics.yaml in {problem_dir}: metric #{index + 1} needs a non-empty name"
            )
        if any(unicodedata.category(char) == "Cf" for char in name):
            raise ValueError(
                f"metrics.yaml in {problem_dir}: metric {name!r} uses unsafe Unicode format controls"
            )
        if _METRIC_NAME_RE.fullmatch(name) is None:
            raise ValueError(
                f"metrics.yaml in {problem_dir}: metric {name!r} must be a safe metric name"
            )
        if name in names:
            raise ValueError(f"metrics.yaml in {problem_dir}: duplicate metric name {name!r}")
        if name == "is_valid":
            raise ValueError(
                f"metrics.yaml in {problem_dir}: 'is_valid' is reserved for evaluator validity"
            )
        names.add(name)

        direction = metric.get("direction", "maximize")
        if direction not in {"maximize", "minimize"}:
            raise ValueError(
                f"metrics.yaml in {problem_dir}: metric {name!r} direction must be "
                "'maximize' or 'minimize'"
            )

        primary_value = metric.get("primary", False)
        if not isinstance(primary_value, bool):
            raise ValueError(
                f"metrics.yaml in {problem_dir}: metric {name!r} primary must be boolean"
            )
        if primary_value:
            primary_names.append(name)

        source = metric.get("source", "evaluator")
        if source not in {"evaluator", "final_fitness"}:
            raise ValueError(
                f"metrics.yaml in {problem_dir}: metric {name!r} source must be "
                "'evaluator' or 'final_fitness'"
            )
        if primary_value and source != "evaluator":
            raise ValueError(
                f"metrics.yaml in {problem_dir}: metric {name!r} primary metric "
                "must use source 'evaluator'"
            )

        raw_weight = metric.get("weight", 1.0)
        if isinstance(raw_weight, bool) or not isinstance(raw_weight, (int, float)):
            raise ValueError(
                f"metrics.yaml in {problem_dir}: metric {name!r} weight must be "
                "a finite non-negative number"
            )
        weight = float(raw_weight)
        if not math.isfinite(weight) or weight < 0.0:
            raise ValueError(
                f"metrics.yaml in {problem_dir}: metric {name!r} weight must be "
                "a finite non-negative number"
            )

        raw_bounds = metric.get("bounds", [0.0, 1.0])
        if not isinstance(raw_bounds, (list, tuple)) or len(raw_bounds) != 2:
            raise ValueError(f"Metric {name!r} bounds must be [lo, hi], got {raw_bounds}")
        if isinstance(raw_bounds[0], bool) or isinstance(raw_bounds[1], bool):
            raise ValueError(
                f"Metric {name!r} bounds must be numeric [lo, hi], got {raw_bounds}"
            )
        try:
            bounds = (float(raw_bounds[0]), float(raw_bounds[1]))
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"Metric {name!r} bounds must be numeric [lo, hi], got {raw_bounds}"
            ) from exc
        if not all(math.isfinite(value) for value in bounds):
            raise ValueError(f"Metric {name!r} bounds must be finite, got {raw_bounds}")
        if bounds[0] >= bounds[1]:
            raise ValueError(
                f"Metric {name!r} bounds must be strictly increasing [lo, hi], "
                f"got {raw_bounds}"
            )

        normalized_metric = dict(metric)
        normalized_metric["name"] = name
        normalized_metric["direction"] = direction
        normalized_metric["bounds"] = [bounds[0], bounds[1]]
        normalized_metric["source"] = source
        normalized_metric["weight"] = weight
        normalized.append(normalized_metric)

    if len(primary_names) > 1:
        raise ValueError(f"metrics.yaml in {problem_dir}: only one metric can be primary")
    if primary_metric is not None:
        if not isinstance(primary_metric, str) or primary_metric not in names:
            raise ValueError(
                f"metrics.yaml in {problem_dir}: primary_metric must reference a declared metric"
            )
        if primary_names and primary_names[0] != primary_metric:
            raise ValueError(
                f"metrics.yaml in {problem_dir}: primary_metric {primary_metric!r} "
                f"conflicts with primary metric {primary_names[0]!r}"
            )
        effective_primary = primary_metric
    else:
        effective_primary = primary_names[0] if primary_names else normalized[0]["name"]
    for metric in normalized:
        metric["primary"] = metric["name"] == effective_primary
        if metric["primary"] and metric["source"] != "evaluator":
            raise ValueError(
                f"metrics.yaml in {problem_dir}: primary metric {metric['name']!r} "
                "must use source 'evaluator'"
            )
    primary_bounds = next(
        (tuple(metric["bounds"]) for metric in normalized if metric["name"] == effective_primary),
        None,
    )
    if primary_bounds is None:
        raise ValueError(
            f"metrics.yaml in {problem_dir}: primary_metric must reference a declared metric"
        )
    return normalized, effective_primary, (float(primary_bounds[0]), float(primary_bounds[1]))


def _freeze_metric_schema(metrics: list[dict]) -> tuple[Mapping[str, object], ...]:
    frozen: list[Mapping[str, object]] = []
    for metric in metrics:
        record = dict(metric)
        bounds = record.get("bounds")
        if isinstance(bounds, list):
            record["bounds"] = tuple(bounds)
        frozen.append(MappingProxyType(record))
    return tuple(frozen)


def _metric_schema_record(metric: Mapping[str, object]) -> dict:
    record = dict(metric)
    bounds = record.get("bounds")
    if isinstance(bounds, tuple):
        record["bounds"] = list(bounds)
    return record


def _validate_direct_primary_bounds(value: object, expected: tuple[float, float]) -> None:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError("primary_bounds must be numeric finite [lo, hi]")
    normalized: list[float] = []
    for bound in value:
        if isinstance(bound, bool) or not isinstance(bound, (int, float)):
            raise ValueError("primary_bounds must be numeric finite [lo, hi]")
        number = float(bound)
        if not math.isfinite(number):
            raise ValueError("primary_bounds must be numeric finite [lo, hi]")
        normalized.append(number)
    if normalized[0] >= normalized[1]:
        raise ValueError("primary_bounds must be strictly increasing [lo, hi]")
    if (normalized[0], normalized[1]) != expected:
        raise ValueError("primary_bounds must match declared primary metric bounds")


def _load_metrics_yaml(path: Path) -> object:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(
            f"{path}: metrics.yaml could not be read: {redact_sensitive_text(str(exc))}"
        ) from exc
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path}: metrics.yaml must be valid UTF-8") from exc
    try:
        return safe_load_unique(text)
    except yaml.YAMLError as exc:
        raise ValueError(
            f"{path}: invalid metrics.yaml YAML: {redacted_yaml_error(exc)}"
        ) from exc


def _problem_file_exists_or_is_invalid(path: Path) -> bool:
    if _is_link(path):
        return True
    try:
        return path.exists()
    except OSError:
        return True


def _load_candidate_runner_declarations(
    problem_dir: Path, raw: Mapping[str, object] | None
) -> tuple[list[dict], list[dict]]:
    """Normalize config.yaml ``candidate_runner`` declarations and stage bindings.

    The checks are ``core.candidate_runner``'s own, so a problem that loads here
    is accepted by :class:`~libreevolve.core.config.Config` as well.  Stage
    bindings are checked on a copy: the problem's raw ``eval_stages`` stay as
    written for the configuration loader.
    """
    if raw is None:
        return [], []
    stages = raw.get("eval_stages")
    network_policy = raw.get("validator_network_policy", "host")
    try:
        language_runners = normalize_language_runners(raw.get("candidate_language_runners"))
        build_systems = normalize_build_systems(raw.get("candidate_build_systems"))
        validate_stage_bindings(
            copy.deepcopy(stages),
            language_runners,
            build_systems,
            validator_network_policy=(
                network_policy if isinstance(network_policy, str) else repr(network_policy)
            ),
        )
    except CandidateRunnerConfigError as exc:
        raise CandidateRunnerConfigError(
            f"{problem_dir / 'config.yaml'}: {redact_sensitive_text(str(exc))}"
        ) from exc
    return language_runners, build_systems


def _problem_config_mapping(problem_dir: Path) -> dict | None:
    """The parsed problem config.yaml mapping, or None when absent or unreadable."""
    path = problem_dir / "config.yaml"
    if _is_link(path):
        return None
    try:
        if not path.exists() or not path.is_file():
            return None
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        raw = safe_load_unique(text) if text.strip() else {}
    except yaml.YAMLError:
        return None
    if not isinstance(raw, dict) or not all(isinstance(key, str) for key in raw):
        return None
    return raw


def _eval_stages_are_embedded_only(stages: object) -> bool:
    if not isinstance(stages, list) or not stages:
        return False
    for stage in stages:
        if (
            not isinstance(stage, dict)
            or not all(isinstance(key, str) for key in stage)
            or stage.get("mode") != "embedded_evaluate"
        ):
            return False
    return True


def _require_problem_file(path: Path, label: str) -> None:
    if _is_link(path):
        raise ValueError(f"{path}: {label} links are not supported")
    try:
        exists = path.exists()
        is_file = path.is_file() if exists else False
    except OSError as exc:
        raise ValueError(
            f"{path}: {label} could not be inspected: "
            f"{redact_sensitive_text(str(exc))}"
        ) from exc
    if not exists:
        raise FileNotFoundError(f"{label} not found in {path.parent}")
    if not is_file:
        raise ValueError(f"{path}: {label} must be a regular file")


def _load_initial_workspaces(
    seed_dir: Path,
) -> tuple[list[CandidateWorkspace], list[dict], list[dict], dict, tuple[SeedPin, ...]]:
    """Read the seed workspaces, pin each digest once and verify declarations.

    The returned :class:`SeedPin` tuple is the single digest computation over
    the seed bytes: declared ``seed_digests`` are checked against it here, and
    strict seed validation in ``evolve`` compares later workspaces against it.
    """
    if _is_link(seed_dir):
        raise ValueError(f"Seed root links are not supported: {seed_dir}")
    if not seed_dir.is_dir():
        return [], [], [], _seed_workspace_policy(None), ()
    workspaces: list[CandidateWorkspace] = []
    sources: list[dict] = []
    skipped: list[dict] = []
    seed_policy = _load_seed_workspace_policy(seed_dir)
    try:
        seed_entries = sorted(seed_dir.iterdir())
    except OSError as exc:
        raise ValueError(
            f"{seed_dir}: initial_programs could not be listed: "
            f"{redact_sensitive_text(str(exc))}"
        ) from exc
    for path in seed_entries:
        if path.name in _SEED_POLICY_MANIFEST_NAMES:
            continue
        rel_path = path.relative_to(seed_dir).as_posix()
        if _seed_path_excluded(rel_path, seed_policy):
            skipped.append(
                _seed_skipped_record(
                    seed_dir,
                    path,
                    "seed_policy_excluded",
                    entry_type=_seed_entry_type(path),
                )
            )
            continue
        if _is_ignored_seed_component(path.name) and not _seed_path_included(rel_path, seed_policy):
            skipped.append(
                _seed_skipped_record(
                    seed_dir,
                    path,
                    _ignored_seed_reason(path.name, top_level=True),
                    entry_type=_seed_entry_type(path),
                )
            )
            continue
        if _is_link(path):
            raise ValueError(f"Seed path links are not supported: {path}")
        if path.is_file() and path.suffix == ".py":
            code = _read_problem_text(path)
            _validate_seed_evolve_blocks(path, code)
            allowed_reserved_paths = (
                frozenset({path.name})
                if _is_reserved_seed_path(path.name)
                else frozenset()
            )
            workspace = CandidateWorkspace(
                {path.name: code},
                path.name,
                allowed_reserved_paths=allowed_reserved_paths,
            )
            workspaces.append(workspace)
            sources.append(
                _seed_source_record(
                    seed_dir,
                    path,
                    len(workspaces) - 1,
                    "file",
                    workspace,
                )
            )
        elif path.is_dir():
            files: dict[str, str] = {}
            static_files: list[dict[str, str | int]] = []
            allowed_reserved_paths: set[str] = set()
            skipped_before = len(skipped)
            for child in sorted(path.rglob("*")):
                rel_parts = child.relative_to(path).parts
                child_rel_to_seed = child.relative_to(seed_dir).as_posix()
                if _seed_path_excluded(child_rel_to_seed, seed_policy):
                    skipped.append(
                        _seed_skipped_record(
                            seed_dir,
                            child,
                            "seed_policy_excluded",
                            entry_type=_seed_entry_type(child),
                        )
                    )
                    continue
                if (
                    any(_is_ignored_seed_component(part) for part in rel_parts)
                    and not _seed_path_included(child_rel_to_seed, seed_policy)
                ):
                    skipped.append(
                        _seed_skipped_record(
                            seed_dir,
                            child,
                            _ignored_seed_reason(next(
                                part for part in rel_parts if _is_ignored_seed_component(part)
                            )),
                            entry_type=_seed_entry_type(child),
                        )
                    )
                    continue
                if _is_link(child):
                    raise ValueError(f"Seed workspace links are not supported: {child}")
                if not child.is_file():
                    continue
                rel = child.relative_to(path).as_posix()
                content = _read_seed_workspace_text(
                    seed_dir,
                    child,
                    skipped,
                    static_files=static_files,
                    static_base=path,
                )
                if content is None:
                    continue
                _validate_seed_evolve_blocks(child, content)
                files[rel] = content
                if _is_reserved_seed_path(rel):
                    allowed_reserved_paths.add(rel)
            if files:
                preferred = _seed_workspace_primary_file(
                    files,
                    configured=seed_policy.get("primary_file"),
                )
                if preferred is None:
                    skipped.append(
                        _seed_skipped_record(
                            seed_dir,
                            path,
                            "no_python_seed_primary",
                            entry_type="directory",
                            file_count=len(files),
                        )
                    )
                    continue
                workspace = CandidateWorkspace(
                    files,
                    preferred,
                    allowed_reserved_paths=frozenset(allowed_reserved_paths),
                    static_files=static_files,
                )
                workspaces.append(workspace)
                sources.append(
                    _seed_source_record(
                        seed_dir,
                        path,
                        len(workspaces) - 1,
                        "directory",
                        workspace,
                    )
                )
            else:
                reason = (
                    "all_seed_workspace_files_skipped"
                    if len(skipped) > skipped_before
                    else "empty_seed_workspace"
                )
                skipped.append(
                    _seed_skipped_record(
                        seed_dir,
                        path,
                        reason,
                        entry_type="directory",
                        skipped_file_count=len(skipped) - skipped_before,
                    )
                )
        elif path.is_file():
            skipped.append(
                _seed_skipped_record(
                    seed_dir,
                    path,
                    "unsupported_top_level_seed_file",
                    entry_type="file",
                    source_type=path.suffix.lstrip(".") or "none",
                )
            )
    seed_pins = pin_seed_workspaces(workspaces)
    _verify_seed_digests(seed_dir, seed_policy, seed_pins, sources)
    return workspaces, sources, skipped, seed_policy, seed_pins


def _load_seed_workspace_policy(seed_dir: Path) -> dict:
    policy_paths = [
        seed_dir / name
        for name in _SEED_POLICY_MANIFEST_NAMES
        if (seed_dir / name).exists() or (seed_dir / name).is_symlink()
    ]
    if not policy_paths:
        return _seed_workspace_policy(None)
    if len(policy_paths) > 1:
        names = [path.name for path in policy_paths]
        raise ValueError(f"{seed_dir}: only one seed policy file is allowed, found {names}")
    policy_path = policy_paths[0]
    if _is_link(policy_path):
        raise ValueError(f"{policy_path}: seed policy links are not supported")
    text = _read_problem_text(policy_path)
    try:
        raw = safe_load_unique(text) if text.strip() else {}
    except yaml.YAMLError as exc:
        raise ValueError(
            f"{policy_path}: invalid seed policy YAML: {redacted_yaml_error(exc)}"
        ) from exc
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError(f"{policy_path}: seed policy must be a mapping")
    if not all(isinstance(key, str) for key in raw):
        raise ValueError(f"{policy_path}: seed policy keys must be strings")
    unsupported = sorted(set(raw) - _SEED_POLICY_FIELDS)
    if unsupported:
        raise ValueError(f"{policy_path}: unsupported seed policy fields {unsupported}")
    include = _seed_policy_pattern_list(policy_path, raw.get("include", []), "include")
    exclude = _seed_policy_pattern_list(policy_path, raw.get("exclude", []), "exclude")
    primary_file = _seed_policy_primary_file(policy_path, raw.get("primary_file"))
    seed_digests = _seed_policy_digests(policy_path, raw.get("seed_digests"))
    require_seed_digests = raw.get("require_seed_digests", False)
    if type(require_seed_digests) is not bool:
        raise ValueError(f"{policy_path}: seed policy require_seed_digests must be true or false")
    return _seed_workspace_policy(
        policy_path.name,
        include=include,
        exclude=exclude,
        primary_file=primary_file,
        seed_digests=seed_digests,
        require_seed_digests=require_seed_digests,
    )


def _seed_workspace_policy(
    source: str | None,
    *,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
    primary_file: str | None = None,
    seed_digests: dict[str, str] | None = None,
    require_seed_digests: bool = False,
) -> dict:
    policy = {
        "policy": "skip_reserved_seed_paths_by_default",
        "reserved_components": ["dot-prefixed", "__pycache__"],
        "source": source,
        "include": list(include or []),
        "exclude": list(exclude or []),
        "exclude_precedence": True,
    }
    if primary_file is not None:
        policy["primary_file"] = primary_file
    if seed_digests:
        policy["seed_digests"] = dict(sorted(seed_digests.items()))
    if require_seed_digests:
        policy["require_seed_digests"] = True
    return policy


def _seed_policy_digests(path: Path, value: object) -> dict[str, str]:
    """Validate ``seed_digests``: top-level seed entry name -> workspace SHA-256."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{path}: seed policy seed_digests must be a mapping of seed names to digests")
    digests: dict[str, str] = {}
    for index, (name, digest) in enumerate(value.items()):
        if (
            not isinstance(name, str)
            or not name
            or name in {".", ".."}
            or "/" in name
            or "\\" in name
            or name in _SEED_POLICY_MANIFEST_NAMES
            or unicodedata.normalize("NFC", name) != name
            or any(ord(char) < 32 or ord(char) == 127 for char in name)
            or redact_sensitive_text(name) != name
        ):
            raise ValueError(
                f"{path}: seed policy seed_digests key {index} must be a top-level "
                "initial_programs entry name"
            )
        try:
            # ArtifactIdentity accepts only 64 lowercase hex characters.
            ArtifactIdentity(f"seed-{index}", digest, ConstructorRole.RAW)
        except ValueError as exc:
            raise ValueError(
                f"{path}: seed policy seed_digests[{name!r}] must be a lowercase "
                "SHA-256 hex digest"
            ) from exc
        digests[name] = digest
    return digests


def _verify_seed_digests(
    seed_dir: Path,
    policy: dict,
    seed_pins: Sequence[SeedPin],
    sources: list[dict],
) -> None:
    """Check declared seed digests against the pins of the seeds just read.

    Each digest is the canonical ``workspace_sha256`` of the seed workspace
    (see :func:`libreevolve.problems.abstractions.workspace_sha256`), which is
    exactly the digest each :class:`SeedPin` already holds, so the seed bytes
    are hashed once for both checks. A match says the seed content is unchanged
    since it was declared; it says nothing about whether the seed is valid for
    the evaluator. A mismatch stays a load-time :class:`SeedDigestError`: the
    problem never loads, so no run, seed evaluation or model call starts and no
    :class:`SeedValidationCode` is assigned.
    """
    declared: dict[str, str] = dict(policy.get("seed_digests", {}))
    required = bool(policy.get("require_seed_digests", False))
    if not declared and not required:
        return
    policy_name = policy.get("source") or "seed policy"
    seen: set[str] = set()
    if len(seed_pins) != len(sources):
        raise ValueError("every loaded seed needs exactly one pin and one source record")
    for pin, source in zip(seed_pins, sources):
        entry = PurePosixPath(source["seed_source_path"]).relative_to(seed_dir.name).as_posix()
        source["seed_sha256"] = pin.sha256
        expected = declared.get(entry)
        if expected is None:
            if required:
                raise SeedDigestError(
                    SeedDigestFailure.UNDECLARED,
                    entry,
                    f"{seed_dir}: seed {entry!r} has no declared digest in {policy_name} "
                    "and require_seed_digests is true",
                )
            source["seed_digest_status"] = "undeclared"
            continue
        seen.add(entry)
        # ``expected`` was already validated as an ArtifactIdentity digest when
        # the policy was parsed; compare it with the pin rather than rehashing.
        if pin.sha256 != expected:
            raise SeedDigestError(
                SeedDigestFailure.MISMATCH,
                entry,
                f"{seed_dir}: seed {entry!r} digest {pin.sha256} does not match "
                f"the digest declared in {policy_name}",
            )
        source["seed_digest_status"] = "verified"
    missing = sorted(set(declared) - seen)
    if missing:
        raise SeedDigestError(
            SeedDigestFailure.SEED_MISSING,
            missing[0],
            f"{seed_dir}: {policy_name} declares digests for seeds that were not "
            f"loaded: {missing}",
        )


def _seed_policy_primary_file(path: Path, value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f"{path}: seed policy primary_file must be a non-empty path")
    try:
        return normalize_candidate_path(value)
    except ValueError as exc:
        raise ValueError(
            f"{path}: seed policy primary_file must be a safe candidate path: {exc}"
        ) from exc


def _seed_policy_pattern_list(path: Path, value: object, field_name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{path}: seed policy {field_name} must be a list of path patterns")
    return [
        _normalize_seed_policy_pattern(path, pattern, field_name, index)
        for index, pattern in enumerate(value)
    ]


def _normalize_seed_policy_pattern(
    path: Path,
    pattern: str,
    field_name: str,
    index: int,
) -> str:
    label = f"{field_name}[{index}]"
    raw = pattern.replace("\\", "/")
    if not raw or raw.startswith("/") or redact_sensitive_text(raw) != raw:
        raise ValueError(f"{path}: seed policy {label} must be a safe relative pattern")
    normalized = unicodedata.normalize("NFC", raw)
    if unicodedata.normalize("NFKC", normalized) != normalized:
        raise ValueError(f"{path}: seed policy {label} must be compatibility-normalized")
    parts = [part for part in normalized.split("/") if part]
    if not parts or len(parts) != len(normalized.split("/")):
        raise ValueError(f"{path}: seed policy {label} must be a safe relative pattern")
    if any(part in {".", ".."} for part in parts):
        raise ValueError(f"{path}: seed policy {label} must not contain dot traversal")
    if any(
        any(ord(char) < 32 or ord(char) == 127 for char in part)
        or any(unicodedata.category(char) in {"Cf", "Cs"} for char in part)
        for part in parts
    ):
        raise ValueError(f"{path}: seed policy {label} contains unsafe characters")
    return "/".join(parts)


def _seed_path_excluded(rel_path: str, policy: dict) -> bool:
    return _matches_any(rel_path, policy.get("exclude", []))


def _seed_path_included(rel_path: str, policy: dict) -> bool:
    include = policy.get("include", [])
    if not _is_reserved_seed_path(rel_path):
        return _matches_any(rel_path, include)
    return any(
        _matches(rel_path, pattern) and _seed_policy_pattern_has_reserved_component(pattern)
        for pattern in include
    )


def _matches_any(rel_path: str, patterns: list[str]) -> bool:
    return any(_matches(rel_path, pattern) for pattern in patterns)


def _matches(rel_path: str, pattern: str) -> bool:
    path_parts = [part for part in unicodedata.normalize("NFC", rel_path).split("/") if part]
    pattern_parts = [part for part in unicodedata.normalize("NFC", pattern).split("/") if part]
    return _matches_path_parts(path_parts, pattern_parts)


def _matches_path_parts(path_parts: list[str], pattern_parts: list[str]) -> bool:
    if not pattern_parts:
        return not path_parts
    pattern_head = pattern_parts[0]
    if pattern_head == "**":
        if len(pattern_parts) == 1:
            return True
        return any(
            _matches_path_parts(path_parts[index:], pattern_parts[1:])
            for index in range(len(path_parts) + 1)
        )
    if not path_parts:
        return False
    return fnmatch.fnmatchcase(path_parts[0], pattern_head) and _matches_path_parts(
        path_parts[1:],
        pattern_parts[1:],
    )


def _is_reserved_seed_path(rel_path: str) -> bool:
    return any(_is_ignored_seed_component(part) for part in rel_path.split("/"))


def _seed_policy_pattern_has_reserved_component(pattern: str) -> bool:
    return any(_is_ignored_seed_component(part) for part in pattern.split("/"))


def _is_ignored_seed_component(part: str) -> bool:
    return part.startswith(".") or part == "__pycache__"


def _ignored_seed_reason(part: str, *, top_level: bool = False) -> str:
    if part == "__pycache__":
        return "top_level_seed_cache" if top_level else "seed_workspace_cache_path"
    return "top_level_hidden_seed_entry" if top_level else "hidden_seed_workspace_path"


def _seed_workspace_primary_file(
    files: dict[str, str],
    *,
    configured: object = None,
) -> str | None:
    if configured is not None:
        if not isinstance(configured, str) or configured not in files:
            raise ValueError(
                "Configured seed workspace primary_file is not present in every "
                f"seed directory: {configured!r}"
            )
        return configured
    return next(
        (p for p in ("main.py", "seed.py") if p in files),
        next((p for p in sorted(files) if p.endswith(".py")), None),
    )


def _seed_entry_type(path: Path) -> str:
    if path.is_dir():
        return "directory"
    if path.is_file():
        return "file"
    return "other"


def _seed_skipped_record(
    seed_dir: Path,
    path: Path,
    reason: str,
    *,
    entry_type: str,
    source_type: str | None = None,
    skipped_file_count: int | None = None,
    file_count: int | None = None,
    byte_count: int | None = None,
    sha256: str | None = None,
    hash_scope: str | None = None,
) -> dict:
    raw_path = path.relative_to(seed_dir.parent).as_posix()
    display_path = redact_sensitive_text(raw_path)
    record = {
        "seed_source_path": display_path,
        "reason": reason,
        "entry_type": entry_type,
    }
    if display_path != raw_path:
        record["seed_source_path_hash"] = hashlib.sha256(
            raw_path.encode("utf-8")
        ).hexdigest()
        record["seed_source_path_redacted"] = True
    if source_type is not None:
        record["source_type"] = source_type
    if skipped_file_count is not None:
        record["skipped_file_count"] = skipped_file_count
    if file_count is not None:
        record["file_count"] = file_count
    if byte_count is not None:
        record["bytes"] = byte_count
    if sha256 is not None:
        record["sha256"] = sha256
    if hash_scope is not None:
        record["hash_scope"] = hash_scope
    return record


def _seed_skipped_error_detail(skipped: list[dict]) -> str:
    if not skipped:
        return ""
    previews = [
        f"{record.get('seed_source_path', '<unknown>')}:{record.get('reason', 'skipped')}"
        for record in skipped[:5]
    ]
    omitted = len(skipped) - len(previews)
    suffix = f"; omitted={omitted}" if omitted > 0 else ""
    return f"; skipped seed entries: {', '.join(previews)}{suffix}"


def _seed_source_record(
    seed_dir: Path,
    source_path: Path,
    index: int,
    kind: str,
    workspace: CandidateWorkspace,
) -> dict:
    seed_source_path = _seed_source_label(seed_dir, source_path)
    record = {
        "seed_index": index,
        "seed_source_path": seed_source_path,
        "seed_source_kind": kind,
        "primary_file": workspace.primary_file,
        "file_count": len(workspace.files),
        "files": sorted(workspace.files),
    }
    if workspace.allowed_reserved_paths:
        record["allowed_reserved_paths"] = sorted(workspace.allowed_reserved_paths)
    if workspace.static_files:
        record["static_file_count"] = len(workspace.static_files)
        record["static_files"] = sorted(item["path"] for item in workspace.static_files)
    return record


def _seed_source_label(seed_dir: Path, source_path: Path) -> str:
    label = source_path.relative_to(seed_dir.parent).as_posix()
    if redact_sensitive_text(label) != label:
        raise ValueError("Seed source path must not contain secret-like text")
    return label


def _read_problem_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(
            f"{path}: could not be read: {redact_sensitive_text(str(exc))}"
        ) from exc
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path}: must be valid UTF-8") from exc


def _read_seed_workspace_text(
    seed_dir: Path,
    path: Path,
    skipped: list[dict],
    *,
    static_files: list[dict[str, str | int]] | None = None,
    static_base: Path | None = None,
) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(
            f"{path}: could not be read: {redact_sensitive_text(str(exc))}"
        ) from exc
    except UnicodeDecodeError:
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise ValueError(
                f"{path}: could not be read: {redact_sensitive_text(str(exc))}"
            ) from exc
        sha256 = hashlib.sha256(raw).hexdigest()
        skipped.append(
            _seed_skipped_record(
                seed_dir,
                path,
                "non_utf8_seed_workspace_file",
                entry_type="file",
                source_type=path.suffix.lstrip(".") or "none",
                byte_count=len(raw),
                sha256=sha256,
                hash_scope="file_bytes",
            )
        )
        if static_files is not None and static_base is not None:
            static_record = {
                "path": path.relative_to(static_base).as_posix(),
                "kind": "binary",
                "sha256": sha256,
                "bytes": len(raw),
                "source_kind": "seed_workspace_file",
                "source_path": path.relative_to(seed_dir.parent).as_posix(),
                "mutation_policy": "immutable",
            }
            if len(raw) <= DEFAULT_MAX_CANDIDATE_STATIC_FILE_BYTES:
                static_record["content_b64"] = base64.b64encode(raw).decode("ascii")
            static_files.append(static_record)
        return None


def _validate_seed_evolve_blocks(path: Path, content: str) -> None:
    marker_error = validate_evolve_blocks(content, path=path.name)
    if marker_error is not None:
        raise ValueError(f"{path}: malformed evolve-block markers: {marker_error}")


def _is_link(path: Path) -> bool:
    return is_path_link(path)
