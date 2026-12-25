"""Benchmark hardening: pinned verifiers, pinned inputs, leakage and replay (#263).

Ported and narrowed from the experimental ``benchmark_hardening`` module.
The experimental version validated hand-written hardening *metadata*
(declared shortcut threats and negative fixtures). This version performs the
checks itself, from the files on disk, against a
:class:`~libreevolve.problems.benchmarks.benchmark_run_contract.BenchmarkRunContract`:

``verifier_pin``
    Re-hash the reference-verifier bundle with
    :func:`libreevolve.core.reference_verifier.pin_reference_bundle` and require
    the contract's pinned digest. An edited verifier or fixture fails.
``input_pins``
    Re-hash every pinned input file. A missing or edited input fails.
``seed_pinning`` and ``run_contract``
    The run record must satisfy the contract
    (:func:`~libreevolve.problems.benchmarks.benchmark_run_contract.validate_run_record`),
    including exact seed coverage and re-hashed artifacts.
``heldout_isolation``
    No run artifact may contain a held-out case. A held-out fingerprint is
    :func:`heldout_fingerprint` of the case's JSON value; every JSON subtree
    of a ``.json``/``.jsonl`` artifact and every stripped line of any other
    artifact is fingerprinted and compared.
``replay``
    A second, independent run of the same contract must reproduce every
    seed's candidate digest, receipt digest and quantized score exactly.

:attr:`HardeningReport.hardened` is True only when every check ran and
passed. A check that could not run is ``not_run``, never ``passed``.

Honesty boundary: these checks detect accidental and naive tampering,
replay drift and leaked held-out cases in recorded artifacts. They do not
sandbox the candidate (local subprocesses are not a security boundary) and
they cannot see a leak that was never written to an artifact.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from libreevolve.core.reference_verifier import (
    ReferenceBundleError,
    ReferencePin,
    pin_reference_bundle,
)

from ._evidence import hash_file, record_digest, resolve_artifact, sorted_issue_records
from ._path_policy import safe_relative_path
from .benchmark_run_contract import (
    BenchmarkRunContract,
    BenchmarkRunRecord,
    parse_run_record,
    validate_run_record,
)

HARDENING_REPORT_SCHEMA = "libreevolve.benchmark_hardening_report.v1"
HARDENING_CHECKS = (
    "verifier_pin",
    "input_pins",
    "run_contract",
    "heldout_isolation",
    "replay",
)
CHECK_STATUSES = frozenset({"passed", "failed", "not_run"})
MAX_SCAN_BYTES = 16 * 1024 * 1024
_JSON_SUFFIXES = frozenset({".json"})
_JSONL_SUFFIXES = frozenset({".jsonl"})

HARDENING_ISSUE_CODES = frozenset(
    {
        "verifier_bundle_unreadable",
        "verifier_pin_mismatch",
        "input_unsafe_path",
        "input_missing",
        "input_tampered",
        "run_contract_violation",
        "heldout_leak",
        "artifact_unreadable",
        "artifact_too_large_to_scan",
        "replay_record_invalid",
        "replay_contract_mismatch",
        "replay_seed_set_mismatch",
        "replay_candidate_mismatch",
        "replay_receipt_mismatch",
        "replay_score_mismatch",
        "replay_acceptance_mismatch",
    }
)


@dataclass(frozen=True)
class HardeningIssue:
    code: str
    subject: str
    message: str

    def __post_init__(self) -> None:
        if self.code not in HARDENING_ISSUE_CODES:
            raise ValueError(f"unknown hardening issue code: {self.code}")


def _issue(code: str, subject: str, message: str) -> HardeningIssue:
    return HardeningIssue(code, subject, message)


# --- pinning ------------------------------------------------------------------


def pin_benchmark_verifier(benchmark: str, bundle_root: str | Path) -> ReferencePin:
    """Stage and pin a bundled benchmark's reference verifier (reuses #628)."""

    from libreevolve.cli_benchmarks import build_reference_bundle, get_benchmark

    return build_reference_bundle(get_benchmark(benchmark), Path(bundle_root))


def check_verifier_pin(
    bundle_root: str | Path, expected_digest: str, *, verifier: str = "verify.py"
) -> tuple[HardeningIssue, ...]:
    """Re-pin ``bundle_root`` and require ``expected_digest``."""

    try:
        pin = pin_reference_bundle(bundle_root, verifier)
    except ReferenceBundleError as exc:
        return (_issue("verifier_bundle_unreadable", "verifier", f"{exc.reason}: {exc}"),)
    if pin.digest != expected_digest:
        return (_issue("verifier_pin_mismatch", "verifier", "bundle bytes differ from the pinned digest"),)
    return ()


def pin_inputs(root: str | Path, paths: Iterable[str]) -> dict[str, str]:
    """SHA-256 pins for ``paths`` (portable relative paths under ``root``)."""

    pins: dict[str, str] = {}
    base = Path(root)
    for path in sorted(set(paths)):
        resolved = resolve_artifact(base, path)
        if resolved is None:
            raise ValueError(f"input {path!r} is unsafe or missing under the root")
        pins[path] = hash_file(resolved)
    return pins


