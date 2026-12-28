"""Read-only source/local comparison using fresh evidence.

The first supported task is exact matrix multiplication rank. The task name is
``matrix:NxMxP``; its metric is integer ``rank``, minimized. Each claim must
include ``local_run_digest``, the canonical digest of its treatment run
record. This is a declaration linking the evidence, not proof of run origin.
The source citation and run records are supplied by the caller; neither their
provenance nor the association between a run and artifact can be established
from these records alone. No benchmark is executed and no release is approved.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from ._evidence import record_digest
from .result_certification import certify_result
from .scientific_report import ArmRunRecord, ComparisonSpec, audit_fairness

SCHEMA = "libreevolve.claim_matrix.row.v1"


def _decimal(value: object) -> Decimal | None:
    if not isinstance(value, str) or not value or value != value.strip():
        return None
    try:
        result = Decimal(value)
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def build_claim_row(
    source: Mapping[str, Any],
    claim: Mapping[str, Any],
    artifact_root: str | Path,
    runs: Sequence[ArmRunRecord],
    spec: ComparisonSpec,
) -> dict[str, Any]:
    """Compare a cited source value with one freshly certified local result.

    ``source`` carries version, locator, task, objective, direction, value and
    comparison. Only the ``exact`` comparison rule is currently supported.
    ``runs`` must contain paired baseline and treatment records. The run digest
    is included in the certified claim so changing the run changes the claim.
    Reasons are stable codes, sorted and deduplicated for deterministic output.
    """
    reasons: set[str] = set()
    for key in ("version", "locator", "task", "objective", "direction"):
        value = source.get(key)
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            reasons.add("source_malformed")
    source_value = _decimal(source.get("value"))
    if source_value is None:
        reasons.add("source_malformed")
    if source.get("comparison") != "exact":
        reasons.add("comparison_unsupported")

    certification = certify_result(claim, artifact_root)
    if not certification.certified:
        reason = certification.reason
        reasons.add("certification:" + (reason.value if reason else "unknown"))

    shape = claim.get("expected_shape")
    task = None
    if (claim.get("kind") == "matrix_decomposition" and isinstance(shape, list)
            and len(shape) == 3 and all(type(n) is int and n > 0 for n in shape)):
        task = "matrix:" + "x".join(str(n) for n in shape)
    else:
        reasons.add("unsupported_task")
    if task is not None and source.get("task") != task:
        reasons.add("task_mismatch")
    if source.get("objective") != "rank" or source.get("direction") != "minimize":
        reasons.add("metric_mismatch")

    ordered = sorted(runs, key=lambda run: (run.arm, run.seed, record_digest(run.to_record())))
    for issue in audit_fairness(ordered, spec):
        reasons.add("fairness:" + issue.code)
    digest = claim.get("local_run_digest")
    selected = [run for run in ordered if run.arm == spec.treatment_arm
                and record_digest(run.to_record()) == digest]
    local_run = selected[0] if len(selected) == 1 else None
    if local_run is None:
        reasons.add("local_run_not_found")
    else:
        if local_run.evaluator_id != task:
            reasons.add("task_mismatch")
        if local_run.metric != "rank" or local_run.metric_direction != "minimize":
            reasons.add("metric_mismatch")
        rank = claim.get("claimed_rank")
        if type(rank) is not int or Decimal(str(local_run.score)) != Decimal(rank):
            reasons.add("local_value_mismatch")

    rank = claim.get("claimed_rank")
    if source_value is not None and type(rank) is int and source_value != Decimal(rank):
        reasons.add("value_disagreement")
    return {
        "schema": SCHEMA,
        "source": dict(source),
        "local": {
            "claim_id": certification.claim_id,
            "claim_digest": certification.claim_digest,
            "run_digest": digest,
            "task": task,
            "value": rank,
            "certified": certification.certified,
            "evidence_tier": certification.evidence_tier,
        },
        "status": "blocked" if reasons else "reproduced",
        "reasons": sorted(reasons),
        "boundary": "declared_records_local_recheck_not_external_reproduction",
    }
