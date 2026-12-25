"""Typed benchmark run contracts and run records (#263).

Ported and narrowed from the experimental ``benchmark_run_contract`` module.
A :class:`BenchmarkRunContract` is what a benchmark run must declare *before*
it starts:

* the bundled benchmark (one of :data:`libreevolve.cli_benchmarks.BENCHMARKS`),
* the evidence tier (``fixture``, ``synthetic`` or ``live_model``),
* the pinned seeds, with a minimum seed count for multi-seed runs,
* the declared score precision (scores are carried as quantized decimal
  strings, never raw floats),
* the SHA-256 digest of the pinned reference-verifier bundle
  (:attr:`libreevolve.core.reference_verifier.ReferencePin.digest`),
* SHA-256 pins for every input file the run reads,
* fingerprints of held-out cases that must never appear in run artifacts,
* the artifact paths the run must produce.

A :class:`BenchmarkRunRecord` is what the run produced. It names the
contract by digest, so a contract edited after the run no longer matches.
:func:`validate_run_record` checks the record against the contract and,
with an artifact root, re-hashes every artifact instead of trusting the
recorded digests.

The experimental module's provider-auth, goal-prompt and CLI-command checks
depend on modules main does not have yet and are not ported here (see the
#263 follow-up list).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from collections.abc import Mapping
from typing import Any

from libreevolve.core.reference_verifier import ReferenceVerificationResult

from ._evidence import (
    EVIDENCE_TIERS,
    hash_file,
    is_identifier,
    is_sha256,
    parse_quantized,
    quantize,
    record_digest,
    resolve_artifact,
    sorted_issue_records,
    valid_precision,
)
from ._path_policy import safe_relative_path

RUN_CONTRACT_SCHEMA = "libreevolve.benchmark_run_contract.v1"
RUN_RECORD_SCHEMA = "libreevolve.benchmark_run_record.v1"
MAX_SEEDS = 1_000

RUN_CONTRACT_ISSUE_CODES = frozenset(
    {
        "invalid_schema",
        "invalid_field",
        "unknown_benchmark",
        "unknown_evidence_tier",
        "invalid_seeds",
        "insufficient_seeds",
        "invalid_precision",
        "invalid_digest",
        "unsafe_path",
        "contract_digest_mismatch",
        "benchmark_mismatch",
        "evidence_tier_mismatch",
        "seed_missing",
        "seed_unexpected",
        "seed_duplicate",
        "score_not_quantized",
        "artifact_missing",
        "artifact_unexpected",
        "artifact_file_missing",
        "artifact_digest_mismatch",
    }
)


@dataclass(frozen=True)
class RunContractIssue:
    code: str
    subject: str
    message: str

    def __post_init__(self) -> None:
        if self.code not in RUN_CONTRACT_ISSUE_CODES:
            raise ValueError(f"unknown run contract issue code: {self.code}")


@dataclass(frozen=True)
class BenchmarkRunContract:
    contract_id: str
    benchmark: str
    evidence_tier: str
    seeds: tuple[int, ...]
    min_seed_count: int
    score_precision: int
    verifier_pin_digest: str
    input_pins: tuple[tuple[str, str], ...]
    heldout_digests: tuple[str, ...]
    expected_artifacts: tuple[str, ...]

    def to_record(self) -> dict[str, Any]:
        return {
            "schema": RUN_CONTRACT_SCHEMA,
            "contract_id": self.contract_id,
            "benchmark": self.benchmark,
            "evidence_tier": self.evidence_tier,
            "seeds": list(self.seeds),
            "min_seed_count": self.min_seed_count,
            "score_precision": self.score_precision,
            "verifier_pin_digest": self.verifier_pin_digest,
            "input_pins": {path: digest for path, digest in self.input_pins},
            "heldout_digests": list(self.heldout_digests),
            "expected_artifacts": list(self.expected_artifacts),
        }

    @property
    def digest(self) -> str:
        return record_digest(self.to_record())


@dataclass(frozen=True)
class RunContractValidation:
    ok: bool
    contract: BenchmarkRunContract | None
    issues: tuple[RunContractIssue, ...]

    def to_record(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "contract_digest": None if self.contract is None else self.contract.digest,
            "issues": sorted_issue_records(list(self.issues)),
        }


@dataclass(frozen=True)
class SeedResult:
    seed: int
    candidate_digest: str
    receipt_digest: str
    score: str
    accepted: bool

    def to_record(self) -> dict[str, Any]:
        return {
            "seed": self.seed,
            "candidate_digest": self.candidate_digest,
            "receipt_digest": self.receipt_digest,
            "score": self.score,
            "accepted": self.accepted,
        }


@dataclass(frozen=True)
class BenchmarkRunRecord:
    contract_digest: str
    benchmark: str
    evidence_tier: str
    seed_results: tuple[SeedResult, ...]
    artifacts: tuple[tuple[str, str], ...]

    def to_record(self) -> dict[str, Any]:
        return {
            "schema": RUN_RECORD_SCHEMA,
            "contract_digest": self.contract_digest,
            "benchmark": self.benchmark,
            "evidence_tier": self.evidence_tier,
            "seed_results": [
                item.to_record() for item in sorted(self.seed_results, key=lambda r: r.seed)
            ],
            "artifacts": {path: digest for path, digest in sorted(self.artifacts)},
        }

    @property
    def digest(self) -> str:
        return record_digest(self.to_record())


@dataclass(frozen=True)
class RunRecordValidation:
    ok: bool
    issues: tuple[RunContractIssue, ...]

    def to_record(self) -> dict[str, Any]:
        return {"ok": self.ok, "issues": sorted_issue_records(list(self.issues))}


def _known_benchmarks() -> frozenset[str]:
    # Imported lazily: cli_benchmarks pulls in the candidate and verifier modules.
    from libreevolve.cli_benchmarks import benchmark_names

    return frozenset(benchmark_names())


def _issue(code: str, subject: str, message: str) -> RunContractIssue:
    return RunContractIssue(code, subject, message)


def _sha256_list(
    value: object, field: str, issues: list[RunContractIssue]
) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(is_sha256(item) for item in value):
        issues.append(_issue("invalid_digest", field, "must be a list of lowercase sha256 hex digests"))
        return ()
    if value != sorted(set(value)):
        issues.append(_issue("invalid_field", field, "must be sorted and unique"))
    return tuple(value)


def _path_list(value: object, field: str, issues: list[RunContractIssue]) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        issues.append(_issue("invalid_field", field, "must be a non-empty list of paths"))
        return ()
    paths: list[str] = []
    for item in value:
        if safe_relative_path(item) is None:
            issues.append(_issue("unsafe_path", field, f"unsafe artifact path {item!r}"))
        else:
            paths.append(item)
    if value != sorted(set(value)):
        issues.append(_issue("invalid_field", field, "must be sorted and unique"))
    return tuple(paths)


def _path_digest_map(
    value: object, field: str, issues: list[RunContractIssue]
) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, Mapping):
        issues.append(_issue("invalid_field", field, "must map relative paths to sha256 digests"))
        return ()
    pairs: list[tuple[str, str]] = []
    for path, digest in value.items():
        if safe_relative_path(path) is None:
            issues.append(_issue("unsafe_path", field, f"unsafe path {path!r}"))
            continue
        if not is_sha256(digest):
            issues.append(_issue("invalid_digest", f"{field}:{path}", "not a sha256 hex digest"))
            continue
        pairs.append((path, digest))
    return tuple(sorted(pairs))


def validate_run_contract(record: object) -> RunContractValidation:
    """Parse and validate a ``libreevolve.benchmark_run_contract.v1`` record."""

    issues: list[RunContractIssue] = []
    if not isinstance(record, Mapping):
        return RunContractValidation(
            False, None, (_issue("invalid_field", "contract", "must be an object"),)
        )
    if record.get("schema") != RUN_CONTRACT_SCHEMA:
        issues.append(_issue("invalid_schema", "schema", f"expected {RUN_CONTRACT_SCHEMA}"))
    known = {
        "schema", "contract_id", "benchmark", "evidence_tier", "seeds", "min_seed_count",
        "score_precision", "verifier_pin_digest", "input_pins", "heldout_digests",
        "expected_artifacts",
    }
    for key in sorted(str(item) for item in record if item not in known):
        issues.append(_issue("invalid_field", key, "unknown contract field"))
    contract_id = record.get("contract_id")
    if not is_identifier(contract_id):
        issues.append(_issue("invalid_field", "contract_id", "must be a safe identifier"))
    benchmark = record.get("benchmark")
    if benchmark not in _known_benchmarks():
        issues.append(_issue("unknown_benchmark", "benchmark", f"not a bundled benchmark: {benchmark!r}"))
    tier = record.get("evidence_tier")
    if tier not in EVIDENCE_TIERS:
        issues.append(_issue("unknown_evidence_tier", "evidence_tier", f"one of {list(EVIDENCE_TIERS)}"))
    seeds = record.get("seeds")
    seed_tuple: tuple[int, ...] = ()
    if (
        not isinstance(seeds, list)
        or not seeds
        or len(seeds) > MAX_SEEDS
        or any(type(item) is not int or item < 0 for item in seeds)
    ):
        issues.append(_issue("invalid_seeds", "seeds", f"1..{MAX_SEEDS} non-negative integers"))
    elif seeds != sorted(set(seeds)):
        issues.append(_issue("invalid_seeds", "seeds", "must be sorted ascending and unique"))
    else:
        seed_tuple = tuple(seeds)
    min_seeds = record.get("min_seed_count")
    if type(min_seeds) is not int or min_seeds < 1:
        issues.append(_issue("invalid_field", "min_seed_count", "must be an integer >= 1"))
    elif seed_tuple and len(seed_tuple) < min_seeds:
        issues.append(
            _issue("insufficient_seeds", "seeds", f"{len(seed_tuple)} seeds < min_seed_count {min_seeds}")
        )
    precision = record.get("score_precision")
    if not valid_precision(precision):
        issues.append(_issue("invalid_precision", "score_precision", "must be an int in [0, 12]"))
    pin = record.get("verifier_pin_digest")
    if not is_sha256(pin):
        issues.append(_issue("invalid_digest", "verifier_pin_digest", "not a sha256 hex digest"))
    input_pins = _path_digest_map(record.get("input_pins"), "input_pins", issues)
    heldout = _sha256_list(record.get("heldout_digests"), "heldout_digests", issues)
    artifacts = _path_list(record.get("expected_artifacts"), "expected_artifacts", issues)
    if issues:
        return RunContractValidation(False, None, tuple(issues))
    contract = BenchmarkRunContract(
        contract_id=contract_id,  # type: ignore[arg-type]
        benchmark=benchmark,  # type: ignore[arg-type]
        evidence_tier=tier,  # type: ignore[arg-type]
        seeds=seed_tuple,
        min_seed_count=min_seeds,  # type: ignore[arg-type]
        score_precision=precision,  # type: ignore[arg-type]
        verifier_pin_digest=pin,  # type: ignore[arg-type]
        input_pins=input_pins,
        heldout_digests=heldout,
        expected_artifacts=artifacts,
    )
    return RunContractValidation(True, contract, ())


def seed_result_from_verification(
    seed: int,
    result: ReferenceVerificationResult,
    *,
    precision: int,
    accepted: bool,
) -> SeedResult:
    """Build a :class:`SeedResult` from a fresh reference verification.

    Only an execution-bound, completed verification with a finite score can
    be recorded; anything else raises ``ValueError`` rather than inventing a
    score. ``accepted`` is the caller's benchmark verdict (validity and
    quality), see :class:`libreevolve.cli_benchmarks.BenchmarkVerdict`.
    """

    if type(seed) is not int or seed < 0:
        raise ValueError("seed must be a non-negative integer")
    if not result.execution_bound or result.score is None:
        raise ValueError("verification is not execution-bound or has no score")
    if accepted and not result.passed:
        raise ValueError("a verification that did not pass cannot be recorded as accepted")
    return SeedResult(
        seed=seed,
        candidate_digest=result.candidate_digest,  # type: ignore[arg-type]
        receipt_digest=result.receipt_digest,
        score=quantize(result.score, precision),
        accepted=bool(accepted),
    )


def parse_run_record(record: object) -> tuple[BenchmarkRunRecord | None, tuple[RunContractIssue, ...]]:
    """Parse a ``libreevolve.benchmark_run_record.v1`` record (shape only)."""

    issues: list[RunContractIssue] = []
    if not isinstance(record, Mapping):
        return None, (_issue("invalid_field", "run", "must be an object"),)
    if record.get("schema") != RUN_RECORD_SCHEMA:
        issues.append(_issue("invalid_schema", "schema", f"expected {RUN_RECORD_SCHEMA}"))
    contract_digest = record.get("contract_digest")
    if not is_sha256(contract_digest):
        issues.append(_issue("invalid_digest", "contract_digest", "not a sha256 hex digest"))
    benchmark = record.get("benchmark")
    if not isinstance(benchmark, str):
        issues.append(_issue("invalid_field", "benchmark", "must be a string"))
    tier = record.get("evidence_tier")
    if tier not in EVIDENCE_TIERS:
        issues.append(_issue("unknown_evidence_tier", "evidence_tier", f"one of {list(EVIDENCE_TIERS)}"))
    raw_results = record.get("seed_results")
    results: list[SeedResult] = []
    if not isinstance(raw_results, list):
        issues.append(_issue("invalid_field", "seed_results", "must be a list"))
        raw_results = []
    for index, item in enumerate(raw_results):
        subject = f"seed_results[{index}]"
        if not isinstance(item, Mapping):
            issues.append(_issue("invalid_field", subject, "must be an object"))
            continue
        seed = item.get("seed")
        if type(seed) is not int or seed < 0:
            issues.append(_issue("invalid_seeds", subject, "seed must be a non-negative integer"))
            continue
        bad = [key for key in ("candidate_digest", "receipt_digest") if not is_sha256(item.get(key))]
        if bad:
            issues.append(_issue("invalid_digest", subject, f"{bad} must be sha256 hex digests"))
            continue
        if not isinstance(item.get("score"), str) or type(item.get("accepted")) is not bool:
            issues.append(_issue("invalid_field", subject, "score must be a string, accepted a bool"))
            continue
        results.append(
            SeedResult(seed, item["candidate_digest"], item["receipt_digest"], item["score"], item["accepted"])
        )
    artifacts = _path_digest_map(record.get("artifacts"), "artifacts", issues)
    if issues:
        return None, tuple(issues)
    return (
        BenchmarkRunRecord(
            contract_digest=contract_digest,  # type: ignore[arg-type]
            benchmark=benchmark,  # type: ignore[arg-type]
            evidence_tier=tier,  # type: ignore[arg-type]
            seed_results=tuple(results),
            artifacts=artifacts,
        ),
        (),
    )


def validate_run_record(
    contract: BenchmarkRunContract,
    record: object,
    *,
    artifact_root: str | Path | None = None,
) -> RunRecordValidation:
    """Check that a run record satisfies ``contract``.

    With ``artifact_root`` every recorded artifact is re-hashed from disk;
    a recorded digest is never trusted on its own.
    """

    run, parse_issues = parse_run_record(record)
    if run is None:
        return RunRecordValidation(False, parse_issues)
    issues: list[RunContractIssue] = []
    if run.contract_digest != contract.digest:
        issues.append(_issue("contract_digest_mismatch", "contract_digest", "run names a different contract"))
    if run.benchmark != contract.benchmark:
        issues.append(_issue("benchmark_mismatch", "benchmark", f"{run.benchmark!r} != {contract.benchmark!r}"))
    if run.evidence_tier != contract.evidence_tier:
        issues.append(
            _issue("evidence_tier_mismatch", "evidence_tier", f"{run.evidence_tier!r} != {contract.evidence_tier!r}")
        )
    seen: dict[int, int] = {}
    for item in run.seed_results:
        seen[item.seed] = seen.get(item.seed, 0) + 1
        if parse_quantized(item.score, contract.score_precision) is None:
            issues.append(
                _issue(
                    "score_not_quantized",
                    f"seed:{item.seed}",
                    f"score must be quantized to {contract.score_precision} decimals",
                )
            )
    for seed in sorted(seed for seed, count in seen.items() if count > 1):
        issues.append(_issue("seed_duplicate", f"seed:{seed}", "seed reported more than once"))
    for seed in sorted(set(contract.seeds) - set(seen)):
        issues.append(_issue("seed_missing", f"seed:{seed}", "pinned seed has no result"))
    for seed in sorted(set(seen) - set(contract.seeds)):
        issues.append(_issue("seed_unexpected", f"seed:{seed}", "seed was not pinned by the contract"))
    recorded = dict(run.artifacts)
    for path in contract.expected_artifacts:
        if path not in recorded:
            issues.append(_issue("artifact_missing", path, "expected artifact not recorded"))
    for path in sorted(set(recorded) - set(contract.expected_artifacts)):
        issues.append(_issue("artifact_unexpected", path, "artifact not declared by the contract"))
    if artifact_root is not None:
        root = Path(artifact_root)
        for path, digest in sorted(recorded.items()):
            resolved = resolve_artifact(root, path)
            if resolved is None:
                issues.append(_issue("artifact_file_missing", path, "artifact file missing or escapes root"))
            elif hash_file(resolved) != digest:
                issues.append(_issue("artifact_digest_mismatch", path, "file bytes differ from recorded digest"))
    return RunRecordValidation(not issues, tuple(issues))


__all__ = [
    "BenchmarkRunContract",
    "BenchmarkRunRecord",
    "MAX_SEEDS",
    "RUN_CONTRACT_ISSUE_CODES",
    "RUN_CONTRACT_SCHEMA",
    "RUN_RECORD_SCHEMA",
    "RunContractIssue",
    "RunContractValidation",
    "RunRecordValidation",
    "SeedResult",
    "parse_run_record",
    "seed_result_from_verification",
    "validate_run_contract",
    "validate_run_record",
]
