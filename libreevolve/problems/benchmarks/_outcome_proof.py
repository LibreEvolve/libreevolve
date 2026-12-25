"""Shared proof checks for promoting an outcome record to ``verified`` (#263).

An outcome record (math or systems) starts as ``claimed``. Promotion to
``verified`` needs a :class:`~libreevolve.problems.benchmarks.result_certification.ResultCertification`
that certified *this* claim (bound by the claim's canonical digest) at the
same evidence tier and for the same value.

A ``live_model`` outcome additionally needs live provenance: the run's own
``manifest.json`` and ``llm_calls.jsonl`` cited by path and SHA-256, both
re-hashed from disk, with the declared number of ``libreevolve.llm_call.v1``
rows actually present. A fixture or synthetic record can never carry live
provenance, so it can never become "live verified".

Honesty boundary: these checks prove that the cited files exist, are
unchanged and are shaped like a live run's artifacts. They cannot prove
that a remote provider actually served the calls; that stays an
engineering-preview limitation.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from libreevolve.core.artifact_schema import LLM_CALL_RECORD_SCHEMA

from ._evidence import hash_file, is_sha256, parse_quantized, quantize, record_digest, resolve_artifact
from ._path_policy import safe_relative_path
from .result_certification import ResultCertification

OUTCOME_STATUSES = ("claimed", "verified")
LIVE_PROVENANCE_KEYS = frozenset(
    {"manifest_path", "manifest_sha256", "llm_calls_path", "llm_calls_sha256", "llm_call_count"}
)
MAX_LLM_CALL_LOG_BYTES = 64 * 1024 * 1024

PROMOTION_FAILURES = frozenset(
    {
        "certification_not_passed",
        "certification_claim_mismatch",
        "certification_tier_mismatch",
        "certification_value_mismatch",
        "live_provenance_missing",
        "live_provenance_malformed",
        "live_provenance_not_allowed",
        "live_artifact_missing",
        "live_artifact_digest_mismatch",
        "live_call_log_invalid",
        "already_verified",
    }
)


class OutcomePromotionError(ValueError):
    """Promotion to ``verified`` was refused; ``reason`` is a typed code."""

    def __init__(self, reason: str, detail: str) -> None:
        if reason not in PROMOTION_FAILURES:
            raise ValueError(f"unknown promotion failure: {reason}")
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class LiveProvenance:
    manifest_path: str
    manifest_sha256: str
    llm_calls_path: str
    llm_calls_sha256: str
    llm_call_count: int

    def to_record(self) -> dict[str, Any]:
        return {
            "manifest_path": self.manifest_path,
            "manifest_sha256": self.manifest_sha256,
            "llm_calls_path": self.llm_calls_path,
            "llm_calls_sha256": self.llm_calls_sha256,
            "llm_call_count": self.llm_call_count,
        }


def parse_live_provenance(value: object) -> LiveProvenance | None:
    """Shape-check a live provenance record; ``None`` when malformed."""

    if not isinstance(value, Mapping) or set(value) != LIVE_PROVENANCE_KEYS:
        return None
    count = value.get("llm_call_count")
    if (
        safe_relative_path(value.get("manifest_path")) is None
        or safe_relative_path(value.get("llm_calls_path")) is None
        or not is_sha256(value.get("manifest_sha256"))
        or not is_sha256(value.get("llm_calls_sha256"))
        or type(count) is not int
        or count < 1
    ):
        return None
    return LiveProvenance(
        value["manifest_path"],
        value["manifest_sha256"],
        value["llm_calls_path"],
        value["llm_calls_sha256"],
        count,
    )


def check_live_provenance(provenance: LiveProvenance, live_root: str | Path) -> None:
    """Re-hash and re-count the cited live-run artifacts or raise typed."""

    root = Path(live_root)
    for path, digest in (
        (provenance.manifest_path, provenance.manifest_sha256),
        (provenance.llm_calls_path, provenance.llm_calls_sha256),
    ):
        target = resolve_artifact(root, path)
        if target is None:
            raise OutcomePromotionError("live_artifact_missing", f"{path!r} is missing")
        if hash_file(target) != digest:
            raise OutcomePromotionError("live_artifact_digest_mismatch", f"{path!r} changed")
    manifest = resolve_artifact(root, provenance.manifest_path)
    calls = resolve_artifact(root, provenance.llm_calls_path)
    assert manifest is not None and calls is not None
    try:
        if not isinstance(json.loads(manifest.read_text(encoding="utf-8")), dict):
            raise ValueError("manifest is not an object")
    except (UnicodeDecodeError, ValueError) as exc:
        raise OutcomePromotionError("live_call_log_invalid", f"manifest unreadable: {exc}") from exc
    if calls.stat().st_size > MAX_LLM_CALL_LOG_BYTES:
        raise OutcomePromotionError("live_call_log_invalid", "llm call log is too large")
    count = 0
    try:
        text = calls.read_bytes().decode("utf-8").replace("\r\n", "\n")
    except UnicodeDecodeError as exc:
        raise OutcomePromotionError("live_call_log_invalid", "llm call log is not UTF-8") from exc
    for line in text.split("\n"):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as exc:
            raise OutcomePromotionError("live_call_log_invalid", "llm call log has a malformed row") from exc
        if isinstance(row, dict) and row.get("record_schema") == LLM_CALL_RECORD_SCHEMA:
            count += 1
    if count != provenance.llm_call_count:
        raise OutcomePromotionError(
            "live_call_log_invalid",
            f"declared {provenance.llm_call_count} llm calls, found {count} {LLM_CALL_RECORD_SCHEMA} rows",
        )


def claim_value(claim: Mapping[str, Any], precision: int) -> str | None:
    """The quantized value a result claim asserts, at ``precision``.

    A matrix claim asserts its rank; a benchmark claim asserts its score and
    only binds at the precision it was quantized to.
    """

    kind = claim.get("kind")
    try:
        if kind in ("matrix_decomposition", "tensor_rank_witness"):
            rank = claim.get("claimed_rank")
            return quantize(rank, precision) if type(rank) is int else None
        if kind == "geometry_construction":
            if claim.get("score_precision") != precision:
                return None
            value = claim.get("claimed_value")
            return value if parse_quantized(value, precision) is not None else None
        if kind == "benchmark_candidate":
            if claim.get("score_precision") != precision:
                return None
            score = claim.get("claimed_score")
            return score if parse_quantized(score, precision) is not None else None
    except ValueError:
        return None
    return None


def check_certification_binding(
    certification: ResultCertification,
    claim: Mapping[str, Any],
    *,
    evidence_tier: str,
    claimed_value: str,
    value_of_claim: str | None,
) -> str:
    """Require a passing certification bound to ``claim``; return its digest."""

    if not certification.certified:
        raise OutcomePromotionError(
            "certification_not_passed",
            f"certification failed: {None if certification.reason is None else certification.reason.value}",
        )
    try:
        claim_digest = record_digest(dict(claim))
    except (TypeError, ValueError) as exc:
        raise OutcomePromotionError("certification_claim_mismatch", "claim is not canonical JSON") from exc
    if certification.claim_digest != claim_digest:
        raise OutcomePromotionError("certification_claim_mismatch", "certification is for a different claim")
    if certification.evidence_tier != evidence_tier or claim.get("evidence_tier") != evidence_tier:
        raise OutcomePromotionError(
            "certification_tier_mismatch",
            f"outcome tier {evidence_tier!r} != certified tier {certification.evidence_tier!r}",
        )
    if value_of_claim is None or value_of_claim != claimed_value:
        raise OutcomePromotionError(
            "certification_value_mismatch",
            f"outcome value {claimed_value} != certified claim value {value_of_claim}",
        )
    return certification.digest


__all__ = [
    "LIVE_PROVENANCE_KEYS",
    "LiveProvenance",
    "OUTCOME_STATUSES",
    "OutcomePromotionError",
    "PROMOTION_FAILURES",
    "check_certification_binding",
    "claim_value",
    "check_live_provenance",
    "parse_live_provenance",
]
