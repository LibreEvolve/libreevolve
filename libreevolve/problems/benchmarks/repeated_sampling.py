"""Controlled repeated-sampling ("no evolution") baseline runner.

The AlphaEvolve ablations compare the evolutionary loop against a baseline
that samples the base model repeatedly from one fixed prompt. This module
runs that baseline and checks that a comparison against an evolutionary run
is controlled.

The runner has no archive, never reuses a parent, feeds no failure back into
later prompts and applies no meta-prompt update: every sample is drawn from
the same rendered prompt, built once from the initial program. Each run
records a :class:`ComparatorContract` (prompt, evaluator, metric, seed, model
and LLM-call budget). :func:`compare_runs` rejects a baseline/evolutionary
pair whose contracts drift on any of those fields, or whose LLM-call usage
exceeds the shared budget.

Nothing here makes model requests. A sampler is any object implementing
:class:`RepeatedSampler`; :class:`GenerateSamplerAdapter` wraps an object with
a ``generate(prompt, role)`` method such as ``LLMEnsemble``. Offline tests use
deterministic fake samplers. The parity check is a structural precondition
for a fair comparison; it is not evidence that either method is better.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import json
import math
import random
from typing import Protocol, runtime_checkable

from libreevolve.core.evaluator import (
    EvaluateContractError,
    oriented_metric_value,
    validate_metric_direction,
)

COMPARATOR_CONTRACT_SCHEMA = "libreevolve.repeated_sampling.comparator_contract.v1"
REPEATED_SAMPLING_RUN_SCHEMA = "libreevolve.repeated_sampling.run.v1"
PARITY_REPORT_SCHEMA = "libreevolve.repeated_sampling.parity_report.v1"

RUN_KIND_REPEATED_SAMPLING = "repeated_sampling"
RUN_KIND_EVOLUTIONARY = "evolutionary"
RUN_KINDS: tuple[str, ...] = (RUN_KIND_REPEATED_SAMPLING, RUN_KIND_EVOLUTIONARY)

PROGRAM_PLACEHOLDER = "{program}"
MAX_LLM_CALL_BUDGET = 1_000_000
_SEED_BITS = 63

DISABLED_CONTROLS: tuple[str, ...] = (
    "archive",
    "parent_reuse",
    "failure_feedback",
    "meta_prompt",
)
"""Search mechanisms that must be off in a repeated-sampling baseline."""

CONTRACT_FIELDS: tuple[str, ...] = (
    "prompt_template_sha256",
    "initial_program_sha256",
    "evaluator_id",
    "evaluator_config_sha256",
    "target_metric",
    "metric_direction",
    "seed",
    "llm_call_budget",
    "model_id",
    "request_parameters_sha256",
)

DRIFT_CODES: Mapping[str, str] = {
    "prompt_template_sha256": "prompt_drift",
    "initial_program_sha256": "prompt_drift",
    "evaluator_id": "evaluator_drift",
    "evaluator_config_sha256": "evaluator_drift",
    "target_metric": "metric_drift",
    "metric_direction": "metric_drift",
    "seed": "seed_drift",
    "llm_call_budget": "llm_budget_drift",
    "model_id": "model_drift",
    "request_parameters_sha256": "request_parameter_drift",
}
"""Issue code reported when a contract field differs between the two runs."""

_SHA256_HEX = frozenset("0123456789abcdef")


class RepeatedSamplingError(ValueError):
    """Invalid repeated-sampling configuration or input."""


@runtime_checkable
class RepeatedSampler(Protocol):
    """Draws one candidate program for a fixed prompt."""

    def sample(self, prompt: str, *, sample_index: int, sample_seed: int) -> str:
        """Return the raw model response for ``prompt``."""
        ...


class _GenerateBackend(Protocol):
    def generate(self, prompt: str, role: str = "mutation") -> tuple[str, int]: ...


class GenerateSamplerAdapter:
    """Adapt a ``generate(prompt, role) -> (text, backend_index)`` object.

    ``LLMEnsemble`` has this shape. The backend index is recorded per sample;
    ``sample_seed`` is recorded by the runner but such backends cannot use it.
    """

    def __init__(self, backend: _GenerateBackend, *, role: str = "mutation") -> None:
        if not callable(getattr(backend, "generate", None)):
            raise RepeatedSamplingError("backend must provide generate(prompt, role)")
        if not isinstance(role, str) or not role:
            raise RepeatedSamplingError("role must be a non-empty string")
        self._backend = backend
        self._role = role
        self.backend_indices: list[int] = []

    def sample(self, prompt: str, *, sample_index: int, sample_seed: int) -> str:
        text, backend_index = self._backend.generate(prompt, self._role)
        self.backend_indices.append(int(backend_index))
        if not isinstance(text, str):
            raise RepeatedSamplingError("backend generate() must return text")
        return text


Evaluator = Callable[[str], Mapping[str, object]]
"""Score a candidate program; returns a metrics mapping."""

CandidateExtractor = Callable[[str], str]
"""Turn a raw model response into candidate program text."""


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_json_sha256(value: object) -> str:
    """Hash a JSON-compatible value with sorted keys and no NaN/Infinity."""
    try:
        encoded = json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except (TypeError, ValueError) as exc:
        raise RepeatedSamplingError(f"value is not canonical JSON: {exc}") from exc
    return sha256_text(encoded)


def extract_fenced_code(response: str) -> str:
    """Return the first fenced code block in ``response``, else the whole text."""
    start = response.find("```")
    if start < 0:
        return response
    body_start = response.find("\n", start)
    if body_start < 0:
        return response
    end = response.find("```", body_start + 1)
    if end < 0:
        return response
    return response[body_start + 1 : end]


def render_prompt(prompt_template: str, initial_program: str) -> str:
    """Render the single fixed prompt every baseline sample is drawn from."""
    return prompt_template.replace(PROGRAM_PLACEHOLDER, initial_program)


def _require_str(name: str, value: object, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise RepeatedSamplingError(f"{name} must be a non-empty string")
    return value


def _require_int(name: str, value: object, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise RepeatedSamplingError(f"{name} must be an integer")
    if not minimum <= value <= maximum:
        raise RepeatedSamplingError(f"{name} must be in [{minimum}, {maximum}]")
    return value


def _is_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(char in _SHA256_HEX for char in value)
    )


@dataclass(frozen=True)
class ComparatorContract:
    """Fields that must match between a baseline and an evolutionary run."""

    prompt_template_sha256: str
    initial_program_sha256: str
    evaluator_id: str
    evaluator_config_sha256: str
    target_metric: str
    metric_direction: str
    seed: int
    llm_call_budget: int
    model_id: str
    request_parameters_sha256: str

    def to_record(self) -> dict[str, object]:
        record: dict[str, object] = {"schema": COMPARATOR_CONTRACT_SCHEMA}
        for name in CONTRACT_FIELDS:
            record[name] = getattr(self, name)
        return record

    @classmethod
    def from_record(cls, record: object) -> "ComparatorContract":
        if not isinstance(record, Mapping):
            raise RepeatedSamplingError("comparator contract must be an object")
        if record.get("schema") != COMPARATOR_CONTRACT_SCHEMA:
            raise RepeatedSamplingError("unsupported comparator contract schema")
        missing = [name for name in CONTRACT_FIELDS if name not in record]
        if missing:
            raise RepeatedSamplingError(
                f"comparator contract lacks fields: {', '.join(missing)}"
            )
        extra = sorted(set(record) - set(CONTRACT_FIELDS) - {"schema"})
        if extra:
            raise RepeatedSamplingError(
                f"comparator contract has unknown fields: {', '.join(extra)}"
            )
        for name in (
            "prompt_template_sha256",
            "initial_program_sha256",
            "evaluator_config_sha256",
            "request_parameters_sha256",
        ):
            if not _is_sha256(record[name]):
                raise RepeatedSamplingError(f"{name} must be a lowercase sha256 hex")
        try:
            direction = validate_metric_direction(
                str(record["target_metric"]), record["metric_direction"]
            )
        except EvaluateContractError as exc:
            raise RepeatedSamplingError(str(exc)) from exc
        return cls(
            prompt_template_sha256=str(record["prompt_template_sha256"]),
            initial_program_sha256=str(record["initial_program_sha256"]),
            evaluator_id=_require_str("evaluator_id", record["evaluator_id"]),
            evaluator_config_sha256=str(record["evaluator_config_sha256"]),
            target_metric=_require_str("target_metric", record["target_metric"]),
            metric_direction=direction,
            seed=_require_int("seed", record["seed"], minimum=0, maximum=2**_SEED_BITS - 1),
            llm_call_budget=_require_int(
                "llm_call_budget",
                record["llm_call_budget"],
                minimum=1,
                maximum=MAX_LLM_CALL_BUDGET,
            ),
            model_id=_require_str("model_id", record["model_id"]),
            request_parameters_sha256=str(record["request_parameters_sha256"]),
        )


@dataclass(frozen=True)
class RepeatedSamplingConfig:
    """Inputs of one controlled repeated-sampling run.

    ``prompt_template`` must contain ``{program}``; it is rendered once with
    ``initial_program`` and that one prompt is used for every sample.
    """

    prompt_template: str
    initial_program: str
    evaluator_id: str
    target_metric: str
    metric_direction: str
    seed: int
    llm_call_budget: int
    model_id: str
    evaluator_config: Mapping[str, object] = field(default_factory=dict)
    request_parameters: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _require_str("prompt_template", self.prompt_template)
        if PROGRAM_PLACEHOLDER not in self.prompt_template:
            raise RepeatedSamplingError(
                f"prompt_template must contain {PROGRAM_PLACEHOLDER}"
            )
        _require_str("initial_program", self.initial_program, allow_empty=True)
        _require_str("evaluator_id", self.evaluator_id)
        _require_str("target_metric", self.target_metric)
        _require_str("model_id", self.model_id)
        try:
            validate_metric_direction(self.target_metric, self.metric_direction)
        except EvaluateContractError as exc:
            raise RepeatedSamplingError(str(exc)) from exc
        _require_int("seed", self.seed, minimum=0, maximum=2**_SEED_BITS - 1)
        _require_int(
            "llm_call_budget",
            self.llm_call_budget,
            minimum=1,
            maximum=MAX_LLM_CALL_BUDGET,
        )
        if not isinstance(self.evaluator_config, Mapping):
            raise RepeatedSamplingError("evaluator_config must be a mapping")
        if not isinstance(self.request_parameters, Mapping):
            raise RepeatedSamplingError("request_parameters must be a mapping")
        canonical_json_sha256(dict(self.evaluator_config))
        canonical_json_sha256(dict(self.request_parameters))

    def contract(self) -> ComparatorContract:
        return ComparatorContract(
            prompt_template_sha256=sha256_text(self.prompt_template),
            initial_program_sha256=sha256_text(self.initial_program),
            evaluator_id=self.evaluator_id,
            evaluator_config_sha256=canonical_json_sha256(dict(self.evaluator_config)),
            target_metric=self.target_metric,
            metric_direction=self.metric_direction,
            seed=self.seed,
            llm_call_budget=self.llm_call_budget,
            model_id=self.model_id,
            request_parameters_sha256=canonical_json_sha256(
                dict(self.request_parameters)
            ),
        )


@dataclass(frozen=True)
class SampleRecord:
    """One LLM call of a repeated-sampling run and its evaluation."""

    sample_index: int
    sample_seed: int
    prompt_sha256: str
    response_sha256: str | None
    candidate_sha256: str | None
    valid: bool
    target_value: float | None
    oriented_score: float | None
    best_oriented_score: float | None
    error: str | None = None

    def to_record(self) -> dict[str, object]:
        return {
            "sample_index": self.sample_index,
            "sample_seed": self.sample_seed,
            "prompt_sha256": self.prompt_sha256,
            "response_sha256": self.response_sha256,
            "candidate_sha256": self.candidate_sha256,
            "valid": self.valid,
            "target_value": self.target_value,
            "oriented_score": self.oriented_score,
            "best_oriented_score": self.best_oriented_score,
            "error": self.error,
        }


@dataclass(frozen=True)
class RepeatedSamplingRun:
    """Result of :func:`run_repeated_sampling`."""

    contract: ComparatorContract
    samples: tuple[SampleRecord, ...]
    best_candidate: str | None

    @property
    def llm_calls_used(self) -> int:
        return len(self.samples)

    @property
    def best_oriented_score(self) -> float | None:
        return self.samples[-1].best_oriented_score if self.samples else None

    @property
    def best_score_by_call(self) -> list[float | None]:
        return [sample.best_oriented_score for sample in self.samples]

    def to_record(self) -> dict[str, object]:
        return {
            "schema": REPEATED_SAMPLING_RUN_SCHEMA,
            "run_kind": RUN_KIND_REPEATED_SAMPLING,
            "contract": self.contract.to_record(),
            "controls": {name: False for name in DISABLED_CONTROLS},
            "llm_calls_used": self.llm_calls_used,
            "valid_sample_count": sum(1 for sample in self.samples if sample.valid),
            "best_oriented_score": self.best_oriented_score,
            "best_candidate_sha256": (
                None if self.best_candidate is None else sha256_text(self.best_candidate)
            ),
            "best_score_by_call": self.best_score_by_call,
            "samples": [sample.to_record() for sample in self.samples],
        }


def derive_sample_seeds(seed: int, count: int) -> list[int]:
    """Per-sample seeds from a run-local RNG; never touches global state."""
    rng = random.Random(seed)
    return [rng.getrandbits(_SEED_BITS) for _ in range(count)]


def run_repeated_sampling(
    config: RepeatedSamplingConfig,
    sampler: RepeatedSampler,
    evaluator: Evaluator,
    *,
    extract_candidate: CandidateExtractor = extract_fenced_code,
) -> RepeatedSamplingRun:
    """Spend exactly ``config.llm_call_budget`` calls on one fixed prompt.

    A sampler or evaluator exception, a missing target metric or a nonfinite
    value makes that sample invalid; the call still counts against the
    budget. Results never influence later prompts.
    """
    if not isinstance(sampler, RepeatedSampler):
        raise RepeatedSamplingError("sampler must implement sample(prompt, ...)")
    if not callable(evaluator):
        raise RepeatedSamplingError("evaluator must be callable")
    contract = config.contract()
    prompt = render_prompt(config.prompt_template, config.initial_program)
    prompt_hash = sha256_text(prompt)
    seeds = derive_sample_seeds(config.seed, config.llm_call_budget)

    samples: list[SampleRecord] = []
    best_score: float | None = None
    best_candidate: str | None = None
    for index, sample_seed in enumerate(seeds):
        response_hash: str | None = None
        candidate_hash: str | None = None
        target_value: float | None = None
        oriented: float | None = None
        error: str | None = None
        try:
            response = sampler.sample(
                prompt, sample_index=index, sample_seed=sample_seed
            )
            if not isinstance(response, str):
                raise RepeatedSamplingError("sampler must return text")
            response_hash = sha256_text(response)
            candidate = extract_candidate(response)
            if not isinstance(candidate, str):
                raise RepeatedSamplingError("candidate extractor must return text")
            candidate_hash = sha256_text(candidate)
            metrics = evaluator(candidate)
            if not isinstance(metrics, Mapping):
                raise RepeatedSamplingError("evaluator must return a mapping")
            if config.target_metric not in metrics:
                raise RepeatedSamplingError(
                    f"evaluator result lacks target metric {config.target_metric!r}"
                )
            oriented = oriented_metric_value(
                config.target_metric,
                metrics[config.target_metric],
                config.metric_direction,
            )
            target_value = (
                -oriented if config.metric_direction == "minimize" else oriented
            )
            if best_score is None or oriented > best_score:
                best_score = oriented
                best_candidate = candidate
        except Exception as exc:  # noqa: BLE001 - recorded, never fed back
            oriented = None
            target_value = None
            error = f"{type(exc).__name__}: {exc}"[:500]
        samples.append(
            SampleRecord(
                sample_index=index,
                sample_seed=sample_seed,
                prompt_sha256=prompt_hash,
                response_sha256=response_hash,
                candidate_sha256=candidate_hash,
                valid=oriented is not None,
                target_value=target_value,
                oriented_score=oriented,
                best_oriented_score=best_score,
                error=error,
            )
        )
    return RepeatedSamplingRun(
        contract=contract, samples=tuple(samples), best_candidate=best_candidate
    )


@dataclass(frozen=True)
class ParityIssue:
    code: str
    message: str

    def to_record(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


@dataclass(frozen=True)
class ParityReport:
    """Outcome of :func:`compare_runs`."""

    issues: tuple[ParityIssue, ...]
    baseline_llm_calls_used: int | None
    evolutionary_llm_calls_used: int | None
    llm_call_budget: int | None
    aligned_call_count: int | None
    baseline_best_at_aligned_call: float | None
    evolutionary_best_at_aligned_call: float | None

    @property
    def ok(self) -> bool:
        return not self.issues

    @property
    def codes(self) -> frozenset[str]:
        return frozenset(issue.code for issue in self.issues)

    def to_record(self) -> dict[str, object]:
        return {
            "schema": PARITY_REPORT_SCHEMA,
            "ok": self.ok,
            "issues": [issue.to_record() for issue in self.issues],
            "baseline_llm_calls_used": self.baseline_llm_calls_used,
            "evolutionary_llm_calls_used": self.evolutionary_llm_calls_used,
            "llm_call_budget": self.llm_call_budget,
            "aligned_call_count": self.aligned_call_count,
            "baseline_best_at_aligned_call": self.baseline_best_at_aligned_call,
            "evolutionary_best_at_aligned_call": self.evolutionary_best_at_aligned_call,
            "claim_boundary": (
                "Parity only shows the two runs share prompt, evaluator, metric, "
                "seed, model and LLM-call budget; it is not evidence that either "
                "method performs better."
            ),
        }


def evolutionary_run_record(
    contract: ComparatorContract,
    *,
    llm_calls_used: int,
    best_score_by_call: Sequence[float | None] = (),
) -> dict[str, object]:
    """Build the comparator record an evolutionary run must provide."""
    return {
        "schema": REPEATED_SAMPLING_RUN_SCHEMA,
        "run_kind": RUN_KIND_EVOLUTIONARY,
        "contract": contract.to_record(),
        "llm_calls_used": llm_calls_used,
        "best_score_by_call": list(best_score_by_call),
    }


def _calls_used(
    label: str, record: Mapping[str, object], issues: list[ParityIssue]
) -> int | None:
    value = record.get("llm_calls_used")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        issues.append(
            ParityIssue(
                "invalid_llm_calls_used",
                f"{label} llm_calls_used must be a non-negative integer",
            )
        )
        return None
    return value


def _best_curve(
    label: str, record: Mapping[str, object], issues: list[ParityIssue]
) -> list[float | None] | None:
    curve = record.get("best_score_by_call", [])
    if not isinstance(curve, list):
        issues.append(
            ParityIssue("invalid_best_score_curve", f"{label} best_score_by_call must be a list")
        )
        return None
    previous: float | None = None
    for value in curve:
        if value is None:
            if previous is not None:
                issues.append(
                    ParityIssue(
                        "invalid_best_score_curve",
                        f"{label} best_score_by_call cannot lose a best score",
                    )
                )
                return None
            continue
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
        ):
            issues.append(
                ParityIssue(
                    "invalid_best_score_curve",
                    f"{label} best_score_by_call must hold finite numbers or null",
                )
            )
            return None
        if previous is not None and float(value) < previous:
            issues.append(
                ParityIssue(
                    "invalid_best_score_curve",
                    f"{label} best_score_by_call must be non-decreasing",
                )
            )
            return None
        previous = float(value)
    return [None if value is None else float(value) for value in curve]


def _baseline_integrity(
    record: Mapping[str, object],
    calls_used: int | None,
    issues: list[ParityIssue],
) -> None:
    controls = record.get("controls")
    if not isinstance(controls, Mapping):
        issues.append(
            ParityIssue("missing_controls", "baseline must record its disabled controls")
        )
    else:
        for name in DISABLED_CONTROLS:
            if controls.get(name) is not False:
                issues.append(
                    ParityIssue(
                        "baseline_control_enabled",
                        f"repeated-sampling baseline must disable {name}",
                    )
                )
    samples = record.get("samples")
    if not isinstance(samples, list):
        issues.append(ParityIssue("invalid_samples", "baseline samples must be a list"))
        return
    if calls_used is not None and len(samples) != calls_used:
        issues.append(
            ParityIssue(
                "sample_count_mismatch",
                "baseline llm_calls_used must equal its sample count",
            )
        )
    prompt_hashes: set[object] = set()
    for position, sample in enumerate(samples):
        if not isinstance(sample, Mapping):
            issues.append(ParityIssue("invalid_samples", "each sample must be an object"))
            return
        if sample.get("sample_index") != position:
            issues.append(
                ParityIssue(
                    "sample_index_gap",
                    "baseline sample indices must be contiguous from 0",
                )
            )
            return
        prompt_hashes.add(sample.get("prompt_sha256"))
    if len(prompt_hashes) > 1:
        issues.append(
            ParityIssue(
                "baseline_prompt_varied",
                "every baseline sample must use the same prompt; a varying prompt "
                "implies parent reuse, failure feedback or meta-prompt updates",
            )
        )


def compare_runs(
    baseline: RepeatedSamplingRun | Mapping[str, object],
    evolutionary: Mapping[str, object],
) -> ParityReport:
    """Reject a baseline/evolutionary pair that is not a controlled comparison.

    Drift in the prompt template or initial program, evaluator id or config,
    target metric or direction, seed, LLM-call budget, model or request
    parameters is reported with the code from :data:`DRIFT_CODES`. Either run
    exceeding the budget is ``llm_budget_exceeded``; calls used that differ
    between the runs are ``llm_calls_used_mismatch``.
    """
    baseline_record = (
        baseline.to_record() if isinstance(baseline, RepeatedSamplingRun) else baseline
    )
    issues: list[ParityIssue] = []
    contracts: dict[str, ComparatorContract] = {}
    calls: dict[str, int | None] = {}
    curves: dict[str, list[float | None] | None] = {}
    for label, record, kind in (
        ("baseline", baseline_record, RUN_KIND_REPEATED_SAMPLING),
        ("evolutionary", evolutionary, RUN_KIND_EVOLUTIONARY),
    ):
        if not isinstance(record, Mapping):
            issues.append(ParityIssue("invalid_shape", f"{label} run must be an object"))
            continue
        if record.get("schema") != REPEATED_SAMPLING_RUN_SCHEMA:
            issues.append(
                ParityIssue("invalid_schema", f"{label} run has an unsupported schema")
            )
        if record.get("run_kind") != kind:
            issues.append(
                ParityIssue("invalid_run_kind", f"{label} run_kind must be {kind!r}")
            )
        try:
            contracts[label] = ComparatorContract.from_record(record.get("contract"))
        except RepeatedSamplingError as exc:
            issues.append(ParityIssue("invalid_contract", f"{label}: {exc}"))
        calls[label] = _calls_used(label, record, issues)
        curves[label] = _best_curve(label, record, issues)

    if "baseline" in contracts and isinstance(baseline_record, Mapping):
        _baseline_integrity(baseline_record, calls.get("baseline"), issues)

    budget: int | None = None
    if len(contracts) == 2:
        left, right = contracts["baseline"], contracts["evolutionary"]
        for name in CONTRACT_FIELDS:
            if getattr(left, name) != getattr(right, name):
                issues.append(
                    ParityIssue(
                        DRIFT_CODES[name],
                        f"{name} differs: baseline={getattr(left, name)!r} "
                        f"evolutionary={getattr(right, name)!r}",
                    )
                )
        budget = min(left.llm_call_budget, right.llm_call_budget)
        for label in ("baseline", "evolutionary"):
            used = calls.get(label)
            if used is not None and used > contracts[label].llm_call_budget:
                issues.append(
                    ParityIssue(
                        "llm_budget_exceeded",
                        f"{label} used {used} LLM calls over its budget "
                        f"{contracts[label].llm_call_budget}",
                    )
                )

    baseline_used, evolutionary_used = calls.get("baseline"), calls.get("evolutionary")
    if (
        baseline_used is not None
        and evolutionary_used is not None
        and baseline_used != evolutionary_used
    ):
        issues.append(
            ParityIssue(
                "llm_calls_used_mismatch",
                f"baseline used {baseline_used} LLM calls, evolutionary used "
                f"{evolutionary_used}",
            )
        )

    aligned: int | None = None
    baseline_best: float | None = None
    evolutionary_best: float | None = None
    baseline_curve, evolutionary_curve = curves.get("baseline"), curves.get("evolutionary")
    if baseline_curve and evolutionary_curve:
        aligned = min(len(baseline_curve), len(evolutionary_curve))
        baseline_best = baseline_curve[aligned - 1]
        evolutionary_best = evolutionary_curve[aligned - 1]

    return ParityReport(
        issues=tuple(issues),
        baseline_llm_calls_used=baseline_used,
        evolutionary_llm_calls_used=evolutionary_used,
        llm_call_budget=budget,
        aligned_call_count=aligned,
        baseline_best_at_aligned_call=baseline_best,
        evolutionary_best_at_aligned_call=evolutionary_best,
    )
