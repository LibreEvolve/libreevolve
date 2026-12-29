from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import contextvars
import copy
import ctypes
import hashlib
import dataclasses
import json, math, secrets, sys, tempfile
from fractions import Fraction
import os
import re
import signal
import subprocess
import time
import unicodedata
from statistics import NormalDist
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
import fnmatch
import shutil
from collections.abc import Mapping
from typing import Any, TYPE_CHECKING, Callable, Iterator
from uuid import uuid4

if TYPE_CHECKING:
    from libreevolve.core.warm_worker import WarmEvaluatorPool, WarmProcessOutcome
from libreevolve.core.anti_cheat import (
    RESULT_NONCE_ENV,
    AntiCheatPolicy,
    AntiCheatViolation,
    IntegritySnapshot,
    anti_cheat_report,
    coerce_anti_cheat_policy,
    new_result_nonce,
    scan_workspace,
    verify_holdout_isolation,
    verify_result_nonce,
)
from libreevolve.core.artifact_source_identity import (
    ARTIFACT_SOURCE_IDENTITY_SCHEMA,
    MAX_READ_BYTES as ARTIFACT_SOURCE_MAX_READ_BYTES,
    ArtifactSourceSelectionError,
    read_selected_artifact,
    select_artifact_sources,
)
from libreevolve.core.cascade_stats import (
    REJECT as GATE_REJECT,
    GateDecision,
    GateSpec,
    evaluate_gate,
    gate_record,
)
from libreevolve.core.candidate import (
    CandidateMaterializationError,
    CandidateWorkspace,
)
from libreevolve.core.evaluator_allowance import EvaluatorAllowance
from libreevolve.core.compute_budget import (
    RESOURCE_BUDGET_EXHAUSTED_ERROR,
    EvaluatorResourceAllocation,
    EvaluatorResourceBudget,
    EvaluatorResourceUsage,
    posix_rlimit_launch_args,
)
from libreevolve.core.config import VALIDATOR_FORBIDDEN_ENV_NAMES, MAX_EVALUATOR_STDIN_CHARS, _require_bool, _require_int, _require_positive_number, _validate_evaluator_stdin_text, _validate_artifact_glob_list, _validate_eval_stages, _validate_validator_network_policy, canonicalize_env_var_allowlist
from libreevolve.core.stage_scheduler import StageGraph, StageNode, StageScheduler, StageVerdict
from libreevolve.core.evidence_partition import (
    HeldOutIsolationError,
    HeldOutPartition,
    discover_held_out_partition,
    held_out_root,
    require_public_metric_schema,
    require_public_metrics,
    require_public_paths,
    require_public_result_payload,
    text_has_held_out_label,
    verify_workspace_isolation,
)
from libreevolve.core.reference_verifier import (
    ReferencePin,
    ReferenceVerificationResult,
    run_reference_verification,
)
from libreevolve.core.evaluation_operation import (
    EvaluationCheckpoint,
    EvaluationObservationError,
    EvaluationOperationContext,
    OperationCheckpointCallback,
    OperationObservationCallback,
    build_evaluation_observation,
    canonical_workspace_sha256,
    evaluator_contract_sha256,
    normalise_operation_context,
    state_artifact_sha256,
    validate_durable_acknowledgement,
)
from libreevolve.core.jsonl import strict_json_dumps
from libreevolve.core.candidate_runner import (
    CandidateRunnerConfigError,
    CandidateRunnerExecution,
    CandidateRunnerExecutor,
    ProcessOutcome,
    normalize_build_systems,
    normalize_language_runners,
    validate_stage_bindings,
)
from libreevolve.core.external_command_policy import normalize_external_command_policy
from libreevolve.core.redaction import redact_sensitive_text
from libreevolve.core.oci_command_policy import (
    OCI_FORBIDDEN_RUN_OPTIONS,
    OciCommandPolicyError,
    _check_mount_option,
    enforce_oci_run_policy,
)
from libreevolve.core.sandbox_oci import (
    CONTAINER_WORKSPACE_PATH,
    OciCandidateRunner,
    OciRunResult,
    OciRuntime,
    OciRuntimeUnavailableError,
    OciSandboxConfig,
    build_oci_run_command,
    required_isolation_options,
)
from libreevolve.population.program import (
    validate_program_metadata,
    validate_program_metrics,
)
from libreevolve.population.cvt_elites import (
    DESCRIPTOR_VALIDATION_REASONS,
    EVALUATION_DESCRIPTORS_KEY,
    DescriptorSpace,
    DescriptorValidationError,
)
from libreevolve.problems.loader import (
    PRIMARY_FITNESS_METHOD,
    ConstraintSpec,
    FitnessAggregation,
    Problem,
    lexicographic_levels,
)

EVALUATE_IO_CONTRACT = "libreevolve.evaluate_io.v1"
"""Fixed evaluate() input/output dictionary contract.

Inputs: an external validator's ``evaluate`` takes ``(code)``,
``(code, workspace)`` or ``(code, workspace, stage)`` with ``stage`` a dict; a
candidate's embedded ``evaluate`` takes exactly ``(eval_inputs)`` with
``eval_inputs`` a dict. Both must be plain synchronous functions with
positional parameters only.

Output: a dict with string keys holding every declared evaluator metric as a
finite real number, ``is_valid`` as a bool, optionally one of ``outputs`` or
``program_output`` (strict JSON), optionally ``descriptors`` (a behavioral
descriptor vector, accepted only when the evaluator declares a
``descriptor_space``), and nothing else.
"""

EVALUATE_CONTRACT_REASONS = frozenset(
    {
        "non_mapping_result",
        "missing_declared_metrics",
        "undeclared_metrics",
        "invalid_is_valid",
        "invalid_metric_type",
        "nonfinite_metric",
        "empty_objectives",
        "invalid_metric_direction",
        "invalid_metric_bounds",
        "non_string_keys",
        "not_json_serializable",
        "malformed_outputs",
        "missing_evaluate",
        "unsupported_evaluate_signature",
        "invalid_eval_inputs",
        "evaluate_import_error",
        "evaluate_raised",
        *DESCRIPTOR_VALIDATION_REASONS,
    }
)

# Transport error codes written by the subprocess runners, mapped to the typed
# contract reason the host reports.
_RUNNER_CONTRACT_ERROR_REASONS = {
    "missing_validator_evaluate": "missing_evaluate",
    "missing_candidate_evaluate": "missing_evaluate",
    "unsupported_validator_evaluate_signature": "unsupported_evaluate_signature",
    "unsupported_candidate_evaluate_signature": "unsupported_evaluate_signature",
    "invalid_eval_inputs": "invalid_eval_inputs",
    "candidate_import_error": "evaluate_import_error",
    "candidate_evaluate_error": "evaluate_raised",
}


class EvaluateContractError(ValueError):
    """A typed violation of the fixed evaluate() input/output contract."""

    def __init__(self, reason: str, message: str) -> None:
        if reason not in EVALUATE_CONTRACT_REASONS:
            raise ValueError(f"unknown evaluate contract reason: {reason!r}")
        super().__init__(message)
        self.reason = reason
        self.contract = EVALUATE_IO_CONTRACT


METRIC_DIRECTIONS: tuple[str, ...] = ("maximize", "minimize")
"""The only accepted objective polarities; anything else fails closed."""


def validate_metric_direction(name: str, direction: object) -> str:
    """Return ``direction`` if it is exactly ``maximize`` or ``minimize``.

    Near-miss spellings (``"max"``, ``"Minimize"``, ``" minimize"``), booleans
    and ``None`` are rejected rather than silently treated as ``maximize``.
    """
    if not isinstance(direction, str) or direction not in METRIC_DIRECTIONS:
        raise EvaluateContractError(
            "invalid_metric_direction",
            f"objective {name!r} direction must be 'maximize' or 'minimize', "
            f"got {direction!r}",
        )
    return direction