def check_input_pins(root: str | Path, pins: Iterable[tuple[str, str]]) -> tuple[HardeningIssue, ...]:
    issues: list[HardeningIssue] = []
    base = Path(root)
    for path, digest in sorted(pins):
        if safe_relative_path(path) is None:
            issues.append(_issue("input_unsafe_path", path, "unsafe input path"))
            continue
        resolved = resolve_artifact(base, path)
        if resolved is None:
            issues.append(_issue("input_missing", path, "pinned input is missing"))
        elif hash_file(resolved) != digest:
            issues.append(_issue("input_tampered", path, "input bytes differ from the pin"))
    return tuple(issues)


# --- held-out isolation -------------------------------------------------------


def heldout_fingerprint(case: object) -> str:
    """Fingerprint of a held-out case: SHA-256 of its canonical JSON.

    Fingerprints are what a contract stores, so the cases themselves never
    have to sit next to the run. A text line is fingerprinted as a JSON
    string, so ``heldout_fingerprint("3 1 2")`` matches a stripped artifact
    line ``3 1 2``.
    """

    return record_digest(case)


def _json_subtree_digests(value: object, out: set[str]) -> None:
    out.add(record_digest(value))
    if isinstance(value, dict):
        for item in value.values():
            _json_subtree_digests(item, out)
    elif isinstance(value, list):
        for item in value:
            _json_subtree_digests(item, out)


def _reject_constant(token: str) -> object:
    raise ValueError(f"non-finite JSON constant {token}")


def _artifact_fingerprints(path: Path) -> set[str]:
    text = path.read_bytes().decode("utf-8", errors="replace").replace("\r\n", "\n")
    digests: set[str] = set()
    suffix = path.suffix.lower()
    if suffix in _JSON_SUFFIXES:
        try:
            _json_subtree_digests(json.loads(text, parse_constant=_reject_constant), digests)
        except ValueError:
            pass
    elif suffix in _JSONL_SUFFIXES:
        for line in text.split("\n"):
            if line.strip():
                try:
                    _json_subtree_digests(json.loads(line, parse_constant=_reject_constant), digests)
                except ValueError:
                    pass
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped:
            digests.add(record_digest(stripped))
    return digests


def check_heldout_isolation(
    artifact_root: str | Path,
    artifact_paths: Iterable[str],
    heldout_digests: Iterable[str],
) -> tuple[HardeningIssue, ...]:
    """Report every artifact that contains a held-out case fingerprint."""

    targets = frozenset(heldout_digests)
    issues: list[HardeningIssue] = []
    root = Path(artifact_root)
    for path in sorted(set(artifact_paths)):
        resolved = resolve_artifact(root, path)
        if resolved is None:
            issues.append(_issue("artifact_unreadable", path, "artifact missing or escapes root"))
            continue
        if resolved.stat().st_size > MAX_SCAN_BYTES:
            issues.append(_issue("artifact_too_large_to_scan", path, f"over {MAX_SCAN_BYTES} bytes"))
            continue
        if targets and record_digest(resolved.read_bytes().decode("utf-8", errors="replace")) in targets:
            issues.append(_issue("heldout_leak", path, "artifact is a held-out case"))
            continue
        leaked = sorted(targets & _artifact_fingerprints(resolved))
        if leaked:
            issues.append(
                _issue("heldout_leak", path, f"contains {len(leaked)} held-out case fingerprint(s)")
            )
    return tuple(issues)


# --- replay -------------------------------------------------------------------


def check_replay(
    first: BenchmarkRunRecord, second: object
) -> tuple[HardeningIssue, ...]:
    """Require ``second`` to reproduce ``first`` seed by seed, byte for byte."""

    replay, parse_issues = parse_run_record(second)
    if replay is None:
        detail = ", ".join(sorted({item.code for item in parse_issues}))
        return (_issue("replay_record_invalid", "replay", f"unparseable replay record: {detail}"),)
    issues: list[HardeningIssue] = []
    if replay.contract_digest != first.contract_digest:
        issues.append(_issue("replay_contract_mismatch", "replay", "replay ran a different contract"))
    a = {item.seed: item for item in first.seed_results}
    b = {item.seed: item for item in replay.seed_results}
    if sorted(a) != sorted(b) or len(a) != len(first.seed_results) or len(b) != len(replay.seed_results):
        issues.append(_issue("replay_seed_set_mismatch", "replay", "seed sets differ or repeat"))
    for seed in sorted(set(a) & set(b)):
        x, y = a[seed], b[seed]
        subject = f"seed:{seed}"
        if x.candidate_digest != y.candidate_digest:
            issues.append(_issue("replay_candidate_mismatch", subject, "different candidate produced"))
        if x.receipt_digest != y.receipt_digest:
            issues.append(_issue("replay_receipt_mismatch", subject, "different verification receipt"))
        if x.score != y.score:
            issues.append(_issue("replay_score_mismatch", subject, f"{x.score} != {y.score}"))
        if x.accepted != y.accepted:
            issues.append(_issue("replay_acceptance_mismatch", subject, "acceptance differs"))
    return tuple(issues)


