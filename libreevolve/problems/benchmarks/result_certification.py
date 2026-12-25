"""Independent re-certification of claimed benchmark results (#263).

Ported and narrowed from the experimental ``result_certification`` module.
The experimental version validated certification *metadata* written by
someone else. This version never trusts a stored certificate: it re-checks a
claim from its artifacts with main's existing independent checkers and
reports a typed outcome.

Supported claim kinds (``libreevolve.result_claim.v1``):

``matrix_decomposition``
    The claim cites a ``libreevolve.matrix_decomposition.v1`` artifact and,
    optionally, a stored ``libreevolve.matrix_certificate.v1``. The scheme is
    re-certified exactly with
    :func:`libreevolve.problems.benchmarks.matrix_certification.verify_certificate_record`
    (#709); the claim's shape and rank must match the fresh certificate.
``benchmark_candidate``
    The claim cites a candidate directory for a bundled benchmark (#628). The
    candidate is re-scored in fresh local subprocesses through
    :func:`libreevolve.cli_benchmarks.verify_benchmark` against a freshly
    pinned reference bundle; the claimed quantized score, acceptance and
    (optionally) receipt digest must match the fresh run.
``tensor_rank_witness`` (#263 part 2)
    The claim cites a ``libreevolve.tensor_rank_witness`` record, which is
    re-verified exactly over the claimed field with
    :func:`libreevolve.problems.benchmarks.tensor_rank_witness.verify_witness_record`.
    The shape and rank must match.
``geometry_construction`` (#263 part 2)
    The claim cites a ``libreevolve.combinatorial_geometry.construction``
    record (Heilbronn, spherical code or polygon separation). It is
    re-verified exactly with
    :func:`libreevolve.problems.benchmarks.combinatorial_geometry.verify_construction_record`.
    The exact rational objective, quantized at the claim's precision, must
    equal ``claimed_value``. The verifier's display float is dropped from the
    record.

Every cited artifact is re-hashed first. A claim whose artifacts changed
since it was written is rejected with ``artifact_digest_mismatch`` before
any checker runs.

Honesty boundary: ``certified`` means a fresh local re-check agreed with the
claim. It is not external reproduction, the local subprocesses are not a
security sandbox, and the evidence tier is carried through unchanged: a
``fixture`` claim stays a fixture claim.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from enum import Enum
from fractions import Fraction
import json
from pathlib import Path, PurePosixPath
from typing import Any

from ._evidence import (
    EVIDENCE_TIERS,
    hash_file,
    is_identifier,
    is_sha256,
    parse_quantized,
    quantize,
    record_digest,
    resolve_artifact,
    valid_precision,
)
from ._path_policy import safe_relative_path
from .matrix_certification import verify_certificate_record

CLAIM_SCHEMA = "libreevolve.result_claim.v1"
RESULT_CERTIFICATION_SCHEMA = "libreevolve.result_certification.v1"
CLAIM_KINDS = ("matrix_decomposition", "benchmark_candidate", "tensor_rank_witness", "geometry_construction")
MAX_ARTIFACT_BYTES = 16 * 1024 * 1024


class CertificationReason(str, Enum):
    """Typed reasons a claim is not certified."""

    CLAIM_MALFORMED = "claim_malformed"
    UNSUPPORTED_KIND = "unsupported_kind"
    UNKNOWN_BENCHMARK = "unknown_benchmark"
    ARTIFACT_UNSAFE_PATH = "artifact_unsafe_path"
    ARTIFACT_MISSING = "artifact_missing"
    ARTIFACT_UNDECLARED = "artifact_undeclared"
    ARTIFACT_DIGEST_MISMATCH = "artifact_digest_mismatch"
    ARTIFACT_UNREADABLE = "artifact_unreadable"
    FRESH_CHECK_FAILED = "fresh_check_failed"
    CERTIFICATE_MISMATCH = "certificate_mismatch"
    CLAIMED_VALUE_MISMATCH = "claimed_value_mismatch"
    RECEIPT_MISMATCH = "receipt_mismatch"
    ACCEPTANCE_MISMATCH = "acceptance_mismatch"


@dataclass(frozen=True)
class ResultCertification:
    claim_id: str | None
    claim_digest: str | None
    kind: str | None
    evidence_tier: str | None
    certified: bool
    reason: CertificationReason | None
    detail: str
    fresh: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.certified == (self.reason is not None):
            raise ValueError("a certified result has no reason; a failed one needs one")

    def to_record(self) -> dict[str, Any]:
        return {
            "schema": RESULT_CERTIFICATION_SCHEMA,
            "claim_id": self.claim_id,
            "claim_digest": self.claim_digest,
            "kind": self.kind,
            "evidence_tier": self.evidence_tier,
            "certified": self.certified,
            "reason": None if self.reason is None else self.reason.value,
            "detail": self.detail,
            "fresh": dict(self.fresh),
            "authority": "fresh_local_recheck",
            "stored_certificate_trusted": False,
            "boundary": "local_recheck_not_external_reproduction",
        }

    @property
    def digest(self) -> str:
        return record_digest(self.to_record())

    def to_json(self) -> str:
        return json.dumps(self.to_record(), sort_keys=True, indent=2, allow_nan=False) + "\n"


class _Reject(Exception):
    def __init__(self, reason: CertificationReason, detail: str, fresh: Mapping[str, Any] | None = None):
        super().__init__(detail)
        self.reason = reason
        self.detail = detail
        self.fresh = dict(fresh or {})


def _reject_constant(token: str) -> object:
    raise ValueError(f"non-finite JSON constant {token}")


def _load_json(path: Path) -> object:
    if path.stat().st_size > MAX_ARTIFACT_BYTES:
        raise _Reject(CertificationReason.ARTIFACT_UNREADABLE, f"{path.name} is too large")
    try:
        return json.loads(
            path.read_bytes().decode("utf-8"),
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise _Reject(CertificationReason.ARTIFACT_UNREADABLE, f"{path.name} is not JSON: {exc}") from exc


def _check_artifacts(claim: Mapping[str, Any], root: Path) -> dict[str, Path]:
    artifacts = claim.get("artifacts")
    if not isinstance(artifacts, Mapping) or not artifacts:
        raise _Reject(CertificationReason.CLAIM_MALFORMED, "artifacts must map paths to sha256 digests")
    # Shape-check every declared entry before any of them touches the disk,
    # so an unsafe or malformed entry is refused without resolving the others.
    for path in sorted(artifacts):
        if safe_relative_path(path) is None:
            raise _Reject(CertificationReason.ARTIFACT_UNSAFE_PATH, f"unsafe artifact path {path!r}")
        if not is_sha256(artifacts[path]):
            raise _Reject(CertificationReason.CLAIM_MALFORMED, f"digest for {path!r} is not sha256 hex")
    resolved: dict[str, Path] = {}
    for path in sorted(artifacts):
        digest = artifacts[path]
        target = resolve_artifact(root, path)
        if target is None:
            raise _Reject(CertificationReason.ARTIFACT_MISSING, f"artifact {path!r} is missing")
        if hash_file(target) != digest:
            raise _Reject(CertificationReason.ARTIFACT_DIGEST_MISMATCH, f"artifact {path!r} changed")
        resolved[path] = target
    return resolved


def _cited(claim: Mapping[str, Any], key: str, resolved: Mapping[str, Path], *, optional: bool = False) -> Path | None:
    value = claim.get(key)
    if value is None and optional:
        return None
    if safe_relative_path(value) is None:
        raise _Reject(CertificationReason.ARTIFACT_UNSAFE_PATH, f"{key} is not a safe relative path")
    if value not in resolved:
        raise _Reject(CertificationReason.ARTIFACT_UNDECLARED, f"{key} {value!r} is not a hashed artifact")
    return resolved[value]


def _certify_matrix(claim: Mapping[str, Any], resolved: Mapping[str, Path]) -> dict[str, Any]:
    shape = claim.get("expected_shape")
    rank = claim.get("claimed_rank")
    if (
        not isinstance(shape, list)
        or len(shape) != 3
        or any(type(item) is not int or item < 1 for item in shape)
        or type(rank) is not int
        or rank < 1
    ):
        raise _Reject(CertificationReason.CLAIM_MALFORMED, "expected_shape [n,m,p] and claimed_rank >= 1 required")
    decomposition = _load_json(_cited(claim, "decomposition_path", resolved))  # type: ignore[arg-type]
    certificate_path = _cited(claim, "certificate_path", resolved, optional=True)
    expected_shape = (shape[0], shape[1], shape[2])
    if certificate_path is None:
        from .matrix_certification import certify_record

        fresh = certify_record(decomposition, expected_shape=expected_shape, max_rank=rank)
    else:
        fresh = verify_certificate_record(
            _load_json(certificate_path), decomposition, expected_shape=expected_shape, max_rank=rank
        )
    record = fresh.to_record()
    if not fresh.certified:
        reason = (
            CertificationReason.CERTIFICATE_MISMATCH
            if record.get("reason") == "certificate_mismatch"
            else CertificationReason.FRESH_CHECK_FAILED
        )
        raise _Reject(reason, f"{record.get('reason')}: {fresh.detail}", record)
    if fresh.claimed_rank != rank or fresh.shape != expected_shape:
        raise _Reject(
            CertificationReason.CLAIMED_VALUE_MISMATCH,
            f"claim says rank {rank} for {expected_shape}, artifact certifies "
            f"rank {fresh.claimed_rank} for {fresh.shape}",
            record,
        )
    return record


def _certify_benchmark(claim: Mapping[str, Any], resolved: Mapping[str, Path], root: Path) -> dict[str, Any]:
    from libreevolve.cli_benchmarks import (
        BenchmarkVerdict,
        CliProblemError,
        benchmark_names,
        candidate_workspace,
        get_benchmark,
        verify_benchmark,
    )

    name = claim.get("benchmark")
    if name not in benchmark_names():
        raise _Reject(CertificationReason.UNKNOWN_BENCHMARK, f"not a bundled benchmark: {name!r}")
    precision = claim.get("score_precision")
    claimed_score = claim.get("claimed_score")
    accepted = claim.get("claimed_accepted")
    receipt = claim.get("claimed_receipt_digest")
    candidate_root = claim.get("candidate_root")
    primary = claim.get("primary_file")
    if (
        not valid_precision(precision)
        or parse_quantized(claimed_score, precision) is None  # type: ignore[arg-type]
        or type(accepted) is not bool
        or (receipt is not None and not is_sha256(receipt))
        or safe_relative_path(candidate_root) is None
        or safe_relative_path(primary) is None
    ):
        raise _Reject(
            CertificationReason.CLAIM_MALFORMED,
            "benchmark claims need score_precision, a quantized claimed_score, claimed_accepted, "
            "candidate_root and primary_file",
        )
    prefix = PurePosixPath(candidate_root)  # type: ignore[arg-type]
    candidate_dir = root / Path(*prefix.parts)
    declared = {
        PurePosixPath(path).relative_to(prefix).as_posix()
        for path in resolved
        if PurePosixPath(path).parts[: len(prefix.parts)] == prefix.parts
    }
    try:
        workspace = candidate_workspace(candidate_dir, primary)  # type: ignore[arg-type]
    except CliProblemError as exc:
        raise _Reject(CertificationReason.ARTIFACT_UNREADABLE, str(exc)) from exc
    on_disk = set(workspace.files)
    if on_disk != declared:
        raise _Reject(
            CertificationReason.ARTIFACT_UNDECLARED,
            f"candidate files differ from hashed artifacts: extra {sorted(on_disk - declared)}, "
            f"missing {sorted(declared - on_disk)}",
        )
    spec = get_benchmark(name)  # type: ignore[arg-type]
    result = verify_benchmark(spec, workspace)
    verdict = BenchmarkVerdict(spec, result)
    fresh_score = None if result.score is None else quantize(result.score, precision)  # type: ignore[arg-type]
    record = {
        "benchmark": spec.name,
        "status": result.status,
        "reason": result.reason,
        "is_valid": result.is_valid,
        "score": fresh_score,
        "score_precision": precision,
        "accepted": verdict.accepted,
        "receipt_digest": result.receipt_digest if result.execution_bound else None,
        "candidate_digest": result.candidate_digest,
        "reference_digest": result.reference_digest,
    }
    if not result.execution_bound or fresh_score is None:
        raise _Reject(
            CertificationReason.FRESH_CHECK_FAILED,
            f"fresh verification did not complete: {result.reason}",
            record,
        )
    if receipt is not None and receipt != result.receipt_digest:
        raise _Reject(CertificationReason.RECEIPT_MISMATCH, "fresh receipt differs from the claim", record)
    if fresh_score != claimed_score:
        raise _Reject(
            CertificationReason.CLAIMED_VALUE_MISMATCH,
            f"claimed score {claimed_score} != fresh score {fresh_score}",
            record,
        )
    if accepted != verdict.accepted:
        raise _Reject(CertificationReason.ACCEPTANCE_MISMATCH, "claimed acceptance differs from fresh verdict", record)
    if not verdict.accepted:
        raise _Reject(CertificationReason.FRESH_CHECK_FAILED, "fresh verdict rejects the candidate", record)
    return record


def _certify_witness(claim: Mapping[str, Any], resolved: Mapping[str, Path]) -> dict[str, Any]:
    from .tensor_rank_witness import verify_witness_record

    shape = claim.get("expected_shape")
    rank = claim.get("claimed_rank")
    field_name = claim.get("field")
    if (
        not isinstance(shape, list)
        or len(shape) != 3
        or any(type(item) is not int or item < 1 for item in shape)
        or type(rank) is not int
        or rank < 1
        or field_name not in ("Z", "Q", "R", "C", "F2")
    ):
        raise _Reject(
            CertificationReason.CLAIM_MALFORMED, "expected_shape [n,m,p], claimed_rank >= 1 and a field required"
        )
    fresh = verify_witness_record(_load_json(_cited(claim, "witness_path", resolved)), field_name)  # type: ignore[arg-type]
    record = fresh.to_record()
    if not fresh.valid:
        raise _Reject(CertificationReason.FRESH_CHECK_FAILED, f"witness rejected: {list(fresh.issues)}", record)
    if fresh.claimed_rank != rank or fresh.shape != tuple(shape):
        raise _Reject(
            CertificationReason.CLAIMED_VALUE_MISMATCH,
            f"claim says rank {rank} for {tuple(shape)}, witness has rank {fresh.claimed_rank} for {fresh.shape}",
            record,
        )
    return record


def _fraction_decimal(value: Fraction, precision: int) -> str:
    with localcontext() as context:
        context.prec = 60
        return quantize(str(Decimal(value.numerator) / Decimal(value.denominator)), precision)


def _certify_geometry(claim: Mapping[str, Any], resolved: Mapping[str, Path]) -> dict[str, Any]:
    from .combinatorial_geometry import verify_construction_record

    precision = claim.get("score_precision")
    claimed = claim.get("claimed_value")
    problem = claim.get("problem")
    if (
        not valid_precision(precision)
        or parse_quantized(claimed, precision) is None  # type: ignore[arg-type]
        or not isinstance(problem, str)
    ):
        raise _Reject(
            CertificationReason.CLAIM_MALFORMED,
            "geometry claims need problem, score_precision and a quantized claimed_value",
        )
    construction = _load_json(_cited(claim, "construction_path", resolved))  # type: ignore[arg-type]
    if not isinstance(construction, Mapping):
        raise _Reject(CertificationReason.ARTIFACT_UNREADABLE, "construction must be a JSON object")
    fresh = verify_construction_record(construction)
    record = fresh.to_record()
    record.pop("approx_value", None)  # display float; never part of a certificate
    if not fresh.valid or fresh.exact_value is None:
        raise _Reject(CertificationReason.FRESH_CHECK_FAILED, f"construction rejected: {list(fresh.issues)}", record)
    if fresh.problem != problem:
        raise _Reject(CertificationReason.CLAIMED_VALUE_MISMATCH, f"construction is a {fresh.problem!r} instance", record)
    value = _fraction_decimal(fresh.exact_value, precision)  # type: ignore[arg-type]
    record["value_quantized"] = value
    if value != claimed:
        raise _Reject(
            CertificationReason.CLAIMED_VALUE_MISMATCH, f"claimed value {claimed} != exact value {value}", record
        )
    return record


def certify_result(claim: object, artifact_root: str | Path) -> ResultCertification:
    """Re-certify ``claim`` from the artifacts under ``artifact_root``.

    Never raises on bad input: every refusal is a typed
    :class:`CertificationReason`.
    """

    if not isinstance(claim, Mapping):
        return ResultCertification(None, None, None, None, False, CertificationReason.CLAIM_MALFORMED, "claim must be an object")
    try:
        claim_digest: str | None = record_digest(dict(claim))
    except (TypeError, ValueError):
        claim_digest = None
    claim_id = claim.get("claim_id") if is_identifier(claim.get("claim_id")) else None
    kind = claim.get("kind") if claim.get("kind") in CLAIM_KINDS else None
    tier = claim.get("evidence_tier") if claim.get("evidence_tier") in EVIDENCE_TIERS else None
    try:
        if claim_digest is None or claim.get("schema") != CLAIM_SCHEMA or claim_id is None or tier is None:
            raise _Reject(
                CertificationReason.CLAIM_MALFORMED,
                f"claim needs schema {CLAIM_SCHEMA}, a claim_id, an evidence_tier and finite JSON",
            )
        if kind is None:
            raise _Reject(CertificationReason.UNSUPPORTED_KIND, f"kind must be one of {list(CLAIM_KINDS)}")
        root = Path(artifact_root)
        resolved = _check_artifacts(claim, root)
        if kind == "matrix_decomposition":
            fresh = _certify_matrix(claim, resolved)
            detail = "exact certificate re-derived from the decomposition artifact"
        elif kind == "benchmark_candidate":
            fresh = _certify_benchmark(claim, resolved, root)
            detail = "candidate re-scored by a freshly pinned reference verifier"
        elif kind == "tensor_rank_witness":
            fresh = _certify_witness(claim, resolved)
            detail = "tensor-rank witness re-verified exactly over its field"
        else:
            fresh = _certify_geometry(claim, resolved)
            detail = "geometry construction re-verified exactly"
    except _Reject as rejection:
        return ResultCertification(
            claim_id, claim_digest, kind, tier, False, rejection.reason, rejection.detail, rejection.fresh
        )
    return ResultCertification(claim_id, claim_digest, kind, tier, True, None, detail, fresh)


__all__ = [
    "CLAIM_KINDS",
    "CLAIM_SCHEMA",
    "CertificationReason",
    "RESULT_CERTIFICATION_SCHEMA",
    "ResultCertification",
    "certify_result",
]