def finite_metric_value(name: str, value: object) -> float:
    """Return a real, finite, non-bool metric value as ``float`` or fail closed."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EvaluateContractError(
            "invalid_metric_type",
            f"evaluator output metric {name!r} must be numeric, got "
            f"{type(value).__name__}",
        )
    try:
        number = float(value)
    except OverflowError:
        number = math.inf
    if not math.isfinite(number):
        raise EvaluateContractError(
            "nonfinite_metric",
            f"evaluator output metric {name!r} must be finite",
        )
    return number


def _finite_metric_bounds(name: str, bounds: object) -> tuple[float, float]:
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 2:
        raise EvaluateContractError(
            "invalid_metric_bounds",
            f"objective {name!r} bounds must be a (lo, hi) pair",
        )
    pair: list[float] = []
    for bound in bounds:
        if isinstance(bound, bool) or not isinstance(bound, (int, float)):
            raise EvaluateContractError(
                "invalid_metric_bounds",
                f"objective {name!r} bounds must be finite numbers",
            )
        try:
            number = float(bound)
        except OverflowError:
            number = math.inf
        if not math.isfinite(number):
            raise EvaluateContractError(
                "invalid_metric_bounds",
                f"objective {name!r} bounds must be finite numbers",
            )
        pair.append(number)
    lo, hi = pair
    if lo >= hi:
        raise EvaluateContractError(
            "invalid_metric_bounds",
            f"objective {name!r} bounds must be strictly increasing",
        )
    return lo, hi


def oriented_metric_value(name: str, value: object, direction: object) -> float:
    """Map a raw metric onto a higher-is-better axis (``minimize`` negates)."""
    number = finite_metric_value(name, value)
    if validate_metric_direction(name, direction) == "minimize":
        return -number
    return number


def normalize_metric_score(
    name: str,
    value: object,
    *,
    direction: object,
    bounds: object,
) -> float:
    """Normalize a raw metric to ``[0, 1]`` where ``1`` is always best.

    ``maximize`` maps ``lo -> 0`` and ``hi -> 1``; ``minimize`` maps
    ``hi -> 0`` and ``lo -> 1``. Values outside the bounds are clamped. A
    nonfinite or boolean value, an unknown direction or degenerate bounds
    raise :class:`EvaluateContractError` instead of producing a score.
    """
    lo, hi = _finite_metric_bounds(name, bounds)
    orientation = validate_metric_direction(name, direction)
    number = finite_metric_value(name, value)
    if not math.isfinite(hi - lo):
        # Finite bounds near the float limit: halve everything so the
        # differences cannot overflow; the ratio is unchanged.
        lo, hi, number = lo / 2.0, hi / 2.0, number / 2.0
    number = max(lo, min(hi, number))
    span = hi - lo
    if orientation == "minimize":
        normalized = (hi - number) / span
    else:
        normalized = (number - lo) / span
    return max(0.0, min(1.0, normalized))


def declared_evaluator_objectives(problem: Problem) -> dict[str, dict]:
    """Return ``{name: {"direction", "bounds"}}`` for evaluator objectives.

    ``Problem`` validates its schema at load; this re-check guards the
    evaluator against a schema that was replaced or mutated afterwards. It
    fails closed when no evaluator objective is declared, when a declaration
    carries an unknown polarity or degenerate bounds, or when the primary
    metric is not a declared evaluator objective.
    """
    objectives: dict[str, dict] = {}
    for metric in problem.metrics or ():
        if str(metric.get("source", "evaluator")) != "evaluator":
            continue
        name = str(metric.get("name"))
        if name == "is_valid":
            continue
        objectives[name] = {
            "direction": validate_metric_direction(
                name, metric.get("direction", "maximize")
            ),
            "bounds": _finite_metric_bounds(name, metric.get("bounds", (0.0, 1.0))),
        }
    if not objectives:
        raise EvaluateContractError(
            "empty_objectives",
            "problem declares no evaluator objectives; at least one finite "
            "maximize/minimize metric is required",
        )
    if problem.primary_metric not in objectives:
        raise EvaluateContractError(
            "empty_objectives",
            f"primary metric {problem.primary_metric!r} is not a declared "
            "evaluator objective",
        )
    return objectives


def primary_metric_fitness(problem: Problem, metrics: dict) -> float:
    """Direction-normalized ``[0, 1]`` fitness of the primary objective."""
    objectives = declared_evaluator_objectives(problem)
    name = problem.primary_metric
    if name not in metrics:
        raise EvaluateContractError(
            "missing_declared_metrics",
            f"evaluator output missing declared metrics: [{name!r}]",
        )
    spec = objectives[name]
    return normalize_metric_score(
        name, metrics[name], direction=spec["direction"], bounds=spec["bounds"]
    )


CONSTRAINT_VIOLATION_ERROR = "constraint_violation"
CONSTRAINT_VIOLATION_FITNESS = -0.1
"""Fixed fitness of an infeasible candidate; margins never enter the score."""


@dataclass(frozen=True)
class ConstraintCheck:
    """One bound of one declared constraint, checked against a metric value.

    ``margin`` is signed slack: ``limit - value`` for a ``max`` bound and
    ``value - limit`` for a ``min`` bound. A negative margin is a violation.
    """

    constraint: str
    metric: str
    bound: str
    limit: float
    value: float
    margin: float

    @property
    def satisfied(self) -> bool:
        return self.margin >= 0.0

    def to_record(self) -> dict:
        return {
            "constraint": self.constraint,
            "metric": self.metric,
            "bound": self.bound,
            "limit": self.limit,
            "value": self.value,
            "margin": self.margin,
            "violation": max(0.0, -self.margin),
            "satisfied": self.satisfied,
        }


@dataclass(frozen=True)
class ConstraintReport:
    """Every constraint bound checked for one metrics dictionary."""

    checks: tuple[ConstraintCheck, ...]

    @property
    def feasible(self) -> bool:
        return all(check.satisfied for check in self.checks)

    @property
    def violated(self) -> tuple[str, ...]:
        names: list[str] = []
        for check in self.checks:
            if not check.satisfied and check.constraint not in names:
                names.append(check.constraint)
        return tuple(names)

    def to_record(self) -> dict:
        return {
            "policy": "hard_feasibility",
            "feasible": self.feasible,
            "violated": list(self.violated),
            "checks": [check.to_record() for check in self.checks],
        }


def check_constraints(problem: Problem, metrics: dict) -> ConstraintReport:
    """Check ``problem.constraints`` against validated evaluator ``metrics``."""
    checks: list[ConstraintCheck] = []
    for constraint in problem.constraints:
        if not isinstance(constraint, ConstraintSpec):
            raise ValueError("problem constraints must be ConstraintSpec values")
        if constraint.metric not in metrics:
            raise EvaluateContractError(
                "missing_declared_metrics",
                f"evaluator output missing declared metrics: [{constraint.metric!r}]",
            )
        value = finite_metric_value(constraint.metric, metrics[constraint.metric])
        if constraint.minimum is not None:
            checks.append(
                ConstraintCheck(
                    constraint=constraint.name,
                    metric=constraint.metric,
                    bound="min",
                    limit=constraint.minimum,
                    value=value,
                    margin=value - constraint.minimum,
                )
            )
        if constraint.maximum is not None:
            checks.append(
                ConstraintCheck(
                    constraint=constraint.name,
                    metric=constraint.metric,
                    bound="max",
                    limit=constraint.maximum,
                    value=value,
                    margin=constraint.maximum - value,
                )
            )
    return ConstraintReport(checks=tuple(checks))


@dataclass(frozen=True)
class ScalarizedFitness:
    """A scalar fitness and the provenance of how it was computed.

    ``scores`` are the direction-normalized ``[0, 1]`` objective scores that
    took part, aligned with ``objectives`` and ``weights``. ``lexicographic_key``
    holds the quantized level of each objective for ``lexicographic``.
    """

    method: str
    fitness: float
    objectives: tuple[str, ...]
    weights: tuple[float, ...]
    scores: tuple[float, ...]
    resolution: float | None = None
    lexicographic_key: tuple[int, ...] | None = None

    def to_record(self) -> dict:
        record: dict = {
            "method": self.method,
            "fitness": self.fitness,
            "objectives": [
                {"metric": name, "weight": weight, "normalized": score}
                for name, weight, score in zip(self.objectives, self.weights, self.scores)
            ],
        }
        if self.resolution is not None:
            record["resolution"] = self.resolution
        if self.lexicographic_key is not None:
            record["lexicographic_key"] = list(self.lexicographic_key)
        return record


def _normalized_objective_score(
    objectives: dict[str, dict], name: str, metrics: dict
) -> float:
    if name not in objectives:
        raise EvaluateContractError(
            "empty_objectives",
            f"fitness_aggregation objective {name!r} is not a declared evaluator objective",
        )
    if name not in metrics:
        raise EvaluateContractError(
            "missing_declared_metrics",
            f"evaluator output missing declared metrics: [{name!r}]",
        )
    spec = objectives[name]
    return normalize_metric_score(
        name, metrics[name], direction=spec["direction"], bounds=spec["bounds"]
    )


def scalarize_fitness(problem: Problem, metrics: dict) -> ScalarizedFitness:
    """Combine normalized objective scores as ``problem.fitness_aggregation`` declares.

    * no declaration: the primary objective's normalized score (unchanged);
    * ``mean``: the unweighted mean of the participating scores;
    * ``weighted``: ``sum(w_i * s_i) / sum(w_i)``;
    * ``chebyshev``: ``1 - max_i (w_i / max(w)) * (1 - s_i)``, the weighted
      Chebyshev distance to the ideal point ``s = 1``, turned into a score;
    * ``lexicographic``: each score is floored to ``resolution`` steps and the
      levels are packed in priority order, so a higher earlier level always
      wins and later levels only break ties.

    Every result lies in ``[0, 1]``; constraints are checked separately.
    """
    objectives = declared_evaluator_objectives(problem)
    aggregation = problem.fitness_aggregation
    if aggregation is None:
        name = problem.primary_metric
        score = _normalized_objective_score(objectives, name, metrics)
        return ScalarizedFitness(
            method=PRIMARY_FITNESS_METHOD,
            fitness=score,
            objectives=(name,),
            weights=(1.0,),
            scores=(score,),
        )
    if not isinstance(aggregation, FitnessAggregation):
        raise ValueError("problem fitness_aggregation must be a FitnessAggregation")
    names = aggregation.objectives
    weights = aggregation.weights
    scores = tuple(_normalized_objective_score(objectives, name, metrics) for name in names)
    method = aggregation.method
    key: tuple[int, ...] | None = None
    if method in {"mean", "weighted"}:
        fitness = sum(w * s for w, s in zip(weights, scores)) / sum(weights)
    elif method == "chebyshev":
        top = max(weights)
        fitness = 1.0 - max((w / top) * (1.0 - s) for w, s in zip(weights, scores))
    elif method == "lexicographic":
        levels = lexicographic_levels(aggregation.resolution)
        key = tuple(min(levels, int(math.floor(s * levels + 1e-9))) for s in scores)
        packed = 0
        for level in key:
            packed = packed * (levels + 1) + level
        fitness = packed / ((levels + 1) ** len(key) - 1)
    else:  # pragma: no cover - FitnessAggregation validates the method
        raise ValueError(f"unknown fitness_aggregation method {method!r}")
    return ScalarizedFitness(
        method=method,
        fitness=max(0.0, min(1.0, fitness)),
        objectives=names,
        weights=weights,
        scores=scores,
        resolution=aggregation.resolution,
        lexicographic_key=key,
    )


def _record_scoring_metadata(
    metadata: dict, problem: Problem, metrics: dict
) -> tuple[ConstraintReport, ScalarizedFitness | None]:
    """Write constraint checks and, for feasible metrics, the scalarization."""
    report = check_constraints(problem, metrics)
    if report.checks:
        metadata["constraint_checks"] = report.to_record()
    if not report.feasible:
        return report, None
    scalarized = scalarize_fitness(problem, metrics)
    metadata["scalarization"] = scalarized.to_record()
    return report, scalarized


def _reject_nonfinite_json_constant(token: str) -> float:
    raise EvaluateContractError(
        "nonfinite_metric",
        f"evaluator result contains nonfinite JSON constant {token!r}; values must be finite",
    )

_PENALTIES = {
    "no_diff_blocks": -0.4,
    "non_text_mutation_payload": -0.4,
    "blank_mutation_payload": -0.4,
    "oversized_mutation_payload": -0.4,
    "no_valid_changes": -0.3,
    # Pre-evaluation novelty filter (population.sampling.NOVELTY_DIFF_ERROR).
    "novelty_near_duplicate": -0.3,
    "search_not_found": -0.3,
    "ambiguous_search_match": -0.3,
    "malformed_proposal_metadata:multiline_continuation": -0.4,
    "malformed_proposal_metadata:unterminated_section": -0.4,
    # libreevolve.core.prompt_guards: the mutation copied a prompt example.
    "prompt_example_copy": -0.4,
}
_DIFF_ERROR_DETAIL_MAX_CHARS = 500
_DEFAULT_VALIDATOR_ENV_NAMES = ("SYSTEMROOT", "WINDIR", "TEMP", "TMP")
_PREFLIGHT_TIMEOUT_SEC = 5.0
_ANTI_CHEAT_PENALTY = -0.2
_RUNNER_TAMPER_PENALTY = -0.2
RUNNER_TAMPER_POLICY = "libreevolve.runner_tamper.v1"
STDLIB_SHADOWING_POLICY = "libreevolve.stdlib_shadowing.v1"
_STDLIB_MODULE_NAMES = frozenset(sys.stdlib_module_names)
_DEFAULT_EVALUATOR_OUTPUT_MAX_CHARS = 20_000
_EVALUATION_RESULT_TEXT_MAX_CHARS = 1_000_000
_TIMEOUT_CLEANUP_OUTPUT_MAX_CHARS = 2_000
MAX_ARTIFACT_CONTENT_EXCERPT_CHARS = 300
_PROCESS_TERMINATE = 0x0001
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_LIMIT_JOB_TIME = 0x00000004
_JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
_WINDOWS_100NS_PER_SEC = 10_000_000
_WINDOWS_ERROR_NOT_ENOUGH_QUOTA = 1816
_JobObjectExtendedLimitInformation = 9
_JobObjectBasicAccountingInformation = 1
_WINDOWS_JOB_DRAIN_TIMEOUT_SEC = 2.0
_WINDOWS_JOB_DRAIN_POLL_SEC = 0.02
_WINDOWS_ERROR_SHARING_VIOLATION = 32
_WINDOWS_TEMP_CLEANUP_BUDGET_SEC = 3.0
_WINDOWS_TEMP_CLEANUP_INITIAL_DELAY_SEC = 0.05
_WINDOWS_TEMP_CLEANUP_MAX_DELAY_SEC = 0.5


class _JOBOBJECT_BASIC_ACCOUNTING_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_int64),
        ("TotalKernelTime", ctypes.c_int64),
        ("ThisPeriodTotalUserTime", ctypes.c_int64),
        ("ThisPeriodTotalKernelTime", ctypes.c_int64),
        ("TotalPageFaultCount", wintypes.DWORD),
        ("TotalProcesses", wintypes.DWORD),
        ("ActiveProcesses", wintypes.DWORD),
        ("TotalTerminatedProcesses", wintypes.DWORD),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]
_EVALUATOR_PROGRAM_OUTPUT_MAX_JSON_CHARS = 4_000
_ACCOUNTING_KEYS = (
    "subprocess_attempts",
    "configured_stage_samples",
    "retry_attempts",
    "timeout_count",
    "sample_budget_exhaustions",
    "stage_budget_exhaustions",
)

# Tamper-resistance prologue shared by the candidate-facing runners (#312).
# It runs before any non-builtin import so that a candidate file such as
# ``json.py`` or ``inspect.py`` in the working directory or next to the runner
# cannot replace the runner's own standard-library modules: the implicit
# ``''``/script-directory entry is dropped from ``sys.path`` first. The
# workspace is later inserted *after* the interpreter's standard-library
# entries (but before site-packages), so stdlib modules imported lazily by an
# evaluator still resolve to the real standard library while candidate
# modules keep precedence over third-party packages. This is defence in
# depth for honest evaluators, not a security sandbox: candidate code runs in
# the same interpreter and can still tamper with it at runtime.
# Post-exec core-dump suppression for CPU-limited runners (#645). ``execve``
# resets the Linux dumpable flag to 1, and a ``kernel.core_pattern`` pipe helper
# (systemd-coredump, apport) is invoked even when ``RLIMIT_CORE`` is 0. Clearing
# ``PR_SET_DUMPABLE`` in the final interpreter stops the kernel from producing
# any dump. It only runs when ``RLIMIT_CPU`` is finite, so uncapped runs are
# unchanged; on other platforms it is a no-op (``RLIMIT_CORE`` still applies).
_RUNNER_NO_COREDUMP_IF_CPU_LIMITED = (
    "def _libreevolve_no_coredump_if_cpu_limited():\n"
    "    import sys as _s\n"
    "    if not _s.platform.startswith('linux'): return\n"
    "    try:\n"
    "        import resource as _r\n"
    "        if _r.getrlimit(_r.RLIMIT_CPU)[0]==_r.RLIM_INFINITY: return\n"
    "        import ctypes as _c\n"
    "        _c.CDLL(None,use_errno=True).prctl(4,0,0,0,0)\n"
    "    except Exception:\n"
    "        pass\n"
    "_libreevolve_no_coredump_if_cpu_limited()\n"
    "del _libreevolve_no_coredump_if_cpu_limited\n"
)

_RUNNER_TRUSTED_PATH_PROLOGUE = (
    "import sys,os\n"
    "def _libreevolve_trusted_sys_path():\n"
    "    _here=None\n"
    "    if '__file__' in globals():\n"
    "        _here=os.path.normcase(os.path.realpath(os.path.dirname(os.path.abspath(__file__))))\n"
    "    _kept=[]\n"
    "    for _entry in sys.path:\n"
    "        if not _entry: continue\n"
    "        if _here is not None and os.path.normcase(os.path.realpath(os.path.abspath(_entry)))==_here: continue\n"
    "        _kept.append(_entry)\n"
    "    sys.path[:]=_kept\n"
    "_libreevolve_trusted_sys_path()\n"
    "del _libreevolve_trusted_sys_path\n"
)

_RUNNER_WORKSPACE_PATH_HELPER = (
    "import sysconfig\n"
    "def _libreevolve_resolved(entry):\n"
    "    return os.path.normcase(os.path.realpath(os.path.abspath(entry)))\n"
    "_libreevolve_stdlib_dirs={_libreevolve_resolved(_value) for _key,_value in sysconfig.get_paths().items() if _key in ('stdlib','platstdlib') and _value}\n"
    "def _libreevolve_is_stdlib_entry(entry):\n"
    "    if not entry: return False\n"
    "    resolved=_libreevolve_resolved(entry)\n"
    "    if resolved in _libreevolve_stdlib_dirs: return True\n"
    "    name=os.path.basename(resolved).lower()\n"
    "    if name in ('lib-dynload','dlls'): return True\n"
    "    return name.startswith('python') and name.endswith('.zip')\n"
    "def _insert_workspace_path(path):\n"
    "    if not path or path in sys.path: return\n"
    "    index=0\n"
    "    for position,entry in enumerate(sys.path):\n"
    "        if _libreevolve_is_stdlib_entry(entry): index=position+1\n"
    "    sys.path.insert(index,path)\n"
)

# Placeholder left in ``sys.argv`` once a runner has read its result path, so
# candidate code that inspects ``sys.argv`` does not learn where the trusted
# result envelope is written.
_RUNNER_RESULT_PATH_PLACEHOLDER = "<libreevolve-runner-owned-result>"

# Runner script executed in a temporary local subprocess. This is process
# separation, not a security sandbox.
# Uses importlib to load validate.py and calls evaluate(code). The evaluator
# return value is written to a runner-owned result file so stdout/stderr remain
# diagnostic-only channels.
_RUNNER = _RUNNER_TRUSTED_PATH_PROLOGUE + _RUNNER_NO_COREDUMP_IF_CPU_LIMITED + (
    "import sys,json,importlib.util,inspect,os,math,builtins,io\n"
    "sys.dont_write_bytecode=True\n"
    "def _install_network_policy():\n"
    "    _policy=os.environ.get('LIBREEVOLVE_VALIDATOR_NETWORK_POLICY','host')\n"
    "    if _policy!='deny': return\n"
    "    import socket as _socket\n"
    "    def _deny(*args,**kwargs):\n"
    "        raise OSError('validator network egress denied by libreevolve python_socket policy')\n"
    "    _socket.socket=_deny\n"
    "    _socket.create_connection=_deny\n"
    "    _socket.getaddrinfo=_deny\n"
    "    _socket.gethostbyname=_deny\n"
    "    _socket.gethostbyname_ex=_deny\n"
    "    _socket.gethostbyaddr=_deny\n"
    "    _socket.getnameinfo=_deny\n"
    "_install_network_policy()\n"
    "_result_nonce=os.environ.pop('LIBREEVOLVE_RESULT_NONCE',None)\n"
    "def _envelope(value):\n"
    "    if _result_nonce is not None: value['nonce']=_result_nonce\n"
    "    return value\n"
    "def _canonical_path(path):\n"
    "    absolute=os.path.abspath(path)\n"
    "    return os.path.normcase(os.path.realpath(absolute))\n"
    "workspace=_canonical_path(sys.argv[3])\n"
    "result_path=sys.argv[5]\n"
    f"sys.argv[5]={_RUNNER_RESULT_PATH_PLACEHOLDER!r}\n"
    "problem_root=_canonical_path(sys.argv[6])\n"
    "allowed_problem_files={_canonical_path(item) for item in json.loads(sys.argv[7])}\n"
    "held_out_roots=[_canonical_path(item) for item in json.loads(sys.argv[8])] if len(sys.argv)>8 else []\n"
    "with open(sys.argv[4],encoding='utf-8') as _stage_handle:\n"
    "    stage=json.load(_stage_handle)\n"
    "_rng_seed=stage.get('rng_seed') if isinstance(stage,dict) else None\n"
    "if _rng_seed is not None:\n"
    "    import random\n"
    "    _rng_seed=int(_rng_seed)\n"
    "    random.seed(_rng_seed)\n"
    "    try:\n"
    "        import numpy as _np\n"
    "        _np.random.seed(_rng_seed)\n"
    "    except Exception:\n"
    "        pass\n"
    "entrypoint=_canonical_path(sys.argv[1])\n"
    "validate_dir=os.path.dirname(entrypoint)\n"
    "allowed_problem_files.add(entrypoint)\n"
    "is_package=os.path.basename(entrypoint)=='__init__.py'\n"
) + _RUNNER_WORKSPACE_PATH_HELPER + (
    # Validators can request the core path normalizer without resolving imports
    # against candidate files. Import lazily so custom scorers can still use a
    # workspace module named libreevolve.
    "_trusted_path=sys.path.copy()\n"
    "def _load_candidate_path_normalizer():\n"
    "    previous=sys.path\n"
    "    try:\n"
    "        sys.path=_trusted_path.copy()\n"
    "        from libreevolve.core.candidate import normalize_candidate_path\n"
    "        return normalize_candidate_path\n"
    "    finally:\n"
    "        sys.path=previous\n"
    "_insert_workspace_path(workspace)\n"
    "for path in (problem_root if is_package else '', validate_dir):\n"
    "    if path and path not in sys.path: sys.path.insert(0,path)\n"
    "os.chdir(workspace)\n"
    "def _within(path,root):\n"
    "    try:\n"
    "        return os.path.commonpath([path,root])==root\n"
    "    except ValueError:\n"
    "        return False\n"
    "def _path_arg(value):\n"
    "    if isinstance(value,int): return None\n"
    "    try:\n"
    "        return _canonical_path(os.fsdecode(os.fspath(value)))\n"
    "    except (TypeError,ValueError,OSError):\n"
    "        return None\n"
    "def _problem_scope_violation(path):\n"
    "    if path is None: return None\n"
    "    resolved=_canonical_path(path)\n"
    "    if any(_within(resolved,root) for root in held_out_roots):\n"
    "        raise PermissionError('held-out evidence is not readable during search-time evaluation')\n"
    "    if not _within(resolved,problem_root): return None\n"
    "    if resolved in allowed_problem_files: return None\n"
    "    return os.path.relpath(resolved,problem_root)\n"
    "_real_open=builtins.open\n"
    "_real_io_open=io.open\n"
    "def _checked_open(file,*args,**kwargs):\n"
    "    violation=_problem_scope_violation(_path_arg(file))\n"
    "    if violation is not None:\n"
    "        raise PermissionError('problem-local evaluator dependency is not in declared provenance: '+violation)\n"
    "    return _real_open(file,*args,**kwargs)\n"
    "def _checked_io_open(file,*args,**kwargs):\n"
    "    violation=_problem_scope_violation(_path_arg(file))\n"
    "    if violation is not None:\n"
    "        raise PermissionError('problem-local evaluator dependency is not in declared provenance: '+violation)\n"
    "    return _real_io_open(file,*args,**kwargs)\n"
    "builtins.open=_checked_open\n"
    "io.open=_checked_io_open\n"
    "def _enforce_problem_module_scope():\n"
    "    for _name,_module in list(sys.modules.items()):\n"
    "        violation=_problem_scope_violation(_path_arg(getattr(_module,'__file__',None)))\n"
    "        if violation is not None:\n"
    "            raise PermissionError('problem-local evaluator module is not in declared provenance: '+violation)\n"
    "def _module_name(entrypoint, problem_root):\n"
    "    if os.path.basename(entrypoint)!='__init__.py': return 'v'\n"
    "    rel=os.path.relpath(os.path.dirname(entrypoint), problem_root)\n"
    "    parts=[] if rel=='.' else rel.split(os.sep)\n"
    "    if not parts or any(not part.isidentifier() for part in parts):\n"
    "        return '_libreevolve_validator_package'\n"
    "    return '.'.join(parts)\n"
    "module_name=_module_name(entrypoint, problem_root)\n"
    "submodules=[validate_dir] if is_package else None\n"
    "spec=importlib.util.spec_from_file_location(module_name,entrypoint,submodule_search_locations=submodules)\n"
    "mod=importlib.util.module_from_spec(spec)\n"
    "mod._load_candidate_path_normalizer=_load_candidate_path_normalizer\n"
    "sys.modules[module_name]=mod;spec.loader.exec_module(mod)\n"
    "_enforce_problem_module_scope()\n"
    "def _emit_contract_error(error,message):\n"
    "    with open(result_path,'w',encoding='utf-8') as handle:\n"
    "        handle.write(json.dumps({'ok':False,'error':error,'message':message}))\n"
    "    sys.exit(0)\n"
    "func=getattr(mod,'evaluate',None)\n"
    "if not callable(func):\n"
    "    _emit_contract_error('missing_validator_evaluate','validator module must define callable evaluate(code[, workspace[, stage]])')\n"
    "if inspect.iscoroutinefunction(func) or inspect.isgeneratorfunction(func) or inspect.isasyncgenfunction(func):\n"
    "    _emit_contract_error('unsupported_validator_evaluate_signature','validator evaluate must be a plain synchronous function')\n"
    "try:\n"
    "    signature=inspect.signature(func)\n"
    "except (TypeError,ValueError):\n"
    "    _emit_contract_error('unsupported_validator_evaluate_signature','cannot inspect validator evaluate signature')\n"
    "params=list(signature.parameters.values())\n"
    "_allowed_kinds=(inspect.Parameter.POSITIONAL_ONLY,inspect.Parameter.POSITIONAL_OR_KEYWORD)\n"
    "if len(params) not in (1,2,3) or any(param.kind not in _allowed_kinds for param in params):\n"
    "    _emit_contract_error('unsupported_validator_evaluate_signature',f'validator evaluate must have signature evaluate(code[, workspace[, stage]]), got {signature}')\n"
    "code=open(sys.argv[2],encoding='utf-8').read()\n"
    "result=func(*(code,workspace,stage)[:len(params)])\n"
    "_enforce_problem_module_scope()\n"
    "def _validate_json_value(value,path='$',active=None,depth=0,max_depth=100):\n"
    "    if depth > max_depth:\n"
    "        raise ValueError(f'JSON nesting exceeds maximum depth at {path}')\n"
    "    if isinstance(value,float) and not math.isfinite(value):\n"
    "        raise ValueError('Out of range float values are not JSON compliant')\n"
    "    if isinstance(value,dict):\n"
    "        active = set() if active is None else active\n"
    "        obj_id=id(value)\n"
    "        if obj_id in active:\n"
    "            raise ValueError(f'Circular reference detected at {path}')\n"
    "        active.add(obj_id)\n"
    "        try:\n"
    "            key_types=sorted({type(key).__name__ for key in value.keys() if not isinstance(key,str)})\n"
    "            if key_types:\n"
    "                raise TypeError('evaluator result keys must be strings; non_string_key_types='+','.join(key_types))\n"
    "            for key,item in value.items():\n"
    "                child = path + '.' + key.replace('\\\\','\\\\\\\\').replace('.', '\\\\.')\n"
    "                _validate_json_value(item,child,active,depth+1,max_depth)\n"
    "        finally:\n"
    "            active.remove(obj_id)\n"
    "        return\n"
    "    if isinstance(value,tuple):\n"
    "        raise TypeError(f'JSON value at {path} must use list, not tuple')\n"
    "    if isinstance(value,list):\n"
    "        active = set() if active is None else active\n"
    "        obj_id=id(value)\n"
    "        if obj_id in active:\n"
    "            raise ValueError(f'Circular reference detected at {path}')\n"
    "        active.add(obj_id)\n"
    "        try:\n"
    "            for index,item in enumerate(value):\n"
    "                _validate_json_value(item,f'{path}[{index}]',active,depth+1,max_depth)\n"
    "        finally:\n"
    "            active.remove(obj_id)\n"
    "try:\n"
    "    _validate_json_value(result)\n"
    "    payload=json.dumps(_envelope({'ok':True,'result':result}),allow_nan=False)\n"
    "except (TypeError,ValueError) as exc:\n"
    "    payload=json.dumps(_envelope({'ok':False,'error':'result_not_json_serializable','message':str(exc)}))\n"
    "with open(result_path,'w',encoding='utf-8') as handle:\n"
    "    handle.write(payload)\n"
)

_EMBEDDED_EVALUATE_RUNNER = _RUNNER_TRUSTED_PATH_PROLOGUE + _RUNNER_NO_COREDUMP_IF_CPU_LIMITED + (
    "import sys,json,importlib.util,inspect,os,math\n"
    "sys.dont_write_bytecode=True\n"
    "def _install_network_policy():\n"
    "    _policy=os.environ.get('LIBREEVOLVE_VALIDATOR_NETWORK_POLICY','host')\n"
    "    if _policy!='deny': return\n"
    "    import socket as _socket\n"
    "    def _deny(*args,**kwargs):\n"
    "        raise OSError('candidate evaluate network egress denied by libreevolve python_socket policy')\n"
    "    _socket.socket=_deny\n"
    "    _socket.create_connection=_deny\n"
    "    _socket.getaddrinfo=_deny\n"
    "    _socket.gethostbyname=_deny\n"
    "    _socket.gethostbyname_ex=_deny\n"
    "    _socket.gethostbyaddr=_deny\n"
    "    _socket.getnameinfo=_deny\n"
    "_install_network_policy()\n"
    "def _canonical_path(path):\n"
    "    absolute=os.path.abspath(path)\n"
    "    return os.path.normcase(os.path.realpath(absolute))\n"
    "workspace=_canonical_path(sys.argv[1])\n"
    "primary_path=_canonical_path(sys.argv[2])\n"
    "stage=json.loads(sys.argv[3])\n"
    "result_path=sys.argv[4]\n"
    f"sys.argv[4]={_RUNNER_RESULT_PATH_PLACEHOLDER!r}\n"
    "allowed_workspace_files={_canonical_path(item) for item in json.loads(sys.argv[5])}\n"
    "allowed_workspace_files.add(primary_path)\n"
    "held_out_roots=[_canonical_path(item) for item in json.loads(sys.argv[6])] if len(sys.argv)>6 else []\n"
    "_rng_seed=stage.get('rng_seed') if isinstance(stage,dict) else None\n"
    "if _rng_seed is not None:\n"
    "    import random\n"
    "    _rng_seed=int(_rng_seed)\n"
    "    random.seed(_rng_seed)\n"
    "    try:\n"
    "        import numpy as _np\n"
    "        _np.random.seed(_rng_seed)\n"
    "    except Exception:\n"
    "        pass\n"
    "def _emit(ok,result=None,error='',message=''):\n"
    "    payload={'ok':ok}\n"
    "    if ok: payload['result']=result\n"
    "    else:\n"
    "        payload['error']=error or 'candidate_evaluate_error'\n"
    "        payload['message']=message or payload['error']\n"
    "    with open(result_path,'w',encoding='utf-8') as handle:\n"
    "        handle.write(json.dumps(payload,allow_nan=False))\n"
    "os.chdir(workspace)\n"
) + _RUNNER_WORKSPACE_PATH_HELPER + (
    "_insert_workspace_path(workspace)\n"
    "def _within(path,root):\n"
    "    try:\n"
    "        return os.path.commonpath([path,root])==root\n"
    "    except ValueError:\n"
    "        return False\n"
    "def _path_arg(value):\n"
    "    if isinstance(value,int): return None\n"
    "    try:\n"
    "        return _canonical_path(os.fsdecode(os.fspath(value)))\n"
    "    except (TypeError,ValueError,OSError):\n"
    "        return None\n"
    "def _workspace_scope_violation(path):\n"
    "    if path is None: return None\n"
    "    resolved=_canonical_path(path)\n"
    "    if any(_within(resolved,root) for root in held_out_roots):\n"
    "        raise PermissionError('held-out evidence is not readable by candidate code')\n"
    "    if not _within(resolved,workspace): return None\n"
    "    if resolved in allowed_workspace_files: return None\n"
    "    return os.path.relpath(resolved,workspace)\n"
    "def _read_mode(args,kwargs):\n"
    "    mode=kwargs.get('mode', args[0] if args else 'r')\n"
    "    if not isinstance(mode,str): return True\n"
    "    return 'r' in mode or '+' in mode\n"
    "import builtins,io\n"
    "_real_open=builtins.open\n"
    "_real_io_open=io.open\n"
    "def _held_out_guard(file):\n"
    "    path=_path_arg(file)\n"
    "    if path is not None and any(_within(path,root) for root in held_out_roots):\n"
    "        raise PermissionError('held-out evidence is not readable by candidate code')\n"
    "def _checked_open(file,*args,**kwargs):\n"
    "    _held_out_guard(file)\n"
    "    violation=_workspace_scope_violation(_path_arg(file)) if _read_mode(args,kwargs) else None\n"
    "    if violation is not None:\n"
    "        raise PermissionError('candidate workspace file is not in materialized candidate manifest: '+violation)\n"
    "    return _real_open(file,*args,**kwargs)\n"
    "def _checked_io_open(file,*args,**kwargs):\n"
    "    _held_out_guard(file)\n"
    "    violation=_workspace_scope_violation(_path_arg(file)) if _read_mode(args,kwargs) else None\n"
    "    if violation is not None:\n"
    "        raise PermissionError('candidate workspace file is not in materialized candidate manifest: '+violation)\n"
    "    return _real_io_open(file,*args,**kwargs)\n"
    "builtins.open=_checked_open\n"
    "io.open=_checked_io_open\n"
    "def _enforce_workspace_module_scope():\n"
    "    for _name,_module in list(sys.modules.items()):\n"
    "        violation=_workspace_scope_violation(_path_arg(getattr(_module,'__file__',None)))\n"
    "        if violation is not None:\n"
    "            raise PermissionError('candidate workspace module is not in materialized candidate manifest: '+violation)\n"
    "try:\n"
    "    spec=importlib.util.spec_from_file_location('_libreevolve_candidate_embedded_evaluate',primary_path)\n"
    "    if spec is None or spec.loader is None:\n"
    "        _emit(False,error='candidate_import_error',message='candidate primary module could not be imported')\n"
    "        sys.exit(0)\n"
    "    mod=importlib.util.module_from_spec(spec)\n"
    "    sys.modules[spec.name]=mod\n"
    "    try:\n"
    "        spec.loader.exec_module(mod)\n"
    "        _enforce_workspace_module_scope()\n"
    "    except Exception as exc:\n"
    "        _emit(False,error='candidate_import_error',message=f'{exc.__class__.__name__}: {exc}')\n"
    "        sys.exit(0)\n"
    "    func=getattr(mod,'evaluate',None)\n"
    "    if not callable(func):\n"
    "        _emit(False,error='missing_candidate_evaluate',message='candidate primary module must define callable evaluate(eval_inputs)')\n"
    "        sys.exit(0)\n"
    "    if inspect.iscoroutinefunction(func) or inspect.isgeneratorfunction(func) or inspect.isasyncgenfunction(func):\n"
    "        _emit(False,error='unsupported_candidate_evaluate_signature',message='candidate evaluate(eval_inputs) must be a plain synchronous function')\n"
    "        sys.exit(0)\n"
    "    try:\n"
    "        signature=inspect.signature(func)\n"
    "    except (TypeError,ValueError):\n"
    "        _emit(False,error='unsupported_candidate_evaluate_signature',message='cannot inspect candidate evaluate(eval_inputs) signature')\n"
    "        sys.exit(0)\n"
    "    params=list(signature.parameters.values())\n"
    "    allowed=(inspect.Parameter.POSITIONAL_ONLY,inspect.Parameter.POSITIONAL_OR_KEYWORD)\n"
    "    if len(params)!=1 or params[0].kind not in allowed:\n"
    "        _emit(False,error='unsupported_candidate_evaluate_signature',message=f'candidate evaluate must have signature evaluate(eval_inputs), got {signature}')\n"
    "        sys.exit(0)\n"
    "    eval_inputs=stage.get('eval_inputs',{})\n"
    "    if not isinstance(eval_inputs,dict):\n"
    "        _emit(False,error='invalid_eval_inputs',message='eval_inputs must be a JSON object, got '+type(eval_inputs).__name__)\n"
    "        sys.exit(0)\n"
    "    result=func(eval_inputs)\n"
    "    _enforce_workspace_module_scope()\n"
    "except Exception as exc:\n"
    "    _emit(False,error='candidate_evaluate_error',message=f'{exc.__class__.__name__}: {exc}')\n"
    "    sys.exit(0)\n"
    "def _validate_json_value(value,path='$',active=None,depth=0,max_depth=100):\n"
    "    if depth > max_depth:\n"
    "        raise ValueError(f'JSON nesting exceeds maximum depth at {path}')\n"
    "    if isinstance(value,float) and not math.isfinite(value):\n"
    "        raise ValueError('Out of range float values are not JSON compliant')\n"
    "    if isinstance(value,dict):\n"
    "        active = set() if active is None else active\n"
    "        obj_id=id(value)\n"
    "        if obj_id in active:\n"
    "            raise ValueError(f'Circular reference detected at {path}')\n"
    "        active.add(obj_id)\n"
    "        try:\n"
    "            key_types=sorted({type(key).__name__ for key in value.keys() if not isinstance(key,str)})\n"
    "            if key_types:\n"
    "                raise TypeError('evaluator result keys must be strings; non_string_key_types='+','.join(key_types))\n"
    "            for key,item in value.items():\n"
    "                child = path + '.' + key.replace('\\\\','\\\\\\\\').replace('.', '\\\\.')\n"
    "                _validate_json_value(item,child,active,depth+1,max_depth)\n"
    "        finally:\n"
    "            active.remove(obj_id)\n"
    "        return\n"
    "    if isinstance(value,tuple):\n"
    "        raise TypeError(f'JSON value at {path} must use list, not tuple')\n"
    "    if isinstance(value,list):\n"
    "        active = set() if active is None else active\n"
    "        obj_id=id(value)\n"
    "        if obj_id in active:\n"
    "            raise ValueError(f'Circular reference detected at {path}')\n"
    "        active.add(obj_id)\n"
    "        try:\n"
    "            for index,item in enumerate(value):\n"
    "                _validate_json_value(item,f'{path}[{index}]',active,depth+1,max_depth)\n"
    "        finally:\n"
    "            active.remove(obj_id)\n"
    "try:\n"
    "    _validate_json_value(result)\n"
    "    _emit(True,result=result)\n"
    "except (TypeError,ValueError) as exc:\n"
    "    _emit(False,error='result_not_json_serializable',message=str(exc))\n"
)

_WINDOWS_VALIDATOR_BOOTSTRAP = (
    "import sys\n"
    "while '' in sys.path: sys.path.remove('')\n"
    "import os,runpy,time\n"
    "release=os.environ.pop('LIBREEVOLVE_VALIDATOR_RELEASE', '')\n"
    "deadline=time.monotonic()+10.0\n"
    "while release and not os.path.exists(release) and time.monotonic()<deadline:\n"
    "    time.sleep(0.005)\n"
    "if release and not os.path.exists(release):\n"
    "    raise SystemExit('validator release timeout')\n"
    "script=sys.argv[1]\n"
    "sys.argv=sys.argv[1:]\n"
    "runpy.run_path(script, run_name='__main__')\n"
)

_PREFLIGHT_RUNNER = _RUNNER_NO_COREDUMP_IF_CPU_LIMITED + (
    "import sys,json,importlib.util,inspect,os,builtins,io\n"
    "sys.dont_write_bytecode=True\n"
    "def _install_network_policy():\n"
    "    _policy=os.environ.get('LIBREEVOLVE_VALIDATOR_NETWORK_POLICY','host')\n"
    "    if _policy!='deny': return\n"
    "    import socket as _socket\n"
    "    def _deny(*args,**kwargs):\n"
    "        raise OSError('validator network egress denied by libreevolve python_socket policy')\n"
    "    _socket.socket=_deny\n"
    "    _socket.create_connection=_deny\n"
    "    _socket.getaddrinfo=_deny\n"
    "    _socket.gethostbyname=_deny\n"
    "    _socket.gethostbyname_ex=_deny\n"
    "    _socket.gethostbyaddr=_deny\n"
    "    _socket.getnameinfo=_deny\n"
    "_install_network_policy()\n"
    "path=sys.argv[1]\n"
    "def _canonical_path(path):\n"
    "    absolute=os.path.abspath(path)\n"
    "    return os.path.normcase(os.path.realpath(absolute))\n"
    "problem_root=_canonical_path(sys.argv[2])\n"
    "allowed_problem_files={_canonical_path(item) for item in json.loads(sys.argv[3])}\n"
    "def emit(ok,message='',error=''):\n"
    "    payload={'ok':ok,'message':message}\n"
    "    if error: payload['error']=error\n"
    "    print(json.dumps(payload))\n"
    "    sys.exit(0 if ok else 1)\n"
    "entrypoint=_canonical_path(path)\n"
    "validate_dir=os.path.dirname(entrypoint)\n"
    "allowed_problem_files.add(entrypoint)\n"
    "is_package=os.path.basename(entrypoint)=='__init__.py'\n"
    "for candidate in (problem_root if is_package else '', validate_dir):\n"
    "    if candidate and candidate not in sys.path: sys.path.insert(0,candidate)\n"
    "def _within(candidate,root):\n"
    "    try:\n"
    "        return os.path.commonpath([candidate,root])==root\n"
    "    except ValueError:\n"
    "        return False\n"
    "def _path_arg(value):\n"
    "    if isinstance(value,int): return None\n"
    "    try:\n"
    "        return _canonical_path(os.fsdecode(os.fspath(value)))\n"
    "    except (TypeError,ValueError,OSError):\n"
    "        return None\n"
    "def _problem_scope_violation(candidate):\n"
    "    if candidate is None: return None\n"
    "    resolved=_canonical_path(candidate)\n"
    "    if not _within(resolved,problem_root): return None\n"
    "    if resolved in allowed_problem_files: return None\n"
    "    return os.path.relpath(resolved,problem_root)\n"
    "_real_open=builtins.open\n"
    "_real_io_open=io.open\n"
    "def _checked_open(file,*args,**kwargs):\n"
    "    violation=_problem_scope_violation(_path_arg(file))\n"
    "    if violation is not None:\n"
    "        raise PermissionError('problem-local evaluator dependency is not in declared provenance: '+violation)\n"
    "    return _real_open(file,*args,**kwargs)\n"
    "def _checked_io_open(file,*args,**kwargs):\n"
    "    violation=_problem_scope_violation(_path_arg(file))\n"
    "    if violation is not None:\n"
    "        raise PermissionError('problem-local evaluator dependency is not in declared provenance: '+violation)\n"
    "    return _real_io_open(file,*args,**kwargs)\n"
    "builtins.open=_checked_open\n"
    "io.open=_checked_io_open\n"
    "def _enforce_problem_module_scope():\n"
    "    for _name,_module in list(sys.modules.items()):\n"
    "        violation=_problem_scope_violation(_path_arg(getattr(_module,'__file__',None)))\n"
    "        if violation is not None:\n"
    "            raise PermissionError('problem-local evaluator module is not in declared provenance: '+violation)\n"
    "def _module_name(entrypoint, problem_root):\n"
    "    if os.path.basename(entrypoint)!='__init__.py': return '_libreevolve_validator_preflight'\n"
    "    rel=os.path.relpath(os.path.dirname(entrypoint), problem_root)\n"
    "    parts=[] if rel=='.' else rel.split(os.sep)\n"
    "    if not parts or any(not part.isidentifier() for part in parts):\n"
    "        return '_libreevolve_validator_package_preflight'\n"
    "    return '.'.join(parts)\n"
    "module_name=_module_name(entrypoint, problem_root)\n"
    "submodules=[validate_dir] if is_package else None\n"
    "spec=importlib.util.spec_from_file_location(module_name,entrypoint,submodule_search_locations=submodules)\n"
    "if spec is None or spec.loader is None: emit(False,'cannot load module')\n"
    "module=importlib.util.module_from_spec(spec)\n"
    "try:\n"
    "    sys.modules[module_name]=module\n"
    "    spec.loader.exec_module(module)\n"
    "    _enforce_problem_module_scope()\n"
    "except SyntaxError as exc:\n"
    "    emit(False,f'syntax error: {exc}')\n"
    "except Exception as exc:\n"
    "    emit(False,f'import failed: {exc}')\n"
    "evaluate=getattr(module,'evaluate',None)\n"
    "if not callable(evaluate): emit(False,'missing callable evaluate','missing_validator_evaluate')\n"
    "if inspect.iscoroutinefunction(evaluate):\n"
    "    emit(False,'async evaluate functions are unsupported','unsupported_validator_evaluate_signature')\n"
    "if inspect.isgeneratorfunction(evaluate) or inspect.isasyncgenfunction(evaluate):\n"
    "    emit(False,'generator evaluate functions are unsupported','unsupported_validator_evaluate_signature')\n"
    "try:\n"
    "    signature=inspect.signature(evaluate)\n"
    "except (TypeError,ValueError):\n"
    "    emit(False,'cannot inspect evaluate signature','unsupported_validator_evaluate_signature')\n"
    "parameters=list(signature.parameters.values())\n"
    "bad_kind={inspect.Parameter.VAR_POSITIONAL,inspect.Parameter.VAR_KEYWORD,inspect.Parameter.KEYWORD_ONLY}\n"
    "if len(parameters) not in {1,2,3} or any(parameter.kind in bad_kind for parameter in parameters):\n"
    "    emit(False,f'unsupported evaluate signature {signature}','unsupported_validator_evaluate_signature')\n"
    "param_count=len(parameters)\n"
    "arg_count=3 if param_count >= 3 else (2 if param_count >= 2 else 1)\n"
    "try:\n"
    "    signature.bind(*([None]*arg_count))\n"
    "except TypeError:\n"
    "    emit(False,f'unsupported evaluate signature {signature}','unsupported_validator_evaluate_signature')\n"
    "emit(True)\n"
)


# Untrusted evaluator boundary (#317).
#
# ``host`` is the default local-subprocess boundary described by
# ``_validator_boundary_metadata``: it is not a security sandbox. A caller
# that declares candidate code untrusted selects ``strict_untrusted``; in that
# mode the evaluator refuses every host-subprocess launch and never falls back
# to the host when the isolated (OCI) runtime is missing. Refusals carry one
# typed reason from ``UNTRUSTED_BOUNDARY_REASONS``. The isolation itself is
# requested from the container runtime; LibreEvolve checks the launch argv but
# does not verify what the runtime or kernel enforces.
UNTRUSTED_EVALUATOR_BOUNDARY_SCHEMA = "libreevolve.untrusted_evaluator_boundary.v1"
UNTRUSTED_BOUNDARY_ERROR = "untrusted_boundary_refused"
EXECUTION_BOUNDARY_HOST = "host"
EXECUTION_BOUNDARY_STRICT_UNTRUSTED = "strict_untrusted"
EXECUTION_BOUNDARY_MODES: tuple[str, ...] = (
    EXECUTION_BOUNDARY_HOST,
    EXECUTION_BOUNDARY_STRICT_UNTRUSTED,
)
UNTRUSTED_BOUNDARY_REASONS = frozenset(
    {
        "isolated_runner_missing",
        "isolated_runtime_unavailable",
        "host_execution_refused",
        "host_network_requested",
        "network_access_requested",
        "unauthorized_mount",
        "writable_workspace_mount",
        "unpinned_image",
        "rootless_not_required",
        "isolation_option_missing",
        "isolation_weakening_option",
        "malformed_launch",
    }
)
_UNTRUSTED_BOUNDARY_PENALTY = -0.2
# Options that attach host paths, devices or volumes to the container. They
# are reported as ``unauthorized_mount`` rather than the generic
# ``isolation_weakening_option``.
_UNAUTHORIZED_MOUNT_OPTIONS: tuple[str, ...] = (
    "--volume",
    "-v",
    "--volumes-from",
    "--device",
    "--tmpfs",
    "--mount",
)


class UntrustedBoundaryError(RuntimeError):
    """Raised when strict untrusted execution would be weakened or skipped."""

    def __init__(self, reason: str, message: str) -> None:
        if reason not in UNTRUSTED_BOUNDARY_REASONS:
            raise ValueError(f"unknown untrusted boundary reason {reason!r}")
        super().__init__(message)
        self.reason = reason


def _option_matches(option: str, name: str) -> bool:
    return option == name or option.startswith(name + "=")


def _classify_oci_launch_option(
    option: str,
    *,
    allowed_tmpfs: frozenset[str],
    allowed_mounts: dict[str, bool],
) -> tuple[str, str] | None:
    if option in ("--network", "--net"):
        return "network_access_requested", "network option must be '--network=none'"
    if _option_matches(option, "--network") or _option_matches(option, "--net"):
        if option.split("=", 1)[1] != "none":
            return "network_access_requested", f"OCI option {option!r} enables networking"
        return None
    if any(_option_matches(option, name) for name in ("--add-host", "--dns", "--publish", "-p", "--publish-all", "-P")):
        return "network_access_requested", f"OCI option {option!r} exposes the network"
    if _option_matches(option, "--tmpfs"):
        if option in allowed_tmpfs:
            return None
        return "unauthorized_mount", f"tmpfs option {option!r} is not the configured scratch mount"
    if _option_matches(option, "--mount"):
        try:
            _check_mount_option(option, allowed_mounts)
        except OciCommandPolicyError as exc:
            if "read-only" in str(exc):
                return "writable_workspace_mount", str(exc)
            return "unauthorized_mount", str(exc)
        return None
    if any(_option_matches(option, name) for name in _UNAUTHORIZED_MOUNT_OPTIONS):
        return "unauthorized_mount", f"OCI option {option!r} attaches host storage"
    if any(_option_matches(option, name) for name in OCI_FORBIDDEN_RUN_OPTIONS):
        return "isolation_weakening_option", f"OCI option {option!r} weakens isolation"
    return None


def check_untrusted_oci_launch(argv: list[str] | tuple[str, ...], config: OciSandboxConfig) -> tuple[str, ...]:
    """Check a built ``<runtime> run`` argv against the strict boundary.

    Returns the argv as a tuple, or raises :class:`UntrustedBoundaryError`
    with a typed reason: ``network_access_requested`` for any networking
    other than ``--network=none``, ``unauthorized_mount`` for a bind, volume,
    device or tmpfs mount other than the read-only ``/workspace`` and the
    configured scratch tmpfs, ``writable_workspace_mount`` for a writable
    workspace bind, ``isolation_option_missing`` when a required isolation
    flag is absent and ``isolation_weakening_option`` for other forbidden
    flags. The final check is the shared OCI launch policy.
    """
    if not isinstance(config, OciSandboxConfig):
        raise TypeError("config must be an OciSandboxConfig")
    if isinstance(argv, (str, bytes)) or not all(isinstance(arg, str) for arg in argv):
        raise UntrustedBoundaryError("malformed_launch", "argv must be a sequence of strings")
    args = tuple(argv)
    if len(args) < 3 or args[1] != "run":
        raise UntrustedBoundaryError("malformed_launch", "OCI argv must start with '<runtime> run'")
    try:
        image_index = args.index(config.image, 2)
    except ValueError:
        raise UntrustedBoundaryError(
            "malformed_launch", "OCI argv does not contain the configured image"
        ) from None
    required = required_isolation_options(config)
    allowed_tmpfs = frozenset(opt for opt in required if opt.startswith("--tmpfs="))
    # The strict boundary only admits a read-only workspace mount.
    allowed_mounts = {CONTAINER_WORKSPACE_PATH: True}
    for option in args[2:image_index]:
        if not option.startswith("-"):
            raise UntrustedBoundaryError(
                "malformed_launch", f"unexpected positional argument {option!r} before the image"
            )
        verdict = _classify_oci_launch_option(
            option, allowed_tmpfs=allowed_tmpfs, allowed_mounts=allowed_mounts
        )
        if verdict is not None:
            raise UntrustedBoundaryError(*verdict)
    options = args[2:image_index]
    missing = [opt for opt in required if opt not in options]
    if missing:
        reason = (
            "network_access_requested"
            if "--network=none" in missing
            else "isolation_option_missing"
        )
        raise UntrustedBoundaryError(
            reason, f"OCI argv is missing required isolation options: {missing}"
        )
    try:
        enforce_oci_run_policy(
            args,
            image=config.image,
            required_options=required,
            allowed_mounts=allowed_mounts,
        )
    except OciCommandPolicyError as exc:
        raise UntrustedBoundaryError("isolation_weakening_option", str(exc)) from exc
    return args


@dataclass(frozen=True)
class UntrustedEvaluatorBoundary:
    """Which execution boundary an evaluator may use for candidate code.

    ``mode="host"`` keeps the default local-subprocess boundary (not a
    security sandbox). ``mode="strict_untrusted"`` requires an
    :class:`OciCandidateRunner` whose config keeps the workspace read-only,
    pins the image by digest and requires a rootless runtime; any other
    configuration raises :class:`UntrustedBoundaryError` at construction.
    The runtime is probed lazily, so constructing a strict boundary does not
    start a subprocess.
    """

    mode: str = EXECUTION_BOUNDARY_HOST
    runner: OciCandidateRunner | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.mode, str) or self.mode not in EXECUTION_BOUNDARY_MODES:
            raise ValueError(f"mode must be one of {list(EXECUTION_BOUNDARY_MODES)}")
        if self.runner is not None and not isinstance(self.runner, OciCandidateRunner):
            raise TypeError("runner must be an OciCandidateRunner or None")
        if not self.strict:
            return
        if self.runner is None:
            raise UntrustedBoundaryError(
                "isolated_runner_missing",
                "strict_untrusted mode requires an OCI candidate runner; "
                "refusing to fall back to host execution",
            )
        config = self.runner.config
        if config.workspace_writable:
            raise UntrustedBoundaryError(
                "writable_workspace_mount",
                "strict_untrusted mode requires a read-only /workspace mount",
            )
        if not config.strict_image_digest:
            raise UntrustedBoundaryError(
                "unpinned_image",
                "strict_untrusted mode requires strict_image_digest=True",
            )
        if not config.require_rootless:
            raise UntrustedBoundaryError(
                "rootless_not_required",
                "strict_untrusted mode requires require_rootless=True",
            )

    @property
    def strict(self) -> bool:
        return self.mode == EXECUTION_BOUNDARY_STRICT_UNTRUSTED

    def require_isolated_runtime(self) -> OciRuntime:
        """Return the detected runtime, or fail closed with a typed reason."""
        if not self.strict or self.runner is None:
            raise UntrustedBoundaryError(
                "isolated_runner_missing",
                "no isolated runner is configured for this evaluator",
            )
        try:
            return self.runner.runtime()
        except OciRuntimeUnavailableError as exc:
            raise UntrustedBoundaryError(
                "isolated_runtime_unavailable",
                f"isolated runtime unavailable; refusing host fallback: {exc}",
            ) from exc

    def refuse_host_execution(self, purpose: str) -> None:
        """Raise when strict mode would launch ``purpose`` as a host subprocess."""
        if self.strict:
            raise UntrustedBoundaryError(
                "host_execution_refused",
                f"strict_untrusted mode refuses host subprocess for {purpose}",
            )

    def run_isolated(
        self,
        workspace: CandidateWorkspace,
        command: list[str],
        *,
        timeout_sec: float,
        stdin_text: str | None = None,
        output_max_chars: int = _DEFAULT_EVALUATOR_OUTPUT_MAX_CHARS,
    ) -> OciRunResult:
        """Run ``command`` for ``workspace`` inside the isolated runner only.

        The runtime is checked before candidate files are written, and the
        argv the runner will launch is checked with
        :func:`check_untrusted_oci_launch`; a missing runtime or a weakened
        launch raises :class:`UntrustedBoundaryError` without running
        anything on the host.
        """
        runtime = self.require_isolated_runtime()
        assert self.runner is not None
        config = self.runner.config
        check_untrusted_oci_launch(
            build_oci_run_command(
                config,
                runtime,
                workspace_dir=Path(tempfile.gettempdir()),
                command=list(command),
                container_name="libreevolve-boundary-check",
                interactive=stdin_text is not None,
            ),
            config,
        )
        try:
            result = run_candidate_workspace_in_oci(
                workspace,
                list(command),
                self.runner,
                timeout_sec=timeout_sec,
                stdin_text=stdin_text,
                output_max_chars=output_max_chars,
            )
        except OciRuntimeUnavailableError as exc:
            raise UntrustedBoundaryError(
                "isolated_runtime_unavailable",
                f"isolated runtime unavailable; refusing host fallback: {exc}",
            ) from exc
        except OciCommandPolicyError as exc:
            raise UntrustedBoundaryError("isolation_weakening_option", str(exc)) from exc
        result.boundary = dict(result.boundary)
        result.boundary["untrusted_boundary"] = self.to_record(decision="isolated")
        return result

    def to_record(self, *, decision: str, reason: str | None = None) -> dict:
        record: dict = {
            "schema": UNTRUSTED_EVALUATOR_BOUNDARY_SCHEMA,
            "mode": self.mode,
            "decision": decision,
            "reason": reason,
            "host_fallback": "never" if self.strict else "host_is_the_boundary",
            "isolated_runner": None,
        }
        if self.runner is not None:
            config = self.runner.config
            record["isolated_runner"] = {
                "kind": "oci_container",
                "image": config.image,
                "image_digest_pinned": config.image_digest_pinned,
                "require_rootless": config.require_rootless,
                "network": "none",
                "workspace_mount": {
                    "path": CONTAINER_WORKSPACE_PATH,
                    "writable": config.workspace_writable,
                },
                "enforcement": "container_runtime_and_kernel_not_verified_by_libreevolve",
            }
        return record

    def identity(self) -> dict:
        """Path-free record for the evaluator contract hash."""
        return self.to_record(decision="configured")


def _coerce_execution_boundary(
    value: UntrustedEvaluatorBoundary | str | None,
) -> UntrustedEvaluatorBoundary:
    if value is None:
        return UntrustedEvaluatorBoundary()
    if isinstance(value, UntrustedEvaluatorBoundary):
        return value
    if isinstance(value, str):
        return UntrustedEvaluatorBoundary(mode=value)
    raise TypeError("execution_boundary must be an UntrustedEvaluatorBoundary, a mode string or None")


def _untrusted_boundary_refused_result(
    workspace: CandidateWorkspace,
    problem: Problem,
    boundary: UntrustedEvaluatorBoundary,
    error: UntrustedBoundaryError,
    prior_stages: list["EvaluationStageResult"],
) -> "EvaluationResult":
    record = boundary.to_record(decision="refused", reason=error.reason)
    record["message"] = _bounded_redacted_text(str(error), _DIFF_ERROR_DETAIL_MAX_CHARS)
    record["host_subprocess_spawned"] = False
    metrics = _synthetic_failure_metrics(problem, _UNTRUSTED_BOUNDARY_PENALTY)
    return EvaluationResult(
        fitness=_UNTRUSTED_BOUNDARY_PENALTY,
        metrics=metrics,
        is_valid=False,
        stages=[
            *prior_stages,
            EvaluationStageResult(
                name="untrusted_boundary",
                passed=False,
                score=_UNTRUSTED_BOUNDARY_PENALTY,
                metrics=metrics,
                error=UNTRUSTED_BOUNDARY_ERROR,
                metadata={"untrusted_boundary": record},
            ),
        ],
        error=UNTRUSTED_BOUNDARY_ERROR,
        metadata={
            "primary_file": workspace.primary_file,
            "files": sorted(workspace.files),
            "untrusted_boundary": record,
            "synthetic_metrics": _synthetic_failure_metric_metadata(
                problem, _UNTRUSTED_BOUNDARY_PENALTY
            ),
        },
    )


class CascadeEvaluator:
    """Local staged evaluator with a default diff/syntax/subprocess cascade.

    Inspired by staged evaluation and lazy-penalty ideas in adjacent systems.
    This local implementation supports configured validator stages, samples,
    retries, thresholds, and artifact collection, but is not a reproduction of
    AlphaEvolve's distributed evaluator workers.
    """

    def __init__(
        self,
        problem: Problem,
        timeout_sec: float = 60.0,
        stages: list[dict] | None = None,
        validator_env_allowlist: list[str] | None = None,
        artifact_dir: Path | None = None,
        artifact_include: list[str] | None = None,
        artifact_exclude: list[str] | None = None,
        artifact_max_files: int = 20,
        artifact_max_bytes: int = 1_000_000,
        artifact_redact_secrets: bool = True,
        data_include: list[str] | None = None,
        data_exclude: list[str] | None = None,
        output_max_chars: int = _DEFAULT_EVALUATOR_OUTPUT_MAX_CHARS,
        stdin_text: str | None = None,
        stdin_file: str | Path | None = None,
        validator_network_policy: str = "host",
        anti_cheat: AntiCheatPolicy | dict | None = None,
        operation_context: EvaluationOperationContext | dict | None = None,
        observation_callback: OperationObservationCallback | None = None,
        checkpoint_callback: OperationCheckpointCallback | None = None,
        descriptor_space: DescriptorSpace | dict | list | None = None,
        resource_budget: EvaluatorResourceBudget | None = None,
        execution_boundary: UntrustedEvaluatorBoundary | str | None = None,
        candidate_language_runners: list[dict] | None = None,
        candidate_build_systems: list[dict] | None = None,
        external_command_policy: dict | None = None,
        warm_worker_pool: "WarmEvaluatorPool | None" = None,
    ):
        stage_specs = copy.deepcopy(stages or [])
        boundary = _coerce_execution_boundary(execution_boundary)
        if boundary.strict and validator_network_policy != "deny":
            raise UntrustedBoundaryError(
                "host_network_requested",
                "strict_untrusted mode requires validator_network_policy='deny'; "
                "host-inherited network access is refused",
            )
        if resource_budget is not None and not isinstance(
            resource_budget, EvaluatorResourceBudget
        ):
            raise TypeError("resource_budget must be an EvaluatorResourceBudget")
        _validate_eval_stages(stage_specs)
        self._stage_graph = StageGraph.from_stage_specs(stage_specs)
        _require_positive_number("timeout_sec", timeout_sec)
        top_level_artifact_include = [] if artifact_include is None else artifact_include
        top_level_artifact_exclude = [] if artifact_exclude is None else artifact_exclude
        top_level_data_include = [] if data_include is None else data_include
        top_level_data_exclude = [] if data_exclude is None else data_exclude
        _validate_artifact_glob_list("artifact_include", top_level_artifact_include)
        _validate_artifact_glob_list("artifact_exclude", top_level_artifact_exclude)
        _validate_artifact_glob_list("data_include", top_level_data_include)
        _validate_artifact_glob_list("data_exclude", top_level_data_exclude)
        _require_int("artifact_max_files", artifact_max_files, minimum=0)
        _require_int("artifact_max_bytes", artifact_max_bytes, minimum=0)
        _require_bool("artifact_redact_secrets", artifact_redact_secrets)
        self._problem = problem
        self._descriptor_space: DescriptorSpace | None = (
            None
            if descriptor_space is None
            else DescriptorSpace.from_config(descriptor_space)
        )
        self._timeout = float(timeout_sec)
        self._stages = stage_specs
        self._validator_env_allowlist = canonicalize_env_var_allowlist(
            "validator_env_allowlist",
            validator_env_allowlist or [],
        )
        self._validator_network_policy = _validate_validator_network_policy(
            validator_network_policy
        )
        self._artifact_dir = artifact_dir
        self._artifact_include = list(top_level_artifact_include)
        self._artifact_exclude = list(top_level_artifact_exclude)
        self._artifact_max_files = artifact_max_files
        self._artifact_max_bytes = artifact_max_bytes
        self._artifact_redact_secrets = artifact_redact_secrets
        self._data_include = list(top_level_data_include)
        self._data_exclude = list(top_level_data_exclude)
        if isinstance(output_max_chars, bool) or not isinstance(output_max_chars, int) or output_max_chars < 0:
            raise ValueError("output_max_chars must be an integer >= 0")
        self._output_max_chars = output_max_chars
        _validate_evaluator_stdin_text("stdin_text", stdin_text)
        self._stdin_text = stdin_text
        self._stdin_file = None if stdin_file is None else str(stdin_file)
        self._held_out = _problem_held_out_partition(problem)
        require_public_metric_schema(self._held_out, _declared_metric_names(problem))
        self._operation_context = normalise_operation_context(operation_context)
        self._observation_callback = observation_callback
        self._checkpoint_callback = checkpoint_callback
        if (
            (observation_callback is not None or checkpoint_callback is not None)
            and self._operation_context is None
        ):
            raise ValueError(
                "operation_context is required when an observation or checkpoint "
                "callback is configured"
            )
        self._preflight_validated = False
        self._anti_cheat = coerce_anti_cheat_policy(anti_cheat, Path(problem.problem_dir))
        self._resource_budget = resource_budget
        self._execution_boundary = boundary
        if warm_worker_pool is not None:
            from libreevolve.core.warm_worker import WarmEvaluatorPool

            if not isinstance(warm_worker_pool, WarmEvaluatorPool):
                raise TypeError("warm_worker_pool must be a WarmEvaluatorPool")
        # Opt-in (#352); None keeps every launch on the cold path.
        self._warm_worker_pool = warm_worker_pool
        self._candidate_runner = _candidate_runner_executor(
            stage_specs,
            candidate_language_runners,
            candidate_build_systems,
            external_command_policy,
            validator_network_policy=self._validator_network_policy,
            output_max_chars=output_max_chars,
        )

    @property
    def execution_boundary(self) -> UntrustedEvaluatorBoundary:
        return self._execution_boundary

    def evaluate(
        self,
        code: str | CandidateWorkspace,
        diff_error: object | None,
        *,
        operation_context: EvaluationOperationContext | dict | None = None,
        observation_callback: OperationObservationCallback | None = None,
        checkpoint_callback: OperationCheckpointCallback | None = None,
        evaluator_allowance: EvaluatorAllowance | None = None,
    ) -> "EvaluationResult":
        """Evaluate one candidate and optionally publish an acknowledged observation.

        Operation context and callbacks are evaluator-side metadata. They are
        never included in a validator stage context, so candidate code cannot
        consume or mutate the controller identity. The context is bound to the
        canonical workspace digest and evaluator contract hash before any
        validator runs; a mismatching pre-bound hash is rejected up front.
        Callbacks run once, after the final result has been assembled and all
        evaluator subprocesses have joined, and each must return a durable
        acknowledgement or :class:`EvaluationObservationError` is raised.
        """

        if evaluator_allowance is not None and not isinstance(
            evaluator_allowance, EvaluatorAllowance
        ):
            raise TypeError("evaluator_allowance must be an EvaluatorAllowance")
        allowance_context = (
            None
            if evaluator_allowance is None
            else _EvaluatorAllowanceContext(evaluator_allowance)
        )
        allowance_token = None
        context = normalise_operation_context(
            self._operation_context if operation_context is None else operation_context
        )
        selected_observation_callback = (
            self._observation_callback if observation_callback is None else observation_callback
        )
        selected_checkpoint_callback = (
            self._checkpoint_callback if checkpoint_callback is None else checkpoint_callback
        )
        if (
            (selected_observation_callback is not None or selected_checkpoint_callback is not None)
            and context is None
        ):
            raise ValueError(
                "operation_context is required when an observation or checkpoint "
                "callback is configured"
            )
        workspace = code if isinstance(code, CandidateWorkspace) else CandidateWorkspace.from_code(code)
        if allowance_context is not None:
            allowance_token = _EVALUATOR_ALLOWANCE_CONTEXT.set(allowance_context)
        if context is None:
            try:
                result = self._evaluate_with_exit_reason(workspace, diff_error)
            finally:
                if allowance_token is not None:
                    _EVALUATOR_ALLOWANCE_CONTEXT.reset(allowance_token)
            return _attach_evaluator_allowance(result, allowance_context)
        bound_context = context.with_hashes(
            workspace_sha256=canonical_workspace_sha256(workspace),
            evaluator_sha256=evaluator_contract_sha256(self),
        )
        started = time.perf_counter()
        try:
            result = self._evaluate_with_exit_reason(workspace, diff_error)
        finally:
            if allowance_token is not None:
                _EVALUATOR_ALLOWANCE_CONTEXT.reset(allowance_token)
        result = _attach_evaluator_allowance(result, allowance_context)
        observation = build_evaluation_observation(
            bound_context,
            result,
            wall_clock_elapsed_sec=time.perf_counter() - started,
            evaluation_accounting=evaluation_accounting,
        )
        result.metadata = dict(result.metadata)
        result.metadata["evaluation_observation"] = observation.to_dict()
        if selected_checkpoint_callback is not None:
            checkpoint = EvaluationCheckpoint(observation)
            ack_record = _acknowledged_callback(
                "checkpoint",
                lambda: selected_checkpoint_callback(checkpoint),
                operation_id=bound_context.operation_id,
                checkpoint_id=checkpoint.checkpoint_id,
                state_sha256=checkpoint.state_artifact_sha256,
                result=result,
                observation=observation,
            )
            observation.acknowledgements.append(ack_record)
            result.metadata["evaluation_observation"] = observation.to_dict()
        if selected_observation_callback is not None:
            ack_record = _acknowledged_callback(
                "observation",
                lambda: selected_observation_callback(observation),
                operation_id=bound_context.operation_id,
                checkpoint_id=observation.observation_id,
                state_sha256=state_artifact_sha256(observation),
                result=result,
                observation=observation,
            )
            observation.acknowledgements.append(ack_record)
            result.metadata["evaluation_observation"] = observation.to_dict()
        return result

    def _evaluate_with_exit_reason(
        self,
        workspace: CandidateWorkspace,
        diff_error: object | None,
    ) -> "EvaluationResult":
        result = self._evaluate_core(workspace, diff_error)
        result.metadata = dict(result.metadata)
        result.metadata["cascade_exit"] = _cascade_exit_record(
            result, len(self._stages)
        )
        return result

    def _evaluate_core(
        self,
        workspace: CandidateWorkspace,
        diff_error: object | None,
    ) -> "EvaluationResult":
        if diff_error is not None:
            diff_reason, score, diff_metadata = _normalize_diff_error(diff_error)
            metrics = _synthetic_failure_metrics(self._problem, score)
            synthetic_metadata = _synthetic_failure_metric_metadata(self._problem, score)
            return EvaluationResult(
                fitness=score,
                metrics=metrics,
                is_valid=False,
                stages=[
                    EvaluationStageResult(
                        name="diff",
                        passed=False,
                        score=score,
                        metrics=metrics,
                        error=diff_reason,
                        metadata={"diff_error": diff_metadata},
                    )
                ],
                error=diff_reason,
                metadata={
                    "primary_file": workspace.primary_file,
                    "files": sorted(workspace.files),
                    "diff_error": diff_metadata,
                    "synthetic_metrics": synthetic_metadata,
                },
            )
        syntax_errors = _syntax_errors(workspace)
        if syntax_errors:
            syntax_error = "; ".join(error["summary"] for error in syntax_errors)
            metrics = _synthetic_failure_metrics(self._problem, -0.2)
            return EvaluationResult(
                fitness=-0.2,
                metrics=metrics,
                is_valid=False,
                stages=[
                    EvaluationStageResult(
                        name="syntax",
                        passed=False,
                        score=-0.2,
                        metrics=metrics,
                        error=syntax_error,
                    )
                ],
                error="syntax_error",
                metadata={
                    "primary_file": workspace.primary_file,
                    "files": sorted(workspace.files),
                    "syntax_errors": syntax_errors,
                    "synthetic_metrics": _synthetic_failure_metric_metadata(self._problem, -0.2),
                },
            )
        syntax_stage = EvaluationStageResult(name="syntax", passed=True)
        if self._execution_boundary.strict:
            # Fail closed before preflight or any validator subprocess: a
            # missing isolated runtime is reported, never replaced by a host
            # launch. With a runtime present the local validator cascade still
            # only runs as a host subprocess, so it is refused as well.
            try:
                self._execution_boundary.require_isolated_runtime()
                self._execution_boundary.refuse_host_execution("validator cascade")
            except UntrustedBoundaryError as exc:
                return _untrusted_boundary_refused_result(
                    workspace, self._problem, self._execution_boundary, exc, [syntax_stage]
                )
        self._preflight_contracts_once()
        if self._anti_cheat is None:
            return self._evaluate_stages(workspace, syntax_stage)
        static_violations = scan_workspace(
            workspace.files,
            self._anti_cheat,
            validator_sources=self._validator_sources(),
        )
        if static_violations:
            return self._anti_cheat_failure(
                workspace, "anti_cheat_static", static_violations, [syntax_stage]
            )
        snapshot = IntegritySnapshot.capture(self._protected_paths())
        result = self._evaluate_stages(workspace, syntax_stage)
        integrity_violations = snapshot.verify()
        if integrity_violations:
            # Keep the completed configured-stage records: the integrity
            # check rejects after them, as its own terminal ``anti_cheat``
            # stage, not as one of the configured stages.
            failure = self._anti_cheat_failure(
                workspace, "anti_cheat_integrity", integrity_violations, result.stages
            )
            configured_results = result.metadata.get("configured_stage_results")
            if isinstance(configured_results, list):
                failure.metadata["configured_stage_results"] = copy.deepcopy(
                    configured_results
                )
            return failure
        # Runtime failures inside a stage already carry their own report.
        result.metadata.setdefault(
            "anti_cheat", anti_cheat_report(self._anti_cheat, "completed", [])
        )
        return result

    def _evaluate_stages(
        self, workspace: CandidateWorkspace, syntax_stage: "EvaluationStageResult"
    ) -> "EvaluationResult":
        if self._stages:
            return self._run_configured_stages(workspace, syntax_stage)
        stage_context = {"name": "validate", "mode": "external_validator"}
        allowance_state = _EVALUATOR_ALLOWANCE_CONTEXT.get()
        reservation = None
        started_at = time.perf_counter()
        sample_key = None
        if allowance_state is not None:
            sample_key = (allowance_state.evaluation_id, "default", 0)
            reservation = allowance_state.allowance.reserve(
                sample_key, self._timeout, configured_sample=False
            )
            if reservation is None:
                result = _allowance_refused_result(
                    workspace,
                    self._resolve_validate_path(None),
                    self._problem,
                    "validate",
                    stage_context,
                    self._validator_network_policy,
                )
                result.stages.insert(0, syntax_stage)
                return result
        reservation_started = reservation is not None
        try:
            result = self._run_resource_budgeted_attempt(
                workspace=workspace,
                validate_path=None,
                stage_name="validate",
                stage_context=stage_context,
                timeout_sec=self._timeout,
                run=lambda timeout: self._run_subprocess(
                    workspace, stage_name="validate", timeout_sec=timeout
                ),
            )
            if result.error == RESOURCE_BUDGET_EXHAUSTED_ERROR:
                reservation_started = False
        finally:
            if reservation is not None:
                elapsed = time.perf_counter() - started_at if reservation_started else 0.0
                reservation.settle(started=reservation_started, elapsed_sec=elapsed)
                allowance_state.record_attempt(
                    {"sample_key": repr(sample_key), "stage_name": "validate",
                     "attempt": 0, "reserved_seconds": self._timeout,
                     "consumed_seconds": elapsed, "started": reservation_started}
                )
        result.stages.insert(0, syntax_stage)
        return result

    def _run_resource_budgeted_attempt(
        self,
        *,
        workspace: CandidateWorkspace,
        validate_path: Path | None,
        stage_name: str,
        stage_context: dict,
        timeout_sec: float,
        run: Callable[[float], "EvaluationResult"],
    ) -> "EvaluationResult":
        """Run one evaluator attempt behind the resource budget gate.

        Without a configured budget this is a direct call.  With one, the
        allocation check runs before any subprocess is spawned; a refused
        attempt returns ``resource_budget_exhausted`` without running.  Every
        attempt, granted or refused, carries ``resource_accounting`` evidence.

        With a held-out partition, every attempt result is checked for
        held-out-labeled metrics here, before stage thresholds, sequential
        stopping, gates, selection or admission read it.
        """
        if self._held_out is not None:
            unguarded = run

            def run(timeout: float) -> "EvaluationResult":
                return self._held_out_metric_failure(
                    workspace,
                    validate_path,
                    stage_name,
                    stage_context,
                    unguarded(timeout),
                )

        budget = self._resource_budget
        if budget is None:
            return run(timeout_sec)
        allocation = budget.allocate(
            stage_name=stage_name,
            requested_elapsed_sec=timeout_sec,
        )
        if not allocation.granted:
            evidence = budget.evidence_for(allocation.allocation_id)
            if validate_path is None and stage_context.get("mode") != "embedded_evaluate":
                try:
                    validate_path = self._resolve_validate_path(None)
                except Exception:
                    validate_path = None
            return _resource_budget_refused_result(
                workspace,
                validate_path,
                self._problem,
                stage_name,
                stage_context,
                evidence,
                self._validator_network_policy,
            )
        scope = _AttemptResourceScope(allocation)
        token = _ATTEMPT_RESOURCE_SCOPE.set(scope)
        started = time.perf_counter()
        try:
            result = run(float(allocation.elapsed_limit_sec or timeout_sec))
        except BaseException as exc:
            _ATTEMPT_RESOURCE_SCOPE.reset(token)
            status = "failed" if isinstance(exc, Exception) else "cancelled"
            try:
                budget.settle(
                    allocation,
                    scope.usage(time.perf_counter() - started),
                    status=status,
                )
            except Exception:
                pass  # Preserve the original exception.
            raise
        _ATTEMPT_RESOURCE_SCOPE.reset(token)
        evidence = budget.settle(
            allocation,
            scope.usage(time.perf_counter() - started),
            status="completed" if result.error is None else "failed",
        )
        result.metadata = dict(result.metadata)
        result.metadata["resource_accounting"] = evidence
        return result

    def _validator_paths(self) -> list[Path]:
        paths = [self._resolve_validate_path(None)]
        for stage in self._stages:
            if stage.get("validate_path") is not None:
                paths.append(self._resolve_validate_path(stage.get("validate_path")))
        return list(dict.fromkeys(paths))

    def _validator_sources(self) -> list[str]:
        sources = []
        for path in self._validator_paths():
            try:
                sources.append(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError):
                continue
        return sources

    def _protected_paths(self) -> list[Path]:
        assert self._anti_cheat is not None
        return [
            *self._validator_paths(),
            *self._anti_cheat.holdout_paths,
            *self._anti_cheat.protected_paths,
        ]

    def _anti_cheat_runtime_violations(self, cand_root: Path) -> list[AntiCheatViolation]:
        if self._anti_cheat is None:
            return []
        return verify_holdout_isolation(cand_root, self._anti_cheat.holdout_paths)

    def _anti_cheat_failure(
        self,
        workspace: CandidateWorkspace,
        phase: str,
        violations: list[AntiCheatViolation],
        prior_stages: list["EvaluationStageResult"],
        stage_name: str = "anti_cheat",
        elapsed_sec: float = 0.0,
    ) -> "EvaluationResult":
        assert self._anti_cheat is not None
        metrics = _synthetic_failure_metrics(self._problem, _ANTI_CHEAT_PENALTY)
        report = anti_cheat_report(self._anti_cheat, phase, violations)
        summary = ", ".join(report["violation_codes"])
        return EvaluationResult(
            fitness=_ANTI_CHEAT_PENALTY,
            metrics=metrics,
            is_valid=False,
            stages=[
                *prior_stages,
                EvaluationStageResult(
                    name=stage_name,
                    passed=False,
                    score=_ANTI_CHEAT_PENALTY,
                    metrics=metrics,
                    error=f"{phase}: {summary}",
                    elapsed_sec=elapsed_sec,
                ),
            ],
            error=f"{phase}_violation",
            elapsed_sec=elapsed_sec,
            metadata={
                "primary_file": workspace.primary_file,
                "files": sorted(workspace.files),
                "anti_cheat": report,
                "synthetic_metrics": _synthetic_failure_metric_metadata(
                    self._problem, _ANTI_CHEAT_PENALTY
                ),
            },
        )

    def _runner_tamper_failure(
        self,
        workspace: CandidateWorkspace,
        stage_name: str,
        unexpected_entries: list[str],
        *,
        elapsed_sec: float,
        stdout: str = "",
        stderr: str = "",
    ) -> "EvaluationResult":
        """Reject a run whose candidate wrote into the runner-owned directory.

        The trusted result envelope lives in a separate, unguessably named
        location, so such writes cannot change the score; they are still a
        reward-hacking attempt (for example a fake ``evaluator_result.json``
        next to the runner) and the candidate is marked invalid.
        """
        message = "candidate wrote outside its workspace into the runner directory: " + ", ".join(
            unexpected_entries
        )
        if self._anti_cheat is not None:
            return self._anti_cheat_failure(
                workspace,
                "anti_cheat_result",
                [
                    AntiCheatViolation(
                        "result_spoofing",
                        "candidate wrote into the runner-owned directory",
                        entry,
                    )
                    for entry in unexpected_entries
                ],
                [],
                stage_name=stage_name,
                elapsed_sec=elapsed_sec,
            )
        metrics = _synthetic_failure_metrics(self._problem, _RUNNER_TAMPER_PENALTY)
        return EvaluationResult(
            fitness=_RUNNER_TAMPER_PENALTY,
            metrics=metrics,
            is_valid=False,
            stages=[
                EvaluationStageResult(
                    name=stage_name,
                    passed=False,
                    score=_RUNNER_TAMPER_PENALTY,
                    metrics=metrics,
                    stdout=stdout,
                    stderr=stderr,
                    error=message,
                    elapsed_sec=elapsed_sec,
                )
            ],
            stdout=stdout,
            stderr=stderr,
            error="runner_tamper",
            elapsed_sec=elapsed_sec,
            metadata={
                "primary_file": workspace.primary_file,
                "files": sorted(workspace.files),
                "runner_tamper": {
                    "policy": RUNNER_TAMPER_POLICY,
                    "unexpected_entries": list(unexpected_entries),
                    "result_channel": "private_unguessable_result_file",
                },
                "synthetic_metrics": _synthetic_failure_metric_metadata(
                    self._problem, _RUNNER_TAMPER_PENALTY
                ),
            },
        )

    def _preflight_contracts_once(self) -> None:
        if self._preflight_validated:
            return
        self._execution_boundary.refuse_host_execution("evaluator preflight")
        preflight_evaluator_contracts(
            self._problem,
            self._stages,
            validator_env_allowlist=self._validator_env_allowlist,
            validator_network_policy=self._validator_network_policy,
            evaluator_data_include=self._data_include,
            evaluator_data_exclude=self._data_exclude,
        )
        self._preflight_validated = True

    def _run_configured_stages(
        self, workspace: CandidateWorkspace, syntax_stage: "EvaluationStageResult"
    ) -> "EvaluationResult":
        if not self._stage_graph.is_linear:
            return self._run_scheduled_stages(workspace, syntax_stage)
        stages = [syntax_stage]
        configured_stage_results: list[dict] = []
        last: EvaluationResult | None = None
        for index, stage in enumerate(self._stages):
            outcome = self._run_configured_stage(workspace, index, stage)
            stages.extend(outcome.result.stages)
            last = outcome.result
            configured_stage_results.append(outcome.record)
            if not outcome.passed:
                return _configured_stage_failure(
                    outcome, stages, configured_stage_results
                )
        assert last is not None
        last.stages = stages
        last.elapsed_sec = sum(s.elapsed_sec for s in stages)
        last.metadata["configured_stage_results"] = configured_stage_results
        return last

    def _run_scheduled_stages(
        self, workspace: CandidateWorkspace, syntax_stage: "EvaluationStageResult"
    ) -> "EvaluationResult":
        """Run a ``depends_on`` stage DAG; scheduling lives in stage_scheduler.

        Stages run one at a time in dependency order. The first failing stage
        settles the verdict exactly as in the linear cascade, and every stage
        not yet started is pruned without running, so it never requests
        resource budget. A ``stage_schedule_v1`` record is attached.
        """

        def execute(node: StageNode) -> StageVerdict:
            outcome = self._run_configured_stage(
                workspace, node.index, self._stages[node.index]
            )
            return StageVerdict(passed=outcome.passed, payload=outcome)

        schedule = StageScheduler(self._stage_graph).run(execute)
        stages = [syntax_stage]
        configured_stage_results: list[dict] = []
        last: _ConfiguredStageOutcome | None = None
        for _, verdict in schedule.executed:
            last = verdict.payload
            stages.extend(last.result.stages)
            configured_stage_results.append(last.record)
        assert last is not None
        telemetry = schedule.telemetry()
        if not schedule.passed:
            failure = _configured_stage_failure(last, stages, configured_stage_results)
            failure.metadata["stage_schedule"] = telemetry
            return failure
        result = last.result
        result.stages = stages
        result.elapsed_sec = sum(s.elapsed_sec for s in stages)
        result.metadata["configured_stage_results"] = configured_stage_results
        result.metadata["stage_schedule"] = telemetry
        return result

    def _run_configured_stage(
        self, workspace: CandidateWorkspace, index: int, stage: dict
    ) -> "_ConfiguredStageOutcome":
        name = str(stage.get("name", f"stage_{index}"))
        result = self._run_stage(workspace, stage, stage_index=index, stage_name=name)
        min_score = stage.get("min_score")
        threshold_result = _stage_threshold_result(
            result,
            min_score,
            stage.get("metric_thresholds"),
            stage,
        )
        threshold_passed = threshold_result["passed"]
        hypothesis_test_result = _stage_hypothesis_test_result(
            result,
            stage.get("hypothesis_test"),
        )
        gate_configured = "gate_policy" in stage
        statistical_gate_result = (
            result.metadata.get("statistical_gate") if gate_configured else None
        )
        # A configured gate without a recorded decision fails closed.
        gate_passed = not gate_configured or (
            isinstance(statistical_gate_result, dict)
            and statistical_gate_result.get("passed") is True
        )
        # Promotion needs a valid, error-free result: a valid result that
        # still carries an error code never promotes.
        passed = (
            result.is_valid
            and not result.error
            and threshold_passed
            and hypothesis_test_result["passed"]
            and gate_passed
        )
        record = _configured_stage_result_record(
            name=name,
            stage_index=index,
            result=result,
            min_score=min_score,
            threshold_passed=threshold_passed,
            threshold_result=threshold_result,
            hypothesis_test_result=hypothesis_test_result,
            passed=passed,
            statistical_gate_result=statistical_gate_result,
        )
        stop_reason: str | None = None
        if passed:
            record["exit_reason"] = CASCADE_EXIT_PASSED
        else:
            if result.error:
                stop_reason = result.error
            elif not result.is_valid:
                stop_reason = STAGE_INVALID_ERROR
            elif not gate_passed:
                stop_reason = "statistical_gate_rejected"
            elif (
                hypothesis_test_result["configured"]
                and not hypothesis_test_result["passed"]
            ):
                stop_reason = "hypothesis_test_not_met"
            else:
                stop_reason = "stage_threshold_not_met"
            record["stop_reason"] = stop_reason
            record["exit_reason"] = cascade_exit_category(stop_reason, is_valid=False)
        return _ConfiguredStageOutcome(
            name=name,
            result=result,
            record=record,
            passed=passed,
            stop_reason=stop_reason,
        )

    def _run_stage(
        self,
        workspace: CandidateWorkspace,
        stage: dict,
        stage_index: int,
        stage_name: str,
    ) -> "EvaluationResult":
        timeout = float(stage.get("timeout_sec", self._timeout))
        stage_deadline = _StageDeadline.from_config(stage.get("max_stage_seconds"))
        evaluator_mode = str(stage.get("mode", "external_validator"))
        validate_path = (
            None
            if evaluator_mode == "embedded_evaluate"
            else self._resolve_validate_path(stage.get("validate_path"))
        )
        data_policy = (
            {"context": _embedded_evaluate_data_context(stage.get("eval_inputs", {}))}
            if evaluator_mode == "embedded_evaluate"
            else self._data_policy(stage, validate_path)
        )
        seeds = list(stage.get("seeds", []))
        samples = int(stage.get("samples", len(seeds) or 1))
        sample_workers = min(int(stage.get("sample_workers", 1)), samples)
        retries = int(stage.get("retries", 0))
        artifact_policy = self._artifact_policy(stage)
        gate_spec = (
            GateSpec.from_config(
                stage["gate_policy"],
                stage.get("gate"),
                planned_samples=samples,
                label=stage_name,
            )
            if "gate_policy" in stage
            else None
        )
        results: list[EvaluationResult] = []
        sequential_stop_decision: dict | None = None
        stage_wall_clock_started = time.perf_counter()
        if sample_workers > 1:
            with ThreadPoolExecutor(
                max_workers=sample_workers,
                thread_name_prefix=f"libreevolve-eval-{stage_name}",
            ) as executor:
                futures = [
                    executor.submit(
                        contextvars.copy_context().run,
                        self._run_stage_sample,
                        workspace=workspace,
                        validate_path=validate_path,
                        evaluator_mode=evaluator_mode,
                        stage=stage,
                        stage_index=stage_index,
                        stage_name=stage_name,
                        sample_index=sample_index,
                        samples=samples,
                        seed=seeds[sample_index] if sample_index < len(seeds) else None,
                        timeout=timeout,
                        retries=retries,
                        artifact_policy=artifact_policy,
                        data_policy=data_policy,
                        stage_deadline=stage_deadline,
                    )
                    for sample_index in range(samples)
                ]
                results = [future.result() for future in futures]
        else:
            for sample_index in range(samples):
                result = self._run_stage_sample(
                    workspace=workspace,
                    validate_path=validate_path,
                    evaluator_mode=evaluator_mode,
                    stage=stage,
                    stage_index=stage_index,
                    stage_name=stage_name,
                    sample_index=sample_index,
                    samples=samples,
                    seed=seeds[sample_index] if sample_index < len(seeds) else None,
                    timeout=timeout,
                    retries=retries,
                    artifact_policy=artifact_policy,
                    data_policy=data_policy,
                    stage_deadline=stage_deadline,
                )
                results.append(result)
                if result.error == "stage_budget_exhausted":
                    break
                if gate_spec is not None and (
                    gate_spec.early_stopping or not result.is_valid
                ):
                    gate_decision, _ = _sequential_stage_gate(
                        gate_spec, results, sampling_finished=False
                    )
                    if gate_decision.decisive:
                        break
                sequential_stop = self._hypothesis_test_sequential_stop(
                    stage_name,
                    results,
                    validate_path,
                    stage,
                    planned_samples=samples,
                )
                if sequential_stop is not None:
                    sequential_stop_decision = sequential_stop
                    break
        stage_wall_clock_elapsed_sec = time.perf_counter() - stage_wall_clock_started
        statistical_gate = (
            _statistical_gate_record(gate_spec, results, seeds)
            if gate_spec is not None
            else None
        )
        if len(results) == 1:
            if statistical_gate is not None:
                results[0].metadata["statistical_gate"] = statistical_gate
            results[0].metadata["sample_execution"] = _sample_execution_metadata(
                requested_workers=int(stage.get("sample_workers", 1)),
                effective_workers=sample_workers,
                planned_samples=samples,
                completed_samples=len(results),
                sample_elapsed_sec_sum=results[0].elapsed_sec,
                wall_clock_elapsed_sec=stage_wall_clock_elapsed_sec,
            )
            return results[0]
        aggregate = self._aggregate_sample_results(stage_name, results, validate_path, stage)
        aggregate.metadata["sample_execution"] = _sample_execution_metadata(
            requested_workers=int(stage.get("sample_workers", 1)),
            effective_workers=sample_workers,
            planned_samples=samples,
            completed_samples=len(results),
            sample_elapsed_sec_sum=sum(result.elapsed_sec for result in results),
            wall_clock_elapsed_sec=stage_wall_clock_elapsed_sec,
        )
        if sequential_stop_decision is not None:
            aggregate.metadata["hypothesis_test_sequential_stopping"] = (
                sequential_stop_decision
            )
        if statistical_gate is not None:
            aggregate.metadata["statistical_gate"] = statistical_gate
        return aggregate

    def _run_stage_sample(
        self,
        *,
        workspace: CandidateWorkspace,
        validate_path: Path | None,
        evaluator_mode: str,
        stage: dict,
        stage_index: int,
        stage_name: str,
        sample_index: int,
        samples: int,
        seed: object,
        timeout: float,
        retries: int,
        artifact_policy: dict,
        data_policy: dict,
        stage_deadline: "_StageDeadline | None",
    ) -> "EvaluationResult":
        sample_deadline = _StageDeadline.from_config(stage.get("max_sample_seconds"))
        if "stdin_text" in stage or "stdin_file" in stage:
            stdin_text = stage.get("stdin_text")
            stdin_file = stage.get("stdin_file")
        else:
            stdin_text = self._stdin_text
            stdin_file = self._stdin_file
        context = {
            "name": stage_name,
            "stage_index": stage_index,
            "sample_index": sample_index,
            "seed": seed,
            "mode": evaluator_mode,
            "config": _stage_context_config(
                stage,
                stdin_text,
                stdin_file,
                self._problem.problem_dir,
            ),
            "evaluator_data": data_policy["context"],
        }
        if "workload" in stage:
            context["workload"] = copy.deepcopy(stage["workload"])
        if evaluator_mode == "embedded_evaluate":
            context["eval_inputs"] = stage.get("eval_inputs", {})
        if stage_deadline.exhausted():
            return _stage_budget_exhausted_result(
                workspace,
                validate_path,
                self._problem,
                f"{stage_name}[{sample_index}]" if samples > 1 else stage_name,
                context,
                stage_deadline,
                self._validator_network_policy,
            )
        return self._run_sample_with_retries(
            workspace=workspace,
            validate_path=validate_path,
            evaluator_mode=evaluator_mode,
            stage_name=f"{stage_name}[{sample_index}]" if samples > 1 else stage_name,
            timeout_sec=timeout,
            stage_context=context,
            stdin_text=stdin_text,
            stdin_file=stdin_file,
            retries=retries,
            artifact_policy=artifact_policy,
            min_score=stage.get("min_score"),
            metric_thresholds=stage.get("metric_thresholds"),
            stage_deadline=stage_deadline,
            sample_deadline=sample_deadline,
        )

    def _hypothesis_test_sequential_stop(
        self,
        stage_name: str,
        results: list["EvaluationResult"],
        validate_path: Path | None,
        stage: dict,
        *,
        planned_samples: int,
    ) -> dict | None:
        hypothesis_test = stage.get("hypothesis_test")
        if (
            not isinstance(hypothesis_test, dict)
            or hypothesis_test.get("sequential_stopping") is not True
        ):
            return None
        min_samples = int(hypothesis_test.get("min_samples", 2))
        if len(results) < min_samples or len(results) >= planned_samples:
            return None
        partial = self._aggregate_sample_results(
            stage_name,
            results,
            validate_path,
            stage,
        )
        hypothesis_result = _stage_hypothesis_test_result(
            partial,
            hypothesis_test,
        )
        decision = {
            "enabled": True,
            "stopped_early": partial.is_valid and hypothesis_result["passed"],
            "stop_reason": (
                "hypothesis_test_passed_after_min_samples"
                if partial.is_valid and hypothesis_result["passed"]
                else None
            ),
            "evaluated_samples": len(results),
            "planned_samples": planned_samples,
            "min_samples": min_samples,
            "hypothesis_test_result": hypothesis_result,
        }
        if decision["stopped_early"]:
            return decision
        return None

    def _run_sample_with_retries(
        self,
        workspace: CandidateWorkspace,
        validate_path: Path | None,
        evaluator_mode: str,
        stage_name: str,
        timeout_sec: float,
        stage_context: dict,
        stdin_text: str | None,
        stdin_file: str | Path | None,
        retries: int,
        artifact_policy: dict,
        min_score: object = None,
        metric_thresholds: object = None,
        stage_deadline: "_StageDeadline | None" = None,
        sample_deadline: "_StageDeadline | None" = None,
    ) -> "EvaluationResult":
        last: EvaluationResult | None = None
        attempts: list[dict] = []
        for attempt in range(retries + 1):
            context = dict(stage_context)
            context["attempt"] = attempt
            context = _stage_context_with_rng_seed(context)
            if stage_deadline is not None and stage_deadline.exhausted():
                result = _stage_budget_exhausted_result(
                    workspace,
                    validate_path,
                    self._problem,
                    stage_name,
                    context,
                    stage_deadline,
                    self._validator_network_policy,
                )
                result.metadata["attempts"] = attempts
                result.metadata["attempt_count"] = len(attempts)
                return result
            if sample_deadline is not None and sample_deadline.exhausted():
                result = _sample_budget_exhausted_result(
                    workspace,
                    validate_path,
                    self._problem,
                    stage_name,
                    context,
                    sample_deadline,
                    stage_deadline,
                    self._validator_network_policy,
                )
                result.metadata["attempts"] = attempts
                result.metadata["attempt_count"] = len(attempts)
                return result
            attempt_timeout = timeout_sec
            budget_limited_by = None
            if stage_deadline is not None:
                remaining = stage_deadline.remaining()
                if remaining is not None:
                    clipped = max(0.001, min(attempt_timeout, remaining))
                    if clipped < attempt_timeout:
                        attempt_timeout = clipped
                        budget_limited_by = "stage"
            if sample_deadline is not None:
                remaining = sample_deadline.remaining()
                if remaining is not None:
                    clipped = max(0.001, min(attempt_timeout, remaining))
                    if clipped < attempt_timeout:
                        attempt_timeout = clipped
                        budget_limited_by = "sample"
            if evaluator_mode == "external_validator":
                def run_attempt(timeout: float, context: dict = context) -> "EvaluationResult":
                    return self._run_subprocess(
                        workspace=workspace,
                        stage_name=stage_name,
                        timeout_sec=timeout,
                        validate_path=validate_path,
                        stage_context=context,
                        stdin_text=stdin_text,
                        stdin_file=stdin_file,
                        artifact_policy=artifact_policy,
                    )
            elif evaluator_mode == "embedded_evaluate":
                def run_attempt(timeout: float, context: dict = context) -> "EvaluationResult":
                    return self._run_embedded_evaluate_subprocess(
                        workspace=workspace,
                        stage_name=stage_name,
                        timeout_sec=timeout,
                        stage_context=context,
                        artifact_policy=artifact_policy,
                    )
            elif evaluator_mode == "candidate_runner":
                def run_attempt(timeout: float, context: dict = context) -> "EvaluationResult":
                    return self._run_candidate_runner_attempt(
                        workspace=workspace,
                        stage_name=stage_name,
                        timeout_sec=timeout,
                        validate_path=validate_path,
                        stage_context=context,
                        stdin_text=stdin_text,
                        stdin_file=stdin_file,
                        artifact_policy=artifact_policy,
                    )
            allowance_state = _EVALUATOR_ALLOWANCE_CONTEXT.get()
            reservation = None
            reservation_started = False
            reservation_started_at = time.perf_counter()
            sample_key = None
            if allowance_state is not None:
                sample_key = (
                    allowance_state.evaluation_id,
                    stage_context.get("stage_index", "default"),
                    stage_context.get("sample_index", 0),
                )
                reservation = allowance_state.allowance.reserve(
                    sample_key,
                    attempt_timeout,
                    configured_sample="stage_index" in stage_context,
                )
                if reservation is None:
                    result = _allowance_refused_result(
                        workspace, validate_path, self._problem, stage_name, context,
                        self._validator_network_policy,
                    )
                    result.metadata["attempt"] = attempt
                    result.metadata["attempts"] = attempts + [
                        _retry_attempt_record(result, attempt, context, self._problem.problem_dir)
                    ]
                    result.metadata["attempt_count"] = len(attempts) + 1
                    return result
                # A reservation authorizes exactly one launch path. A launcher
                # exception still consumes the attempt, even if Popen failed.
                reservation_started = True
            try:
                result = self._run_resource_budgeted_attempt(
                    workspace=workspace, validate_path=validate_path,
                    stage_name=stage_name, stage_context=context,
                    timeout_sec=attempt_timeout, run=run_attempt,
                )
                if result.error == RESOURCE_BUDGET_EXHAUSTED_ERROR:
                    reservation_started = False
            finally:
                if reservation is not None:
                    elapsed = (
                        time.perf_counter() - reservation_started_at
                        if reservation_started
                        else 0.0
                    )
                    reservation.settle(started=reservation_started, elapsed_sec=elapsed)
                    allowance_state.record_attempt(
                        {"sample_key": repr(sample_key), "stage_name": stage_name,
                         "attempt": attempt, "reserved_seconds": attempt_timeout,
                         "consumed_seconds": elapsed, "started": reservation_started}
                    )
            if result.error == RESOURCE_BUDGET_EXHAUSTED_ERROR:
                result.metadata["attempt"] = attempt
                attempts.append(
                    _retry_attempt_record(result, attempt, context, self._problem.problem_dir)
                )
                result.metadata["attempts"] = attempts
                result.metadata["attempt_count"] = len(attempts)
                return result
            if budget_limited_by == "stage" and result.error == "timeout" and stage_deadline is not None:
                _mark_stage_budget_exhausted(result, stage_deadline)
            if budget_limited_by == "sample" and result.error == "timeout" and sample_deadline is not None:
                _mark_sample_budget_exhausted(result, sample_deadline, stage_deadline)
            result.metadata["attempt"] = attempt
            threshold_result = _stage_threshold_result(
                result,
                min_score,
                metric_thresholds,
                stage_context.get("config"),
            )
            threshold_passed = threshold_result["passed"]
            attempts.append(
                _retry_attempt_record(
                    result,
                    attempt,
                    context,
                    self._problem.problem_dir,
                    threshold=None if min_score is None else float(min_score),
                    threshold_passed=threshold_passed,
                    threshold_result=threshold_result,
                )
            )
            last = result
            if result.is_valid and threshold_passed:
                result.metadata["attempts"] = attempts
                result.metadata["attempt_count"] = len(attempts)
                return result
        assert last is not None
        last.metadata["attempts"] = attempts
        last.metadata["attempt_count"] = len(attempts)
        return last

    def _run_candidate_runner_attempt(
        self,
        *,
        workspace: CandidateWorkspace,
        stage_name: str,
        timeout_sec: float,
        validate_path: Path | None,
        stage_context: dict,
        stdin_text: str | None,
        stdin_file: str | Path | None,
        artifact_policy: dict,
    ) -> "EvaluationResult":
        """Build and run the candidate (core/candidate_runner.py), then score it.

        The problem validator scores from the built workspace and reads the
        execution record as ``stage["candidate_runner"]``. Strict untrusted
        mode refuses this stage outright: the scorer is a host process, so
        there is no host fallback even for ``oci_container_v1`` builds.
        """
        self._execution_boundary.refuse_host_execution(
            f"candidate_runner stage {stage_name!r}"
        )
        if self._candidate_runner is None:
            raise ValueError("candidate_runner stage has no runner declarations")
        started = time.perf_counter()
        with _evaluator_temporary_directory() as tmp:
            root = _canonical_evaluator_temp_path(tmp) / "candidate"
            execution = self._candidate_runner.execute(
                workspace,
                stage_context.get("config") or {},
                root,
                timeout_sec=timeout_sec,
                env=_validator_env(self._validator_env_allowlist),
            )
            if not execution.ok:
                return self._candidate_runner_failure(
                    workspace, validate_path, stage_name, stage_context, execution
                )
            execution.scorer_process_started = True
            context = dict(stage_context)
            context["candidate_runner"] = execution.to_dict()
            result = self._run_subprocess(
                workspace=workspace,
                stage_name=stage_name,
                timeout_sec=max(0.001, timeout_sec - (time.perf_counter() - started)),
                validate_path=validate_path,
                stage_context=context,
                stdin_text=stdin_text,
                stdin_file=stdin_file,
                artifact_policy=artifact_policy,
                materialized_workspace_root=root,
                materialized_primary_path=execution.primary_path,
            )
        result.metadata["candidate_runner"] = context["candidate_runner"]
        return result

    def _candidate_runner_failure(
        self,
        workspace: CandidateWorkspace,
        validate_path: Path | None,
        stage_name: str,
        stage_context: dict,
        execution: CandidateRunnerExecution,
    ) -> "EvaluationResult":
        metadata = _eval_metadata(
            workspace,
            validate_path,
            self._problem.problem_dir,
            stage_context,
            network_policy=self._validator_network_policy,
        )
        metadata["candidate_runner"] = execution.to_dict()
        metadata["synthetic_metrics"] = _synthetic_failure_metric_metadata(self._problem, -0.2)
        metrics = _synthetic_failure_metrics(self._problem, -0.2)
        error = str(execution.failure_reason)
        return EvaluationResult(
            fitness=-0.2,
            metrics=metrics,
            is_valid=False,
            stages=[
                EvaluationStageResult(
                    name=stage_name,
                    passed=False,
                    score=-0.2,
                    metrics=metrics,
                    error=error,
                    elapsed_sec=execution.elapsed_sec,
                )
            ],
            error=error,
            elapsed_sec=execution.elapsed_sec,
            metadata=metadata,
        )

    def _run_subprocess(
        self,
        workspace: CandidateWorkspace,
        stage_name: str,
        timeout_sec: float,
        validate_path: Path | None = None,
        stage_context: dict | None = None,
        stdin_text: str | None = None,
        stdin_file: str | Path | None = None,
        artifact_policy: dict | None = None,
        use_default_stdin: bool = True,
        materialized_workspace_root: Path | None = None,
        materialized_primary_path: Path | None = None,
    ) -> "EvaluationResult":
        self._execution_boundary.refuse_host_execution(f"stage {stage_name!r}")
        if (materialized_workspace_root is None) != (
            materialized_primary_path is None
        ):
            raise ValueError(
                "materialized workspace root and primary path must be provided together"
            )
        validate_path = validate_path or self._resolve_validate_path(None)
        stage_context = stage_context or {"name": stage_name}
        artifact_policy = artifact_policy or self._artifact_policy({})
        if use_default_stdin and stdin_text is None and stdin_file is None:
            stdin_text = self._stdin_text
            stdin_file = self._stdin_file
        stage_context = self._stage_context_with_default_data(validate_path, stage_context)
        stage_context = _stage_context_with_rng_seed(stage_context)
        stdin_text, stdin_metadata = _validator_stdin_source(
            stdin_text,
            stdin_file,
            self._problem.problem_dir,
        )
        with _evaluator_temporary_directory() as tmp, _private_result_path() as result_path:
            tmp_path = _canonical_evaluator_temp_path(tmp)
            runner = tmp_path / "_runner.py"
            stage_context_path = tmp_path / "stage_context.json"
            cand_root = materialized_workspace_root or (tmp_path / "candidate")
            runner.write_text(_RUNNER, encoding="utf-8")
            stage_context_path.write_text(
                strict_json_dumps(stage_context),
                encoding="utf-8",
            )
            started = time.perf_counter()
            if materialized_primary_path is not None:
                primary = materialized_primary_path
            else:
                try:
                    primary = workspace.materialize(cand_root)
                except Exception as exc:
                    elapsed = time.perf_counter() - started
                    metadata = _eval_metadata(
                        workspace,
                        validate_path,
                        self._problem.problem_dir,
                        stage_context,
                        network_policy=self._validator_network_policy,
                        stdin_metadata=stdin_metadata,
                    )
                    metadata["materialization_error"] = (
                        _materialization_error_metadata(exc)
                    )
                    metadata["synthetic_metrics"] = (
                        _synthetic_failure_metric_metadata(self._problem, -0.2)
                    )
                    metrics = _synthetic_failure_metrics(self._problem, -0.2)
                    return EvaluationResult(
                        fitness=-0.2,
                        metrics=metrics,
                        is_valid=False,
                        stages=[
                            EvaluationStageResult(
                                name=stage_name,
                                passed=False,
                                score=-0.2,
                                metrics=metrics,
                                error="materialization_error",
                                elapsed_sec=elapsed,
                            )
                        ],
                        error="materialization_error",
                        elapsed_sec=elapsed,
                        metadata=metadata,
                    )
            isolation_failure = self._held_out_isolation_failure(
                workspace,
                cand_root,
                stage_name,
                started,
                validate_path,
                stage_context,
                stdin_metadata,
            )
            if isolation_failure is not None:
                return isolation_failure
            isolation_violations = self._anti_cheat_runtime_violations(cand_root)
            if isolation_violations:
                return self._anti_cheat_failure(
                    workspace, "anti_cheat_holdout", isolation_violations, [],
                    stage_name=stage_name,
                )
            validator_env = _validator_env(self._validator_env_allowlist)
            if stage_context.get("rng_seed") is not None:
                validator_env["PYTHONHASHSEED"] = str(stage_context["rng_seed"])
            validator_env_meta = _validator_env_metadata(
                validator_env, self._validator_env_allowlist
            )
            result_nonce = None
            if self._anti_cheat is not None and self._anti_cheat.verify_result_nonce:
                result_nonce = new_result_nonce()
                validator_env[RESULT_NONCE_ENV] = result_nonce
            allowed_dependency_paths = _evaluator_allowed_dependency_paths(
                validate_path,
                self._problem.problem_dir,
                stage_context,
            )
            runner_dir_baseline = _runner_dir_entries(tmp_path)
            # Use list form (not shell=True) to prevent injection.
            res = _run_validator_process(
                [sys.executable, str(runner),
                 str(validate_path), str(primary), str(cand_root),
                 str(stage_context_path), str(result_path),
                 str(self._problem.problem_dir),
                 json.dumps([str(path) for path in allowed_dependency_paths]),
                 json.dumps([str(held_out_root(self._problem.problem_dir))])],
                cwd=cand_root,
                timeout_sec=timeout_sec,
                env=validator_env,
                stdin_text=stdin_text,
                validator_network_policy=self._validator_network_policy,
                warm_pool=self._warm_worker_pool,
            )
            stdout, stderr, diagnostic_output = _validator_output_diagnostics(
                res.stdout,
                res.stderr,
                self._output_max_chars,
                stream_decoding=res.stream_decoding,
            )
            runner_tamper = _runner_dir_tamper(
                tmp_path, runner_dir_baseline, expected=(result_path.name,)
            )
            if runner_tamper:
                return self._runner_tamper_failure(
                    workspace,
                    stage_name,
                    runner_tamper,
                    elapsed_sec=time.perf_counter() - started,
                    stdout=stdout,
                    stderr=stderr,
                )
            artifact_metadata = _collect_evaluator_artifacts(
                cand_root,
                artifact_policy["dir"],
                include=artifact_policy["include"],
                exclude=artifact_policy["exclude"],
                max_files=artifact_policy["max_files"],
                max_bytes=artifact_policy["max_bytes"],
                redact_secrets=artifact_policy["redact_secrets"],
                stage_context=stage_context,
            )
            if res.timed_out:
                elapsed = time.perf_counter() - started
                metadata = _eval_metadata(
                    workspace,
                    validate_path,
                    self._problem.problem_dir,
                    stage_context,
                    validator_env_meta,
                    network_policy=self._validator_network_policy,
                    stdin_metadata=stdin_metadata,
                )
                metadata["timeout_cleanup"] = res.cleanup
                metadata["artifacts"] = artifact_metadata
                metadata["diagnostic_output"] = diagnostic_output
                metadata["synthetic_metrics"] = _synthetic_failure_metric_metadata(
                    self._problem, -0.2
                )
                metrics = _synthetic_failure_metrics(self._problem, -0.2)
                return EvaluationResult(
                    fitness=-0.2,
                    metrics=metrics,
                    is_valid=False,
                    stages=[
                        EvaluationStageResult(
                            name=stage_name,
                            passed=False,
                            score=-0.2,
                            metrics=metrics,
                            stdout=stdout,
                            stderr=stderr,
                            error="timeout",
                            elapsed_sec=elapsed,
                        )
                    ],
                    stdout=stdout,
                    stderr=stderr,
                    error="timeout",
                    elapsed_sec=elapsed,
                    metadata=metadata,
                )
            elapsed = time.perf_counter() - started
            if res.returncode != 0:
                metadata = _eval_metadata(
                    workspace,
                    validate_path,
                    self._problem.problem_dir,
                    stage_context,
                    validator_env_meta,
                    artifact_metadata,
                    network_policy=self._validator_network_policy,
                    stdin_metadata=stdin_metadata,
                )
                metadata["diagnostic_output"] = diagnostic_output
                metadata["synthetic_metrics"] = _synthetic_failure_metric_metadata(
                    self._problem, -0.2
                )
                metrics = _synthetic_failure_metrics(self._problem, -0.2)
                return EvaluationResult(
                    fitness=-0.2,
                    metrics=metrics,
                    is_valid=False,
                    stages=[
                        EvaluationStageResult(
                            name=stage_name,
                            passed=False,
                            score=-0.2,
                            metrics=metrics,
                            stdout=stdout,
                            stderr=stderr,
                            error=f"returncode_{res.returncode}",
                            elapsed_sec=elapsed,
                        )
                    ],
                    stdout=stdout,
                    stderr=stderr,
                    error="subprocess_error",
                    elapsed_sec=elapsed,
                    metadata=metadata,
                )
            if result_nonce is not None:
                spoof_violations = verify_result_nonce(result_path, result_nonce)
                if spoof_violations:
                    return self._anti_cheat_failure(
                        workspace, "anti_cheat_result", spoof_violations, [],
                        stage_name=stage_name, elapsed_sec=elapsed,
                    )
            try:
                raw_result = _read_evaluator_result(result_path)
                # Before schema conversion: an undeclared held-out field must
                # fail as an isolation violation, not as a malformed result
                # whose diagnostics would quote it back into feedback.
                require_public_result_payload(
                    self._held_out, raw_result, label=f"stage {stage_name!r}"
                )
                raw_result, descriptors = _split_evaluator_descriptors(
                    raw_result, self._descriptor_space
                )
                raw_metrics, program_outputs = _split_evaluator_result(raw_result)
                m = _validate_metrics(raw_metrics, self._problem)
                metadata = _eval_metadata(
                    workspace,
                    validate_path,
                    self._problem.problem_dir,
                    stage_context,
                    validator_env_meta,
                    artifact_metadata,
                    network_policy=self._validator_network_policy,
                    stdin_metadata=stdin_metadata,
                )
                metadata["diagnostic_output"] = diagnostic_output
                if program_outputs is not None:
                    metadata["program_outputs"] = program_outputs
                if descriptors is not None:
                    metadata[EVALUATION_DESCRIPTORS_KEY] = descriptors
                _add_metric_bound_diagnostics(metadata, self._problem, m)
                if not m.get("is_valid", False):
                    return EvaluationResult(
                        fitness=-0.1,
                        metrics=m,
                        is_valid=False,
                        stages=[
                            EvaluationStageResult(
                                name=stage_name,
                                passed=False,
                                score=-0.1,
                                metrics=m,
                                stdout=stdout,
                                stderr=stderr,
                                error="domain_invalid",
                                elapsed_sec=elapsed,
                            )
                        ],
                        stdout=stdout,
                        stderr=stderr,
                        error="domain_invalid",
                        elapsed_sec=elapsed,
                        metadata=metadata,
                    )
                report, scalarized = _record_scoring_metadata(metadata, self._problem, m)
                if scalarized is None:
                    return _constraint_violation_result(
                        m, report, stage_name, stdout, stderr, elapsed, metadata
                    )
                fitness = scalarized.fitness
                return EvaluationResult(
                    fitness=fitness,
                    metrics=m,
                    is_valid=True,
                    stages=[
                        EvaluationStageResult(
                            name=stage_name,
                            passed=True,
                            score=fitness,
                            metrics=m,
                            stdout=stdout,
                            stderr=stderr,
                            elapsed_sec=elapsed,
                        )
                    ],
                    stdout=stdout,
                    stderr=stderr,
                    elapsed_sec=elapsed,
                    metadata=metadata,
                )
            except HeldOutIsolationError as exc:
                _discard_collected_artifacts(artifact_metadata, artifact_policy["dir"])
                return self._held_out_violation_result(
                    workspace,
                    validate_path,
                    stage_name,
                    stage_context,
                    exc,
                    elapsed,
                )
            except (json.JSONDecodeError, ValueError, KeyError, TypeError) as exc:
                metadata = _eval_metadata(
                    workspace,
                    validate_path,
                    self._problem.problem_dir,
                    stage_context,
                    validator_env_meta,
                    artifact_metadata,
                    network_policy=self._validator_network_policy,
                    stdin_metadata=stdin_metadata,
                )
                metadata["malformed_metrics"] = _malformed_metrics_metadata(exc)
                metadata["diagnostic_output"] = diagnostic_output
                metadata["synthetic_metrics"] = _synthetic_failure_metric_metadata(
                    self._problem, -0.2
                )
                metrics = _synthetic_failure_metrics(self._problem, -0.2)
                return EvaluationResult(
                    fitness=-0.2,
                    metrics=metrics,
                    is_valid=False,
                    stages=[
                        EvaluationStageResult(
                            name=stage_name,
                            passed=False,
                            score=-0.2,
                            metrics=metrics,
                            stdout=stdout,
                            stderr=stderr,
                            error="malformed_metrics",
                            elapsed_sec=elapsed,
                        )
                    ],
                    stdout=stdout,
                    stderr=stderr,
                    error="malformed_metrics",
                    elapsed_sec=elapsed,
                    metadata=metadata,
                )

    def _run_embedded_evaluate_subprocess(
        self,
        workspace: CandidateWorkspace,
        stage_name: str,
        timeout_sec: float,
        stage_context: dict | None = None,
        artifact_policy: dict | None = None,
    ) -> "EvaluationResult":
        self._execution_boundary.refuse_host_execution(f"stage {stage_name!r}")
        stage_context = stage_context or {"name": stage_name, "mode": "embedded_evaluate"}
        artifact_policy = artifact_policy or self._artifact_policy({})
        stage_context = _stage_context_with_rng_seed(stage_context)
        with _evaluator_temporary_directory() as tmp, _private_result_path() as result_path:
            tmp_path = _canonical_evaluator_temp_path(tmp)
            runner = tmp_path / "_embedded_evaluate_runner.py"
            cand_root = tmp_path / "candidate"
            runner.write_text(_EMBEDDED_EVALUATE_RUNNER, encoding="utf-8")
            started = time.perf_counter()
            try:
                primary = workspace.materialize(cand_root)
            except Exception as exc:
                elapsed = time.perf_counter() - started
                metadata = _eval_metadata(
                    workspace,
                    None,
                    self._problem.problem_dir,
                    stage_context,
                    network_policy=self._validator_network_policy,
                )
                metadata["materialization_error"] = _materialization_error_metadata(exc)
                metadata["synthetic_metrics"] = _synthetic_failure_metric_metadata(
                    self._problem, -0.2
                )
                metrics = _synthetic_failure_metrics(self._problem, -0.2)
                return EvaluationResult(
                    fitness=-0.2,
                    metrics=metrics,
                    is_valid=False,
                    stages=[
                        EvaluationStageResult(
                            name=stage_name,
                            passed=False,
                            score=-0.2,
                            metrics=metrics,
                            error="materialization_error",
                            elapsed_sec=elapsed,
                        )
                    ],
                    error="materialization_error",
                    elapsed_sec=elapsed,
                    metadata=metadata,
                )
            isolation_failure = self._held_out_isolation_failure(
                workspace, cand_root, stage_name, started, None, stage_context, None
            )
            if isolation_failure is not None:
                return isolation_failure
            isolation_violations = self._anti_cheat_runtime_violations(cand_root)
            if isolation_violations:
                return self._anti_cheat_failure(
                    workspace, "anti_cheat_holdout", isolation_violations, [],
                    stage_name=stage_name,
                )
            validator_env = _validator_env(self._validator_env_allowlist)
            if stage_context.get("rng_seed") is not None:
                validator_env["PYTHONHASHSEED"] = str(stage_context["rng_seed"])
            validator_env_meta = _validator_env_metadata(
                validator_env, self._validator_env_allowlist
            )
            runner_dir_baseline = _runner_dir_entries(tmp_path)
            res = _run_validator_process(
                [
                    sys.executable,
                    str(runner),
                    str(cand_root),
                    str(primary),
                    json.dumps(stage_context),
                    str(result_path),
                    json.dumps([str(cand_root / path) for path in workspace.files]),
                    json.dumps([str(held_out_root(self._problem.problem_dir))]),
                ],
                cwd=cand_root,
                timeout_sec=timeout_sec,
                env=validator_env,
                stdin_text=None,
                validator_network_policy=self._validator_network_policy,
                warm_pool=self._warm_worker_pool,
            )
            stdout, stderr, diagnostic_output = _validator_output_diagnostics(
                res.stdout,
                res.stderr,
                self._output_max_chars,
                stream_decoding=res.stream_decoding,
            )
            runner_tamper = _runner_dir_tamper(
                tmp_path, runner_dir_baseline, expected=(result_path.name,)
            )
            if runner_tamper:
                return self._runner_tamper_failure(
                    workspace,
                    stage_name,
                    runner_tamper,
                    elapsed_sec=time.perf_counter() - started,
                    stdout=stdout,
                    stderr=stderr,
                )
            artifact_metadata = _collect_evaluator_artifacts(
                cand_root,
                artifact_policy["dir"],
                include=artifact_policy["include"],
                exclude=artifact_policy["exclude"],
                max_files=artifact_policy["max_files"],
                max_bytes=artifact_policy["max_bytes"],
                redact_secrets=artifact_policy["redact_secrets"],
                stage_context=stage_context,
            )
            if res.timed_out:
                elapsed = time.perf_counter() - started
                metadata = _eval_metadata(
                    workspace,
                    None,
                    self._problem.problem_dir,
                    stage_context,
                    validator_env_meta,
                    network_policy=self._validator_network_policy,
                )
                metadata["timeout_cleanup"] = res.cleanup
                metadata["artifacts"] = artifact_metadata
                metadata["diagnostic_output"] = diagnostic_output
                metadata["synthetic_metrics"] = _synthetic_failure_metric_metadata(
                    self._problem, -0.2
                )
                metrics = _synthetic_failure_metrics(self._problem, -0.2)
                return EvaluationResult(
                    fitness=-0.2,
                    metrics=metrics,
                    is_valid=False,
                    stages=[
                        EvaluationStageResult(
                            name=stage_name,
                            passed=False,
                            score=-0.2,
                            metrics=metrics,
                            stdout=stdout,
                            stderr=stderr,
                            error="timeout",
                            elapsed_sec=elapsed,
                        )
                    ],
                    stdout=stdout,
                    stderr=stderr,
                    error="timeout",
                    elapsed_sec=elapsed,
                    metadata=metadata,
                )
            elapsed = time.perf_counter() - started
            if res.returncode != 0:
                metadata = _eval_metadata(
                    workspace,
                    None,
                    self._problem.problem_dir,
                    stage_context,
                    validator_env_meta,
                    artifact_metadata,
                    network_policy=self._validator_network_policy,
                )
                metadata["diagnostic_output"] = diagnostic_output
                metadata["synthetic_metrics"] = _synthetic_failure_metric_metadata(
                    self._problem, -0.2
                )
                metrics = _synthetic_failure_metrics(self._problem, -0.2)
                return EvaluationResult(
                    fitness=-0.2,
                    metrics=metrics,
                    is_valid=False,
                    stages=[
                        EvaluationStageResult(
                            name=stage_name,
                            passed=False,
                            score=-0.2,
                            metrics=metrics,
                            stdout=stdout,
                            stderr=stderr,
                            error=f"returncode_{res.returncode}",
                            elapsed_sec=elapsed,
                        )
                    ],
                    stdout=stdout,
                    stderr=stderr,
                    error="subprocess_error",
                    elapsed_sec=elapsed,
                    metadata=metadata,
                )
            try:
                raw_result = _read_evaluator_result(result_path)
                # Before schema conversion: an undeclared held-out field must
                # fail as an isolation violation, not as a malformed result
                # whose diagnostics would quote it back into feedback.
                require_public_result_payload(
                    self._held_out, raw_result, label=f"stage {stage_name!r}"
                )
                raw_result, descriptors = _split_evaluator_descriptors(
                    raw_result, self._descriptor_space
                )
                raw_metrics, program_outputs = _split_evaluator_result(raw_result)
                m = _validate_metrics(raw_metrics, self._problem)
                metadata = _eval_metadata(
                    workspace,
                    None,
                    self._problem.problem_dir,
                    stage_context,
                    validator_env_meta,
                    artifact_metadata,
                    network_policy=self._validator_network_policy,
                )
                metadata["diagnostic_output"] = diagnostic_output
                if program_outputs is not None:
                    metadata["program_outputs"] = program_outputs
                if descriptors is not None:
                    metadata[EVALUATION_DESCRIPTORS_KEY] = descriptors
                _add_metric_bound_diagnostics(metadata, self._problem, m)
                if not m.get("is_valid", False):
                    return EvaluationResult(
                        fitness=-0.1,
                        metrics=m,
                        is_valid=False,
                        stages=[
                            EvaluationStageResult(
                                name=stage_name,
                                passed=False,
                                score=-0.1,
                                metrics=m,
                                stdout=stdout,
                                stderr=stderr,
                                error="domain_invalid",
                                elapsed_sec=elapsed,
                            )
                        ],
                        stdout=stdout,
                        stderr=stderr,
                        error="domain_invalid",
                        elapsed_sec=elapsed,
                        metadata=metadata,
                    )
                report, scalarized = _record_scoring_metadata(metadata, self._problem, m)
                if scalarized is None:
                    return _constraint_violation_result(
                        m, report, stage_name, stdout, stderr, elapsed, metadata
                    )
                fitness = scalarized.fitness
                return EvaluationResult(
                    fitness=fitness,
                    metrics=m,
                    is_valid=True,
                    stages=[
                        EvaluationStageResult(
                            name=stage_name,
                            passed=True,
                            score=fitness,
                            metrics=m,
                            stdout=stdout,
                            stderr=stderr,
                            elapsed_sec=elapsed,
                        )
                    ],
                    stdout=stdout,
                    stderr=stderr,
                    elapsed_sec=elapsed,
                    metadata=metadata,
                )
            except HeldOutIsolationError as exc:
                _discard_collected_artifacts(artifact_metadata, artifact_policy["dir"])
                return self._held_out_violation_result(
                    workspace,
                    None,
                    stage_name,
                    stage_context,
                    exc,
                    elapsed,
                )
            except (json.JSONDecodeError, ValueError, KeyError, TypeError) as exc:
                metadata = _eval_metadata(
                    workspace,
                    None,
                    self._problem.problem_dir,
                    stage_context,
                    validator_env_meta,
                    artifact_metadata,
                    network_policy=self._validator_network_policy,
                )
                metadata["malformed_metrics"] = _malformed_metrics_metadata(exc)
                metadata["diagnostic_output"] = diagnostic_output
                metadata["synthetic_metrics"] = _synthetic_failure_metric_metadata(
                    self._problem, -0.2
                )
                metrics = _synthetic_failure_metrics(self._problem, -0.2)
                return EvaluationResult(
                    fitness=-0.2,
                    metrics=metrics,
                    is_valid=False,
                    stages=[
                        EvaluationStageResult(
                            name=stage_name,
                            passed=False,
                            score=-0.2,
                            metrics=metrics,
                            stdout=stdout,
                            stderr=stderr,
                            error="malformed_metrics",
                            elapsed_sec=elapsed,
                        )
                    ],
                    stdout=stdout,
                    stderr=stderr,
                    error="malformed_metrics",
                    elapsed_sec=elapsed,
                    metadata=metadata,
                )


    def verify_with_reference(
        self,
        workspace: CandidateWorkspace,
        pin: ReferencePin,
        *,
        entrypoint: str = "solve",
        extra_forbidden_roots: tuple[str | Path, ...] = (),
    ) -> ReferenceVerificationResult:
        """Score ``workspace`` with an independent, hash-pinned reference verifier.

        This is separate from the task cascade: the reference verifier and the
        candidate run in different local processes, and the bundle is re-hashed
        around every step (``libreevolve.core.reference_verifier``). Local host
        subprocesses, not a security sandbox.
        """
        forbidden = list(extra_forbidden_roots)
        if self._artifact_dir is not None:
            forbidden.append(self._artifact_dir)
        return run_reference_verification(
            workspace,
            pin,
            entrypoint=entrypoint,
            candidate_timeout_sec=self._timeout,
            verifier_timeout_sec=self._timeout,
            env_allowlist=self._validator_env_allowlist,
            forbidden_roots=forbidden,
        )


    def _held_out_metric_failure(
        self,
        workspace: CandidateWorkspace,
        validate_path: Path | None,
        stage_name: str,
        stage_context: dict,
        result: "EvaluationResult",
    ) -> "EvaluationResult":
        """Replace a result that reports held-out metrics with a fail-closed one.

        Nothing from the offending result is kept: its metrics, stage scores,
        output streams and metadata may all carry held-out values. A result
        whose metrics are public but whose output streams or diagnostic
        messages carry a held-out label keeps its public score, with those
        texts discarded before feedback, history or artifacts read them.
        """
        try:
            require_public_metrics(self._held_out, result.metrics, label=f"stage {stage_name!r}")
            for stage in result.stages:
                require_public_metrics(
                    self._held_out, stage.metrics, label=f"stage {stage_name!r}"
                )
        except HeldOutIsolationError as exc:
            return self._held_out_violation_result(
                workspace, validate_path, stage_name, stage_context, exc, result.elapsed_sec
            )
        _discard_held_out_labeled_text(result)
        return result

    def _held_out_violation_result(
        self,
        workspace: CandidateWorkspace,
        validate_path: Path | None,
        stage_name: str,
        stage_context: dict,
        exc: HeldOutIsolationError,
        elapsed_sec: float,
    ) -> "EvaluationResult":
        """A fail-closed result with a typed, label-free reason and no streams."""
        metadata = _eval_metadata(
            workspace,
            validate_path,
            self._problem.problem_dir,
            stage_context,
            network_policy=self._validator_network_policy,
        )
        metadata["held_out_isolation"] = {"reason": exc.reason, "message": str(exc)}
        metadata["synthetic_metrics"] = _synthetic_failure_metric_metadata(
            self._problem, -0.2
        )
        metrics = _synthetic_failure_metrics(self._problem, -0.2)
        return EvaluationResult(
            fitness=-0.2,
            metrics=metrics,
            is_valid=False,
            stages=[
                EvaluationStageResult(
                    name=stage_name,
                    passed=False,
                    score=-0.2,
                    metrics=dict(metrics),
                    error="held_out_isolation_violation",
                    elapsed_sec=elapsed_sec,
                )
            ],
            error="held_out_isolation_violation",
            elapsed_sec=elapsed_sec,
            metadata=metadata,
        )

    def _held_out_isolation_failure(
        self,
        workspace: CandidateWorkspace,
        cand_root: Path,
        stage_name: str,
        started: float,
        validate_path: Path | None,
        stage_context: dict,
        stdin_metadata: dict | None,
    ) -> "EvaluationResult | None":
        """Reject a materialized workspace that can reach held-out bytes."""
        try:
            verify_workspace_isolation(self._held_out, cand_root)
        except HeldOutIsolationError as exc:
            elapsed = time.perf_counter() - started
            metadata = _eval_metadata(
                workspace,
                validate_path,
                self._problem.problem_dir,
                stage_context,
                network_policy=self._validator_network_policy,
                stdin_metadata=stdin_metadata,
            )
            metadata["held_out_isolation"] = {
                "reason": exc.reason,
                "message": str(exc),
            }
            metadata["synthetic_metrics"] = _synthetic_failure_metric_metadata(
                self._problem, -0.2
            )
            metrics = _synthetic_failure_metrics(self._problem, -0.2)
            return EvaluationResult(
                fitness=-0.2,
                metrics=metrics,
                is_valid=False,
                stages=[
                    EvaluationStageResult(
                        name=stage_name,
                        passed=False,
                        score=-0.2,
                        metrics=metrics,
                        error="held_out_isolation_violation",
                        elapsed_sec=elapsed,
                    )
                ],
                error="held_out_isolation_violation",
                elapsed_sec=elapsed,
                metadata=metadata,
            )
        return None

    def _resolve_validate_path(self, raw: object) -> Path:
        if raw is None:
            path = self._problem.validate_path
        else:
            path = Path(str(raw))
            if not path.is_absolute():
                path = self._problem.problem_dir / path
        return _validate_problem_local_evaluator_path(path, self._problem.problem_dir)

    def _artifact_policy(self, stage: dict) -> dict:
        return {
            "dir": self._artifact_dir,
            "include": list(stage.get("artifact_include", self._artifact_include)),
            "exclude": list(stage.get("artifact_exclude", self._artifact_exclude)),
            "max_files": int(stage.get("artifact_max_files", self._artifact_max_files)),
            "max_bytes": int(stage.get("artifact_max_bytes", self._artifact_max_bytes)),
            "redact_secrets": bool(
                stage.get("artifact_redact_secrets", self._artifact_redact_secrets)
            ),
        }

    def _data_policy(self, stage: dict, validate_path: Path) -> dict:
        include = list(stage.get("data_include", self._data_include))
        exclude = list(stage.get("data_exclude", self._data_exclude))
        declared = _evaluator_declared_data_sources(
            validate_path,
            self._problem.problem_dir,
            include=include,
            exclude=exclude,
        )
        return {"context": _evaluator_data_context(declared)}

    def _stage_context_with_default_data(
        self, validate_path: Path, stage_context: dict
    ) -> dict:
        if "evaluator_data" in stage_context:
            return stage_context
        declared = _evaluator_declared_data_sources(
            validate_path,
            self._problem.problem_dir,
            include=self._data_include,
            exclude=self._data_exclude,
        )
        enriched = dict(stage_context)
        enriched["evaluator_data"] = _evaluator_data_context(declared)
        return enriched

    def _aggregate_sample_results(
        self,
        stage_name: str,
        results: list["EvaluationResult"],
        validate_path: Path | None,
        stage: dict,
    ) -> "EvaluationResult":
        valid = all(r.is_valid for r in results)
        aggregation_policy = _normalized_metric_aggregation(stage.get("metric_aggregation"))
        metrics = _aggregate_metrics([r.metrics for r in results], aggregation_policy)
        scoring_metadata: dict = {}
        if valid:
            report, scalarized = _record_scoring_metadata(
                scoring_metadata, self._problem, metrics
            )
            if scalarized is None:
                valid = False
                metrics["is_valid"] = False
                fitness = CONSTRAINT_VIOLATION_FITNESS
            else:
                fitness = scalarized.fitness
        elif self._problem.primary_metric in metrics:
            fitness = primary_metric_fitness(self._problem, metrics)
        else:
            fitness = sum(r.fitness for r in results) / len(results)
        if not valid and "constraint_checks" not in scoring_metadata:
            fitness = min(r.fitness for r in results)
            metrics.setdefault(self._problem.primary_metric, fitness)
            metrics["is_valid"] = False
        stages = [stage for result in results for stage in result.stages]
        stdout_join = "\n".join(r.stdout for r in results if r.stdout)
        stderr_join = "\n".join(r.stderr for r in results if r.stderr)
        stdout, stdout_meta = _bounded_diagnostic_stream(stdout_join, self._output_max_chars)
        stderr, stderr_meta = _bounded_diagnostic_stream(stderr_join, self._output_max_chars)
        metadata = {
            "stage": stage_name,
            "sample_count": len(results),
            "planned_sample_count": int(stage.get("samples", len(results))),
            "metric_aggregation": aggregation_policy,
            "samples": [r.to_dict() for r in results],
            "diagnostic_output": {
                "policy": "aggregate_sample_outputs_then_truncate",
                "max_chars": self._output_max_chars,
                "stdout": stdout_meta,
                "stderr": stderr_meta,
            },
        }
        if results:
            boundary = results[0].metadata.get("validator_boundary")
            if isinstance(boundary, dict) and all(
                sample.metadata.get("validator_boundary") == boundary for sample in results[1:]
            ):
                metadata["validator_boundary"] = copy.deepcopy(boundary)
        evaluator_mode = (
            results[0].metadata.get("evaluator_mode")
            if results and isinstance(results[0].metadata, dict)
            else None
        )
        if isinstance(evaluator_mode, str):
            metadata["evaluator_mode"] = evaluator_mode
        if validate_path is not None:
            metadata.update(_evaluator_path_metadata(validate_path, self._problem.problem_dir))
        else:
            metadata["evaluator_mode"] = "embedded_evaluate"
            metadata["candidate_evaluator"] = _candidate_evaluator_metadata(
                results[0].metadata if results else {}
            )
        _add_metric_bound_diagnostics(metadata, self._problem, metrics)
        metadata.update(scoring_metadata)
        if valid:
            error = None
        elif scoring_metadata.get("constraint_checks", {}).get("feasible") is False:
            error = CONSTRAINT_VIOLATION_ERROR
        else:
            error = next((r.error for r in results if r.error), "sample_invalid")
        return EvaluationResult(
            fitness=fitness,
            metrics=metrics,
            is_valid=valid,
            stages=stages,
            stdout=stdout,
            stderr=stderr,
            error=error,
            elapsed_sec=sum(r.elapsed_sec for r in results),
            metadata=metadata,
        )


def _constraint_violation_result(
    metrics: dict,
    report: ConstraintReport,
    stage_name: str,
    stdout: str,
    stderr: str,
    elapsed: float,
    metadata: dict,
) -> "EvaluationResult":
    """Mark an evaluator-valid but infeasible candidate invalid.

    The evaluator's own ``is_valid`` verdict is kept in metadata; the margins
    stay in ``metadata["constraint_checks"]`` and never enter the fitness.
    """
    metrics = dict(metrics)
    metadata["evaluator_reported_is_valid"] = bool(metrics.get("is_valid", False))
    metrics["is_valid"] = False
    metadata["constraint_checks"] = report.to_record()
    return EvaluationResult(
        fitness=CONSTRAINT_VIOLATION_FITNESS,
        metrics=metrics,
        is_valid=False,
        stages=[
            EvaluationStageResult(
                name=stage_name,
                passed=False,
                score=CONSTRAINT_VIOLATION_FITNESS,
                metrics=metrics,
                stdout=stdout,
                stderr=stderr,
                error=CONSTRAINT_VIOLATION_ERROR,
                elapsed_sec=elapsed,
            )
        ],
        stdout=stdout,
        stderr=stderr,
        error=CONSTRAINT_VIOLATION_ERROR,
        elapsed_sec=elapsed,
        metadata=metadata,
    )


def _acknowledged_callback(
    callback_kind: str,
    invoke,
    *,
    operation_id: str,
    checkpoint_id: str,
    state_sha256: str,
    result: "EvaluationResult",
    observation,
) -> dict:
    """Run one durable callback and validate its acknowledgement."""

    try:
        return validate_durable_acknowledgement(
            invoke(),
            operation_id=operation_id,
            checkpoint_id=checkpoint_id,
            state_artifact_sha256=state_sha256,
        )
    except EvaluationObservationError as exc:
        exc.callback_kind = callback_kind
        exc.result = result
        exc.observation = observation
        raise
    except Exception as exc:
        raise EvaluationObservationError(
            f"{callback_kind} callback failed: {exc.__class__.__name__}: "
            f"{redact_sensitive_text(str(exc))}",
            callback_kind=callback_kind,
            result=result,
            observation=observation,
        ) from exc


def _sample_execution_metadata(
    *,
    requested_workers: int,
    effective_workers: int,
    planned_samples: int,
    completed_samples: int,
    sample_elapsed_sec_sum: float,
    wall_clock_elapsed_sec: float,
) -> dict:
    sample_elapsed_sec_sum = max(0.0, float(sample_elapsed_sec_sum))
    wall_clock_elapsed_sec = max(0.0, float(wall_clock_elapsed_sec))
    compression_ratio = (
        sample_elapsed_sec_sum / wall_clock_elapsed_sec
        if wall_clock_elapsed_sec > 0.0
        else None
    )
    return {
        "mode": "thread_pool" if effective_workers > 1 else "serial",
        "requested_workers": requested_workers,
        "effective_workers": effective_workers,
        "planned_samples": planned_samples,
        "completed_samples": completed_samples,
        "deterministic_result_order": "sample_index",
        "sample_elapsed_sec_sum": sample_elapsed_sec_sum,
        "wall_clock_elapsed_sec": wall_clock_elapsed_sec,
        "wall_clock_compression_ratio": compression_ratio,
        "wall_clock_compression_observed": (
            compression_ratio is not None and compression_ratio > 1.0
        ),
    }


@dataclass
class EvaluationStageResult:
    name: str
    passed: bool
    score: float | None = None
    metrics: dict = field(default_factory=dict)
    stdout: str = ""
    stderr: str = ""
    error: str | None = None
    elapsed_sec: float = 0.0
    metadata: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.name = _validate_evaluation_stage_name(self.name)
        self.passed = _validate_evaluation_bool("EvaluationStageResult.passed", self.passed)
        self.score = _validate_evaluation_number(
            "EvaluationStageResult.score",
            self.score,
            allow_none=True,
        )
        self.metrics = _validate_evaluation_metrics(
            "EvaluationStageResult.metrics",
            self.metrics,
        )
        self.stdout = _validate_evaluation_text("EvaluationStageResult.stdout", self.stdout)
        self.stderr = _validate_evaluation_text("EvaluationStageResult.stderr", self.stderr)
        self.error = _validate_evaluation_text(
            "EvaluationStageResult.error",
            self.error,
            allow_none=True,
        )
        self.elapsed_sec = _validate_evaluation_number(
            "EvaluationStageResult.elapsed_sec",
            self.elapsed_sec,
            minimum=0.0,
        )
        self.metadata = _validate_evaluation_metadata(
            "EvaluationStageResult.metadata",
            self.metadata,
        )

    def to_dict(self) -> dict:
        self.__post_init__()
        return {
            "name": self.name,
            "passed": self.passed,
            "score": self.score,
            "metrics": self.metrics,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "error": self.error,
            "elapsed_sec": self.elapsed_sec,
            "metadata": self.metadata,
        }


@dataclass
class EvaluationResult:
    fitness: float
    metrics: dict
    is_valid: bool
    stages: list[EvaluationStageResult] = field(default_factory=list)
    stdout: str = ""
    stderr: str = ""
    error: str | None = None
    elapsed_sec: float = 0.0
    metadata: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.fitness = _validate_evaluation_number("EvaluationResult.fitness", self.fitness)
        self.metrics = _validate_evaluation_metrics("EvaluationResult.metrics", self.metrics)
        self.is_valid = _validate_evaluation_bool("EvaluationResult.is_valid", self.is_valid)
        if not isinstance(self.stages, list):
            raise ValueError("EvaluationResult.stages must be a list of EvaluationStageResult")
        normalized_stages: list[EvaluationStageResult] = []
        for index, stage in enumerate(self.stages):
            if not isinstance(stage, EvaluationStageResult):
                raise ValueError(
                    "EvaluationResult.stages "
                    f"must contain EvaluationStageResult objects at index {index}"
                )
            stage.__post_init__()
            normalized_stages.append(stage)
        self.stages = normalized_stages
        self.stdout = _validate_evaluation_text("EvaluationResult.stdout", self.stdout)
        self.stderr = _validate_evaluation_text("EvaluationResult.stderr", self.stderr)
        self.error = _validate_evaluation_text(
            "EvaluationResult.error",
            self.error,
            allow_none=True,
        )
        self.elapsed_sec = _validate_evaluation_number(
            "EvaluationResult.elapsed_sec",
            self.elapsed_sec,
            minimum=0.0,
        )
        self.metadata = _validate_evaluation_metadata(
            "EvaluationResult.metadata",
            self.metadata,
        )

    def __float__(self) -> float:
        return self.fitness

    def __eq__(self, other: object) -> bool:
        if isinstance(other, (int, float)):
            return self.fitness == float(other)
        return super().__eq__(other)

    def __sub__(self, other: object) -> float:
        if isinstance(other, (int, float)):
            return self.fitness - float(other)
        return NotImplemented

    def __rsub__(self, other: object) -> float:
        if isinstance(other, (int, float)):
            return float(other) - self.fitness
        return NotImplemented

    def to_dict(self) -> dict:
        self.__post_init__()
        return {
            "fitness": self.fitness,
            "metrics": self.metrics,
            "is_valid": self.is_valid,
            "stages": [stage.to_dict() for stage in self.stages],
            "stdout": self.stdout,
            "stderr": self.stderr,
            "error": self.error,
            "elapsed_sec": self.elapsed_sec,
            "metadata": self.metadata,
            "accounting": evaluation_accounting(self),
        }


def _validate_evaluation_stage_name(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("EvaluationStageResult.name must be a manifest-safe stage label")
    if redact_sensitive_text(value) != value:
        raise ValueError("EvaluationStageResult.name must be a manifest-safe stage label")
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:\-\[\]]{0,191}", value) is None:
        raise ValueError("EvaluationStageResult.name must be a manifest-safe stage label")
    return value


def _validate_evaluation_bool(label: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{label} must be boolean")
    return value


def _validate_evaluation_number(
    label: str,
    value: object,
    *,
    allow_none: bool = False,
    minimum: float | None = None,
) -> float | None:
    if value is None and allow_none:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{label} must be finite")
    if minimum is not None and number < minimum:
        raise ValueError(f"{label} must be >= {minimum}")
    return number


def _validate_evaluation_metrics(label: str, value: object) -> dict:
    try:
        return validate_program_metrics(value)
    except ValueError as exc:
        raise ValueError(f"{label} must be JSON-safe finite metrics") from exc


def _validate_evaluation_metadata(label: str, value: object) -> dict:
    try:
        return validate_program_metadata(value, label)
    except ValueError as exc:
        raise ValueError(f"{label} must be JSON-safe metadata") from exc


def _validate_evaluation_text(
    label: str,
    value: object,
    *,
    allow_none: bool = False,
) -> str | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    text = _redact_secrets(value)
    if len(text) > _EVALUATION_RESULT_TEXT_MAX_CHARS:
        raise ValueError(
            f"{label} must be <= {_EVALUATION_RESULT_TEXT_MAX_CHARS} characters"
        )
    return text


def evaluation_accounting(result: EvaluationResult | dict) -> dict:
    """Return durable evaluator work counters for a structured evaluation."""
    accounting = {key: 0 for key in _ACCOUNTING_KEYS}
    accounting["schema"] = "evaluator_accounting_v1"
    _add_evaluation_accounting(accounting, result)
    return accounting


def _add_evaluation_accounting(accounting: dict, result: EvaluationResult | dict) -> None:
    if isinstance(result, EvaluationResult):
        metadata = result.metadata if isinstance(result.metadata, dict) else {}
        error = result.error
    elif isinstance(result, dict):
        embedded = result.get("accounting")
        if isinstance(embedded, dict):
            _add_embedded_accounting(accounting, embedded)
            return
        metadata = result.get("metadata") if isinstance(result.get("metadata"), dict) else {}
        error = result.get("error")
    else:
        return

    configured = metadata.get("configured_stage_results")
    if isinstance(configured, list):
        for record in configured:
            if not isinstance(record, dict):
                continue
            embedded_result = {
                "metadata": record.get("metadata") if isinstance(record.get("metadata"), dict) else {},
                "error": record.get("error"),
            }
            _add_evaluation_accounting(accounting, embedded_result)
        return

    samples = metadata.get("samples")
    if isinstance(samples, list):
        for sample in samples:
            if isinstance(sample, dict):
                _add_evaluation_accounting(accounting, sample)
        return

    attempts = metadata.get("attempts")
    if isinstance(attempts, list):
        if _is_configured_stage_metadata(metadata):
            accounting["configured_stage_samples"] += 1
        spawned = [
            attempt for attempt in attempts
            if not (
                isinstance(attempt, dict)
                and attempt.get("error") == RESOURCE_BUDGET_EXHAUSTED_ERROR
            )
        ]
        accounting["subprocess_attempts"] += len(spawned)
        accounting["retry_attempts"] += max(0, len(spawned) - 1)
        for attempt in attempts:
            if isinstance(attempt, dict):
                _add_accounting_error(accounting, attempt.get("error"))
        if not attempts:
            _add_accounting_error(accounting, error)
        return

    if _metadata_has_subprocess_attempt(metadata):
        accounting["subprocess_attempts"] += 1
    _add_accounting_error(accounting, error)


def _add_embedded_accounting(accounting: dict, embedded: dict) -> None:
    for key in _ACCOUNTING_KEYS:
        value = embedded.get(key, 0)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            accounting[key] += value


def _is_configured_stage_metadata(metadata: dict) -> bool:
    stage = metadata.get("stage")
    return isinstance(stage, dict) and "stage_index" in stage


def _metadata_has_subprocess_attempt(metadata: dict) -> bool:
    if not isinstance(metadata.get("validate_path"), str):
        return False
    if "resource_budget_refusal" in metadata:
        return False
    if "materialization_error" in metadata:
        return False
    return True


def _add_accounting_error(accounting: dict, error: object) -> None:
    if error == "timeout" or (
        isinstance(error, str)
        and error
        in {
            "candidate_build_timeout",
            "candidate_runner_timeout",
            "candidate_toolchain_probe_timeout",
        }
    ):
        accounting["timeout_count"] += 1
    elif error == "sample_budget_exhausted":
        accounting["sample_budget_exhaustions"] += 1
    elif error == "stage_budget_exhausted":
        accounting["stage_budget_exhaustions"] += 1


@dataclass
class _ValidatorProcessResult:
    returncode: int | None
    stdout: str
    stderr: str
    stream_decoding: dict = field(default_factory=dict)
    timed_out: bool = False
    cleanup: dict = field(default_factory=dict)
    resource_usage: dict | None = None


@dataclass
class _AttemptResourceScope:
    """Per-attempt limits and process usage, bound to the running thread."""

    allocation: EvaluatorResourceAllocation
    process_usage: list[dict] = field(default_factory=list)

    def usage(self, elapsed_sec: float) -> EvaluatorResourceUsage:
        user = system = None
        peak = None
        signals: list[str] = []
        methods = sorted({str(item.get("measurement")) for item in self.process_usage})
        for item in self.process_usage:
            if item.get("cpu_user_sec") is not None:
                user = (user or 0.0) + float(item["cpu_user_sec"])
            if item.get("cpu_system_sec") is not None:
                system = (system or 0.0) + float(item["cpu_system_sec"])
            if item.get("peak_memory_bytes") is not None:
                peak = max(peak or 0, int(item["peak_memory_bytes"]))
            signals.extend(item.get("limit_signals", []))
        return EvaluatorResourceUsage(
            elapsed_sec=max(0.0, float(elapsed_sec)),
            cpu_user_sec=user,
            cpu_system_sec=system,
            peak_memory_bytes=peak,
            measurement="+".join(methods) if methods else "wall_clock_only",
            limit_signals=signals,
        )


@dataclass
class _EvaluatorAllowanceContext:
    allowance: EvaluatorAllowance
    evaluation_id: str = field(default_factory=lambda: uuid4().hex)
    attempts: list[dict] = field(default_factory=list)
    lock: Any = field(default_factory=__import__("threading").Lock)

    def record_attempt(self, record: dict) -> None:
        with self.lock:
            self.attempts.append(record)


def _attach_evaluator_allowance(
    result: "EvaluationResult", context: _EvaluatorAllowanceContext | None
) -> "EvaluationResult":
    if context is None:
        return result
    with context.lock:
        attempts = copy.deepcopy(context.attempts)
    consumed = {
        "attempts": sum(1 for item in attempts if item["started"]),
        "samples": len(
            {
                item["sample_key"]
                for item in attempts
                if item["started"] and item["attempt"] == 0
            }
        ),
        "retries": sum(
            1 for item in attempts if item["attempt"] > 0 and item["started"]
        ),
        "seconds": sum(
            item["consumed_seconds"] for item in attempts if item["started"]
        ),
    }
    result.metadata = dict(result.metadata)
    result.metadata["evaluator_allowance"] = {
        "reservations": attempts,
        "consumed": consumed,
    }
    runtime = result.metadata.get("runtime")
    if not isinstance(runtime, dict):
        runtime = {}
        result.metadata["runtime"] = runtime
    runtime["consumed"] = copy.deepcopy(consumed)
    return result


def _allowance_refused_result(
    workspace: CandidateWorkspace,
    validate_path: Path | None,
    problem: Problem,
    stage_name: str,
    stage_context: dict,
    network_policy: str,
) -> "EvaluationResult":
    metadata = _eval_metadata(
        workspace, validate_path, problem.problem_dir, stage_context,
        network_policy=network_policy,
    )
    metadata["resource_budget_refusal"] = {
        "reason": RESOURCE_BUDGET_EXHAUSTED_ERROR,
        "subprocess_spawned": False,
        "reservation": "evaluator_allowance",
    }
    metadata["synthetic_metrics"] = _synthetic_failure_metric_metadata(problem, -0.2)
    metrics = _synthetic_failure_metrics(problem, -0.2)
    return EvaluationResult(
        fitness=-0.2, metrics=metrics, is_valid=False,
        stages=[
            EvaluationStageResult(
                name=stage_name,
                passed=False,
                score=-0.2,
                metrics=metrics,
                error=RESOURCE_BUDGET_EXHAUSTED_ERROR,
                metadata=metadata,
            )
        ],
        error=RESOURCE_BUDGET_EXHAUSTED_ERROR,
        metadata=metadata,
    )


_EVALUATOR_ALLOWANCE_CONTEXT: contextvars.ContextVar[_EvaluatorAllowanceContext | None] = (
    contextvars.ContextVar("libreevolve_evaluator_allowance_context", default=None)
)


_ATTEMPT_RESOURCE_SCOPE: contextvars.ContextVar[_AttemptResourceScope | None] = (
    contextvars.ContextVar("libreevolve_attempt_resource_scope", default=None)
)


def _resource_budget_refused_result(
    workspace: CandidateWorkspace,
    validate_path: Path | None,
    problem: Problem,
    stage_name: str,
    stage_context: dict,
    evidence: dict,
    validator_network_policy: str = "host",
) -> "EvaluationResult":
    metadata = _eval_metadata(
        workspace,
        validate_path,
        problem.problem_dir,
        stage_context,
        network_policy=validator_network_policy,
    )
    refusal = {
        "reason": evidence.get("refusal_reason"),
        "allocation_id": evidence.get("allocation_id"),
        "subprocess_spawned": False,
    }
    metadata["resource_budget_refusal"] = refusal
    metadata["resource_accounting"] = evidence
    metadata["synthetic_metrics"] = _synthetic_failure_metric_metadata(problem, -0.2)
    metrics = _synthetic_failure_metrics(problem, -0.2)
    return EvaluationResult(
        fitness=-0.2,
        metrics=metrics,
        is_valid=False,
        stages=[
            EvaluationStageResult(
                name=stage_name,
                passed=False,
                score=-0.2,
                metrics=metrics,
                error=RESOURCE_BUDGET_EXHAUSTED_ERROR,
                elapsed_sec=0.0,
                metadata={"resource_budget_refusal": refusal},
            )
        ],
        error=RESOURCE_BUDGET_EXHAUSTED_ERROR,
        elapsed_sec=0.0,
        metadata=metadata,
    )


@dataclass
class _StageDeadline:
    max_seconds: float | None = None
    started: float = field(default_factory=time.perf_counter)

    @classmethod
    def from_config(cls, value: object) -> "_StageDeadline":
        if value is None:
            return cls(None)
        return cls(float(value))

    def elapsed(self) -> float:
        return time.perf_counter() - self.started

    def remaining(self) -> float | None:
        if self.max_seconds is None:
            return None
        return max(0.0, self.max_seconds - self.elapsed())

    def exhausted(self) -> bool:
        remaining = self.remaining()
        return remaining is not None and remaining <= 0.0


def _stage_budget_metadata(deadline: _StageDeadline) -> dict:
    remaining = deadline.remaining()
    return {
        "policy": "max_stage_seconds",
        "max_stage_seconds": deadline.max_seconds,
        "elapsed_sec": deadline.elapsed(),
        "remaining_sec": remaining,
        "exhausted": remaining is not None and remaining <= 0.0,
    }


def _sample_budget_metadata(deadline: _StageDeadline) -> dict:
    remaining = deadline.remaining()
    return {
        "policy": "max_sample_seconds",
        "max_sample_seconds": deadline.max_seconds,
        "elapsed_sec": deadline.elapsed(),
        "remaining_sec": remaining,
        "exhausted": remaining is not None and remaining <= 0.0,
    }


def _stage_budget_exhausted_result(
    workspace: CandidateWorkspace,
    validate_path: Path | None,
    problem: Problem,
    stage_name: str,
    stage_context: dict,
    deadline: _StageDeadline,
    validator_network_policy: str = "host",
) -> EvaluationResult:
    elapsed = deadline.elapsed()
    metadata = _eval_metadata(
        workspace,
        validate_path,
        problem.problem_dir,
        stage_context,
        network_policy=validator_network_policy,
    )
    metadata["stage_budget"] = _stage_budget_metadata(deadline)
    metadata["synthetic_metrics"] = _synthetic_failure_metric_metadata(problem, -0.2)
    metrics = _synthetic_failure_metrics(problem, -0.2)
    return EvaluationResult(
        fitness=-0.2,
        metrics=metrics,
        is_valid=False,
        stages=[
            EvaluationStageResult(
                name=stage_name,
                passed=False,
                score=-0.2,
                metrics=metrics,
                error="stage_budget_exhausted",
                elapsed_sec=elapsed,
                metadata={"stage_budget": metadata["stage_budget"]},
            )
        ],
        error="stage_budget_exhausted",
        elapsed_sec=elapsed,
        metadata=metadata,
    )


def _sample_budget_exhausted_result(
    workspace: CandidateWorkspace,
    validate_path: Path | None,
    problem: Problem,
    stage_name: str,
    stage_context: dict,
    sample_deadline: _StageDeadline,
    stage_deadline: _StageDeadline | None = None,
    validator_network_policy: str = "host",
) -> EvaluationResult:
    elapsed = sample_deadline.elapsed()
    metadata = _eval_metadata(
        workspace,
        validate_path,
        problem.problem_dir,
        stage_context,
        network_policy=validator_network_policy,
    )
    metadata["sample_budget"] = _sample_budget_metadata(sample_deadline)
    if stage_deadline is not None and stage_deadline.max_seconds is not None:
        metadata["stage_budget"] = _stage_budget_metadata(stage_deadline)
    metadata["synthetic_metrics"] = _synthetic_failure_metric_metadata(problem, -0.2)
    stage_metadata = {"sample_budget": metadata["sample_budget"]}
    if "stage_budget" in metadata:
        stage_metadata["stage_budget"] = metadata["stage_budget"]
    metrics = _synthetic_failure_metrics(problem, -0.2)
    return EvaluationResult(
        fitness=-0.2,
        metrics=metrics,
        is_valid=False,
        stages=[
            EvaluationStageResult(
                name=stage_name,
                passed=False,
                score=-0.2,
                metrics=metrics,
                error="sample_budget_exhausted",
                elapsed_sec=elapsed,
                metadata=stage_metadata,
            )
        ],
        error="sample_budget_exhausted",
        elapsed_sec=elapsed,
        metadata=metadata,
    )


def _mark_stage_budget_exhausted(result: EvaluationResult, deadline: _StageDeadline) -> None:
    budget = _stage_budget_metadata(deadline)
    result.error = "stage_budget_exhausted"
    result.metadata["stage_budget"] = budget
    for stage in result.stages:
        if stage.error == "timeout":
            stage.error = "stage_budget_exhausted"
            stage.metadata["stage_budget"] = budget


def _mark_sample_budget_exhausted(
    result: EvaluationResult,
    sample_deadline: _StageDeadline,
    stage_deadline: _StageDeadline | None = None,
) -> None:
    budget = _sample_budget_metadata(sample_deadline)
    result.error = "sample_budget_exhausted"
    result.metadata["sample_budget"] = budget
    if stage_deadline is not None and stage_deadline.max_seconds is not None:
        result.metadata["stage_budget"] = _stage_budget_metadata(stage_deadline)
    for stage in result.stages:
        if stage.error == "timeout":
            stage.error = "sample_budget_exhausted"
            stage.metadata["sample_budget"] = budget
            if "stage_budget" in result.metadata:
                stage.metadata["stage_budget"] = result.metadata["stage_budget"]


def _syntax_errors(workspace: CandidateWorkspace) -> list[dict]:
    errors: list[dict] = []
    for rel_path, content in sorted(workspace.files.items()):
        if not rel_path.endswith(".py"):
            continue
        try:
            compile(content, rel_path, "exec")
        except SyntaxError as exc:
            errors.append(
                {
                    "path": rel_path,
                    "line": exc.lineno,
                    "offset": exc.offset,
                    "message": exc.msg,
                    "summary": f"{rel_path}: {exc.__class__.__name__}: {exc}",
                }
            )
    return errors


def _candidate_runner_executor(
    stages: list[dict],
    language_runners: list[dict] | None,
    build_systems: list[dict] | None,
    external_command_policy: dict | None,
    *,
    validator_network_policy: str,
    output_max_chars: int,
) -> CandidateRunnerExecutor | None:
    """Validate runner declarations and build the executor (None if unused)."""
    try:
        languages = normalize_language_runners(language_runners)
        builds = normalize_build_systems(build_systems)
        validate_stage_bindings(
            stages,
            languages,
            builds,
            validator_network_policy=validator_network_policy,
        )
        policy = normalize_external_command_policy(external_command_policy)
    except CandidateRunnerConfigError:
        raise
    except ValueError as exc:
        raise CandidateRunnerConfigError(str(exc)) from exc
    if not any(stage.get("mode") == "candidate_runner" for stage in stages):
        return None

    def run_host_process(
        argv: list[str], cwd: Path, timeout_sec: float, env: dict[str, str]
    ) -> ProcessOutcome:
        # Same launcher as validators: new session/process group, Windows
        # kill-on-close job, attempt rlimits, owned-tree kill on timeout.
        res = _run_validator_process(
            list(argv),
            cwd=cwd,
            timeout_sec=timeout_sec,
            env=env,
            validator_network_policy=validator_network_policy,
            python_script_bootstrap=False,
        )
        return ProcessOutcome(
            res.returncode,
            res.stdout,
            res.stderr,
            timed_out=res.timed_out,
            cleanup=dict(res.cleanup),
        )

    return CandidateRunnerExecutor(
        languages,
        builds,
        host_process_runner=run_host_process,
        output_max_chars=output_max_chars,
        external_command_policy=policy,
    )


def _run_validator_process(
    args: list[str],
    cwd: Path,
    timeout_sec: float,
    env: dict[str, str],
    stdin_text: str | None = None,
    validator_network_policy: str = "host",
    python_script_bootstrap: bool = True,
    warm_pool: "WarmEvaluatorPool | None" = None,
) -> _ValidatorProcessResult:
    launch_args = list(args)
    launch_env = dict(env)
    launch_env["LIBREEVOLVE_VALIDATOR_NETWORK_POLICY"] = (
        _validate_validator_network_policy(validator_network_policy)
    )
    release_file: Path | None = None
    if (
        python_script_bootstrap
        and os.name == "nt"
        and len(args) > 1
        and args[1] != "-c"
    ):
        release_file = cwd / f".libreevolve-validator-release-{uuid4().hex}"
        launch_env["LIBREEVOLVE_VALIDATOR_RELEASE"] = str(release_file)
        launch_args = [
            args[0],
            "-c",
            _WINDOWS_VALIDATOR_BOOTSTRAP,
            *args[1:],
        ]
    scope = _ATTEMPT_RESOURCE_SCOPE.get()
    process_limits = (
        scope.allocation.process_limits() if scope is not None
        else {"cpu_time_sec": None, "memory_bytes": None}
    )
    if os.name != "nt":
        launch_args = posix_rlimit_launch_args(
            launch_args,
            cpu_time_sec=process_limits["cpu_time_sec"],
            memory_bytes=process_limits["memory_bytes"],
            python_executable=sys.executable,
        )
    if warm_pool is not None and python_script_bootstrap and release_file is None:
        # Opt-in warm path (#352). It inspects the final launch arguments, so
        # any wrapper it does not recognise keeps this launch cold.
        warm = warm_pool.try_run(
            launch_args,
            cwd=cwd,
            env=launch_env,
            timeout_sec=timeout_sec,
            stdin_bytes=None if stdin_text is None else stdin_text.encode("utf-8"),
        )
        if warm is not None:
            return _warm_validator_process_result(warm, scope)
    rusage_before = _children_rusage() if scope is not None else None
    stdin_bytes = None if stdin_text is None else stdin_text.encode("utf-8")
    kwargs = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL if stdin_bytes is None else subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": launch_env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(launch_args, **kwargs)
    job = _assign_windows_kill_job(
        proc,
        cpu_time_sec=process_limits["cpu_time_sec"],
        memory_bytes=process_limits["memory_bytes"],
    )
    if release_file is not None:
        release_file.write_text("go", encoding="utf-8")
    try:
        stdout_raw, stderr_raw = proc.communicate(
            input=stdin_bytes,
            timeout=timeout_sec,
        )
        job_usage = None
        if job is not None:
            # A background child can outlive ``communicate()``.  Terminate
            # the job and wait (bounded) for its processes to exit so they
            # release handles inside the candidate directory before cleanup.
            _drain_windows_job(job)
            job_usage = _query_windows_job_usage(job) if scope is not None else None
            _close_windows_job(job)
        stdout, stdout_meta = _decode_validator_stream(stdout_raw)
        stderr, stderr_meta = _decode_validator_stream(stderr_raw)
        return _ValidatorProcessResult(
            proc.returncode,
            stdout,
            stderr,
            stream_decoding={
                "policy": "utf-8_replace",
                "stdout": stdout_meta,
                "stderr": stderr_meta,
            },
            resource_usage=_record_process_usage(
                scope, rusage_before, job, job_usage, proc.returncode
            ),
        )
    except subprocess.TimeoutExpired:
        job_drain = _drain_windows_job(job) if job is not None else None
        job_usage = (
            _query_windows_job_usage(job)
            if job is not None and scope is not None
            else None
        )
        job_cleanup = _close_windows_job(job) if job is not None else None
        cleanup = _terminate_process_tree(proc)
        if job is not None:
            cleanup["job_object"] = job_cleanup
            cleanup["job_object_drain"] = job_drain
        try:
            stdout_raw, stderr_raw = proc.communicate(timeout=2.0)
        except subprocess.TimeoutExpired:
            cleanup["direct_kill_after_tree_timeout"] = True
            proc.kill()
            stdout_raw, stderr_raw = proc.communicate(timeout=2.0)
        stdout, stdout_meta = _decode_validator_stream(stdout_raw)
        stderr, stderr_meta = _decode_validator_stream(stderr_raw)
        return _ValidatorProcessResult(
            proc.returncode,
            stdout,
            stderr,
            stream_decoding={
                "policy": "utf-8_replace",
                "stdout": stdout_meta,
                "stderr": stderr_meta,
            },
            timed_out=True,
            cleanup=cleanup,
            resource_usage=_record_process_usage(
                scope, rusage_before, job, job_usage, proc.returncode
            ),
        )


def _warm_validator_process_result(
    warm: "WarmProcessOutcome", scope: "_AttemptResourceScope | None"
) -> _ValidatorProcessResult:
    """Convert a warm-pool outcome into the cold launcher's result shape."""
    stdout, stdout_meta = _decode_validator_stream(warm.stdout)
    stderr, stderr_meta = _decode_validator_stream(warm.stderr)
    cleanup = dict(warm.cleanup)
    cleanup["warm_worker"] = {"worker_id": warm.worker_id, "work_id": warm.work_id}
    if warm.recovery is not None:
        cleanup["warm_worker"]["recovery"] = warm.recovery
    resource_usage = None
    if scope is not None:
        resource_usage = {
            "measurement": "unmeasured",
            "cpu_user_sec": None,
            "cpu_system_sec": None,
            "peak_memory_bytes": None,
            "limit_signals": [],
        }
        if warm.rusage is not None:
            resource_usage.update(
                {
                    "measurement": "warm_worker_wait4",
                    "cpu_user_sec": warm.rusage.get("cpu_user_sec"),
                    "cpu_system_sec": warm.rusage.get("cpu_system_sec"),
                    "peak_memory_bytes": warm.rusage.get("peak_memory_bytes"),
                    "attribution": "single_child_wait4",
                }
            )
        returncode = warm.returncode
        sigxcpu = getattr(signal, "SIGXCPU", None)
        if (
            returncode is not None
            and returncode < 0
            and sigxcpu is not None
            and -returncode == int(sigxcpu)
        ):
            resource_usage["limit_signals"].append("cpu_time")
        scope.process_usage.append(resource_usage)
    return _ValidatorProcessResult(
        warm.returncode,
        stdout,
        stderr,
        stream_decoding={
            "policy": "utf-8_replace",
            "stdout": stdout_meta,
            "stderr": stderr_meta,
        },
        timed_out=warm.timed_out,
        cleanup=cleanup,
        resource_usage=resource_usage,
    )


