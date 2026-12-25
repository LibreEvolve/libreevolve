"""Typed systems result records with gated readiness (#263).

Ported and narrowed from the experimental ``systems_results`` module. Kept:
the benchmark domains, the three gates (``optimization``, ``heldout``,
``reference_correctness``), their statuses and the per-domain readiness
requirements. Dropped for now (listed in the #263 follow-ups): the
scheduling deployment, compiler IR/stack/adoption and hardware RTL/EDA
provenance validators, which describe evidence main cannot produce yet.

What this module adds over the experimental metadata validator:

* Metrics are quantized decimal strings with a declared precision and
  direction; comparisons with a baseline use :class:`decimal.Decimal`.
* A ``passed`` gate must cite an artifact by path and SHA-256, and
  readiness re-hashes those artifacts from disk. Without an artifact root,
  a result is never ``ready``.
* Evidence tiers and statuses follow :mod:`.math_outcomes`: only
  :func:`verify_systems_result` reaches ``verified``, through a passing
  :class:`~libreevolve.problems.benchmarks.result_certification.ResultCertification`
  bound to the claim and the primary metric's value, plus live provenance
  for ``live_model`` results.

Honesty boundary: a ready, verified systems result says the local gates and
a local re-check agreed. It is not a deployment measurement.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
import json
from pathlib import Path
from typing import Any

from ._evidence import (
    EVIDENCE_TIERS,
    hash_file,
    is_identifier,
    is_sha256,
    parse_quantized,
    quantize,
    resolve_artifact,
    sorted_issue_records,
    valid_precision,
)
from ._outcome_proof import (
    OUTCOME_STATUSES,
    LiveProvenance,
    OutcomePromotionError,
    check_certification_binding,
    check_live_provenance,
    claim_value,
    parse_live_provenance,
)
from ._path_policy import safe_relative_path
from .math_outcomes import DIRECTIONS, compare_to_prior
from .result_certification import ResultCertification

SYSTEMS_RESULT_SCHEMA = "libreevolve.systems_result.v1"
BENCHMARK_DOMAINS = ("compiler", "hardware", "kernel", "scheduling", "systems")
GATE_NAMES = ("optimization", "heldout", "reference_correctness")
GATE_STATUSES = ("passed", "failed", "not_checked", "not_applicable")
DOMAIN_READY_GATE_REQUIREMENTS: Mapping[str, Mapping[str, str]] = {
    "scheduling": {"heldout": "passed"},
    "kernel": {"heldout": "passed"},
    "compiler": {"reference_correctness": "passed"},
    "hardware": {"reference_correctness": "passed"},
    "systems": {"heldout": "passed", "reference_correctness": "passed"},
}
IMPROVEMENT_PRECISION = 4
MAX_METRICS = 64

SYSTEMS_ISSUE_CODES = frozenset(
    {
        "invalid_schema",
        "invalid_field",
        "unknown_domain",
        "unknown_evidence_tier",
        "unknown_status",
        "invalid_metric",
        "value_not_quantized",
        "unknown_primary_metric",
        "invalid_gate",
        "passed_gate_without_artifact",
        "verified_without_certification",
        "claimed_with_certification",
        "live_verified_without_provenance",
        "live_provenance_malformed",
        "live_provenance_not_allowed",
    }
)
READINESS_BLOCKERS = frozenset(
    {
        "optimization_not_passed",
        "domain_gate_not_passed",
        "gate_not_passed_or_not_applicable",
        "gate_artifacts_not_checked",
        "gate_artifact_missing",
        "gate_artifact_digest_mismatch",
    }
)


@dataclass(frozen=True)
class SystemsIssue:
    code: str
    subject: str
    message: str

    def __post_init__(self) -> None:
        if self.code not in SYSTEMS_ISSUE_CODES | READINESS_BLOCKERS:
            raise ValueError(f"unknown systems issue code: {self.code}")


@dataclass(frozen=True)
class SystemsMetric:
    name: str
    direction: str
    precision: int
    value: str
    baseline: str | None

    @property
    def comparison(self) -> str:
        return compare_to_prior(self.value, self.baseline, self.direction, self.precision)

    @property
    def relative_improvement_percent(self) -> str | None:
        """Signed improvement over the baseline in percent, quantized.

        Positive means better in the metric's direction. ``None`` without a
        baseline or with a zero baseline.
        """

        if self.baseline is None:
            return None
        base = Decimal(self.baseline)
        if base == 0:
            return None
        value = Decimal(self.value)
        gain = (base - value) if self.direction == "minimize" else (value - base)
        return quantize(str(gain * 100 / abs(base)), IMPROVEMENT_PRECISION)

    def to_record(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "direction": self.direction,
            "precision": self.precision,
            "value": self.value,
            "baseline": self.baseline,
        }


@dataclass(frozen=True)
class SystemsGate:
    name: str
    status: str
    artifact_path: str | None
    artifact_sha256: str | None

    def to_record(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "artifact_path": self.artifact_path,
            "artifact_sha256": self.artifact_sha256,
        }


@dataclass(frozen=True)
class SystemsResult:
    result_id: str
    domain: str
    benchmark: str
    evidence_tier: str
    metrics: tuple[SystemsMetric, ...]
    primary_metric: str
    gates: tuple[SystemsGate, ...]
    status: str = "claimed"
    certification_digest: str | None = None
    live_provenance: LiveProvenance | None = None

    def metric(self, name: str) -> SystemsMetric:
        for item in self.metrics:
            if item.name == name:
                return item
        raise KeyError(name)

    def gate(self, name: str) -> SystemsGate:
        for item in self.gates:
            if item.name == name:
                return item
        raise KeyError(name)

    def to_record(self) -> dict[str, Any]:
        return {
            "schema": SYSTEMS_RESULT_SCHEMA,
            "result_id": self.result_id,
            "domain": self.domain,
            "benchmark": self.benchmark,
            "evidence_tier": self.evidence_tier,
            "metrics": [item.to_record() for item in sorted(self.metrics, key=lambda m: m.name)],
            "primary_metric": self.primary_metric,
            "gates": {item.name: item.to_record() for item in self.gates},
            "status": self.status,
            "certification_digest": self.certification_digest,
            "live_provenance": None if self.live_provenance is None else self.live_provenance.to_record(),
        }


@dataclass(frozen=True)
class SystemsResultValidation:
    result: SystemsResult | None
    issues: tuple[SystemsIssue, ...]
    blockers: tuple[SystemsIssue, ...]

    @property
    def ok(self) -> bool:
        return self.result is not None and not self.issues

    @property
    def ready(self) -> bool:
        return self.ok and not self.blockers

    def to_record(self) -> dict[str, Any]:
        result = self.result
        return {
            "schema": SYSTEMS_RESULT_SCHEMA,
            "ok": self.ok,
            "ready": self.ready,
            "result_id": None if result is None else result.result_id,
            "metrics": (
                []
                if result is None
                else [
                    {
                        "name": item.name,
                        "comparison": item.comparison,
                        "relative_improvement_percent": item.relative_improvement_percent,
                    }
                    for item in sorted(result.metrics, key=lambda m: m.name)
                ]
            ),
            "issues": sorted_issue_records(list(self.issues)),
            "readiness_blockers": sorted_issue_records(list(self.blockers)),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_record(), sort_keys=True, indent=2, allow_nan=False) + "\n"


def _issue(code: str, subject: str, message: str) -> SystemsIssue:
    return SystemsIssue(code, subject, message)


def _parse_metrics(value: object, issues: list[SystemsIssue]) -> tuple[SystemsMetric, ...]:
    if not isinstance(value, list) or not value or len(value) > MAX_METRICS:
        issues.append(_issue("invalid_metric", "metrics", f"1..{MAX_METRICS} metric objects"))
        return ()
    metrics: list[SystemsMetric] = []
    for index, item in enumerate(value):
        subject = f"metrics[{index}]"
        if not isinstance(item, Mapping) or set(item) != {"name", "direction", "precision", "value", "baseline"}:
            issues.append(_issue("invalid_metric", subject, "name, direction, precision, value, baseline"))
            continue
        name, direction, precision = item["name"], item["direction"], item["precision"]
        if not is_identifier(name) or direction not in DIRECTIONS or not valid_precision(precision):
            issues.append(_issue("invalid_metric", subject, "bad name, direction or precision"))
            continue
        if parse_quantized(item["value"], precision) is None or (
            item["baseline"] is not None and parse_quantized(item["baseline"], precision) is None
        ):
            issues.append(_issue("value_not_quantized", subject, f"values must be quantized to {precision}"))
            continue
        metrics.append(SystemsMetric(name, direction, precision, item["value"], item["baseline"]))
    names = [item.name for item in metrics]
    if names != sorted(set(names)):
        issues.append(_issue("invalid_metric", "metrics", "metric names must be sorted and unique"))
    return tuple(metrics)


def _parse_gates(value: object, issues: list[SystemsIssue]) -> tuple[SystemsGate, ...]:
    if not isinstance(value, Mapping) or set(value) != set(GATE_NAMES):
        issues.append(_issue("invalid_gate", "gates", f"exactly {list(GATE_NAMES)}"))
        return ()
    gates: list[SystemsGate] = []
    for name in GATE_NAMES:
        item = value[name]
        if not isinstance(item, Mapping) or set(item) != {"status", "artifact_path", "artifact_sha256"}:
            issues.append(_issue("invalid_gate", name, "status, artifact_path, artifact_sha256"))
            continue
        status, path, digest = item["status"], item["artifact_path"], item["artifact_sha256"]
        if status not in GATE_STATUSES:
            issues.append(_issue("invalid_gate", name, f"status one of {list(GATE_STATUSES)}"))
            continue
        if (path is None) != (digest is None) or (
            path is not None and (safe_relative_path(path) is None or not is_sha256(digest))
        ):
            issues.append(_issue("invalid_gate", name, "artifact_path and artifact_sha256 go together"))
            continue
        if status == "passed" and path is None:
            issues.append(_issue("passed_gate_without_artifact", name, "a passed gate must cite evidence"))
            continue
        gates.append(SystemsGate(name, status, path, digest))
    return tuple(gates)


def _readiness_blockers(result: SystemsResult, artifact_root: str | Path | None) -> list[SystemsIssue]:
    blockers: list[SystemsIssue] = []
    statuses = {gate.name: gate.status for gate in result.gates}
    if statuses.get("optimization") != "passed":
        blockers.append(_issue("optimization_not_passed", "optimization", "optimization gate must pass"))
    for name in ("heldout", "reference_correctness"):
        if statuses.get(name) not in ("passed", "not_applicable"):
            blockers.append(_issue("gate_not_passed_or_not_applicable", name, f"status {statuses.get(name)!r}"))
    for name, required in DOMAIN_READY_GATE_REQUIREMENTS[result.domain].items():
        if statuses.get(name) != required:
            blockers.append(_issue("domain_gate_not_passed", name, f"{result.domain} requires {name} {required}"))
    if artifact_root is None:
        blockers.append(_issue("gate_artifacts_not_checked", "gates", "no artifact root to re-hash evidence"))
        return blockers
    root = Path(artifact_root)
    for gate in result.gates:
        if gate.status != "passed" or gate.artifact_path is None:
            continue
        target = resolve_artifact(root, gate.artifact_path)
        if target is None:
            blockers.append(_issue("gate_artifact_missing", gate.name, f"{gate.artifact_path!r} is missing"))
        elif hash_file(target) != gate.artifact_sha256:
            blockers.append(_issue("gate_artifact_digest_mismatch", gate.name, f"{gate.artifact_path!r} changed"))
    return blockers


def validate_systems_result(
    record: object, *, artifact_root: str | Path | None = None
) -> SystemsResultValidation:
    """Validate a ``libreevolve.systems_result.v1`` record and compute readiness."""

    if not isinstance(record, Mapping):
        return SystemsResultValidation(None, (_issue("invalid_field", "result", "must be an object"),), ())
    issues: list[SystemsIssue] = []
    if record.get("schema") != SYSTEMS_RESULT_SCHEMA:
        issues.append(_issue("invalid_schema", "schema", f"expected {SYSTEMS_RESULT_SCHEMA}"))
    for key in ("result_id", "benchmark"):
        if not is_identifier(record.get(key)):
            issues.append(_issue("invalid_field", key, "must be a safe identifier"))
    domain = record.get("domain")
    if domain not in BENCHMARK_DOMAINS:
        issues.append(_issue("unknown_domain", "domain", f"one of {list(BENCHMARK_DOMAINS)}"))
    tier = record.get("evidence_tier")
    if tier not in EVIDENCE_TIERS:
        issues.append(_issue("unknown_evidence_tier", "evidence_tier", f"one of {list(EVIDENCE_TIERS)}"))
    status = record.get("status")
    if status not in OUTCOME_STATUSES:
        issues.append(_issue("unknown_status", "status", f"one of {list(OUTCOME_STATUSES)}"))
    metrics = _parse_metrics(record.get("metrics"), issues)
    primary = record.get("primary_metric")
    if primary not in {item.name for item in metrics}:
        issues.append(_issue("unknown_primary_metric", "primary_metric", "must name a listed metric"))
    gates = _parse_gates(record.get("gates"), issues)
    certification = record.get("certification_digest")
    if certification is not None and not is_sha256(certification):
        issues.append(_issue("invalid_field", "certification_digest", "must be sha256 hex or null"))
    if status == "verified" and certification is None:
        issues.append(_issue("verified_without_certification", "status", "verified needs a certification digest"))
    if status == "claimed" and certification is not None:
        issues.append(_issue("claimed_with_certification", "status", "a certified result must say verified"))
    raw_provenance = record.get("live_provenance")
    provenance = None
    if raw_provenance is not None:
        provenance = parse_live_provenance(raw_provenance)
        if tier != "live_model":
            issues.append(_issue("live_provenance_not_allowed", "live_provenance", "only live_model results"))
        elif provenance is None:
            issues.append(_issue("live_provenance_malformed", "live_provenance", "malformed provenance"))
    if tier == "live_model" and status == "verified" and raw_provenance is None:
        issues.append(_issue("live_verified_without_provenance", "live_provenance", "live verified needs provenance"))
    if issues:
        return SystemsResultValidation(None, tuple(issues), ())
    result = SystemsResult(
        result_id=record["result_id"],
        domain=domain,  # type: ignore[arg-type]
        benchmark=record["benchmark"],
        evidence_tier=tier,  # type: ignore[arg-type]
        metrics=metrics,
        primary_metric=primary,  # type: ignore[arg-type]
        gates=gates,
        status=status,  # type: ignore[arg-type]
        certification_digest=certification,
        live_provenance=provenance,
    )
    return SystemsResultValidation(result, (), tuple(_readiness_blockers(result, artifact_root)))


def verify_systems_result(
    result: SystemsResult,
    certification: ResultCertification,
    claim: Mapping[str, Any],
    *,
    artifact_root: str | Path,
    live_root: str | Path | None = None,
) -> SystemsResult:
    """Promote a ready ``result`` to ``verified`` or raise :class:`OutcomePromotionError`.

    Readiness is recomputed from the gate artifacts first; a result that is
    not ready is refused with ``certification_not_passed``.
    """

    if result.status == "verified":
        raise OutcomePromotionError("already_verified", "result is already verified")
    validation = validate_systems_result(result.to_record(), artifact_root=artifact_root)
    if not validation.ready:
        codes = sorted({item.code for item in validation.issues + validation.blockers})
        raise OutcomePromotionError("certification_not_passed", f"result is not ready: {codes}")
    primary = result.metric(result.primary_metric)
    digest = check_certification_binding(
        certification,
        claim,
        evidence_tier=result.evidence_tier,
        claimed_value=primary.value,
        value_of_claim=claim_value(claim, primary.precision),
    )
    if result.evidence_tier == "live_model":
        if result.live_provenance is None or live_root is None:
            raise OutcomePromotionError("live_provenance_missing", "live_model results need re-checked provenance")
        check_live_provenance(result.live_provenance, live_root)
    elif result.live_provenance is not None:
        raise OutcomePromotionError("live_provenance_not_allowed", "only live_model results carry provenance")
    return replace(result, status="verified", certification_digest=digest)


__all__ = [
    "BENCHMARK_DOMAINS",
    "DOMAIN_READY_GATE_REQUIREMENTS",
    "GATE_NAMES",
    "GATE_STATUSES",
    "READINESS_BLOCKERS",
    "SYSTEMS_ISSUE_CODES",
    "SYSTEMS_RESULT_SCHEMA",
    "SystemsGate",
    "SystemsIssue",
    "SystemsMetric",
    "SystemsResult",
    "SystemsResultValidation",
    "validate_systems_result",
    "verify_systems_result",
]