# --- report -------------------------------------------------------------------


@dataclass(frozen=True)
class HardeningReport:
    contract: BenchmarkRunContract
    run_digest: str | None
    checks: tuple[tuple[str, str], ...]
    issues: tuple[HardeningIssue, ...]

    def __post_init__(self) -> None:
        names = tuple(name for name, _ in self.checks)
        if names != HARDENING_CHECKS:
            raise ValueError("hardening report must list every check in order")
        if any(status not in CHECK_STATUSES for _, status in self.checks):
            raise ValueError("unknown check status")

    @property
    def hardened(self) -> bool:
        return not self.issues and all(status == "passed" for _, status in self.checks)

    def to_record(self) -> dict[str, Any]:
        return {
            "schema": HARDENING_REPORT_SCHEMA,
            "contract_id": self.contract.contract_id,
            "contract_digest": self.contract.digest,
            "benchmark": self.contract.benchmark,
            "evidence_tier": self.contract.evidence_tier,
            "run_digest": self.run_digest,
            "checks": [{"check": name, "status": status} for name, status in self.checks],
            "hardened": self.hardened,
            "issues": sorted_issue_records(list(self.issues)),
            "boundary": "local_checks_not_a_security_sandbox",
        }

    def to_json(self) -> str:
        """Deterministic, byte-stable JSON (sorted keys, two-space indent)."""

        return json.dumps(self.to_record(), sort_keys=True, indent=2, allow_nan=False) + "\n"


def _status(ran: bool, issues: tuple[HardeningIssue, ...]) -> str:
    if not ran:
        return "not_run"
    return "failed" if issues else "passed"


def harden_run(
    contract: BenchmarkRunContract,
    run_record: object,
    *,
    artifact_root: str | Path,
    verifier_root: str | Path | None,
    input_root: str | Path | None,
    replay_record: Mapping[str, Any] | None = None,
    verifier: str = "verify.py",
) -> HardeningReport:
    """Run every hardening check and return a deterministic report.

    ``verifier_root``, ``input_root`` or ``replay_record`` set to ``None``
    leaves that check ``not_run``, so the report cannot be ``hardened``.
    """

    issues: list[HardeningIssue] = []
    checks: list[tuple[str, str]] = []

    verifier_issues: tuple[HardeningIssue, ...] = ()
    if verifier_root is not None:
        verifier_issues = check_verifier_pin(verifier_root, contract.verifier_pin_digest, verifier=verifier)
    checks.append(("verifier_pin", _status(verifier_root is not None, verifier_issues)))
    issues.extend(verifier_issues)

    input_issues: tuple[HardeningIssue, ...] = ()
    if input_root is not None:
        input_issues = check_input_pins(input_root, contract.input_pins)
    checks.append(("input_pins", _status(input_root is not None, input_issues)))
    issues.extend(input_issues)

    validation = validate_run_record(contract, run_record, artifact_root=artifact_root)
    contract_issues = tuple(
        _issue("run_contract_violation", f"{item.code}:{item.subject}", item.message)
        for item in validation.issues
    )
    checks.append(("run_contract", _status(True, contract_issues)))
    issues.extend(contract_issues)

    run, _ = parse_run_record(run_record)
    heldout_issues: tuple[HardeningIssue, ...] = ()
    if run is not None:
        heldout_issues = check_heldout_isolation(
            artifact_root, (path for path, _ in run.artifacts), contract.heldout_digests
        )
    checks.append(("heldout_isolation", _status(run is not None, heldout_issues)))
    issues.extend(heldout_issues)

    replay_issues: tuple[HardeningIssue, ...] = ()
    replay_ran = run is not None and replay_record is not None
    if replay_ran:
        replay_issues = check_replay(run, replay_record)  # type: ignore[arg-type]
    checks.append(("replay", _status(replay_ran, replay_issues)))
    issues.extend(replay_issues)

    return HardeningReport(
        contract=contract,
        run_digest=None if run is None else run.digest,
        checks=tuple(checks),
        issues=tuple(issues),
    )


__all__ = [
    "CHECK_STATUSES",
    "HARDENING_CHECKS",
    "HARDENING_ISSUE_CODES",
    "HARDENING_REPORT_SCHEMA",
    "HardeningIssue",
    "HardeningReport",
    "MAX_SCAN_BYTES",
    "check_heldout_isolation",
    "check_input_pins",
    "check_replay",
    "check_verifier_pin",
    "harden_run",
    "heldout_fingerprint",
    "pin_benchmark_verifier",
    "pin_inputs",
]