def _children_rusage() -> tuple[float, float, int] | None:
    """Return reaped-children CPU seconds and max RSS bytes on POSIX."""
    if os.name == "nt":
        return None
    try:
        import resource
    except ImportError:
        return None
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    # ru_maxrss is KiB on Linux and bytes on macOS.
    scale = 1 if sys.platform == "darwin" else 1024
    return float(usage.ru_utime), float(usage.ru_stime), int(usage.ru_maxrss) * scale


def _record_process_usage(
    scope: "_AttemptResourceScope | None",
    rusage_before: tuple[float, float, int] | None,
    job: dict | None,
    job_usage: dict | None,
    returncode: int | None,
) -> dict | None:
    """Measure one validator process and append it to the attempt scope."""
    if scope is None:
        return None
    record: dict = {
        "measurement": "unmeasured",
        "cpu_user_sec": None,
        "cpu_system_sec": None,
        "peak_memory_bytes": None,
        "limit_signals": [],
    }
    if job_usage is not None and job_usage.get("queried"):
        record.update(
            {
                "measurement": "windows_job_object_accounting",
                "cpu_user_sec": job_usage.get("cpu_user_sec"),
                "cpu_system_sec": job_usage.get("cpu_system_sec"),
                "peak_memory_bytes": job_usage.get("peak_job_memory_bytes"),
            }
        )
    elif rusage_before is not None:
        after = _children_rusage()
        if after is not None:
            # RUSAGE_CHILDREN is process wide: concurrent evaluator threads
            # reaping their own children inside this window are included.
            record.update(
                {
                    "measurement": "posix_rusage_children_delta",
                    "cpu_user_sec": max(0.0, after[0] - rusage_before[0]),
                    "cpu_system_sec": max(0.0, after[1] - rusage_before[1]),
                    "peak_memory_bytes": (
                        after[2] if after[2] > rusage_before[2] else None
                    ),
                    "attribution": "process_wide_children_window",
                }
            )
    if os.name != "nt" and returncode is not None and returncode < 0:
        sigxcpu = getattr(signal, "SIGXCPU", None)
        if sigxcpu is not None and -returncode == int(sigxcpu):
            record["limit_signals"].append("cpu_time")
    if (
        os.name == "nt"
        and returncode == _WINDOWS_ERROR_NOT_ENOUGH_QUOTA
        and job is not None
        and "cpu_time_limit_sec" in job
    ):
        record["limit_signals"].append("cpu_time")
    if job is not None and job.get("error") and (
        "cpu_time_limit_sec" in job or "job_memory_limit_bytes" in job
    ):
        # The job object could not carry the requested limits; the attempt
        # ran without them and the evidence says so.
        record["limit_enforcement_error"] = job["error"]
    scope.process_usage.append(record)
    return record


