"""Typed math outcome records with explicit evidence tiers (#263).

Ported and narrowed from the experimental ``math_outcomes`` module. The
experimental module pinned the AlphaEvolve paper's Section 3.2 summary
counts as hard-coded "boundary" expectations; main does not carry that
paper-claim registry (see the #263 follow-up list for ``appendix_b_registry``).
What is kept is the outcome model itself, made checkable:

* A :class:`MathOutcome` records one problem instance's result: the value
  (a quantized decimal string at a declared precision), the optimisation
  direction, an optional prior best, and the comparison derived from them
  (``improved``, ``matched``, ``worse`` or ``not_compared``). The
  comparison is recomputed with :class:`decimal.Decimal`, never with floats.
* Every outcome carries an evidence tier (``fixture``, ``synthetic`` or
  ``live_model``) and a status (``claimed`` or ``verified``).
* :func:`verify_math_outcome` is the only way to reach ``verified``: it
  needs a passing :class:`~libreevolve.problems.benchmarks.result_certification.ResultCertification`
  for the same claim, tier and value. A ``live_model`` outcome also needs
  re-hashed live-run provenance (see
  :mod:`libreevolve.problems.benchmarks._outcome_proof`).
* :func:`validate_math_outcome` rejects records that look verified without
  a certification digest, fixture or synthetic records that carry live
  provenance, and comparisons that disagree with the values.
* :func:`summarize_math_outcomes` aggregates per evidence tier and never
  pools tiers together.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
import json
from pathlib import Path
from typing import Any

from ._evidence import (
    EVIDENCE_TIERS,
    canonical_json,
    is_identifier,
    is_sha256,
    parse_quantized,
    quantize,
    record_digest,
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
from .result_certification import ResultCertification

MATH_OUTCOME_SCHEMA = "libreevolve.math_outcome.v1"
MATH_OUTCOME_SUMMARY_SCHEMA = "libreevolve.math_outcome_summary.v1"
DIRECTIONS = ("minimize", "maximize")
COMPARISONS = ("improved", "matched", "worse", "not_compared")
SUMMARY_PERCENT_PRECISION = 2

MATH_OUTCOME_ISSUE_CODES = frozenset(
    {
        "invalid_schema",
        "invalid_field",
        "unknown_evidence_tier",
        "unknown_status",
        "unknown_direction",
        "invalid_precision",
        "value_not_quantized",
        "comparison_mismatch",
        "verified_without_certification",
        "claimed_with_certification",
        "live_verified_without_provenance",
        "live_provenance_malformed",
        "live_provenance_not_allowed",
    }
)


@dataclass(frozen=True)
class MathOutcomeIssue:
    code: str
    subject: str
    message: str

    def __post_init__(self) -> None:
        if self.code not in MATH_OUTCOME_ISSUE_CODES:
            raise ValueError(f"unknown math outcome issue code: {self.code}")


def compare_to_prior(value: str, prior_best: str | None, direction: str, precision: int) -> str:
    """Compare quantized ``value`` with ``prior_best`` in ``direction``."""

    if direction not in DIRECTIONS:
        raise ValueError(f"direction must be one of {DIRECTIONS}")
    current = parse_quantized(value, precision)
    if current is None:
        raise ValueError("value is not quantized at the declared precision")
    if prior_best is None:
        return "not_compared"
    prior = parse_quantized(prior_best, precision)
    if prior is None:
        raise ValueError("prior_best is not quantized at the declared precision")
    if current == prior:
        return "matched"
    better = current < prior if direction == "minimize" else current > prior
    return "improved" if better else "worse"


@dataclass(frozen=True)
class MathOutcome:
    instance_id: str
    problem_family: str
    evidence_tier: str
    direction: str
    precision: int
    value: str
    prior_best: str | None
    prior_best_reference: str | None
    status: str = "claimed"
    certification_digest: str | None = None
    live_provenance: LiveProvenance | None = None

    @property
    def comparison(self) -> str:
        return compare_to_prior(self.value, self.prior_best, self.direction, self.precision)

    @property
    def live_verified_shape(self) -> bool:
        """Record *shape* of a live verified outcome; not proof by itself.

        Use :func:`is_live_verified` to re-check the proof from artifacts.
        """

        return (
            self.status == "verified"
            and self.evidence_tier == "live_model"
            and self.certification_digest is not None
            and self.live_provenance is not None
        )

    def to_record(self) -> dict[str, Any]:
        return {
            "schema": MATH_OUTCOME_SCHEMA,
            "instance_id": self.instance_id,
            "problem_family": self.problem_family,
            "evidence_tier": self.evidence_tier,
            "direction": self.direction,
            "precision": self.precision,
            "value": self.value,
            "prior_best": self.prior_best,
            "prior_best_reference": self.prior_best_reference,
            "comparison": self.comparison,
            "status": self.status,
            "certification_digest": self.certification_digest,
            "live_provenance": None if self.live_provenance is None else self.live_provenance.to_record(),
        }


def build_math_outcome(
    *,
    instance_id: str,
    problem_family: str,
    evidence_tier: str,
    direction: str,
    precision: int,
    value: object,
    prior_best: object | None = None,
    prior_best_reference: str | None = None,
    live_provenance: Mapping[str, Any] | None = None,
) -> MathOutcome:
    """Build a ``claimed`` outcome, quantizing ``value`` and ``prior_best``."""

    if not is_identifier(instance_id) or not is_identifier(problem_family):
        raise ValueError("instance_id and problem_family must be safe identifiers")
    if evidence_tier not in EVIDENCE_TIERS:
        raise ValueError(f"evidence_tier must be one of {EVIDENCE_TIERS}")
    if direction not in DIRECTIONS:
        raise ValueError(f"direction must be one of {DIRECTIONS}")
    provenance = None
    if live_provenance is not None:
        if evidence_tier != "live_model":
            raise ValueError("only live_model outcomes may carry live provenance")
        provenance = parse_live_provenance(live_provenance)
        if provenance is None:
            raise ValueError("live provenance is malformed")
    if prior_best is None and prior_best_reference is not None:
        raise ValueError("prior_best_reference needs a prior_best")
    return MathOutcome(
        instance_id=instance_id,
        problem_family=problem_family,
        evidence_tier=evidence_tier,
        direction=direction,
        precision=precision,
        value=quantize(value, precision),
        prior_best=None if prior_best is None else quantize(prior_best, precision),
        prior_best_reference=prior_best_reference,
        live_provenance=provenance,
    )


def verify_math_outcome(
    outcome: MathOutcome,
    certification: ResultCertification,
    claim: Mapping[str, Any],
    *,
    live_root: str | Path | None = None,
) -> MathOutcome:
    """Promote ``outcome`` to ``verified`` or raise :class:`OutcomePromotionError`."""

    if outcome.status == "verified":
        raise OutcomePromotionError("already_verified", "outcome is already verified")
    digest = check_certification_binding(
        certification,
        claim,
        evidence_tier=outcome.evidence_tier,
        claimed_value=outcome.value,
        value_of_claim=claim_value(claim, outcome.precision),
    )
    if outcome.evidence_tier == "live_model":
        if outcome.live_provenance is None:
            raise OutcomePromotionError("live_provenance_missing", "live_model outcomes need live provenance")
        if live_root is None:
            raise OutcomePromotionError("live_provenance_missing", "live_root is required to re-check provenance")
        check_live_provenance(outcome.live_provenance, live_root)
    elif outcome.live_provenance is not None:
        raise OutcomePromotionError("live_provenance_not_allowed", "only live_model outcomes carry provenance")
    return replace(outcome, status="verified", certification_digest=digest)


def is_live_verified(
    outcome: MathOutcome,
    certification: ResultCertification,
    claim: Mapping[str, Any],
    *,
    live_root: str | Path,
) -> bool:
    """Re-check every proof behind a live verified outcome; never trusts the label."""

    if not outcome.live_verified_shape:
        return False
    try:
        verify_math_outcome(replace(outcome, status="claimed", certification_digest=None), certification, claim, live_root=live_root)
    except OutcomePromotionError:
        return False
    return certification.digest == outcome.certification_digest


def _issue(code: str, subject: str, message: str) -> MathOutcomeIssue:
    return MathOutcomeIssue(code, subject, message)


def validate_math_outcome(record: object) -> tuple[MathOutcome | None, tuple[MathOutcomeIssue, ...]]:
    """Shape and consistency check for a ``libreevolve.math_outcome.v1`` record."""

    if not isinstance(record, Mapping):
        return None, (_issue("invalid_field", "outcome", "must be an object"),)
    issues: list[MathOutcomeIssue] = []
    if record.get("schema") != MATH_OUTCOME_SCHEMA:
        issues.append(_issue("invalid_schema", "schema", f"expected {MATH_OUTCOME_SCHEMA}"))
    for key in ("instance_id", "problem_family"):
        if not is_identifier(record.get(key)):
            issues.append(_issue("invalid_field", key, "must be a safe identifier"))
    tier = record.get("evidence_tier")
    if tier not in EVIDENCE_TIERS:
        issues.append(_issue("unknown_evidence_tier", "evidence_tier", f"one of {list(EVIDENCE_TIERS)}"))
    status = record.get("status")
    if status not in OUTCOME_STATUSES:
        issues.append(_issue("unknown_status", "status", f"one of {list(OUTCOME_STATUSES)}"))
    direction = record.get("direction")
    if direction not in DIRECTIONS:
        issues.append(_issue("unknown_direction", "direction", f"one of {list(DIRECTIONS)}"))
    precision = record.get("precision")
    if not valid_precision(precision):
        issues.append(_issue("invalid_precision", "precision", "must be an int in [0, 12]"))
    else:
        if parse_quantized(record.get("value"), precision) is None:
            issues.append(_issue("value_not_quantized", "value", f"not quantized to {precision} decimals"))
        prior = record.get("prior_best")
        if prior is not None and parse_quantized(prior, precision) is None:
            issues.append(_issue("value_not_quantized", "prior_best", f"not quantized to {precision} decimals"))
    reference = record.get("prior_best_reference")
    if reference is not None and (not isinstance(reference, str) or record.get("prior_best") is None):
        issues.append(_issue("invalid_field", "prior_best_reference", "a string, and only with prior_best"))
    certification = record.get("certification_digest")
    if certification is not None and not is_sha256(certification):
        issues.append(_issue("invalid_field", "certification_digest", "must be sha256 hex or null"))
    if status == "verified" and certification is None:
        issues.append(_issue("verified_without_certification", "status", "verified needs a certification digest"))
    if status == "claimed" and certification is not None:
        issues.append(_issue("claimed_with_certification", "status", "a certified outcome must say verified"))
    raw_provenance = record.get("live_provenance")
    provenance = None
    if raw_provenance is not None:
        provenance = parse_live_provenance(raw_provenance)
        if tier != "live_model":
            issues.append(_issue("live_provenance_not_allowed", "live_provenance", "only live_model outcomes"))
        elif provenance is None:
            issues.append(_issue("live_provenance_malformed", "live_provenance", "malformed provenance"))
    if tier == "live_model" and status == "verified" and raw_provenance is None:
        issues.append(_issue("live_verified_without_provenance", "live_provenance", "live verified needs provenance"))
    if issues:
        return None, tuple(issues)
    outcome = MathOutcome(
        instance_id=record["instance_id"],
        problem_family=record["problem_family"],
        evidence_tier=tier,  # type: ignore[arg-type]
        direction=direction,  # type: ignore[arg-type]
        precision=precision,  # type: ignore[arg-type]
        value=record["value"],
        prior_best=record.get("prior_best"),
        prior_best_reference=reference,
        status=status,  # type: ignore[arg-type]
        certification_digest=certification,
        live_provenance=provenance,
    )
    if record.get("comparison") != outcome.comparison:
        return None, (_issue("comparison_mismatch", "comparison", f"values say {outcome.comparison!r}"),)
    return outcome, ()


def _percent(part: int, whole: int) -> str:
    if whole == 0:
        return quantize(0, SUMMARY_PERCENT_PRECISION)
    return quantize(str(Decimal(part) * 100 / Decimal(whole)), SUMMARY_PERCENT_PRECISION)


def summarize_math_outcomes(outcomes: Iterable[MathOutcome]) -> dict[str, Any]:
    """Per-tier counts and percentages; tiers are never pooled."""

    per_tier: dict[str, dict[str, Any]] = {}
    for tier in EVIDENCE_TIERS:
        per_tier[tier] = {"total": 0, "verified": 0, **{name: 0 for name in COMPARISONS}}
    instances: list[str] = []
    for outcome in outcomes:
        bucket = per_tier[outcome.evidence_tier]
        bucket["total"] += 1
        bucket[outcome.comparison] += 1
        if outcome.status == "verified":
            bucket["verified"] += 1
        instances.append(record_digest(outcome.to_record()))
    for bucket in per_tier.values():
        total = bucket["total"]
        bucket["percent"] = {
            name: _percent(bucket[name], total) for name in (*COMPARISONS, "verified")
        }
    return {
        "schema": MATH_OUTCOME_SUMMARY_SCHEMA,
        "percent_precision": SUMMARY_PERCENT_PRECISION,
        "percent_rounding": "half_even",
        "tiers": per_tier,
        "outcome_digests": sorted(instances),
    }


def summary_json(summary: Mapping[str, Any]) -> str:
    """Byte-stable JSON for a summary or outcome record."""

    json.loads(canonical_json(summary))  # refuse NaN/inf early
    return json.dumps(summary, sort_keys=True, indent=2, allow_nan=False) + "\n"


__all__ = [
    "COMPARISONS",
    "DIRECTIONS",
    "MATH_OUTCOME_ISSUE_CODES",
    "MATH_OUTCOME_SCHEMA",
    "MATH_OUTCOME_SUMMARY_SCHEMA",
    "MathOutcome",
    "MathOutcomeIssue",
    "build_math_outcome",
    "compare_to_prior",
    "is_live_verified",
    "summarize_math_outcomes",
    "summary_json",
    "validate_math_outcome",
    "verify_math_outcome",
]