def _query_windows_job_usage(assignment: dict) -> dict:
    """Read CPU time and peak committed memory from a Windows job object."""
    result: dict = {"queried": False}
    if os.name != "nt" or not assignment.get("assigned") or "handle" not in assignment:
        return result
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        basic = _JOBOBJECT_BASIC_ACCOUNTING_INFORMATION()
        if not kernel32.QueryInformationJobObject(
            assignment["handle"],
            _JobObjectBasicAccountingInformation,
            ctypes.byref(basic),
            ctypes.sizeof(basic),
            None,
        ):
            result["error"] = f"QueryInformationJobObject failed: {ctypes.get_last_error()}"
            return result
        extended = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        peak = None
        if kernel32.QueryInformationJobObject(
            assignment["handle"],
            _JobObjectExtendedLimitInformation,
            ctypes.byref(extended),
            ctypes.sizeof(extended),
            None,
        ):
            peak = int(extended.PeakJobMemoryUsed)
        result.update(
            {
                "queried": True,
                "cpu_user_sec": int(basic.TotalUserTime) / _WINDOWS_100NS_PER_SEC,
                "cpu_system_sec": int(basic.TotalKernelTime) / _WINDOWS_100NS_PER_SEC,
                "peak_job_memory_bytes": peak,
            }
        )
    except Exception as exc:
        result.update(_bounded_cleanup_error(exc))
    return result


def _canonical_evaluator_temp_path(path: str | Path) -> Path:
    """Resolve host aliases before using an internal path as a workspace root.

    macOS exposes its temporary directory through a ``/var`` symlink to
    ``/private/var``.  Candidate workspace materialization deliberately
    rejects linked ancestors for caller supplied roots, so internal evaluator
    roots must use the physical spelling before materialization.
    """
    return Path(path).resolve()


def _terminate_process_tree(proc: subprocess.Popen) -> dict:
    result = {
        "pid": proc.pid,
        "attempted": True,
        "output_policy": {
            "policy": "redact_then_truncate",
            "max_chars": _TIMEOUT_CLEANUP_OUTPUT_MAX_CHARS,
        },
    }
    if proc.poll() is not None:
        result.update({"method": "already_exited", "returncode": proc.returncode})
        return result
    if os.name == "nt":
        result["method"] = "taskkill"
        try:
            completed = subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                text=True,
                timeout=5.0,
            )
            result.update(
                {
                    "returncode": completed.returncode,
                    **_bounded_cleanup_output(completed.stdout, completed.stderr),
                }
            )
            if completed.returncode != 0:
                child_pids = _reported_taskkill_child_pids(
                    completed.stdout,
                    completed.stderr,
                    root_pid=proc.pid,
                )
                if child_pids:
                    result["reported_child_pids"] = child_pids
                    result["direct_child_kill"] = _terminate_windows_reported_pids(child_pids)
        except (FileNotFoundError, subprocess.SubprocessError) as exc:
            result.update({"fallback": "kill", **_bounded_cleanup_error(exc)})
            proc.kill()
    else:
        result["method"] = "killpg"
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            result["returncode"] = 0
        except ProcessLookupError:
            result.update({"returncode": 0, "already_exited": True})
        except OSError as exc:
            result.update({"fallback": "kill", **_bounded_cleanup_error(exc)})
            proc.kill()
    return result


def _reported_taskkill_child_pids(
    stdout: str | None,
    stderr: str | None,
    *,
    root_pid: int,
) -> list[int]:
    text = "\n".join(part for part in (stdout or "", stderr or "") if part)
    pids = sorted({int(value) for value in re.findall(r"\bPID\s+(\d+)\b", text)})
    return [pid for pid in pids if pid != root_pid]


def _terminate_windows_reported_pids(pids: list[int]) -> list[dict]:
    attempts = []
    for pid in pids:
        record: dict = {
            "pid": pid,
            "method": "taskkill_pid",
            "output_policy": {
                "policy": "redact_then_truncate",
                "max_chars": _TIMEOUT_CLEANUP_OUTPUT_MAX_CHARS,
            },
        }
        try:
            completed = subprocess.run(
                ["taskkill", "/PID", str(pid), "/F"],
                capture_output=True,
                text=True,
                timeout=5.0,
            )
            record.update(
                {
                    "returncode": completed.returncode,
                    **_bounded_cleanup_output(completed.stdout, completed.stderr),
                }
            )
            if completed.returncode != 0:
                record["fallback"] = "terminate_process"
                record["terminate_process"] = _terminate_windows_pid(pid)
        except (FileNotFoundError, subprocess.SubprocessError) as exc:
            record.update({"fallback": "terminate_process", **_bounded_cleanup_error(exc)})
            record["terminate_process"] = _terminate_windows_pid(pid)
        attempts.append(record)
    return attempts


def _terminate_windows_pid(pid: int) -> dict:
    result = {"pid": pid, "attempted": True, "method": "TerminateProcess"}
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(_PROCESS_TERMINATE, False, int(pid))
        if not handle:
            result["opened"] = False
            result["error"] = f"OpenProcess failed: {ctypes.get_last_error()}"
            return result
        result["opened"] = True
        try:
            ok = bool(kernel32.TerminateProcess(handle, 1))
            result["terminated"] = ok
            if not ok:
                result["error"] = f"TerminateProcess failed: {ctypes.get_last_error()}"
        finally:
            result["closed"] = bool(kernel32.CloseHandle(handle))
    except Exception as exc:
        result.update(_bounded_cleanup_error(exc))
    return result


def _assign_windows_kill_job(
    proc: subprocess.Popen,
    *,
    cpu_time_sec: float | None = None,
    memory_bytes: int | None = None,
):
    if os.name != "nt":
        return None
    assignment = {"attempted": True, "assigned": False, "kill_on_close": True}
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            assignment["error"] = f"CreateJobObjectW failed: {ctypes.get_last_error()}"
            return assignment
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        flags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if cpu_time_sec is not None:
            flags |= _JOB_OBJECT_LIMIT_JOB_TIME
            info.BasicLimitInformation.PerJobUserTimeLimit = int(
                math.ceil(float(cpu_time_sec) * _WINDOWS_100NS_PER_SEC)
            )
            assignment["cpu_time_limit_sec"] = float(cpu_time_sec)
        if memory_bytes is not None:
            flags |= _JOB_OBJECT_LIMIT_JOB_MEMORY
            info.JobMemoryLimit = int(memory_bytes)
            assignment["job_memory_limit_bytes"] = int(memory_bytes)
        info.BasicLimitInformation.LimitFlags = flags
        ok = kernel32.SetInformationJobObject(
            handle,
            _JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            assignment["error"] = f"SetInformationJobObject failed: {ctypes.get_last_error()}"
            kernel32.CloseHandle(handle)
            return assignment
        if not kernel32.AssignProcessToJobObject(handle, int(proc._handle)):
            assignment["error"] = f"AssignProcessToJobObject failed: {ctypes.get_last_error()}"
            kernel32.CloseHandle(handle)
            return assignment
        assignment.update({"assigned": True, "handle": handle})
        return assignment
    except Exception as exc:
        assignment.update(_bounded_cleanup_error(exc))
        return assignment


def _close_windows_job(assignment: dict) -> dict:
    result = {
        key: value for key, value in assignment.items()
        if key != "handle"
    }
    result.setdefault("closed", False)
    if not assignment.get("assigned") or "handle" not in assignment:
        return result
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        result["closed"] = bool(kernel32.CloseHandle(assignment["handle"]))
    except Exception as exc:
        result.update(_bounded_cleanup_error(exc))
    return result


def _drain_windows_job(
    assignment: dict,
    *,
    timeout_sec: float = _WINDOWS_JOB_DRAIN_TIMEOUT_SEC,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict:
    """Terminate every process in a Windows kill job and wait for them to exit.

    Closing a kill-on-close job terminates its processes asynchronously, so a
    background child may still hold a handle in the candidate directory when
    temporary-directory cleanup starts.  This waits a bounded time for the
    job's active process count to reach zero.  It never raises; failures are
    recorded in the returned dict.  It is a no-op off Windows.
    """
    result: dict = {"attempted": False}
    if os.name != "nt" or not assignment.get("assigned") or "handle" not in assignment:
        return result
    result.update({"attempted": True, "timeout_sec": timeout_sec, "drained": False})
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = assignment["handle"]
        if not kernel32.TerminateJobObject(handle, 1):
            result["terminate_error"] = f"TerminateJobObject failed: {ctypes.get_last_error()}"
        info = _JOBOBJECT_BASIC_ACCOUNTING_INFORMATION()
        deadline = monotonic() + timeout_sec
        while True:
            ok = kernel32.QueryInformationJobObject(
                handle,
                _JobObjectBasicAccountingInformation,
                ctypes.byref(info),
                ctypes.sizeof(info),
                None,
            )
            if not ok:
                result["error"] = f"QueryInformationJobObject failed: {ctypes.get_last_error()}"
                return result
            result["active_processes"] = int(info.ActiveProcesses)
            if info.ActiveProcesses == 0:
                result["drained"] = True
                return result
            if monotonic() >= deadline:
                result["timed_out"] = True
                return result
            sleep(_WINDOWS_JOB_DRAIN_POLL_SEC)
    except Exception as exc:
        result.update(_bounded_cleanup_error(exc))
    return result


class CandidateTempCleanupError(OSError):
    """Raised when an evaluator temporary directory could not be removed.

    The candidate files under :attr:`path` may still exist on disk.
    """

    def __init__(self, message: str, path: str, attempts: int) -> None:
        super().__init__(message)
        self.path = path
        self.attempts = attempts


def _is_windows_sharing_violation(exc: BaseException) -> bool:
    return (
        isinstance(exc, OSError)
        and getattr(exc, "winerror", None) == _WINDOWS_ERROR_SHARING_VIOLATION
    )


def _remove_temp_tree_with_windows_retry(
    path: str,
    remover: Callable[[], None],
    *,
    budget_sec: float = _WINDOWS_TEMP_CLEANUP_BUDGET_SEC,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> int:
    """Run ``remover`` to delete ``path`` and return the number of attempts.

    On POSIX the remover runs exactly once and any error propagates
    unchanged.  On Windows, only ``ERROR_SHARING_VIOLATION`` (WinError 32,
    a handle still held by an exiting process) is retried, with exponential
    backoff bounded by ``budget_sec``.  Any other error propagates at once.
    If sharing violations persist past the budget, a
    :class:`CandidateTempCleanupError` naming the left-behind path is raised
    from the last error.
    """
    if os.name != "nt":
        remover()
        return 1
    deadline = monotonic() + budget_sec
    delay = _WINDOWS_TEMP_CLEANUP_INITIAL_DELAY_SEC
    attempts = 0
    while True:
        attempts += 1
        try:
            remover()
            return attempts
        except OSError as exc:
            if not _is_windows_sharing_violation(exc):
                raise
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise CandidateTempCleanupError(
                    "evaluator temporary directory cleanup failed after "
                    f"{attempts} attempts over {budget_sec:g}s because a "
                    "process still holds a file handle (WinError 32); "
                    f"candidate files may remain at {path!r}",
                    path,
                    attempts,
                ) from exc
            sleep(min(delay, remaining))
            delay = min(delay * 2, _WINDOWS_TEMP_CLEANUP_MAX_DELAY_SEC)


@contextmanager
def _evaluator_temporary_directory(prefix: str | None = None) -> Iterator[str]:
    """``tempfile.TemporaryDirectory`` with bounded Windows handle-race retry.

    POSIX cleanup is the standard library cleanup, run once.  When the body
    raises and cleanup also fails, the original exception is re-raised with a
    note naming the directory that may have been left behind.
    """
    manager = tempfile.TemporaryDirectory(prefix=prefix)
    name = manager.__enter__()

    def remove() -> None:
        # ``TemporaryDirectory.__exit__`` runs its cleanup, which is safe to
        # repeat: it only removes the tree while the directory still exists.
        manager.__exit__(None, None, None)

    try:
        yield name
    except BaseException as exc:
        try:
            _remove_temp_tree_with_windows_retry(name, remove)
        except Exception as cleanup_exc:
            exc.add_note(
                f"evaluator temporary directory cleanup also failed; candidate "
                f"files may remain at {name!r}: {cleanup_exc}"
            )
        raise
    _remove_temp_tree_with_windows_retry(name, remove)


def _decode_validator_stream(raw: object) -> tuple[str, dict]:
    if raw is None:
        raw_bytes = b""
    elif isinstance(raw, bytes):
        raw_bytes = raw
    elif isinstance(raw, str):
        text = raw
        encoded = text.encode("utf-8", errors="replace")
        return text, {
            "encoding": "utf-8",
            "errors": "replace",
            "byte_count": len(encoded),
            "decoded_chars": len(text),
            "replacement_chars": text.count("\ufffd"),
            "malformed": False,
            "source": "text",
        }
    else:
        text = str(raw)
        encoded = text.encode("utf-8", errors="replace")
        return text, {
            "encoding": "utf-8",
            "errors": "replace",
            "byte_count": len(encoded),
            "decoded_chars": len(text),
            "replacement_chars": text.count("\ufffd"),
            "malformed": False,
            "source": "coerced",
        }
    text = raw_bytes.decode("utf-8", errors="replace")
    replacement_chars = text.count("\ufffd")
    return text, {
        "encoding": "utf-8",
        "errors": "replace",
        "byte_count": len(raw_bytes),
        "decoded_chars": len(text),
        "replacement_chars": replacement_chars,
        "malformed": replacement_chars > 0,
        "source": "bytes",
    }


def _bounded_cleanup_output(stdout: str | None, stderr: str | None) -> dict:
    stored_stdout, stdout_meta = _bounded_diagnostic_stream(
        stdout or "", _TIMEOUT_CLEANUP_OUTPUT_MAX_CHARS
    )
    stored_stderr, stderr_meta = _bounded_diagnostic_stream(
        stderr or "", _TIMEOUT_CLEANUP_OUTPUT_MAX_CHARS
    )
    return {
        "stdout": stored_stdout,
        "stderr": stored_stderr,
        "stdout_diagnostics": stdout_meta,
        "stderr_diagnostics": stderr_meta,
    }


def _bounded_cleanup_error(exc: BaseException) -> dict:
    message = f"{exc.__class__.__name__}: {exc}"
    stored, diagnostics = _bounded_diagnostic_stream(
        message, _TIMEOUT_CLEANUP_OUTPUT_MAX_CHARS
    )
    return {"error": stored, "error_diagnostics": diagnostics}


def _eval_metadata(
    workspace: CandidateWorkspace,
    validate_path: Path | None,
    problem_dir: Path,
    stage_context: dict,
    validator_env: dict | None = None,
    artifacts: dict | None = None,
    network_policy: str = "host",
    stdin_metadata: dict | None = None,
) -> dict:
    evaluator_mode = str(stage_context.get("mode", "external_validator"))
    metadata = {
        "primary_file": workspace.primary_file,
        "files": sorted(workspace.files),
        "evaluator_mode": evaluator_mode,
        "validator_boundary": _validator_boundary_metadata(network_policy),
        "stage": _stage_context_metadata(stage_context, problem_dir),
    }
    if validate_path is not None:
        metadata.update(_evaluator_path_metadata(validate_path, problem_dir))
        metadata["evaluator_dependency_policy"] = _evaluator_dependency_metadata(
            validate_path,
            problem_dir,
            stage_context,
        )
    else:
        metadata["candidate_evaluator"] = {
            "entrypoint": workspace.primary_file,
            "callable": "evaluate",
            "signature": "evaluate(eval_inputs)",
            "eval_inputs": _eval_inputs_metadata(
                stage_context.get("eval_inputs", {})
            ),
        }
        metadata["evaluator_dependency_policy"] = {
            "policy": "candidate_primary_module_embedded_evaluate_v1",
            "allowed_scope": "materialized_candidate_workspace",
            "workspace_dependency_policy": (
                "materialized_candidate_files_only_for_workspace_local_modules_and_reads"
            ),
            "runtime_enforced": True,
            "file_count": len(workspace.files),
            "problem_local_dependency_policy": "not_used",
            "outside_problem_policy": "not_constrained_by_this_policy",
        }
    if validator_env is not None:
        metadata["validator_env"] = validator_env
        metadata["stdin"] = stdin_metadata or _validator_stdin_metadata(None)
    if artifacts is not None:
        metadata["artifacts"] = artifacts
    shadowing = stdlib_shadowing_report(workspace.files)
    if shadowing is not None:
        metadata["stdlib_shadowing"] = shadowing
    return metadata


def stdlib_shadowing_modules(files) -> dict[str, list[str]]:
    """Map shadowed standard-library module names to the candidate files.

    A top-level ``name.py`` file or a top-level ``name/`` package directory
    whose ``name`` is a standard-library module (``sys.stdlib_module_names``)
    would shadow that module if the workspace were first on ``sys.path``.
    """
    shadowed: dict[str, list[str]] = {}
    for rel_path in sorted(str(item) for item in files):
        parts = PurePosixPath(rel_path.replace("\\", "/")).parts
        if not parts:
            continue
        if len(parts) == 1:
            if not parts[0].endswith(".py"):
                continue
            top = parts[0][:-3]
        else:
            top = parts[0]
        if top.isidentifier() and top in _STDLIB_MODULE_NAMES:
            shadowed.setdefault(top, []).append(rel_path)
    return shadowed


def stdlib_shadowing_report(files) -> dict | None:
    """Flag candidate files named like stdlib modules, or ``None`` if none.

    The runners isolate such files by placing the workspace after the
    standard library on ``sys.path``; the report records that the candidate
    tried to provide them so callers can surface or reject it.
    """
    shadowed = stdlib_shadowing_modules(files)
    if not shadowed:
        return None
    return {
        "policy": STDLIB_SHADOWING_POLICY,
        "isolation": "workspace_after_stdlib_on_sys_path",
        "modules": sorted(shadowed),
        "files": sorted(path for paths in shadowed.values() for path in paths),
    }


@contextmanager
def _private_result_path() -> Iterator[Path]:
    """Yield a runner result path outside the candidate tree and runner dir.

    The file lives in its own temporary directory under a random name, so a
    candidate cannot guess it relative to its working directory (as it could
    with ``../evaluator_result.json``). The runner also scrubs the path from
    ``sys.argv`` before evaluator or candidate code runs.
    """
    with _evaluator_temporary_directory(prefix="libreevolve-result-") as raw:
        directory = _canonical_evaluator_temp_path(raw)
        yield directory / f"result-{secrets.token_hex(16)}.json"


def _runner_dir_entries(runner_dir: Path) -> frozenset[str]:
    try:
        return frozenset(entry.name for entry in runner_dir.iterdir())
    except OSError:
        return frozenset()


def _runner_dir_tamper(
    runner_dir: Path,
    baseline: frozenset[str],
    expected: tuple[str, ...] = (),
) -> list[str]:
    """Names the subprocess added to the runner-owned directory.

    ``expected`` lists runner-owned names (the private result file) that may
    legitimately appear if the host temporary root aliases both directories.
    """
    return sorted(_runner_dir_entries(runner_dir) - baseline - set(expected))


def _candidate_evaluator_metadata(metadata: dict) -> dict:
    candidate = metadata.get("candidate_evaluator")
    if isinstance(candidate, dict):
        return copy.deepcopy(candidate)
    return {
        "entrypoint": metadata.get("primary_file"),
        "callable": "evaluate",
        "signature": "evaluate(eval_inputs)",
    }


def _embedded_evaluate_data_context(eval_inputs: object) -> dict:
    return {
        "enabled": True,
        "policy": "embedded_candidate_eval_inputs",
        "eval_inputs": _eval_inputs_metadata(eval_inputs),
    }


def _eval_inputs_metadata(eval_inputs: object) -> dict:
    payload = strict_json_dumps(eval_inputs)
    raw = payload.encode("utf-8")
    return {
        "schema": "libreevolve.eval_inputs_provenance.v1",
        "type": type(eval_inputs).__name__,
        "json_bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "retained": False,
    }


def _validator_stdin_source(
    stdin_text: str | None,
    stdin_file: str | Path | None,
    problem_dir: Path,
) -> tuple[str | None, dict]:
    if stdin_text is not None and stdin_file is not None:
        raise ValueError("validator stdin cannot set both stdin_text and stdin_file")
    if stdin_file is None:
        return stdin_text, _validator_stdin_metadata(stdin_text)
    path = Path(str(stdin_file))
    if not path.is_absolute():
        path = problem_dir / path
    resolved = _validate_problem_local_stdin_file_path(path, problem_dir)
    raw = resolved.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("validator stdin_file must be UTF-8 text") from exc
    if len(text) > MAX_EVALUATOR_STDIN_CHARS:
        raise ValueError(
            f"validator stdin_file must be <= {MAX_EVALUATOR_STDIN_CHARS} characters"
        )
    metadata = _validator_stdin_metadata(text)
    metadata.update(
        {
            "policy": "configured_file",
            "source": "problem_local_file",
            "path": _configured_stdin_file_display(resolved, problem_dir),
            "path_hash": hashlib.sha256(str(resolved).encode("utf-8")).hexdigest(),
            "file_bytes": len(raw),
            "file_sha256": hashlib.sha256(raw).hexdigest(),
        }
    )
    return text, metadata


def _validator_filesystem_capabilities() -> dict:
    return {
        "schema": "libreevolve.validator_filesystem_capabilities.v1",
        "policy": "candidate_root_plus_declared_problem_files",
        "enforcement": "python_runner_problem_local_provenance_checks",
        "cwd": {
            "path": "materialized_candidate_root",
            "read": True,
            "write": True,
            "execute": True,
            "lifetime": "temporary_per_attempt",
        },
        "candidate_workspace": {
            "scope": "materialized_candidate_files",
            "read": True,
            "write": True,
            "execute": True,
            "host_filesystem_sandbox": "unsupported",
        },
        "declared_problem_files": {
            "scope": "entrypoint_companion_data_and_stdin_provenance",
            "read": True,
            "write": False,
            "execute": True,
            "undeclared_problem_local_reads": "python_open_and_import_checks_denied",
        },
        "evaluator_artifacts": {
            "write": "bounded_include_globs",
            "copy_out": "hashed_redacted_optional",
            "symlink_policy": "link_metadata_not_unbounded_follow",
        },
        "host_filesystem": {
            "os_sandbox": "unsupported",
            "ambient_access_possible": True,
            "undeclared_host_paths": "not_capability_enforced",
        },
    }


def _validator_resource_limit_policy() -> dict:
    return {
        "schema": "libreevolve.validator_resource_limit_policy.v1",
        "policy": "wall_clock_timeout_only",
        "enforcement": "local_subprocess_timeout_cleanup",
        "wall_clock_timeout": {
            "supported": True,
            "source": "configured_stage_or_sample_timeout",
            "cleanup": "process_group_or_windows_job_object_plus_tree_kill",
        },
        "cpu": {"supported": False, "quota": "unsupported"},
        "memory": {"supported": False, "quota": "unsupported"},
        "gpu": {"supported": False, "quota": "unsupported"},
        "disk": {"supported": False, "quota": "unsupported"},
        "process_count": {"supported": False, "quota": "unsupported"},
        "container_runtime_limits": "unsupported",
        "remaining_gap": (
            "CPU/memory/GPU/disk/process quotas require an external sandbox "
            "or worker runtime"
        ),
    }


def _validator_network_boundary(network_policy: str) -> dict:
    network_policy = _validate_validator_network_policy(network_policy)
    if network_policy == "deny":
        return {
            "network_policy": network_policy,
            "network_egress": "python_socket_denied_not_os_sandbox",
            "network_denial": "python_socket_monkeypatch",
        }
    return {
        "network_policy": network_policy,
        "network_egress": "host_inherited_not_sandboxed",
        "network_denial": "unsupported",
    }


def _validator_boundary_metadata(network_policy: str = "host") -> dict:
    network = _validator_network_boundary(network_policy)
    return {
        "policy": "local_subprocess_boundary_v1",
        "execution": "temporary_local_subprocess",
        "security_sandbox": "unsupported",
        "container": "unsupported",
        "filesystem_capability_model": "candidate_root_plus_declared_problem_files",
        "filesystem_capabilities": _validator_filesystem_capabilities(),
        "network_policy": network["network_policy"],
        "network_egress": network["network_egress"],
        "network_denial": network["network_denial"],
        "network_denial_scope": "python_socket_api_only_not_kernel_or_container",
        "resource_limits": {
            "wall_clock_timeout": "configured_stage_or_sample_timeout",
            "cpu": "unsupported",
            "memory": "unsupported",
            "gpu": "unsupported",
            "disk": "unsupported",
            "process_count": "unsupported",
        },
        "resource_limit_policy": _validator_resource_limit_policy(),
        "secret_boundary": "minimal_environment_allowlist_with_redacted_diagnostics",  # pragma: allowlist secret
    }


def _validator_stdin_metadata(stdin_text: str | None) -> dict:
    if stdin_text is None:
        return {
            "policy": "devnull",
            "interactive_input": "unsupported",
            "generated_input": "unsupported",
        }
    raw = stdin_text.encode("utf-8")
    redacted = redact_sensitive_text(stdin_text)
    return {
        "policy": "configured_text",
        "interactive_input": "fixture_text",
        "generated_input": "unsupported",
        "encoding": "utf-8",
        "chars": len(stdin_text),
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "text_retained": False,
        "redacted": redacted != stdin_text,
        "max_chars": MAX_EVALUATOR_STDIN_CHARS,
    }


def _validate_problem_local_stdin_file_path(path: Path, problem_dir: Path) -> Path:
    resolved_root = problem_dir.resolve()
    resolved = path.resolve(strict=False)
    if resolved_root != resolved and resolved_root not in resolved.parents:
        raise ValueError(
            "validator stdin_file escapes problem directory: "
            f"{_configured_stdin_file_display(resolved, problem_dir)}"
        )
    if not resolved.exists():
        raise ValueError(
            "validator stdin_file does not exist: "
            f"{_configured_stdin_file_display(resolved, problem_dir)}"
        )
    if not resolved.is_file():
        raise ValueError(
            "validator stdin_file is not a file: "
            f"{_configured_stdin_file_display(resolved, problem_dir)}"
        )
    return resolved


def _configured_stdin_file_display(path: Path, problem_dir: Path) -> str:
    resolved = path.resolve(strict=False)
    try:
        display = resolved.relative_to(problem_dir.resolve()).as_posix()
    except ValueError:
        display = f"<outside-problem>/{resolved.name}"
    return redact_sensitive_text(_escape_diagnostic_controls(display))


def _stage_context_config(
    stage: dict,
    stdin_text: str | None,
    stdin_file: str | Path | None,
    problem_dir: Path,
) -> dict:
    config = copy.deepcopy(stage)
    if "eval_inputs" in config:
        config["eval_inputs"] = _eval_inputs_metadata(config["eval_inputs"])
    if "stdin_text" in config or "stdin_file" in config:
        config.pop("stdin_text", None)
        config.pop("stdin_file", None)
        _, stdin_metadata = _validator_stdin_source(
            stdin_text,
            stdin_file,
            problem_dir,
        )
        config["stdin"] = stdin_metadata
    return config


def _materialization_error_metadata(exc: Exception) -> dict:
    message = _bounded_redacted_text(str(exc), 500)
    record = {
        "exception_type": exc.__class__.__name__,
        "message": message,
    }
    if isinstance(exc, CandidateMaterializationError):
        record["reason"] = _bounded_redacted_text(exc.reason, 100)
        record["paths"] = [
            _bounded_redacted_text(path, 240)
            for path in exc.paths[:4]
        ]
    return record


def _validator_output_diagnostics(
    stdout: str,
    stderr: str,
    max_chars: int,
    *,
    stream_decoding: dict | None = None,
) -> tuple[str, str, dict]:
    stored_stdout, stdout_meta = _bounded_diagnostic_stream(stdout, max_chars)
    stored_stderr, stderr_meta = _bounded_diagnostic_stream(stderr, max_chars)
    diagnostic_output = {
        "policy": "decode_utf8_replace_then_redact_then_truncate",
        "max_chars": max_chars,
        "stdout": stdout_meta,
        "stderr": stderr_meta,
    }
    if stream_decoding is not None:
        diagnostic_output["stream_decoding"] = stream_decoding
    return (
        stored_stdout,
        stored_stderr,
        diagnostic_output,
    )


def _bounded_diagnostic_stream(text: str, max_chars: int) -> tuple[str, dict]:
    redacted = _redact_secrets(text)
    stored = _truncate_diagnostic_text(redacted, max_chars)
    return stored, {
        "redacted": redacted != text,
        "redacted_chars": len(redacted),
        "stored_chars": len(stored),
        "truncated": len(stored) < len(redacted),
        "omitted_chars": max(0, len(redacted) - len(stored)),
    }


def _truncate_diagnostic_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    if max_chars <= 0:
        return ""
    suffix = "...<truncated>"
    if max_chars <= len(suffix):
        return suffix[:max_chars]
    return text[: max_chars - len(suffix)] + suffix


HELD_OUT_STREAM_REDACTION_REASON = "held_out_label_in_output"


def _discard_held_out_labeled_text(result: "EvaluationResult") -> None:
    """Drop output streams and diagnostic messages that carry a held-out label.

    Only called when the problem has a held-out partition. A label in text
    means the neighbouring values may be held-out results too, so the whole
    text is discarded rather than edited; ``held_out_redaction`` records which
    texts went, by name only.
    """
    dropped: list[str] = []
    for field in ("stdout", "stderr"):
        if text_has_held_out_label(getattr(result, field, "")):
            setattr(result, field, "")
            dropped.append(field)
    for stage in result.stages:
        for field in ("stdout", "stderr"):
            if text_has_held_out_label(getattr(stage, field, "")):
                setattr(stage, field, "")
                dropped.append(f"stages.{stage.name}.{field}")
    malformed = result.metadata.get("malformed_metrics")
    if isinstance(malformed, dict) and text_has_held_out_label(malformed.get("message")):
        malformed["message"] = "<discarded: held-out label>"
        dropped.append("metadata.malformed_metrics.message")
    if dropped:
        result.metadata["held_out_redaction"] = {
            "reason": HELD_OUT_STREAM_REDACTION_REASON,
            "discarded": dropped,
        }


def _discard_collected_artifacts(artifact_metadata: dict, artifact_dir: Path | None) -> None:
    """Remove artifacts stored for an attempt whose result carried held-out data."""
    collection_id = artifact_metadata.get("collection_id")
    if not artifact_dir or not isinstance(collection_id, str) or not collection_id:
        return
    shutil.rmtree(Path(artifact_dir) / collection_id, ignore_errors=True)


def _malformed_metrics_metadata(exc: Exception) -> dict:
    return {
        "reason": _malformed_metrics_reason(exc),
        "contract": EVALUATE_IO_CONTRACT,
        # Contract violations keep the stable ``ValueError`` category; the
        # typed classification is carried by ``reason``.
        "exception_type": (
            "ValueError"
            if isinstance(exc, EvaluateContractError)
            else exc.__class__.__name__
        ),
        "message": _bounded_redacted_text(str(exc), 500),
    }


def _malformed_metrics_reason(exc: Exception) -> str:
    if isinstance(exc, EvaluateContractError):
        return exc.reason
    if isinstance(exc, json.JSONDecodeError):
        return "invalid_json"
    message = str(exc)
    if "evaluator result keys must be strings" in message:
        return "non_string_keys"
    if "evaluator outputs" in message or "program_output" in message or (
        "outputs" in message and "JSON value" in message
    ):
        return "malformed_outputs"
    if "not JSON serializable" in message or "Out of range float values" in message:
        return "not_json_serializable"
    if "missing declared metrics" in message:
        return "missing_declared_metrics"
    if "undeclared metrics" in message:
        return "undeclared_metrics"
    if "is_valid" in message:
        return "invalid_is_valid"
    if "must be numeric" in message:
        return "invalid_metric_type"
    if "must be finite" in message:
        return "nonfinite_metric"
    if "must be a metrics dictionary" in message:
        return "non_mapping_result"
    return "malformed_metrics"


def _json_transport_reason(message: str) -> str:
    if "evaluator result keys must be strings" in message:
        return "non_string_keys"
    if "$.outputs" in message or "$.program_output" in message:
        return "malformed_outputs"
    return "not_json_serializable"


def _bounded_redacted_text(text: str, max_chars: int) -> str:
    text = _redact_secrets(text)
    if len(text) <= max_chars:
        return text
    suffix = "...<truncated>"
    return text[: max_chars - len(suffix)] + suffix


def _synthetic_failure_metrics(problem: Problem, penalty: float) -> dict:
    metrics = {
        str(metric["name"]): float(penalty)
        for metric in problem.metrics
        if str(metric.get("name")) != "is_valid"
    }
    metrics["is_valid"] = False
    return metrics


def _synthetic_failure_metric_metadata(problem: Problem, penalty: float) -> dict:
    metric_names = [
        str(metric["name"])
        for metric in problem.metrics
        if str(metric.get("name")) != "is_valid"
    ]
    return {
        "schema": "synthetic_failure_metrics_v1",
        "policy": "declared_metric_penalty",
        "penalty": float(penalty),
        "metric_names": metric_names,
    }


def _normalize_diff_error(diff_error: object) -> tuple[str, float, dict]:
    if isinstance(diff_error, str) and diff_error in _PENALTIES:
        reason = diff_error
        score = _PENALTIES[reason]
        return reason, score, {
            "schema": "diff_error_v1",
            "reason": reason,
            "known": True,
            "value_type": "str",
            "penalty": score,
        }

    score = -0.4
    reason = "unknown_diff_error" if isinstance(diff_error, str) else "malformed_diff_error"
    raw = diff_error if isinstance(diff_error, str) else repr(diff_error)
    redacted = _redact_secrets(raw)
    escaped = _escape_diagnostic_controls(redacted)
    detail = _truncate_diagnostic_text(escaped, _DIFF_ERROR_DETAIL_MAX_CHARS)
    return reason, score, {
        "schema": "diff_error_v1",
        "reason": reason,
        "known": False,
        "value_type": type(diff_error).__name__,
        "penalty": score,
        "detail": detail,
        "detail_chars": len(escaped),
        "stored_detail_chars": len(detail),
        "detail_redacted": redacted != raw,
        "detail_escaped": escaped != redacted,
        "detail_truncated": len(detail) < len(escaped),
    }


def _escape_diagnostic_controls(text: str) -> str:
    parts = []
    for char in text:
        category = unicodedata.category(char)
        if category.startswith("C"):
            parts.append(f"\\u{ord(char):04x}")
        else:
            parts.append(char)
    return "".join(parts)


def _evaluator_path_metadata(validate_path: Path, problem_dir: Path) -> dict:
    resolved = validate_path.resolve()
    raw_path = str(resolved)
    try:
        raw_display_path = resolved.relative_to(problem_dir.resolve()).as_posix()
        path_scope = "problem_relative"
    except ValueError:
        raw_display_path = raw_path
        path_scope = "redacted_absolute"
    display_path = redact_sensitive_text(_escape_diagnostic_controls(raw_display_path))
    return {
        "validate_path": display_path,
        "validate_path_scope": path_scope,
        "validate_path_hash": hashlib.sha256(raw_path.encode("utf-8")).hexdigest(),
        "validate_path_redacted": display_path != raw_path,
    }


def _stage_context_metadata(value: object, problem_dir: Path) -> object:
    if isinstance(value, dict):
        sanitized: dict = {}
        for key, item in value.items():
            if key == "validate_path" and isinstance(item, (str, Path)):
                sanitized[key] = _configured_validate_path_display(item, problem_dir)
            elif key == "eval_inputs":
                if isinstance(item, dict) and item.get("schema") == "libreevolve.eval_inputs_provenance.v1":
                    sanitized[key] = copy.deepcopy(item)
                else:
                    sanitized[key] = _eval_inputs_metadata(item)
            else:
                sanitized[key] = _stage_context_metadata(item, problem_dir)
        return sanitized
    if isinstance(value, list):
        return [_stage_context_metadata(item, problem_dir) for item in value]
    return value


def _configured_validate_path_display(value: str | Path, problem_dir: Path) -> str:
    raw = str(value)
    path = Path(raw)
    if not path.is_absolute():
        path = problem_dir / path
    resolved = path.resolve(strict=False)
    try:
        display = resolved.relative_to(problem_dir.resolve()).as_posix()
    except ValueError:
        display = raw
    return redact_sensitive_text(_escape_diagnostic_controls(display))


def _evaluator_path_error_context(path: Path, problem_dir: Path) -> str:
    resolved = path.resolve(strict=False)
    raw_path = str(resolved)
    resolved_root = problem_dir.resolve()
    try:
        raw_display = resolved.relative_to(resolved_root).as_posix()
        scope = "problem_relative"
    except ValueError:
        safe_name = redact_sensitive_text(
            _escape_diagnostic_controls(resolved.name)
        ) or "<unnamed>"
        raw_display = f"<outside-problem>/{safe_name}"
        scope = "outside_problem"
    display = redact_sensitive_text(_escape_diagnostic_controls(raw_display))
    digest = hashlib.sha256(raw_path.encode("utf-8")).hexdigest()[:16]
    return f"{display} (path_scope={scope}, path_hash={digest})"


def _validate_problem_local_evaluator_path(path: Path, problem_dir: Path) -> Path:
    resolved_root = problem_dir.resolve()
    resolved = path.resolve(strict=False)
    context = _evaluator_path_error_context(path, problem_dir)
    if resolved_root != resolved and resolved_root not in resolved.parents:
        raise ValueError(f"Evaluator validate_path escapes problem directory: {context}")
    if not resolved.exists():
        raise ValueError(f"Evaluator validate_path does not exist: {context}")
    if resolved.is_dir():
        init_path = resolved / "__init__.py"
        if not init_path.exists():
            raise ValueError(
                "Evaluator validate_path package directory is missing __init__.py: "
                f"{context}"
            )
        return _validate_problem_local_evaluator_path(init_path, problem_dir)
    if not resolved.is_file():
        raise ValueError(f"Evaluator validate_path is not a file: {context}")
    if resolved.suffix != ".py":
        raise ValueError(f"Evaluator validate_path must be a Python file: {context}")
    return resolved


def _collect_evaluator_artifacts(
    cand_root: Path,
    artifact_dir: Path | None,
    *,
    include: list[str],
    exclude: list[str],
    max_files: int,
    max_bytes: int,
    redact_secrets: bool,
    stage_context: dict,
) -> dict:
    metadata = {
        "enabled": bool(artifact_dir and include),
        "include": include,
        "exclude": exclude,
        "max_files": max_files,
        "max_bytes": max_bytes,
        "redact_secrets": redact_secrets,
        "files": [],
        "skipped": [],
        "total_bytes": 0,
        "path_root": "artifact_dir_parent",
        "byte_limit_policy": "precheck_source_size_then_store",
        # The source helper has a hard read bound. Record both the configured
        # and effective policy so a larger evaluator budget is never mistaken
        # for an unbounded source read.
        "source_read_max_bytes": min(max_bytes, ARTIFACT_SOURCE_MAX_READ_BYTES),
        "source_read_cap_bytes": ARTIFACT_SOURCE_MAX_READ_BYTES,
        "source_read_cap_applied": max_bytes > ARTIFACT_SOURCE_MAX_READ_BYTES,
        "source_read_cap_policy": "artifact_source_identity_max_read_bytes_v1",
    }
    if not artifact_dir or not include:
        return metadata
    collection_id = uuid4().hex
    metadata["collection_id"] = collection_id
    stage_name = str(stage_context.get("name", "stage"))
    sample_index = stage_context.get("sample_index")
    attempt = stage_context.get("attempt")
    metadata["stage"] = {
        "name": stage_name,
        "sample_index": sample_index,
        "attempt": attempt,
    }
    target_root = artifact_dir / collection_id
    metadata["artifact_dir_name"] = artifact_dir.name
    try:
        selected, safety_skips = select_artifact_sources(
            cand_root,
            include,
            exclude,
            max_files=max_files,
        )
    except ArtifactSourceSelectionError as exc:
        metadata["skipped"].append(
            {
                "path": "<selection>",
                "reason": str(exc.reason),
                "source_identity": {
                    "schema": ARTIFACT_SOURCE_IDENTITY_SCHEMA,
                    "status": "selection_failed",
                },
                "source_identity_status": "selection_failed",
            }
        )
        return metadata
    metadata["skipped"].extend(safety_skips)
    source_read_max_bytes = min(max_bytes, ARTIFACT_SOURCE_MAX_READ_BYTES)
    for selection in selected:
        rel = selection.relative_path
        if len(metadata["files"]) >= max_files:
            metadata["skipped"].append({"path": rel, "reason": "max_files"})
            continue
        selection_size = selection.selection_identity.get("size")
        source_bytes = (
            selection_size
            if isinstance(selection_size, int)
            and not isinstance(selection_size, bool)
            and selection_size >= 0
            else None
        )
        if source_bytes is None:
            metadata["skipped"].append(
                {
                    "path": rel,
                    "reason": "source_identity_unavailable",
                    "source_identity": selection.to_metadata(),
                    "source_identity_status": "platform_limited",
                    "shared_file": bool(selection.shared_file),
                }
            )
            continue
        if metadata["total_bytes"] + source_bytes > max_bytes:
            metadata["skipped"].append(
                {"path": rel, "reason": "max_bytes", "source_bytes": source_bytes}
            )
            continue
        source_result = read_selected_artifact(
            selection,
            max_bytes=source_read_max_bytes,
        )
        if not source_result.ok or source_result.data is None:
            metadata["skipped"].append(
                {
                    "path": rel,
                    "reason": source_result.reason or source_result.status,
                    "source_identity": source_result.source_identity,
                    "source_identity_status": source_result.status,
                    "shared_file": bool(selection.shared_file),
                }
            )
            continue
        raw = source_result.data
        stored_raw, redacted, redaction_status = _artifact_stored_bytes(
            raw, redact_secrets
        )
        size = len(stored_raw)
        if metadata["total_bytes"] + size > max_bytes:
            metadata["skipped"].append(
                {
                    "path": rel,
                    "reason": "max_bytes_after_redaction",
                    "bytes": size,
                    "source_bytes": source_bytes,
                }
            )
            continue
        dest = target_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(stored_raw)
        metadata["total_bytes"] += size
        artifact_path = (Path(artifact_dir.name) / collection_id / rel).as_posix()
        artifact_record = {
            "path": rel,
            "artifact_path": artifact_path,
            "artifact_path_root": "artifact_dir_parent",
            "artifact_relative_path": (Path(collection_id) / rel).as_posix(),
            "bytes": size,
            "source_bytes": source_bytes,
            "sha256": hashlib.sha256(stored_raw).hexdigest(),
            "redacted": redacted,
            "redaction_status": redaction_status,
            "source_identity": source_result.source_identity,
            "source_identity_status": source_result.status,
            "shared_file": bool(selection.shared_file),
            "stage_name": stage_name,
            "sample_index": sample_index,
            "attempt": attempt,
        }
        artifact_record.update(_artifact_content_excerpt_metadata(stored_raw))
        metadata["files"].append(artifact_record)
    return metadata


def _artifact_content_excerpt_metadata(stored_raw: bytes) -> dict:
    try:
        text = stored_raw.decode("utf-8")
    except UnicodeDecodeError:
        return {
            "content_excerpt_policy": "stored_utf8_artifact_excerpt_v1",
            "content_excerpt_status": "binary_or_non_utf8",
            "content_excerpt_chars": 0,
            "content_excerpt_truncated": False,
            "content_excerpt_max_chars": MAX_ARTIFACT_CONTENT_EXCERPT_CHARS,
        }
    excerpt = _truncate_diagnostic_text(text, MAX_ARTIFACT_CONTENT_EXCERPT_CHARS)
    return {
        "content_excerpt_policy": "stored_utf8_artifact_excerpt_v1",
        "content_excerpt_status": "included",
        "content_excerpt": excerpt,
        "content_excerpt_chars": len(excerpt),
        "content_excerpt_truncated": len(excerpt) < len(text),
        "content_excerpt_max_chars": MAX_ARTIFACT_CONTENT_EXCERPT_CHARS,
        "content_sha256_scope": "stored_artifact_bytes",
    }


def _artifact_stored_bytes(raw: bytes, redact_secrets: bool) -> tuple[bytes, bool, str]:
    if not redact_secrets:
        return raw, False, "disabled"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw, False, "binary_or_non_utf8"
    redacted_text = _redact_secrets(text)
    redacted = redacted_text != text
    return redacted_text.encode("utf-8"), redacted, "redacted" if redacted else "unchanged"


def _artifact_glob_matches(rel_path: str, pattern: str) -> bool:
    rel_parts = rel_path.split("/")
    pattern_parts = pattern.replace("\\", "/").split("/")
    return _artifact_glob_match_segments(pattern_parts, rel_parts)


def _artifact_glob_match_segments(pattern_parts: list[str], rel_parts: list[str]) -> bool:
    if not pattern_parts:
        return not rel_parts
    head = pattern_parts[0]
    tail = pattern_parts[1:]
    if head == "**":
        return _artifact_glob_match_segments(tail, rel_parts) or (
            bool(rel_parts) and _artifact_glob_match_segments(pattern_parts, rel_parts[1:])
        )
    if not rel_parts:
        return False
    return fnmatch.fnmatchcase(rel_parts[0], head) and _artifact_glob_match_segments(
        tail,
        rel_parts[1:],
    )


def _validator_env(allowlist: list[str]) -> dict[str, str]:
    env = {"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    for name in [*_DEFAULT_VALIDATOR_ENV_NAMES, *allowlist]:
        if name.upper() in VALIDATOR_FORBIDDEN_ENV_NAMES:
            continue
        found = _find_env(name)
        if found is not None:
            key, value = found
            env[key] = value
    # Remove differently cased overrides before setting the canonical names.
    flags = {"PYTHONNOUSERSITE", "PYTHONDONTWRITEBYTECODE"}
    env = {key: value for key, value in env.items() if key.upper() not in flags}
    env.update({name: "1" for name in flags})
    return env


def _stage_context_with_rng_seed(stage_context: dict) -> dict:
    seed = stage_context.get("seed")
    if seed is None:
        return stage_context
    rng_seed = _stage_rng_seed(seed)
    if stage_context.get("rng_seed") == rng_seed:
        return stage_context
    enriched = dict(stage_context)
    enriched["rng_seed"] = rng_seed
    return enriched


def _stage_rng_seed(seed: object) -> int:
    if isinstance(seed, bool):
        raise ValueError("stage seed must not be boolean")
    if isinstance(seed, int) and 0 <= seed <= 4_294_967_295:
        return seed
    payload = json.dumps(seed, sort_keys=True, separators=(",", ":"), allow_nan=False)
    digest = hashlib.sha256(payload.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big")


def _validator_env_metadata(env: dict[str, str], allowlist: list[str]) -> dict:
    return {
        "policy": "minimal_allowlist",
        "default_keys": sorted(
            key for key in env if key.upper() in set(_DEFAULT_VALIDATOR_ENV_NAMES)
        ),
        "allowlist": sorted(allowlist),
        "provided_keys": sorted(env),
        "values_redacted": True,
    }


def _find_env(name: str) -> tuple[str, str] | None:
    if name in os.environ:
        return name, os.environ[name]
    upper = name.upper()
    for key, value in os.environ.items():
        if key.upper() == upper:
            return key, value
    return None


def _redact_secrets(text: str) -> str:
    if not text:
        return text
    return redact_sensitive_text(text)


_EVALUATOR_SOURCE_HASH_CHUNK_BYTES = 64 * 1024
_EVALUATOR_COMPANION_MAX_FILES = 128
_EVALUATOR_COMPANION_MAX_FILE_BYTES = 5 * 1024 * 1024
_EVALUATOR_COMPANION_INCLUDE_SUFFIXES = frozenset(
    {".py", ".json", ".jsonl", ".yaml", ".yml", ".txt", ".csv", ".tsv", ".md"}
)
_EVALUATOR_COMPANION_EXCLUDED_DIRS = frozenset(
    {".git", ".mypy_cache", ".pytest_cache", "__pycache__", "runs"}
)
_EVALUATOR_DECLARED_DATA_MAX_FILES = 128
_EVALUATOR_DECLARED_DATA_MAX_FILE_BYTES = 5 * 1024 * 1024
_EVALUATOR_DEPENDENCY_POLICY = "declared_problem_local_evaluator_dependencies_v1"


def _evaluator_entrypoint_specs(
    problem: Problem,
    stages: list[dict] | None = None,
    *,
    evaluator_data_include: list[str] | None = None,
    evaluator_data_exclude: list[str] | None = None,
) -> list[tuple[Path, dict]]:
    stage_configs = stages or []
    data_include = [] if evaluator_data_include is None else evaluator_data_include
    data_exclude = [] if evaluator_data_exclude is None else evaluator_data_exclude
    _validate_artifact_glob_list("evaluator_data_include", data_include)
    _validate_artifact_glob_list("evaluator_data_exclude", data_exclude)
    if not stage_configs:
        path = _validate_problem_local_evaluator_path(
            problem.validate_path, problem.problem_dir
        )
        return [
            (
                path,
                {
                    "role": "default",
                    "data_include": list(data_include),
                    "data_exclude": list(data_exclude),
                },
            )
        ]

    specs: list[tuple[Path, dict]] = []
    for index, stage in enumerate(stage_configs):
        if stage.get("mode") == "embedded_evaluate":
            continue
        raw_path = stage.get("validate_path")
        if raw_path is None:
            path = problem.validate_path
        else:
            path = Path(str(raw_path))
            if not path.is_absolute():
                path = problem.problem_dir / path
        resolved = _validate_problem_local_evaluator_path(path, problem.problem_dir)
        specs.append(
            (
                resolved,
                {
                    "role": "stage",
                    "stage_name": str(stage.get("name", f"stage_{index}")),
                    "stage_index": index,
                    "configured_validate_path": None
                    if raw_path is None
                    else str(raw_path),
                    "data_include": list(stage.get("data_include", data_include)),
                    "data_exclude": list(stage.get("data_exclude", data_exclude)),
                },
            )
        )
    return specs


def preflight_evaluator_contracts(
    problem: Problem,
    stages: list[dict] | None = None,
    validator_env_allowlist: list[str] | None = None,
    validator_network_policy: str = "host",
    evaluator_data_include: list[str] | None = None,
    evaluator_data_exclude: list[str] | None = None,
) -> list[dict]:
    """Validate evaluator entrypoints before run artifacts are created or replaced."""
    allowlist = canonicalize_env_var_allowlist(
        "validator_env_allowlist",
        validator_env_allowlist or [],
    )
    network_policy = _validate_validator_network_policy(validator_network_policy)
    records: list[dict] = []
    for path, record_kwargs in _evaluator_entrypoint_specs(
        problem,
        stages,
        evaluator_data_include=evaluator_data_include,
        evaluator_data_exclude=evaluator_data_exclude,
    ):
        path_context = _evaluator_path_error_context(path, problem.problem_dir)
        allowed_dependency_paths = _evaluator_allowed_dependency_paths(
            path,
            problem.problem_dir,
            {
                "evaluator_data": _evaluator_data_context(
                    _evaluator_declared_data_sources(
                        path,
                        problem.problem_dir,
                        include=list(record_kwargs.get("data_include", [])),
                        exclude=list(record_kwargs.get("data_exclude", [])),
                    )
                )
            },
        )
        _preflight_evaluator_module(
            path,
            problem.problem_dir,
            allowlist,
            network_policy,
            path_context,
            allowed_dependency_paths,
        )
        records.append(
            _evaluator_source_record(
                path,
                problem.problem_dir,
                **record_kwargs,
            )
        )
    return records


def _evaluator_source_record(
    path: Path,
    problem_dir: Path,
    *,
    role: str,
    stage_name: str | None = None,
    stage_index: int | None = None,
    configured_validate_path: str | None = None,
    data_include: list[str] | None = None,
    data_exclude: list[str] | None = None,
) -> dict:
    record = {
        "role": role,
        "source_type": "python",
    }
    record.update(_evaluator_source_path_metadata(path, problem_dir))
    record.update(_evaluator_source_hash_record(path))
    record["companion_sources"] = _evaluator_companion_sources(path, problem_dir)
    record["declared_data_sources"] = _evaluator_declared_data_sources(
        path,
        problem_dir,
        include=[] if data_include is None else data_include,
        exclude=[] if data_exclude is None else data_exclude,
    )
    record["dependency_policy"] = {
        "policy": _EVALUATOR_DEPENDENCY_POLICY,
        "problem_local_files": (
            "entrypoint plus captured companion_sources plus captured "
            "declared_data_sources"
        ),
        "runtime_enforced": True,
        "outside_problem_policy": "not_constrained_by_this_policy",
    }
    if stage_name is not None:
        record["stage_name"] = stage_name
    if stage_index is not None:
        record["stage_index"] = stage_index
    if configured_validate_path is not None:
        record.update(
            _configured_evaluator_source_path_metadata(
                configured_validate_path, problem_dir
            )
        )
    return record


def _evaluator_source_hash_record(path: Path) -> dict:
    digest = hashlib.sha256()
    total = 0
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(_EVALUATOR_SOURCE_HASH_CHUNK_BYTES), b""):
                total += len(chunk)
                digest.update(chunk)
    except OSError as exc:
        return {
            "status": "read_error",
            "reason": "read_error",
            "error_type": exc.__class__.__name__,
            "error": _redact_secrets(str(exc)),
            "source_hash_policy": "streamed_full_file",
            "hash_chunk_bytes": _EVALUATOR_SOURCE_HASH_CHUNK_BYTES,
        }
    return {
        "status": "ok",
        "sha256": digest.hexdigest(),
        "bytes": total,
        "source_hash_policy": "streamed_full_file",
        "hash_chunk_bytes": _EVALUATOR_SOURCE_HASH_CHUNK_BYTES,
    }


def _evaluator_companion_sources(path: Path, problem_dir: Path) -> dict:
    root = path.parent
    held_out = held_out_root(problem_dir)
    resolved_root = root.resolve()
    resolved_problem = problem_dir.resolve()
    root_rel = resolved_root.relative_to(resolved_problem).as_posix()
    files: list[dict] = []
    skipped: list[dict] = []
    total_bytes = 0
    for candidate in sorted(root.rglob("*"), key=lambda item: item.as_posix()):
        rel_to_root = candidate.relative_to(root)
        if any(
            part in _EVALUATOR_COMPANION_EXCLUDED_DIRS for part in rel_to_root.parts
        ):
            continue
        rel = candidate.relative_to(resolved_problem).as_posix()
        display_rel = redact_sensitive_text(_escape_diagnostic_controls(rel))
        if candidate == path:
            continue
        if candidate.is_symlink():
            skipped.append({"path": display_rel, "reason": "link_not_followed"})
            continue
        if not candidate.is_file():
            continue
        if candidate.suffix.lower() not in _EVALUATOR_COMPANION_INCLUDE_SUFFIXES:
            continue
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as exc:
            skipped.append(
                {
                    "path": display_rel,
                    "reason": "resolve_error",
                    "error": _redact_secrets(str(exc)),
                }
            )
            continue
        if resolved != resolved_problem and resolved_problem not in resolved.parents:
            skipped.append({"path": display_rel, "reason": "path_escape"})
            continue
        # Held-out evidence is never a search-time companion: its bytes must
        # not reach evaluator provenance, cache identities or prompts. It is
        # left out silently so neither its contents nor its file list change
        # search-time records.
        if _path_within(resolved, held_out):
            continue
        if len(files) >= _EVALUATOR_COMPANION_MAX_FILES:
            skipped.append({"path": display_rel, "reason": "max_files"})
            continue
        try:
            source_bytes = resolved.stat().st_size
        except OSError as exc:
            skipped.append(
                {
                    "path": display_rel,
                    "reason": "stat_error",
                    "error": _redact_secrets(str(exc)),
                }
            )
            continue
        if source_bytes > _EVALUATOR_COMPANION_MAX_FILE_BYTES:
            skipped.append(
                {
                    "path": display_rel,
                    "reason": "max_file_bytes",
                    "bytes": source_bytes,
                }
            )
            continue
        record = _evaluator_companion_source_record(resolved, problem_dir)
        if record.get("status") == "ok":
            total_bytes += int(record.get("bytes", 0))
        files.append(record)
    return {
        "policy": "bounded_validator_directory_companion_sources_v1",
        "root": redact_sensitive_text(_escape_diagnostic_controls(root_rel)),
        "root_scope": "problem_relative",
        "include_suffixes": sorted(_EVALUATOR_COMPANION_INCLUDE_SUFFIXES),
        "excluded_dirs": sorted(_EVALUATOR_COMPANION_EXCLUDED_DIRS),
        "max_files": _EVALUATOR_COMPANION_MAX_FILES,
        "max_file_bytes": _EVALUATOR_COMPANION_MAX_FILE_BYTES,
        "hash_chunk_bytes": _EVALUATOR_SOURCE_HASH_CHUNK_BYTES,
        "files": files,
        "skipped": skipped,
        "file_count": len(files),
        "skipped_count": len(skipped),
        "total_bytes": total_bytes,
        "aggregate_sha256": _evaluator_companion_aggregate_hash(files),
    }


def _evaluator_companion_source_record(path: Path, problem_dir: Path) -> dict:
    record = _evaluator_companion_path_metadata(path, problem_dir)
    record.update(_evaluator_source_hash_record(path))
    record["source_type"] = "python" if path.suffix.lower() == ".py" else "data"
    return record


def _evaluator_companion_path_metadata(path: Path, problem_dir: Path) -> dict:
    raw_path = str(path)
    relative_path = path.relative_to(problem_dir.resolve()).as_posix()
    display_path = redact_sensitive_text(_escape_diagnostic_controls(relative_path))
    return {
        "path": display_path,
        "path_scope": "problem_relative",
        "path_hash": hashlib.sha256(raw_path.encode("utf-8")).hexdigest(),
        "path_redacted": display_path != raw_path,
        "relative_path": display_path,
        "relative_path_hash": hashlib.sha256(
            relative_path.encode("utf-8")
        ).hexdigest(),
        "relative_path_redacted": display_path != relative_path,
    }


def _evaluator_companion_aggregate_hash(records: list[dict]) -> str:
    payload = strict_json_dumps(records)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _evaluator_declared_data_sources(
    path: Path,
    problem_dir: Path,
    *,
    include: list[str],
    exclude: list[str],
) -> dict:
    root = path.parent
    resolved_root = root.resolve()
    resolved_problem = problem_dir.resolve()
    root_rel = resolved_root.relative_to(resolved_problem).as_posix()
    files: list[dict] = []
    skipped: list[dict] = []
    total_bytes = 0
    if not include:
        return {
            "enabled": False,
            "policy": "declared_evaluator_data_files_v1",
            "root": redact_sensitive_text(_escape_diagnostic_controls(root_rel)),
            "root_scope": "problem_relative",
            "include": [],
            "exclude": list(exclude),
            "max_files": _EVALUATOR_DECLARED_DATA_MAX_FILES,
            "max_file_bytes": _EVALUATOR_DECLARED_DATA_MAX_FILE_BYTES,
            "hash_chunk_bytes": _EVALUATOR_SOURCE_HASH_CHUNK_BYTES,
            "files": [],
            "skipped": [],
            "file_count": 0,
            "skipped_count": 0,
            "total_bytes": 0,
            "aggregate_sha256": _hash_manifest_records([]),
        }
    for candidate in sorted(root.rglob("*"), key=lambda item: item.as_posix()):
        rel_to_root = candidate.relative_to(root).as_posix()
        rel_problem = candidate.relative_to(resolved_problem).as_posix()
        display_rel = redact_sensitive_text(_escape_diagnostic_controls(rel_problem))
        if not any(_artifact_glob_matches(rel_to_root, pattern) for pattern in include):
            continue
        if any(_artifact_glob_matches(rel_to_root, pattern) for pattern in exclude):
            skipped.append({"path": display_rel, "reason": "excluded"})
            continue
        if candidate == path:
            skipped.append({"path": display_rel, "reason": "entrypoint"})
            continue
        if candidate.is_symlink():
            skipped.append({"path": display_rel, "reason": "link_not_followed"})
            continue
        if not candidate.is_file():
            continue
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as exc:
            skipped.append(
                {
                    "path": display_rel,
                    "reason": "resolve_error",
                    "error": _redact_secrets(str(exc)),
                }
            )
            continue
        if resolved != resolved_problem and resolved_problem not in resolved.parents:
            skipped.append({"path": display_rel, "reason": "path_escape"})
            continue
        if len(files) >= _EVALUATOR_DECLARED_DATA_MAX_FILES:
            skipped.append({"path": display_rel, "reason": "max_files"})
            continue
        try:
            source_bytes = resolved.stat().st_size
        except OSError as exc:
            skipped.append(
                {
                    "path": display_rel,
                    "reason": "stat_error",
                    "error": _redact_secrets(str(exc)),
                }
            )
            continue
        if source_bytes > _EVALUATOR_DECLARED_DATA_MAX_FILE_BYTES:
            skipped.append(
                {
                    "path": display_rel,
                    "reason": "max_file_bytes",
                    "bytes": source_bytes,
                }
            )
            continue
        record = _evaluator_companion_source_record(resolved, problem_dir)
        safe_data_path = redact_sensitive_text(_escape_diagnostic_controls(rel_to_root))
        record["data_path"] = safe_data_path
        record["data_path_hash"] = hashlib.sha256(
            rel_to_root.encode("utf-8")
        ).hexdigest()
        record["data_path_redacted"] = safe_data_path != rel_to_root
        if record.get("status") == "ok":
            total_bytes += int(record.get("bytes", 0))
        files.append(record)
    return {
        "enabled": True,
        "policy": "declared_evaluator_data_files_v1",
        "root": redact_sensitive_text(_escape_diagnostic_controls(root_rel)),
        "root_scope": "problem_relative",
        "include": list(include),
        "exclude": list(exclude),
        "max_files": _EVALUATOR_DECLARED_DATA_MAX_FILES,
        "max_file_bytes": _EVALUATOR_DECLARED_DATA_MAX_FILE_BYTES,
        "hash_chunk_bytes": _EVALUATOR_SOURCE_HASH_CHUNK_BYTES,
        "files": files,
        "skipped": skipped,
        "file_count": len(files),
        "skipped_count": len(skipped),
        "total_bytes": total_bytes,
        "aggregate_sha256": _hash_manifest_records(files),
    }


def _evaluator_data_context(declared: dict) -> dict:
    return {
        "enabled": bool(declared.get("enabled")),
        "policy": declared.get("policy"),
        "root": declared.get("root"),
        "root_scope": declared.get("root_scope"),
        "include": list(declared.get("include", [])),
        "exclude": list(declared.get("exclude", [])),
        "files": [
            {
                "path": record["data_path"],
                "problem_relative_path": record["relative_path"],
            }
            for record in declared.get("files", [])
            if isinstance(record.get("data_path"), str)
            and isinstance(record.get("relative_path"), str)
        ],
        "file_count": int(declared.get("file_count", 0)),
        "skipped_count": int(declared.get("skipped_count", 0)),
    }


def _evaluator_allowed_dependency_paths(
    path: Path,
    problem_dir: Path,
    stage_context: dict,
) -> list[Path]:
    evaluator_data = stage_context.get("evaluator_data")
    include: list[str] = []
    exclude: list[str] = []
    if isinstance(evaluator_data, dict):
        include = [
            item for item in evaluator_data.get("include", []) if isinstance(item, str)
        ]
        exclude = [
            item for item in evaluator_data.get("exclude", []) if isinstance(item, str)
        ]
    allowed = {
        path.resolve(),
        *_evaluator_companion_allowed_paths(path, problem_dir),
        *_evaluator_declared_data_allowed_paths(
            path,
            problem_dir,
            include=include,
            exclude=exclude,
        ),
    }
    # Search-time evaluator entrypoints, companions and declared data must stay
    # public: allowing a held-out path here would let the runner's open hook
    # admit held-out reads during search.
    require_public_paths(
        problem_dir, allowed, label="search-time evaluator dependency"
    )
    return sorted(allowed, key=lambda item: str(item))


def _path_within(path: Path, root: Path) -> bool:
    canonical = os.path.normcase(os.path.realpath(os.path.abspath(path)))
    try:
        return os.path.commonpath([canonical, str(root)]) == str(root)
    except ValueError:
        return False


def _declared_metric_names(problem: Problem) -> list[object]:
    names: list[object] = [
        metric.get("name")
        for metric in getattr(problem, "metrics", ())
        if isinstance(metric, Mapping)
    ]
    names.append(getattr(problem, "primary_metric", None))
    return names


def _problem_held_out_partition(problem: Problem) -> HeldOutPartition | None:
    partition = getattr(problem, "held_out", None)
    if partition is not None:
        return partition
    return discover_held_out_partition(problem.problem_dir)


def _evaluator_dependency_metadata(
    path: Path,
    problem_dir: Path,
    stage_context: dict,
) -> dict:
    allowed = _evaluator_allowed_dependency_paths(path, problem_dir, stage_context)
    resolved_problem = problem_dir.resolve()
    files = []
    for item in allowed:
        rel = item.relative_to(resolved_problem).as_posix()
        display = redact_sensitive_text(_escape_diagnostic_controls(rel))
        files.append(
            {
                "path": display,
                "path_hash": hashlib.sha256(str(item).encode("utf-8")).hexdigest(),
                "path_redacted": display != rel,
            }
        )
    return {
        "policy": _EVALUATOR_DEPENDENCY_POLICY,
        "allowed_scope": "problem_local_files_in_manifest_evaluator_provenance",
        "outside_problem_policy": "not_constrained_by_this_policy",
        "files": files,
        "file_count": len(files),
    }


def _evaluator_companion_allowed_paths(path: Path, problem_dir: Path) -> list[Path]:
    root = path.parent
    resolved_problem = problem_dir.resolve()
    held_out = held_out_root(problem_dir)
    paths: list[Path] = []
    for candidate in sorted(root.rglob("*"), key=lambda item: item.as_posix()):
        rel_to_root = candidate.relative_to(root)
        if any(
            part in _EVALUATOR_COMPANION_EXCLUDED_DIRS for part in rel_to_root.parts
        ):
            continue
        if candidate == path or candidate.is_symlink() or not candidate.is_file():
            continue
        if candidate.suffix.lower() not in _EVALUATOR_COMPANION_INCLUDE_SUFFIXES:
            continue
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            continue
        if resolved != resolved_problem and resolved_problem not in resolved.parents:
            continue
        # Held-out evidence is never an implicit search-time companion.
        if _path_within(resolved, held_out):
            continue
        if len(paths) >= _EVALUATOR_COMPANION_MAX_FILES:
            continue
        try:
            source_bytes = resolved.stat().st_size
        except OSError:
            continue
        if source_bytes > _EVALUATOR_COMPANION_MAX_FILE_BYTES:
            continue
        paths.append(resolved)
    return paths


def _evaluator_declared_data_allowed_paths(
    path: Path,
    problem_dir: Path,
    *,
    include: list[str],
    exclude: list[str],
) -> list[Path]:
    if not include:
        return []
    root = path.parent
    resolved_problem = problem_dir.resolve()
    paths: list[Path] = []
    for candidate in sorted(root.rglob("*"), key=lambda item: item.as_posix()):
        rel_to_root = candidate.relative_to(root).as_posix()
        if not any(_artifact_glob_matches(rel_to_root, pattern) for pattern in include):
            continue
        if any(_artifact_glob_matches(rel_to_root, pattern) for pattern in exclude):
            continue
        if candidate == path or candidate.is_symlink() or not candidate.is_file():
            continue
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            continue
        if resolved != resolved_problem and resolved_problem not in resolved.parents:
            continue
        if len(paths) >= _EVALUATOR_DECLARED_DATA_MAX_FILES:
            continue
        try:
            source_bytes = resolved.stat().st_size
        except OSError:
            continue
        if source_bytes > _EVALUATOR_DECLARED_DATA_MAX_FILE_BYTES:
            continue
        paths.append(resolved)
    return paths


def _hash_manifest_records(records: list[dict]) -> str:
    payload = strict_json_dumps(records)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _evaluator_source_path_metadata(path: Path, problem_dir: Path) -> dict:
    raw_path = str(path)
    relative_path = path.relative_to(problem_dir.resolve()).as_posix()
    display_path = redact_sensitive_text(_escape_diagnostic_controls(relative_path))
    record = {
        "path": display_path,
        "path_scope": "problem_relative",
        "path_hash": hashlib.sha256(raw_path.encode("utf-8")).hexdigest(),
        "path_redacted": display_path != raw_path,
        "relative_path": display_path,
        "relative_path_hash": hashlib.sha256(
            relative_path.encode("utf-8")
        ).hexdigest(),
        "relative_path_redacted": display_path != relative_path,
    }
    return record


def _configured_evaluator_source_path_metadata(
    configured_validate_path: str, problem_dir: Path
) -> dict:
    display = _configured_validate_path_display(configured_validate_path, problem_dir)
    safe_display = redact_sensitive_text(display)
    record = {
        "configured_validate_path": safe_display,
        "configured_validate_path_hash": hashlib.sha256(
            configured_validate_path.encode("utf-8")
        ).hexdigest(),
        "configured_validate_path_redacted": safe_display
        != configured_validate_path,
    }
    return record


def _preflight_evaluator_module(
    path: Path,
    problem_dir: Path,
    validator_env_allowlist: list[str],
    validator_network_policy: str,
    path_context: str,
    allowed_dependency_paths: list[Path],
) -> None:
    env = _validator_env(validator_env_allowlist)
    with _evaluator_temporary_directory(prefix="libreevolve-preflight-") as tmp:
        result = _run_validator_process(
            [
                sys.executable,
                "-c",
                _PREFLIGHT_RUNNER,
                str(path),
                str(problem_dir),
                json.dumps([str(item) for item in allowed_dependency_paths]),
            ],
            cwd=Path(tmp),
            timeout_sec=_PREFLIGHT_TIMEOUT_SEC,
            env=env,
            validator_network_policy=validator_network_policy,
        )
    if result.timed_out:
        raise ValueError(f"Evaluator preflight failed for {path_context}: timeout")
    message = _preflight_process_message(result)
    if result.returncode != 0:
        text = f"Evaluator preflight failed for {path_context}: {message}"
        reason = _RUNNER_CONTRACT_ERROR_REASONS.get(_preflight_process_error_code(result) or "")
        if reason is not None:
            raise EvaluateContractError(reason, text)
        raise ValueError(text)
    if message is None:
        return
    raise ValueError(
        f"Evaluator preflight failed for {path_context}: malformed preflight result"
    )


def _preflight_process_message(result: _ValidatorProcessResult) -> str | None:
    for line in reversed((result.stdout or "").splitlines()):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            break
        if isinstance(payload, dict) and payload.get("ok") is True:
            return None
        if isinstance(payload, dict) and isinstance(payload.get("message"), str):
            return payload["message"] or "failed"
        break
    stderr = _redact_secrets(result.stderr.strip())
    stdout = _redact_secrets(result.stdout.strip())
    if stderr:
        return f"returncode_{result.returncode}: {stderr}"
    if stdout:
        return f"returncode_{result.returncode}: {stdout}"
    return f"returncode_{result.returncode}"


def _preflight_process_error_code(result: _ValidatorProcessResult) -> str | None:
    for line in reversed((result.stdout or "").splitlines()):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            return None
        if isinstance(payload, dict) and isinstance(payload.get("error"), str):
            return payload["error"]
        return None
    return None


def _read_evaluator_result(path: Path) -> object:
    if not path.exists():
        raise ValueError("evaluator result file was not written")
    payload = json.loads(
        path.read_text(encoding="utf-8"),
        parse_constant=_reject_nonfinite_json_constant,
    )
    if not isinstance(payload, dict):
        raise ValueError("evaluator result envelope must be an object")
    if payload.get("ok") is not True:
        message = payload.get("message")
        error = payload.get("error")
        text = (
            message
            if isinstance(message, str) and message
            else (error if isinstance(error, str) and error else "")
        )
        if not text:
            raise ValueError("evaluator result transport failed")
        if isinstance(error, str):
            reason = _RUNNER_CONTRACT_ERROR_REASONS.get(error)
            if reason is None and error == "result_not_json_serializable":
                reason = _json_transport_reason(text)
            if reason is not None:
                raise EvaluateContractError(reason, text)
        raise ValueError(text)
    if "result" not in payload:
        raise ValueError("evaluator result envelope is missing result")
    return payload["result"]


def _retry_attempt_record(
    result: EvaluationResult,
    attempt: int,
    context: dict,
    problem_dir: Path,
    *,
    threshold: float | None = None,
    threshold_passed: bool = True,
    threshold_result: dict | None = None,
) -> dict:
    record = {
        "attempt": attempt,
        "passed": result.is_valid and threshold_passed,
        "local_valid": result.is_valid,
        "threshold": threshold,
        "threshold_passed": threshold_passed,
        "fitness": result.fitness,
        "metrics": dict(result.metrics),
        "stdout": result.stdout,
        "stderr": result.stderr,
        "error": result.error,
        "elapsed_sec": result.elapsed_sec,
        "stage": _stage_context_metadata(context, problem_dir),
        "stages": [stage.to_dict() for stage in result.stages],
    }
    if isinstance(result.metadata, dict) and "resource_accounting" in result.metadata:
        record["resource_accounting"] = result.metadata["resource_accounting"]
    if threshold_result is not None:
        record["threshold_result"] = threshold_result
        record["metric_thresholds"] = threshold_result["metric_thresholds"]
        record["artifact_output_checks"] = threshold_result["artifact_output_checks"]
    return record


@dataclass
class _ConfiguredStageOutcome:
    """One configured stage's result, record and promotion decision."""

    name: str
    result: "EvaluationResult"
    record: dict
    passed: bool
    stop_reason: str | None


def _configured_stage_failure(
    outcome: _ConfiguredStageOutcome,
    stages: list["EvaluationStageResult"],
    configured_stage_results: list[dict],
) -> "EvaluationResult":
    result = outcome.result
    return EvaluationResult(
        fitness=result.fitness,
        metrics=result.metrics,
        is_valid=False,
        stages=stages,
        stdout=result.stdout,
        stderr=result.stderr,
        error=outcome.stop_reason,
        elapsed_sec=sum(s.elapsed_sec for s in stages),
        metadata={
            **result.metadata,
            "stopped_at": outcome.name,
            "configured_stage_results": configured_stage_results,
        },
    )


def _configured_stage_result_record(
    *,
    name: str,
    stage_index: int,
    result: EvaluationResult,
    min_score: object,
    threshold_passed: bool,
    threshold_result: dict,
    hypothesis_test_result: dict,
    passed: bool,
    statistical_gate_result: dict | None = None,
) -> dict:
    record = {
        "name": name,
        "stage_index": stage_index,
        "passed": passed,
        "local_valid": result.is_valid,
        "threshold": None if min_score is None else float(min_score),
        "threshold_passed": threshold_passed,
        "threshold_result": threshold_result,
        "metric_thresholds": threshold_result["metric_thresholds"],
        "artifact_output_checks": threshold_result["artifact_output_checks"],
        "hypothesis_test_result": hypothesis_test_result,
        "fitness": result.fitness,
        "metrics": dict(result.metrics),
        "stdout": result.stdout,
        "stderr": result.stderr,
        "error": result.error,
        "elapsed_sec": result.elapsed_sec,
        "stages": [stage.to_dict() for stage in result.stages],
        "metadata": copy.deepcopy(result.metadata),
    }
    if statistical_gate_result is not None:
        record["statistical_gate"] = copy.deepcopy(statistical_gate_result)
        record["pruning_reason"] = statistical_gate_result.get("pruning_reason")
    return record


# --- cascade exit reasons ----------------------------------------------------
#
# ``EvaluationResult.error`` keeps the detailed, pre-existing code (for example
# ``domain_invalid`` or ``stage_threshold_not_met``). Every evaluation also
# records one stable category from the closed set below, so consumers can branch
# on a small typed vocabulary without parsing free-form codes. Validity and
# fitness stay separate: the category reflects only whether the candidate
# cleared each stage, never the fitness value itself.

CASCADE_EXIT_SCHEMA = "cascade_exit_v1"
CASCADE_EXIT_PASSED = "passed"
CASCADE_EXIT_BELOW_THRESHOLD = "below_threshold"
CASCADE_EXIT_GATE_REJECTED = "gate_rejected"
CASCADE_EXIT_INVALID = "invalid"
CASCADE_EXIT_TIMEOUT = "timeout"
CASCADE_EXIT_BUDGET_EXHAUSTED = "budget_exhausted"
CASCADE_EXIT_BOUNDARY_REFUSED = "boundary_refused"
CASCADE_EXIT_INTEGRITY_VIOLATION = "integrity_violation"
CASCADE_EXIT_ERROR = "error"
CASCADE_EXIT_CATEGORIES: tuple[str, ...] = (
    CASCADE_EXIT_PASSED,
    CASCADE_EXIT_BELOW_THRESHOLD,
    CASCADE_EXIT_GATE_REJECTED,
    CASCADE_EXIT_INVALID,
    CASCADE_EXIT_TIMEOUT,
    CASCADE_EXIT_BUDGET_EXHAUSTED,
    CASCADE_EXIT_BOUNDARY_REFUSED,
    CASCADE_EXIT_INTEGRITY_VIOLATION,
    CASCADE_EXIT_ERROR,
)
STAGE_INVALID_ERROR = "sample_invalid"

_CASCADE_EXIT_CODE_CATEGORIES: dict[str, str] = {
    "stage_threshold_not_met": CASCADE_EXIT_BELOW_THRESHOLD,
    "statistical_gate_rejected": CASCADE_EXIT_GATE_REJECTED,
    "hypothesis_test_not_met": CASCADE_EXIT_GATE_REJECTED,
    "timeout": CASCADE_EXIT_TIMEOUT,
    "stage_budget_exhausted": CASCADE_EXIT_BUDGET_EXHAUSTED,
    "sample_budget_exhausted": CASCADE_EXIT_BUDGET_EXHAUSTED,
    RESOURCE_BUDGET_EXHAUSTED_ERROR: CASCADE_EXIT_BUDGET_EXHAUSTED,
    UNTRUSTED_BOUNDARY_ERROR: CASCADE_EXIT_BOUNDARY_REFUSED,
    "runner_tamper": CASCADE_EXIT_INTEGRITY_VIOLATION,
    "held_out_isolation_violation": CASCADE_EXIT_INTEGRITY_VIOLATION,
    STAGE_INVALID_ERROR: CASCADE_EXIT_INVALID,
    "domain_invalid": CASCADE_EXIT_INVALID,
    CONSTRAINT_VIOLATION_ERROR: CASCADE_EXIT_INVALID,
    "malformed_metrics": CASCADE_EXIT_INVALID,
    "syntax_error": CASCADE_EXIT_INVALID,
    "materialization_error": CASCADE_EXIT_INVALID,
    "unknown_diff_error": CASCADE_EXIT_INVALID,
    "malformed_diff_error": CASCADE_EXIT_INVALID,
    **{reason: CASCADE_EXIT_INVALID for reason in _PENALTIES},
    "subprocess_error": CASCADE_EXIT_ERROR,
}


def cascade_exit_category(code: str | None, *, is_valid: bool) -> str:
    """Map a detailed evaluator exit code to its stable category.

    Only a valid result without an error code is ``passed``. Unknown codes
    fail closed to ``error`` and never to ``passed``.
    """

    if code is None:
        return CASCADE_EXIT_PASSED if is_valid else CASCADE_EXIT_INVALID
    category = _CASCADE_EXIT_CODE_CATEGORIES.get(code)
    if category is not None:
        return category
    if code.startswith("anti_cheat_") and code.endswith("_violation"):
        return CASCADE_EXIT_INTEGRITY_VIOLATION
    return CASCADE_EXIT_ERROR


def _cascade_exit_record(result: "EvaluationResult", stages_planned: int | None) -> dict:
    """Summarise where and why the cascade exited for ``result``."""

    passed = result.is_valid and result.error is None
    code = CASCADE_EXIT_PASSED if passed else (result.error or STAGE_INVALID_ERROR)
    configured = result.metadata.get("configured_stage_results")
    configured = configured if isinstance(configured, list) else []
    promoted = [
        record.get("name")
        for record in configured
        if isinstance(record, dict) and record.get("passed") is True
    ]
    stage_index: int | None = None
    stopped_at = result.metadata.get("stopped_at")
    if passed:
        exit_stage = result.stages[-1].name if result.stages else None
    elif (
        isinstance(stopped_at, str)
        and configured
        and configured[-1].get("name") == stopped_at
    ):
        exit_stage = stopped_at
        stage_index = configured[-1].get("stage_index")
    elif result.stages and not result.stages[-1].passed:
        # Terminal checks after the configured stages (for example the
        # anti-cheat integrity check) append their own failing stage last
        # and carry no configured stage index.
        exit_stage = result.stages[-1].name
    else:
        failed = [stage.name for stage in result.stages if not stage.passed]
        exit_stage = failed[0] if failed else (
            result.stages[-1].name if result.stages else None
        )
    return {
        "schema": CASCADE_EXIT_SCHEMA,
        "category": cascade_exit_category(
            None if passed else code, is_valid=passed
        ),
        "code": code,
        "stage": exit_stage,
        "configured_stage_index": stage_index,
        "configured_stages_planned": stages_planned,
        "configured_stages_run": len(configured),
        "promoted_stages": promoted,
        "promoted_stage_count": len(promoted),
    }


def _gate_observation(spec: GateSpec, result: "EvaluationResult") -> object | None:
    """Return one sample's gate observation, or None when it is missing."""

    if spec.metric == "fitness":
        value: object = result.fitness
    elif spec.metric == "is_valid":
        value = result.is_valid
    else:
        value = result.metrics.get(spec.metric)
    if spec.is_bernoulli and spec.success_threshold is None:
        return value if isinstance(value, bool) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(float(value)):
        return None
    if spec.is_bernoulli:
        assert spec.success_threshold is not None
        return Fraction(repr(float(value))) >= spec.success_threshold
    return value


def _sequential_stage_gate(
    spec: GateSpec,
    results: list["EvaluationResult"],
    *,
    sampling_finished: bool = True,
) -> tuple[GateDecision, list[GateDecision]]:
    """Apply ``spec`` to sample results in index order.

    With ``sampling_finished`` the stage ran out of samples: an undecided
    gate that stopped before the planned samples (for example because the
    stage budget ran out) rejects with ``samples_incomplete``.

    An invalid sample, or one without the gate metric, prunes the stage at
    that sample: the aggregate of an invalid sample can never pass.
    """

    observations: list[object] = []
    trace: list[GateDecision] = []
    for index, result in enumerate(results):
        count = index + 1
        observation = _gate_observation(spec, result) if result.is_valid else None
        if observation is None:
            stats = evaluate_gate(spec, observations, final=False)
            reason = "invalid_sample" if not result.is_valid else "missing_metric_observation"
            pruned = dataclasses.replace(
                stats,
                decision=GATE_REJECT,
                sample_count=count,
                final=True,
                reason=reason,
                summary={
                    **stats.summary,
                    "pruned_sample_index": index,
                    "sample_error": result.error,
                },
            )
            trace.append(pruned)
            return pruned, trace
        observations.append(observation)
        decision = evaluate_gate(
            spec, observations, final=count >= spec.planned_samples
        )
        trace.append(decision)
        if decision.decisive:
            return decision, trace
    if not trace:
        trace.append(evaluate_gate(spec, [], final=True))
    elif sampling_finished and len(results) < spec.planned_samples:
        # Stopped before the planned samples without a decision.
        trace.append(
            dataclasses.replace(
                trace[-1],
                decision=GATE_REJECT,
                final=True,
                reason="samples_incomplete",
            )
        )
    return trace[-1], trace


def _statistical_gate_record(
    spec: GateSpec, results: list["EvaluationResult"], seeds: list
) -> dict:
    decision, trace = _sequential_stage_gate(spec, results)
    return gate_record(
        spec,
        decision,
        trace,
        executed_samples=len(results),
        seeds=seeds,
    )


def _stage_threshold_result(
    result: "EvaluationResult",
    min_score: object,
    metric_thresholds: object,
    stage_policy: object = None,
) -> dict:
    score_threshold = None
    checks: list[dict] = []
    if min_score is not None:
        threshold = float(min_score)
        passed = result.fitness >= threshold
        score_threshold = {
            "metric": "fitness",
            "value": result.fitness,
            "min": threshold,
            "passed": passed,
        }
        checks.append(score_threshold)
    for metric, spec in sorted(_normalized_metric_thresholds(metric_thresholds).items()):
        value = result.metrics.get(metric)
        check = {
            "metric": metric,
            "value": value,
            "min": spec.get("min"),
            "max": spec.get("max"),
            "passed": False,
        }
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            check["reason"] = "missing_or_non_numeric_metric"
        else:
            numeric = float(value)
            check["value"] = numeric
            min_ok = "min" not in spec or numeric >= float(spec["min"])
            max_ok = "max" not in spec or numeric <= float(spec["max"])
            check["passed"] = bool(min_ok and max_ok)
            if not min_ok:
                check["reason"] = "below_min"
            elif not max_ok:
                check["reason"] = "above_max"
        checks.append(check)
    artifact_checks = _artifact_output_threshold_checks(result, stage_policy)
    checks.extend(artifact_checks)
    return {
        "passed": all(check["passed"] for check in checks),
        "score_threshold": score_threshold,
        "metric_thresholds": checks[1 : 1 + len(_normalized_metric_thresholds(metric_thresholds))]
        if score_threshold is not None
        else checks[: len(_normalized_metric_thresholds(metric_thresholds))],
        "artifact_output_checks": artifact_checks,
    }


def _stage_hypothesis_test_result(
    result: "EvaluationResult",
    hypothesis_test: object,
) -> dict:
    if not isinstance(hypothesis_test, dict):
        return {
            "configured": False,
            "passed": True,
            "test_name": None,
        }
    test_name = str(hypothesis_test.get("type", "one_sided_lower_confidence_bound"))
    if test_name == "binomial_success_rate":
        return _stage_binomial_success_rate_result(result, hypothesis_test)
    return _stage_lower_confidence_bound_result(result, hypothesis_test)


def _stage_lower_confidence_bound_result(
    result: "EvaluationResult",
    hypothesis_test: dict,
) -> dict:
    metric = str(hypothesis_test.get("metric", "fitness"))
    threshold = float(hypothesis_test["min"])
    confidence = float(hypothesis_test.get("confidence", 0.95))
    min_samples = int(hypothesis_test.get("min_samples", 2))
    sequential_stopping = hypothesis_test.get("sequential_stopping") is True
    observations = _hypothesis_test_observations(result, metric)
    values = [item["value"] for item in observations]
    sequential_decision = result.metadata.get("hypothesis_test_sequential_stopping")
    if not isinstance(sequential_decision, dict):
        sequential_decision = None
    record: dict = {
        "configured": True,
        "test_name": "one_sided_lower_confidence_bound",
        "metric": metric,
        "min": threshold,
        "confidence": confidence,
        "min_samples": min_samples,
        "sample_count": len(values),
        "observations": observations,
        "sequential_stopping": sequential_stopping,
        "sequential_stop": (
            {
                "enabled": True,
                "stopped_early": sequential_decision.get("stopped_early") is True,
                "stop_reason": sequential_decision.get("stop_reason"),
                "evaluated_samples": sequential_decision.get("evaluated_samples"),
                "planned_samples": sequential_decision.get("planned_samples"),
            }
            if sequential_decision is not None
            else {
                "enabled": sequential_stopping,
                "stopped_early": False,
                "stop_reason": None,
                "evaluated_samples": len(values),
                "planned_samples": result.metadata.get("planned_sample_count"),
            }
        ),
        "passed": False,
    }
    if len(values) < min_samples:
        record["reason"] = "insufficient_samples"
        return record
    mean = sum(values) / len(values)
    if len(values) > 1:
        variance = sum((value - mean) ** 2 for value in values) / (len(values) - 1)
        sample_stddev = math.sqrt(max(0.0, variance))
    else:
        sample_stddev = 0.0
    standard_error = sample_stddev / math.sqrt(len(values))
    z = NormalDist().inv_cdf(confidence)
    lower_bound = mean - z * standard_error
    if standard_error == 0.0:
        z_score = None
        p_value = 0.0 if mean >= threshold else 1.0
    else:
        z_score = (mean - threshold) / standard_error
        p_value = 1.0 - NormalDist().cdf(z_score)
    record.update(
        {
            "mean": mean,
            "sample_stddev": sample_stddev,
            "standard_error": standard_error,
            "z_critical": z,
            "lower_bound": lower_bound,
            "confidence_interval": {
                "kind": "one_sided_lower",
                "lower": lower_bound,
                "upper": None,
            },
            "z_score": z_score,
            "p_value": p_value,
            "passed": lower_bound >= threshold,
        }
    )
    error_budget_result = _stage_hypothesis_error_budget_result(
        hypothesis_test,
        confidence=confidence,
        z_critical=z,
        standard_error=standard_error,
    )
    record["error_budget"] = error_budget_result
    if record["passed"] and not error_budget_result["passed"]:
        record["passed"] = False
        record["reason"] = error_budget_result["reason"]
    if not record["passed"]:
        record.setdefault("reason", "lower_confidence_bound_below_min")
    return record


def _stage_binomial_success_rate_result(
    result: "EvaluationResult",
    hypothesis_test: dict,
) -> dict:
    metric = str(hypothesis_test.get("metric", "is_valid"))
    min_success_rate = float(hypothesis_test["min_success_rate"])
    success_threshold = hypothesis_test.get("success_threshold")
    confidence = float(hypothesis_test.get("confidence", 0.95))
    min_samples = int(hypothesis_test.get("min_samples", 2))
    sequential_stopping = hypothesis_test.get("sequential_stopping") is True
    observations = _hypothesis_test_success_observations(
        result,
        metric,
        success_threshold=float(success_threshold)
        if isinstance(success_threshold, (int, float))
        and not isinstance(success_threshold, bool)
        else None,
    )
    sequential_decision = result.metadata.get("hypothesis_test_sequential_stopping")
    if not isinstance(sequential_decision, dict):
        sequential_decision = None
    success_count = sum(1 for item in observations if item["success"])
    sample_count = len(observations)
    record: dict = {
        "configured": True,
        "test_name": "binomial_success_rate",
        "metric": metric,
        "success_threshold": (
            float(success_threshold)
            if isinstance(success_threshold, (int, float))
            and not isinstance(success_threshold, bool)
            else None
        ),
        "min_success_rate": min_success_rate,
        "confidence": confidence,
        "min_samples": min_samples,
        "sample_count": sample_count,
        "success_count": success_count,
        "failure_count": sample_count - success_count,
        "observations": observations,
        "sequential_stopping": sequential_stopping,
        "sequential_stop": (
            {
                "enabled": True,
                "stopped_early": sequential_decision.get("stopped_early") is True,
                "stop_reason": sequential_decision.get("stop_reason"),
                "evaluated_samples": sequential_decision.get("evaluated_samples"),
                "planned_samples": sequential_decision.get("planned_samples"),
            }
            if sequential_decision is not None
            else {
                "enabled": sequential_stopping,
                "stopped_early": False,
                "stop_reason": None,
                "evaluated_samples": sample_count,
                "planned_samples": result.metadata.get("planned_sample_count"),
            }
        ),
        "passed": False,
    }
    if sample_count < min_samples:
        record["reason"] = "insufficient_samples"
        return record

    success_rate = success_count / sample_count
    z = NormalDist().inv_cdf(confidence)
    lower_bound = _wilson_lower_bound(success_count, sample_count, z)
    p_value = _binomial_tail_at_least(
        successes=success_count,
        trials=sample_count,
        probability=min_success_rate,
    )
    record.update(
        {
            "success_rate": success_rate,
            "z_critical": z,
            "lower_bound": lower_bound,
            "confidence_interval": {
                "kind": "one_sided_wilson_lower",
                "lower": lower_bound,
                "upper": None,
            },
            "p_value": p_value,
            "passed": lower_bound >= min_success_rate,
        }
    )
    error_budget_result = _stage_binomial_error_budget_result(
        hypothesis_test,
        confidence=confidence,
        min_success_rate=min_success_rate,
        sample_count=sample_count,
        z_critical=z,
    )
    record["error_budget"] = error_budget_result
    if record["passed"] and not error_budget_result["passed"]:
        record["passed"] = False
        record["reason"] = error_budget_result["reason"]
    if not record["passed"]:
        record.setdefault("reason", "success_rate_lower_bound_below_min")
    return record


def _stage_hypothesis_error_budget_result(
    hypothesis_test: dict,
    *,
    confidence: float,
    z_critical: float,
    standard_error: float,
) -> dict:
    error_budget = hypothesis_test.get("error_budget")
    if not isinstance(error_budget, dict):
        return {
            "configured": False,
            "passed": True,
            "calibration_method": None,
            "false_promotion": None,
            "false_rejection": None,
        }
    max_false_promotion_rate = error_budget.get("max_false_promotion_rate")
    false_promotion: dict | None = None
    passed = True
    reason: str | None = None
    if isinstance(max_false_promotion_rate, (int, float)) and not isinstance(
        max_false_promotion_rate, bool
    ):
        approximate_rate = max(0.0, 1.0 - confidence)
        false_promotion = {
            "configured": True,
            "max_rate": float(max_false_promotion_rate),
            "estimated_rate": approximate_rate,
            "passed": approximate_rate <= float(max_false_promotion_rate) + 1e-12,
            "basis": "one_sided_confidence_level",
        }
        if false_promotion["passed"] is False:
            passed = False
            reason = "false_promotion_budget_not_met"
    else:
        false_promotion = {
            "configured": False,
            "max_rate": None,
            "estimated_rate": None,
            "passed": True,
            "basis": None,
        }

    max_false_rejection_rate = error_budget.get("max_false_rejection_rate")
    min_effect_size = error_budget.get("min_effect_size")
    false_rejection: dict | None = None
    if (
        isinstance(max_false_rejection_rate, (int, float))
        and not isinstance(max_false_rejection_rate, bool)
        and isinstance(min_effect_size, (int, float))
        and not isinstance(min_effect_size, bool)
    ):
        if standard_error == 0.0:
            approximate_rate = 0.0
        else:
            approximate_rate = NormalDist().cdf(
                z_critical - (float(min_effect_size) / standard_error)
            )
        false_rejection = {
            "configured": True,
            "max_rate": float(max_false_rejection_rate),
            "estimated_rate": approximate_rate,
            "passed": approximate_rate
            <= float(max_false_rejection_rate) + 1e-12,
            "basis": "normal_approximation_min_effect_size",
            "min_effect_size": float(min_effect_size),
        }
        if false_rejection["passed"] is False:
            passed = False
            reason = reason or "false_rejection_budget_not_met"
    else:
        false_rejection = {
            "configured": False,
            "max_rate": None,
            "estimated_rate": None,
            "passed": True,
            "basis": None,
            "min_effect_size": None,
        }

    return {
        "configured": True,
        "passed": passed,
        "reason": reason,
        "calibration_method": "normal_approximation_one_sided_lcb",
        "false_promotion": false_promotion,
        "false_rejection": false_rejection,
    }


def _stage_binomial_error_budget_result(
    hypothesis_test: dict,
    *,
    confidence: float,
    min_success_rate: float,
    sample_count: int,
    z_critical: float,
) -> dict:
    error_budget = hypothesis_test.get("error_budget")
    if not isinstance(error_budget, dict):
        return {
            "configured": False,
            "passed": True,
            "calibration_method": None,
            "false_promotion": None,
            "false_rejection": None,
        }
    max_false_promotion_rate = error_budget.get("max_false_promotion_rate")
    passed = True
    reason: str | None = None
    if isinstance(max_false_promotion_rate, (int, float)) and not isinstance(
        max_false_promotion_rate, bool
    ):
        approximate_rate = max(0.0, 1.0 - confidence)
        false_promotion = {
            "configured": True,
            "max_rate": float(max_false_promotion_rate),
            "estimated_rate": approximate_rate,
            "passed": approximate_rate <= float(max_false_promotion_rate) + 1e-12,
            "basis": "one_sided_wilson_confidence_level",
        }
        if false_promotion["passed"] is False:
            passed = False
            reason = "false_promotion_budget_not_met"
    else:
        false_promotion = {
            "configured": False,
            "max_rate": None,
            "estimated_rate": None,
            "passed": True,
            "basis": None,
        }

    max_false_rejection_rate = error_budget.get("max_false_rejection_rate")
    min_effect_size = error_budget.get("min_effect_size")
    if (
        isinstance(max_false_rejection_rate, (int, float))
        and not isinstance(max_false_rejection_rate, bool)
        and isinstance(min_effect_size, (int, float))
        and not isinstance(min_effect_size, bool)
    ):
        alternative_rate = min(1.0, min_success_rate + float(min_effect_size))
        required_successes = _minimum_wilson_successes_for_rate(
            trials=sample_count,
            min_success_rate=min_success_rate,
            z_critical=z_critical,
        )
        estimated_rate = _binomial_cdf_at_most(
            successes=required_successes - 1,
            trials=sample_count,
            probability=alternative_rate,
        )
        false_rejection = {
            "configured": True,
            "max_rate": float(max_false_rejection_rate),
            "estimated_rate": estimated_rate,
            "passed": estimated_rate <= float(max_false_rejection_rate) + 1e-12,
            "basis": "exact_binomial_min_effect_size",
            "min_effect_size": float(min_effect_size),
        }
        if false_rejection["passed"] is False:
            passed = False
            reason = reason or "false_rejection_budget_not_met"
    else:
        false_rejection = {
            "configured": False,
            "max_rate": None,
            "estimated_rate": None,
            "passed": True,
            "basis": None,
            "min_effect_size": None,
        }

    return {
        "configured": True,
        "passed": passed,
        "reason": reason,
        "calibration_method": "binomial_wilson_success_rate",
        "false_promotion": false_promotion,
        "false_rejection": false_rejection,
    }


def _hypothesis_test_observations(
    result: "EvaluationResult",
    metric: str,
) -> list[dict]:
    samples = result.metadata.get("samples")
    raw_samples = samples if isinstance(samples, list) else [result.to_dict()]
    observations: list[dict] = []
    for index, sample in enumerate(raw_samples):
        if not isinstance(sample, dict):
            continue
        if metric == "fitness":
            value = sample.get("fitness")
        else:
            metrics = sample.get("metrics")
            value = metrics.get(metric) if isinstance(metrics, dict) else None
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
        ):
            observations.append({"sample_index": index, "value": float(value)})
    return observations


def _hypothesis_test_success_observations(
    result: "EvaluationResult",
    metric: str,
    *,
    success_threshold: float | None,
) -> list[dict]:
    samples = result.metadata.get("samples")
    raw_samples = samples if isinstance(samples, list) else [result.to_dict()]
    observations: list[dict] = []
    for index, sample in enumerate(raw_samples):
        if not isinstance(sample, dict):
            continue
        if metric == "fitness":
            value = sample.get("fitness")
        elif metric == "is_valid":
            value = sample.get("is_valid")
        else:
            metrics = sample.get("metrics")
            value = metrics.get(metric) if isinstance(metrics, dict) else None
        if isinstance(value, bool):
            success = value
            comparable_value: bool | float = value
        elif (
            success_threshold is not None
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
        ):
            comparable_value = float(value)
            success = comparable_value >= success_threshold
        else:
            continue
        observations.append(
            {
                "sample_index": index,
                "value": comparable_value,
                "success": success,
            }
        )
    return observations


def _wilson_lower_bound(successes: int, trials: int, z_critical: float) -> float:
    if trials <= 0:
        return 0.0
    phat = successes / trials
    z2 = z_critical * z_critical
    denominator = 1.0 + (z2 / trials)
    center = (phat + (z2 / (2.0 * trials))) / denominator
    margin = (
        z_critical
        * math.sqrt((phat * (1.0 - phat) / trials) + (z2 / (4.0 * trials * trials)))
        / denominator
    )
    return max(0.0, center - margin)


def _minimum_wilson_successes_for_rate(
    *,
    trials: int,
    min_success_rate: float,
    z_critical: float,
) -> int:
    for successes in range(trials + 1):
        if _wilson_lower_bound(successes, trials, z_critical) >= min_success_rate:
            return successes
    return trials + 1


def _binomial_tail_at_least(
    *,
    successes: int,
    trials: int,
    probability: float,
) -> float:
    if successes <= 0:
        return 1.0
    if successes > trials:
        return 0.0
    return min(
        1.0,
        sum(
            math.comb(trials, index)
            * (probability**index)
            * ((1.0 - probability) ** (trials - index))
            for index in range(successes, trials + 1)
        ),
    )


def _binomial_cdf_at_most(
    *,
    successes: int,
    trials: int,
    probability: float,
) -> float:
    if successes < 0:
        return 0.0
    if successes >= trials:
        return 1.0
    return min(
        1.0,
        sum(
            math.comb(trials, index)
            * (probability**index)
            * ((1.0 - probability) ** (trials - index))
            for index in range(0, successes + 1)
        ),
    )


def _normalized_metric_thresholds(metric_thresholds: object) -> dict[str, dict]:
    if metric_thresholds is None:
        return {}
    if not isinstance(metric_thresholds, dict):
        return {}
    normalized: dict[str, dict] = {}
    for metric, spec in metric_thresholds.items():
        if not isinstance(metric, str) or not isinstance(spec, dict):
            continue
        record: dict = {}
        if "min" in spec:
            record["min"] = float(spec["min"])
        if "max" in spec:
            record["max"] = float(spec["max"])
        if record:
            normalized[metric] = record
    return normalized


def _artifact_output_threshold_checks(result: "EvaluationResult", stage_policy: object) -> list[dict]:
    if not isinstance(stage_policy, dict):
        return []
    checks: list[dict] = []
    if stage_policy.get("require_program_output") is True:
        present = _program_output_present(result.metadata)
        check = {
            "type": "program_output",
            "required": True,
            "present": present,
            "passed": present,
        }
        if not present:
            check["reason"] = "missing_or_omitted_program_output"
        checks.append(check)
    if "min_artifacts" in stage_policy:
        minimum = int(stage_policy["min_artifacts"])
        count = _artifact_file_count(result.metadata)
        check = {
            "type": "artifacts",
            "count": count,
            "min": minimum,
            "passed": count >= minimum,
        }
        if count < minimum:
            check["reason"] = "below_min_artifacts"
        checks.append(check)
    for pattern in stage_policy.get("required_artifacts", []):
        matched = _artifact_pattern_present(result.metadata, str(pattern))
        check = {
            "type": "required_artifact",
            "pattern": str(pattern),
            "matched": matched,
            "passed": matched,
        }
        if not matched:
            check["reason"] = "missing_required_artifact"
        checks.append(check)
    for output_check in stage_policy.get("program_output_checks", []):
        if not isinstance(output_check, dict):
            continue
        path = str(output_check.get("path", ""))
        expected = output_check.get("equals")
        passed, actual, reason = _program_output_equals(result.metadata, path, expected)
        check = {
            "type": "program_output_equals",
            "path": path,
            "expected": expected,
            "actual": actual,
            "passed": passed,
        }
        if not passed:
            check["reason"] = reason
        checks.append(check)
    return checks


def _program_output_present(metadata: dict) -> bool:
    samples = metadata.get("samples")
    if isinstance(samples, list):
        if not samples:
            return False
        return all(
            isinstance(sample, dict)
            and isinstance(sample.get("metadata"), dict)
            and _program_output_present(sample["metadata"])
            for sample in samples
        )
    outputs = metadata.get("program_outputs")
    return isinstance(outputs, dict) and outputs.get("omitted") is False


def _artifact_file_count(metadata: dict) -> int:
    samples = metadata.get("samples")
    if isinstance(samples, list):
        return sum(
            _artifact_file_count(sample.get("metadata", {}))
            for sample in samples
            if isinstance(sample, dict)
        )
    artifacts = metadata.get("artifacts")
    if not isinstance(artifacts, dict):
        return 0
    files = artifacts.get("files")
    return len(files) if isinstance(files, list) else 0


def _artifact_pattern_present(metadata: dict, pattern: str) -> bool:
    return any(_artifact_glob_matches(path, pattern) for path in _artifact_paths(metadata))


def _artifact_paths(metadata: dict) -> list[str]:
    samples = metadata.get("samples")
    if isinstance(samples, list):
        paths: list[str] = []
        for sample in samples:
            if isinstance(sample, dict):
                paths.extend(_artifact_paths(sample.get("metadata", {})))
        return paths
    artifacts = metadata.get("artifacts")
    if not isinstance(artifacts, dict):
        return []
    files = artifacts.get("files")
    if not isinstance(files, list):
        return []
    return [
        str(record["path"])
        for record in files
        if isinstance(record, dict) and isinstance(record.get("path"), str)
    ]


def _program_output_equals(metadata: dict, path: str, expected: object) -> tuple[bool, object, str | None]:
    samples = metadata.get("samples")
    if isinstance(samples, list):
        actual_values = []
        reasons = []
        for sample in samples:
            if not isinstance(sample, dict) or not isinstance(sample.get("metadata"), dict):
                return False, None, "missing_sample_metadata"
            passed, actual, reason = _program_output_equals(sample["metadata"], path, expected)
            actual_values.append(actual)
            if not passed:
                reasons.append(reason or "value_mismatch")
        return not reasons, actual_values, reasons[0] if reasons else None
    outputs = metadata.get("program_outputs")
    if not isinstance(outputs, dict) or outputs.get("omitted") is not False:
        return False, None, "missing_or_omitted_program_output"
    present, actual = _lookup_dotted_output_path(outputs.get("value"), path)
    if not present:
        return False, None, "missing_program_output_path"
    if actual != expected:
        return False, actual, "value_mismatch"
    return True, actual, None


def _lookup_dotted_output_path(value: object, path: str) -> tuple[bool, object]:
    current = value
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return False, None
        current = current[part]
    return True, current


def _validate_metrics(raw: object, problem: Problem) -> dict:
    if not isinstance(raw, dict):
        raise EvaluateContractError(
            "non_mapping_result",
            "evaluator output must be a metrics dictionary, got "
            f"{type(raw).__name__}",
        )
    non_string_keys = sorted({type(key).__name__ for key in raw if not isinstance(key, str)})
    if non_string_keys:
        raise EvaluateContractError(
            "non_string_keys",
            "evaluator result keys must be strings; non_string_key_types="
            + ",".join(non_string_keys),
        )
    metrics = dict(raw)
    declared = set(declared_evaluator_objectives(problem))
    declared.add("is_valid")
    missing = sorted(declared - set(metrics))
    if missing:
        raise EvaluateContractError(
            "missing_declared_metrics",
            f"evaluator output missing declared metrics: {missing}",
        )
    undeclared = sorted(set(metrics) - declared)
    if undeclared:
        raise EvaluateContractError(
            "undeclared_metrics",
            f"evaluator output included undeclared metrics: {undeclared}",
        )
    if not isinstance(metrics.get("is_valid"), bool):
        raise EvaluateContractError(
            "invalid_is_valid",
            "evaluator output metric 'is_valid' must be boolean, got "
            f"{type(metrics.get('is_valid')).__name__}",
        )
    for name in sorted(declared - {"is_valid"}):
        metrics[name] = finite_metric_value(name, metrics[name])
    return metrics


def _split_evaluator_descriptors(
    raw: object, space: DescriptorSpace | None
) -> tuple[object, dict[str, float] | None]:
    """Pop and validate the optional ``descriptors`` key of an evaluate result.

    Descriptors must name every axis of the evaluator's declared
    ``descriptor_space`` (or list them positionally) with finite values inside
    the declared bounds. Without a declared space the key is rejected as
    undeclared, so metric validation never mistakes it for a metric.
    """
    if not isinstance(raw, dict) or EVALUATION_DESCRIPTORS_KEY not in raw:
        return raw, None
    remaining = dict(raw)
    value = remaining.pop(EVALUATION_DESCRIPTORS_KEY)
    if space is None:
        raise EvaluateContractError(
            "undeclared_descriptors",
            "evaluator output included 'descriptors' but no descriptor_space is declared",
        )
    try:
        descriptors = space.validate(value)
    except DescriptorValidationError as exc:
        raise EvaluateContractError(exc.reason, str(exc)) from exc
    return remaining, descriptors


def _split_evaluator_result(raw: object) -> tuple[object, dict | None]:
    if not isinstance(raw, dict):
        return raw, None
    has_outputs = "outputs" in raw
    has_program_output = "program_output" in raw
    if has_outputs and has_program_output:
        raise EvaluateContractError(
            "malformed_outputs",
            "evaluator output must use either 'outputs' or 'program_output', not both",
        )
    if not has_outputs and not has_program_output:
        return raw, None
    key = "outputs" if has_outputs else "program_output"
    metrics = dict(raw)
    value = metrics.pop(key)
    return metrics, _program_outputs_metadata(value, key)


def _program_outputs_metadata(value: object, source_key: str) -> dict:
    redaction = {"redacted": False, "truncated_strings": 0}
    safe_value = _redact_program_output_value(value, redaction)
    try:
        json_text = strict_json_dumps(safe_value, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise EvaluateContractError(
            "malformed_outputs", f"evaluator outputs must be strict JSON: {exc}"
        ) from exc
    digest = hashlib.sha256(json_text.encode("utf-8")).hexdigest()
    metadata = {
        "source_key": source_key,
        "policy": "strict_json_redact_bound",
        "max_json_chars": _EVALUATOR_PROGRAM_OUTPUT_MAX_JSON_CHARS,
        "json_chars": len(json_text),
        "sha256": digest,
        "redacted": redaction["redacted"],
        "truncated_strings": redaction["truncated_strings"],
    }
    if len(json_text) <= _EVALUATOR_PROGRAM_OUTPUT_MAX_JSON_CHARS:
        metadata["value"] = safe_value
        metadata["omitted"] = False
    else:
        metadata["value"] = None
        metadata["omitted"] = True
        metadata["preview"] = _truncate_diagnostic_text(
            json_text, _EVALUATOR_PROGRAM_OUTPUT_MAX_JSON_CHARS
        )
    return metadata


def _redact_program_output_value(value: object, redaction: dict) -> object:
    if isinstance(value, str):
        redacted = _redact_secrets(value)
        if redacted != value:
            redaction["redacted"] = True
        return redacted
    if isinstance(value, list):
        return [_redact_program_output_value(item, redaction) for item in value]
    if isinstance(value, dict):
        return {
            key: _redact_program_output_value(item, redaction)
            for key, item in value.items()
        }
    return value


def _add_metric_bound_diagnostics(metadata: dict, problem: Problem, metrics: dict) -> None:
    diagnostics: list[dict] = []
    for metric in problem.metrics:
        name = str(metric["name"])
        if name == "is_valid" or name not in metrics:
            continue
        value = metrics[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        raw_value = float(value)
        lo, hi = problem.metric_bounds(name)
        if lo <= raw_value <= hi:
            continue
        diagnostics.append(
            {
                "metric": name,
                "value": raw_value,
                "bounds": [lo, hi],
                "direction": problem.metric_direction(name),
                "normalized": problem.normalize_metric(name, raw_value),
                "clamped": True,
            }
        )
    if diagnostics:
        metadata["metric_bound_diagnostics"] = diagnostics


def _aggregate_metrics(metrics_list: list[dict], aggregation_policy: dict | None = None) -> dict:
    if not metrics_list:
        return {}
    aggregation_policy = aggregation_policy or {}
    keys = sorted({key for metrics in metrics_list for key in metrics})
    result: dict = {}
    for key in keys:
        values = [metrics[key] for metrics in metrics_list if key in metrics]
        policy = aggregation_policy.get(key)
        if values and all(isinstance(v, bool) for v in values):
            bool_values = [bool(v) for v in values]
            result[key] = all(bool_values) if policy != "any" else any(bool_values)
        elif values and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values):
            numeric_values = [float(v) for v in values]
            if policy == "min":
                result[key] = min(numeric_values)
            elif policy == "max":
                result[key] = max(numeric_values)
            elif policy == "last":
                result[key] = numeric_values[-1]
            elif isinstance(policy, dict) and policy.get("policy") == "quantile":
                result[key] = _quantile(numeric_values, float(policy["q"]))
            else:
                result[key] = sum(numeric_values) / len(numeric_values)
        elif values:
            result[key] = values[-1]
    if "is_valid" in result:
        result["is_valid"] = bool(result["is_valid"])
    return result


def _normalized_metric_aggregation(metric_aggregation: object) -> dict:
    if not isinstance(metric_aggregation, dict):
        return {}
    normalized: dict = {}
    for metric, policy in metric_aggregation.items():
        if isinstance(metric, str) and isinstance(policy, str):
            normalized[metric] = policy
        elif (
            isinstance(metric, str)
            and isinstance(policy, dict)
            and policy.get("policy") == "quantile"
            and isinstance(policy.get("q"), (int, float))
            and not isinstance(policy.get("q"), bool)
        ):
            normalized[metric] = {"policy": "quantile", "q": float(policy["q"])}
    return normalized


def _quantile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = q * (len(ordered) - 1)
    lower_index = int(math.floor(position))
    upper_index = int(math.ceil(position))
    if lower_index == upper_index:
        return ordered[lower_index]
    fraction = position - lower_index
    return ordered[lower_index] + (ordered[upper_index] - ordered[lower_index]) * fraction


def run_candidate_workspace_in_oci(
    workspace: CandidateWorkspace,
    command: list[str],
    runner: OciCandidateRunner,
    *,
    timeout_sec: float,
    stdin_text: str | None = None,
    output_max_chars: int = _DEFAULT_EVALUATOR_OUTPUT_MAX_CHARS,
) -> OciRunResult:
    """Materialize ``workspace`` and run ``command`` inside an OCI container.

    The candidate files are written to a fresh temporary directory, bind
    mounted at ``/workspace`` (read-only unless the runner config says
    otherwise), and the command runs with the runner's network, filesystem
    and cgroup limits. The temporary directory is removed afterwards.

    Materialized files are made world-readable (directories also
    world-searchable) because a rootless runtime maps the in-container
    non-root user to a subordinate host uid that cannot read the host user's
    private files; the enclosing temporary directory stays private on the
    host. Output is redacted and truncated like local validator output, and
    ``boundary`` carries the requested isolation, which LibreEvolve does not
    independently verify. If no runtime is available this raises
    ``OciRuntimeUnavailableError`` without running anything on the host.
    """
    if isinstance(output_max_chars, bool) or not isinstance(output_max_chars, int) or output_max_chars < 0:
        raise ValueError("output_max_chars must be an integer >= 0")
    _validate_evaluator_stdin_text("stdin_text", stdin_text)
    runner.runtime()  # fail closed before writing candidate files
    with tempfile.TemporaryDirectory() as tmp:
        cand_root = _canonical_evaluator_temp_path(tmp) / "candidate"
        workspace.materialize(cand_root)
        _make_tree_container_readable(cand_root, writable=runner.config.workspace_writable)
        result = runner.run(
            cand_root,
            list(command),
            timeout_sec=timeout_sec,
            stdin_text=stdin_text,
        )
    stdout, stderr, diagnostic_output = _validator_output_diagnostics(
        result.stdout,
        result.stderr,
        output_max_chars,
    )
    result.stdout = stdout
    result.stderr = stderr
    result.boundary = dict(result.boundary)
    result.boundary["diagnostic_output"] = diagnostic_output
    result.boundary["primary_file"] = workspace.primary_file
    result.boundary["files"] = sorted(workspace.files)
    return result


def _make_tree_container_readable(root: Path, *, writable: bool) -> None:
    dir_mode = 0o777 if writable else 0o755
    file_mode = 0o666 if writable else 0o644
    for dirpath, _dirnames, filenames in os.walk(root):
        os.chmod(dirpath, dir_mode)
        for name in filenames:
            path = Path(dirpath) / name
            if not path.is_symlink():
                executable = path.stat().st_mode & 0o100
                os.chmod(path, file_mode | (0o111 if executable else 0))
