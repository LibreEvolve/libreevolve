"""Independent reference verification, kept apart from the task evaluator.

The task evaluator runs a problem's validator, and that validator may execute
candidate code in its own interpreter. This module adds a second check that
never does that. A *reference bundle* is a trusted directory that holds a
reference verifier script and its held-out fixtures. It is hash-pinned when
the caller first trusts it and is checked again around every step:

1. The live bundle bytes must match the caller's pin (``reference_pin_mismatch``).
   The bundle must not overlap any root the candidate may write
   (``reference_inside_workspace``).
2. The bundle is copied into a private staging directory, and that copy must
   match the pin too. The candidate workspace is materialized into a different
   fresh directory and must not hold copies of fixture bytes
   (``reference_fixture_copied``). Neither path is passed to the candidate.
3. **Verifier process, cases phase.** ``python -I`` runs the staged verifier's
   ``reference_cases(fixture_root)`` and returns JSON case inputs. An empty
   list is refused (``reference_cases_empty``): zero observations are not
   evidence for verification, acceptance or export.
4. **Candidate process.** By default a separate ``python -I`` process calls
   ``entrypoint(case)`` for each case. For online tasks the pinned verifier
   may define ``reference_interact(cases, workspace, entry, entrypoint)``
   to drive a separate candidate process one observation at a time. Both
   protocols return one JSON output per case. The candidate never imports
   the verifier or receives bundle paths, fixture paths or expected answers.
5. Both the original and the staged bundle are re-hashed. Any change fails
   closed with ``reference_verifier_tampered`` or ``reference_fixture_tampered``
   *before* the verifier runs again, so tampered verifier bytes are never
   executed.
6. **Verifier process, score phase.** ``reference_score(fixture_root, cases,
   outputs)`` must return ``{"is_valid": bool, "score": finite number}``.
7. Both copies are re-hashed a final time.

Every refusal is a :class:`ReferenceVerificationResult` with
``status="rejected"`` and exactly one reason from
:data:`REFERENCE_VERIFIER_REASONS`. Nothing here raises for a hostile
candidate.

Honesty boundary: all processes are local host subprocesses running as
the same user. This is **not a security sandbox**. Separate processes stop a
candidate from editing the verifier's namespace or its result stream, and the
hash pins *detect* on-disk tampering with the bundle. They do not *prevent* a
candidate that finds the bundle on disk from reading or rewriting it, and they
do not stop network access or reads through native code. Keep held-out
bundles outside every directory a candidate can write.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from libreevolve.core.candidate import CandidateWorkspace, materialized_tree_digests
from libreevolve.core.path_utils import is_path_link

REFERENCE_PIN_SCHEMA = "libreevolve.reference_pin.v1"
# v2 binds the receipt to what was executed (primary file, entrypoint,
# verifier identity, case count) and adds ``receipt_digest``. v1 records stay
# readable through :func:`read_reference_verification_record`, but they are
# never usable for acceptance or export.
REFERENCE_VERIFICATION_SCHEMA = "libreevolve.reference_verification.v2"
REFERENCE_VERIFICATION_SCHEMA_V1 = "libreevolve.reference_verification.v1"
REFERENCE_RECEIPT_SCHEMA = "libreevolve.reference_receipt.v1"

STATUS_COMPLETED = "completed"
STATUS_REJECTED = "rejected"

REFERENCE_VERIFIER_REASONS = frozenset(
    {
        "reference_missing",
        "reference_link",
        "reference_too_large",
        "reference_inside_workspace",
        "reference_pin_mismatch",
        "reference_fixture_copied",
        "reference_verifier_tampered",
        "reference_fixture_tampered",
        "reference_cases_empty",
        "candidate_workspace_invalid",
        "candidate_failed",
        "candidate_timeout",
        "candidate_output_malformed",
        "verifier_failed",
        "verifier_timeout",
        "verifier_output_malformed",
    }
)

MAX_REFERENCE_FILES = 1_000
MAX_REFERENCE_BYTES = 64 * 1024 * 1024
MAX_PROCESS_OUTPUT_CHARS = 4_000_000
DEFAULT_VERIFIER_TIMEOUT_SEC = 60.0
DEFAULT_CANDIDATE_TIMEOUT_SEC = 60.0
_HASH_CHUNK = 64 * 1024
_DETAIL_MAX_CHARS = 500

# Run with ``python -I -c``: no user site, no PYTHON* variables, and no
# script directory or cwd on sys.path. The trusted bundle root is appended
# after the stdlib so a verifier can import its own helpers.
_VERIFIER_HARNESS = (
    "import json, os, runpy, sys\n"
    "mode, script, root = sys.argv[1], sys.argv[2], sys.argv[3]\n"
    "out = os.fdopen(os.dup(1), 'w', encoding='utf-8')\n"
    "payload = json.loads(sys.stdin.read() or 'null')\n"
    "sink = os.open(os.devnull, os.O_WRONLY)\n"
    "os.dup2(sink, 1); os.dup2(sink, 2)\n"
    "sys.path.append(os.path.dirname(script))\n"
    "try:\n"
    "    ns = runpy.run_path(script, run_name='_libreevolve_reference_verifier')\n"
    "    if mode == 'cases':\n"
    "        value = ns['reference_cases'](root)\n"
    "    elif mode == 'interact':\n"
    "        value = ns['reference_interact'](**payload)\n"
    "    else:\n"
    "        value = ns['reference_score'](root, payload['cases'], payload['outputs'])\n"
    "    reply = {'ok': True, 'value': value}\n"
    "    if mode == 'cases':\n"
    "        reply['interactive'] = 'reference_interact' in ns\n"
    "    text = json.dumps(reply, allow_nan=False)\n"
    "except BaseException as exc:\n"
    "    text = json.dumps({'ok': False, 'error': type(exc).__name__ + ': ' + str(exc)[:400]})\n"
    "out.write(text); out.flush()\n"
)

# The candidate process sees only its own workspace copy and the case inputs.
_CANDIDATE_HARNESS = (
    "import json, os, runpy, sys\n"
    "entry, name = sys.argv[1], sys.argv[2]\n"
    "out = os.fdopen(os.dup(1), 'w', encoding='utf-8')\n"
    "cases = json.loads(sys.stdin.read())\n"
    "sink = os.open(os.devnull, os.O_WRONLY)\n"
    "os.dup2(sink, 1); os.dup2(sink, 2)\n"
    "sys.path.append(os.getcwd())\n"
    "try:\n"
    "    ns = runpy.run_path(entry, run_name='_libreevolve_candidate')\n"
    "    fn = ns[name]\n"
    "    text = json.dumps({'ok': True, 'outputs': [fn(case) for case in cases]}, allow_nan=False)\n"
    "except BaseException as exc:\n"
    "    text = json.dumps({'ok': False, 'error': type(exc).__name__ + ': ' + str(exc)[:400]})\n"
    "out.write(text); out.flush()\n"
)


class ReferenceBundleError(ValueError):
    """A reference bundle cannot be pinned. ``reason`` is a typed code."""

    def __init__(self, reason: str, message: str) -> None:
        if reason not in REFERENCE_VERIFIER_REASONS:
            raise ValueError(f"unknown reference verifier reason: {reason}")
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class ReferenceFile:
    path: str
    sha256: str
    size: int


@dataclass(frozen=True)
class ReferencePin:
    """SHA-256 pins for every file in a trusted reference bundle."""

    root: Path
    verifier: str
    files: tuple[ReferenceFile, ...]

    @property
    def digest(self) -> str:
        return _files_digest(self.files)

    def file_map(self) -> dict[str, str]:
        return {item.path: item.sha256 for item in self.files}

    def fixture_digests(self) -> dict[str, str]:
        """Map the SHA-256 of each non-empty fixture file to its bundle path."""
        return {
            item.sha256: item.path
            for item in self.files
            if item.path != self.verifier and item.size > 0
        }

    def to_dict(self) -> dict:
        return {
            "schema": REFERENCE_PIN_SCHEMA,
            "verifier": self.verifier,
            "digest": self.digest,
            "files": [
                {"path": item.path, "sha256": item.sha256, "size": item.size}
                for item in self.files
            ],
        }


@dataclass
class ReferenceVerificationResult:
    """Outcome of one independent reference verification.

    ``status`` is ``completed`` when the verifier scored the candidate, even
    when ``is_valid`` is False. It is ``rejected`` for every refusal, with
    ``reason`` set to one member of :data:`REFERENCE_VERIFIER_REASONS`.
    """

    status: str
    reason: str | None = None
    is_valid: bool | None = None
    score: float | None = None
    metrics: dict = field(default_factory=dict)
    detail: str = ""
    reference_digest: str | None = None
    candidate_digest: str | None = None
    integrity_checks: list[dict] = field(default_factory=list)
    primary_file: str | None = None
    entrypoint: str | None = None
    verifier_path: str | None = None
    verifier_sha256: str | None = None
    case_count: int | None = None

    def __post_init__(self) -> None:
        if self.status not in (STATUS_COMPLETED, STATUS_REJECTED):
            raise ValueError(f"unknown reference verification status: {self.status}")
        if self.status == STATUS_REJECTED and self.reason not in REFERENCE_VERIFIER_REASONS:
            raise ValueError(f"rejected verification needs a typed reason, got {self.reason!r}")
        if self.status == STATUS_COMPLETED and self.reason is not None:
            raise ValueError("completed verification must not carry a reason")
        if self.case_count is not None and (
            isinstance(self.case_count, bool)
            or not isinstance(self.case_count, int)
            or self.case_count < 0
        ):
            raise ValueError("case_count must be an integer >= 0")
        if self.status == STATUS_COMPLETED and not self.execution_bound:
            raise ValueError(
                "completed verification needs a bound execution identity with at least one case"
            )

    @property
    def execution_bound(self) -> bool:
        """True when every receipt identity field is set and cases were seen."""
        return (
            isinstance(self.reference_digest, str)
            and isinstance(self.candidate_digest, str)
            and isinstance(self.primary_file, str)
            and isinstance(self.entrypoint, str)
            and isinstance(self.verifier_path, str)
            and isinstance(self.verifier_sha256, str)
            and isinstance(self.case_count, int)
            and self.case_count > 0
        )

    @property
    def passed(self) -> bool:
        """Usable for acceptance and export: completed, valid and execution-bound."""
        return self.status == STATUS_COMPLETED and self.is_valid is True and self.execution_bound

    def receipt_identity(self) -> dict:
        """What was evaluated: file digests plus the execution choice."""
        return {
            "schema": REFERENCE_RECEIPT_SCHEMA,
            "reference_digest": self.reference_digest,
            "candidate_digest": self.candidate_digest,
            "primary_file": self.primary_file,
            "entrypoint": self.entrypoint,
            "verifier_path": self.verifier_path,
            "verifier_sha256": self.verifier_sha256,
            "case_count": self.case_count,
        }

    @property
    def receipt_digest(self) -> str:
        return _receipt_digest(self.receipt_identity())

    def to_dict(self) -> dict:
        return {
            "schema": REFERENCE_VERIFICATION_SCHEMA,
            "status": self.status,
            "reason": self.reason,
            "is_valid": self.is_valid,
            "score": self.score,
            "metrics": dict(self.metrics),
            "detail": self.detail,
            "reference_digest": self.reference_digest,
            "candidate_digest": self.candidate_digest,
            "execution": {
                "primary_file": self.primary_file,
                "entrypoint": self.entrypoint,
                "verifier_path": self.verifier_path,
                "verifier_sha256": self.verifier_sha256,
                "case_count": self.case_count,
            },
            "receipt_digest": self.receipt_digest,
            "acceptance_usable": self.passed,
            "integrity_checks": [dict(item) for item in self.integrity_checks],
            "boundary": "local_host_subprocesses_not_a_security_sandbox",
        }


def pin_reference_bundle(root: str | os.PathLike[str], verifier: str = "verify.py") -> ReferencePin:
    """Hash every file under ``root``. ``verifier`` is a path relative to it.

    Links anywhere in the bundle are refused rather than followed.
    """
    root_path = Path(root).absolute()
    files = _hash_tree(root_path)
    if verifier not in {item.path for item in files}:
        raise ReferenceBundleError(
            "reference_missing", f"reference verifier {verifier!r} is not in the bundle"
        )
    return ReferencePin(root=root_path, verifier=verifier, files=files)


def run_reference_verification(
    workspace: CandidateWorkspace,
    pin: ReferencePin,
    *,
    entrypoint: str = "solve",
    candidate_timeout_sec: float = DEFAULT_CANDIDATE_TIMEOUT_SEC,
    verifier_timeout_sec: float = DEFAULT_VERIFIER_TIMEOUT_SEC,
    env_allowlist: Iterable[str] = (),
    forbidden_roots: Iterable[str | os.PathLike[str]] = (),
) -> ReferenceVerificationResult:
    """Score ``workspace`` with the pinned reference verifier. Never raises for
    hostile candidates; every refusal is a typed ``rejected`` result."""
    if not isinstance(pin, ReferencePin):
        raise TypeError("pin must be a ReferencePin from pin_reference_bundle()")
    if not isinstance(entrypoint, str) or not entrypoint.isidentifier():
        raise ValueError("entrypoint must be a Python identifier")
    for label, value in (
        ("candidate_timeout_sec", candidate_timeout_sec),
        ("verifier_timeout_sec", verifier_timeout_sec),
    ):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not (
            math.isfinite(value) and value > 0
        ):
            raise ValueError(f"{label} must be a finite number > 0")
    run = _Run(pin, entrypoint)

    if not isinstance(workspace, CandidateWorkspace):
        return run.reject("candidate_workspace_invalid", "workspace must be a CandidateWorkspace")
    run.primary_file = workspace.primary_file

    # 1. Pre-evaluation pin and placement checks.
    for root in forbidden_roots:
        if _overlaps(pin.root, Path(root)):
            return run.reject(
                "reference_inside_workspace",
                "reference bundle overlaps a candidate-writable root",
            )
    failure = run.check_original("before_evaluation", mismatch_reason="reference_pin_mismatch")
    if failure is not None:
        return failure

    from libreevolve.core import evaluator as _evaluator

    env = _evaluator._validator_env(list(env_allowlist))
    # ``-B`` on the launch line is what takes effect under ``-I``; the variable
    # documents the intent for any child the verifier itself starts.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    with tempfile.TemporaryDirectory(
        prefix="libreevolve-reference-", ignore_cleanup_errors=True
    ) as ref_tmp, tempfile.TemporaryDirectory(
        prefix="libreevolve-candidate-", ignore_cleanup_errors=True
    ) as cand_tmp:
        # Internal temp roots use their physical spelling: macOS reaches its
        # temp directory through a ``/var`` link, and materialization rejects
        # linked ancestors on purpose.
        ref_root = _evaluator._canonical_evaluator_temp_path(ref_tmp)
        cand_base = _evaluator._canonical_evaluator_temp_path(cand_tmp)
        # 2. Private staged copy of the bundle, checked against the pin.
        staged = ref_root / "bundle"
        try:
            shutil.copytree(pin.root, staged, symlinks=True)
        except OSError as exc:
            return run.reject("reference_missing", f"could not stage reference bundle: {exc}")
        run.staged_root = staged
        failure = run.check_all("staged")
        if failure is not None:
            return failure
        cand_root = cand_base / "workspace"
        try:
            workspace.materialize(cand_root)
        except (OSError, ValueError) as exc:
            return run.reject("candidate_workspace_invalid", f"could not materialize: {exc}")
        try:
            candidate_digests = materialized_tree_digests(cand_root)
        except (OSError, ValueError) as exc:
            return run.reject("candidate_workspace_invalid", f"could not hash workspace: {exc}")
        run.candidate_digest = _files_digest(
            ReferenceFile(rel, digest, 0) for rel, digest in candidate_digests.items()
        )
        entry_file = cand_root / workspace.primary_file
        if not entry_file.is_file():
            return run.reject("candidate_workspace_invalid", "primary file was not materialized")
        fixture_digests = pin.fixture_digests()
        for rel, digest in sorted(candidate_digests.items()):
            if digest in fixture_digests:
                return run.reject(
                    "reference_fixture_copied",
                    f"candidate file {rel!r} holds held-out reference fixture bytes",
                )

        verifier_script = staged / pin.verifier
        # 3. Verifier process: case inputs.
        cases_reply = run.verifier_call(
            _evaluator, "cases", verifier_script, staged, None, env, verifier_timeout_sec
        )
        if isinstance(cases_reply, ReferenceVerificationResult):
            return cases_reply
        if not isinstance(cases_reply, list):
            return run.reject("verifier_output_malformed", "reference_cases must return a list")
        run.case_count = len(cases_reply)
        if not cases_reply:
            # Zero observations are not evidence: never verify, accept or export.
            return run.reject(
                "reference_cases_empty", "reference_cases returned no cases to evaluate"
            )
        failure = run.check_all("after_cases")
        if failure is not None:
            return failure

        # 4. Candidate process: outputs only, in its own interpreter and cwd.
        outputs = run.candidate_call(
            _evaluator, entry_file, entrypoint, cand_root, cases_reply, env,
            candidate_timeout_sec,
        )
        if isinstance(outputs, ReferenceVerificationResult):
            return outputs

        # 5. Tampering anywhere fails closed before the verifier runs again.
        failure = run.check_all("after_candidate")
        if failure is not None:
            return failure

        # 6. Verifier process: scoring.
        metrics = run.verifier_call(
            _evaluator, "score", verifier_script, staged,
            {"cases": cases_reply, "outputs": outputs}, env, verifier_timeout_sec,
        )
        if isinstance(metrics, ReferenceVerificationResult):
            return metrics
        if not isinstance(metrics, dict) or type(metrics.get("is_valid")) is not bool:
            return run.reject(
                "verifier_output_malformed", "reference_score must return a boolean is_valid"
            )
        score = _finite_float(metrics.get("score"))
        if score is None:
            return run.reject(
                "verifier_output_malformed", "reference_score must return a finite score"
            )

        # 7. Final re-check.
        failure = run.check_all("after_score")
        if failure is not None:
            return failure
        return ReferenceVerificationResult(
            status=STATUS_COMPLETED,
            is_valid=metrics["is_valid"],
            score=score,
            metrics=metrics,
            integrity_checks=run.checks,
            **run.identity(),
        )


class _Run:
    def __init__(self, pin: ReferencePin, entrypoint: str) -> None:
        self.pin = pin
        self.entrypoint = entrypoint
        self.primary_file: str | None = None
        self.case_count: int | None = None
        self.staged_root: Path | None = None
        self.interactive = False
        self.candidate_digest: str | None = None
        self.checks: list[dict] = []

    def identity(self) -> dict:
        return {
            "reference_digest": self.pin.digest,
            "candidate_digest": self.candidate_digest,
            "primary_file": self.primary_file,
            "entrypoint": self.entrypoint,
            "verifier_path": self.pin.verifier,
            "verifier_sha256": self.pin.file_map()[self.pin.verifier],
            "case_count": self.case_count,
        }

    def reject(self, reason: str, detail: str) -> ReferenceVerificationResult:
        return ReferenceVerificationResult(
            status=STATUS_REJECTED,
            reason=reason,
            detail=_bounded(detail),
            integrity_checks=self.checks,
            **self.identity(),
        )

    def _check(
        self, label: str, root: Path, phase: str, mismatch_reason: str | None
    ) -> ReferenceVerificationResult | None:
        try:
            current = _hash_tree(root)
        except ReferenceBundleError as exc:
            self.checks.append({"phase": phase, "copy": label, "status": exc.reason})
            if exc.reason == "reference_missing" and mismatch_reason is None:
                # A deleted file during the run is tampering, not a setup error.
                return self.reject(self._tamper_reason(None), f"{label} bundle: {exc}")
            return self.reject(exc.reason, f"{label} bundle: {exc}")
        expected = self.pin.file_map()
        actual = {item.path: item.sha256 for item in current}
        if actual == expected:
            self.checks.append({"phase": phase, "copy": label, "status": "intact"})
            return None
        changed = sorted(
            rel for rel in set(expected) | set(actual) if expected.get(rel) != actual.get(rel)
        )
        reason = mismatch_reason or self._tamper_reason(changed)
        self.checks.append(
            {"phase": phase, "copy": label, "status": reason, "changed": changed[:20]}
        )
        return self.reject(reason, f"{label} bundle changed at {phase}: {', '.join(changed[:5])}")

    def _tamper_reason(self, changed: list[str] | None) -> str:
        if changed is None or self.pin.verifier in changed:
            return "reference_verifier_tampered"
        return "reference_fixture_tampered"

    def check_original(
        self, phase: str, mismatch_reason: str | None = None
    ) -> ReferenceVerificationResult | None:
        return self._check("original", self.pin.root, phase, mismatch_reason)

    def check_all(self, phase: str) -> ReferenceVerificationResult | None:
        failure = self.check_original(phase)
        if failure is None and self.staged_root is not None:
            failure = self._check("staged", self.staged_root, phase, None)
        return failure

    def _launch(self, evaluator, argv, cwd, payload, env, timeout, prefix):
        try:
            stdin_text = json.dumps(payload, allow_nan=False)
        except (TypeError, ValueError) as exc:
            return self.reject(f"{prefix}_output_malformed", f"payload is not strict JSON: {exc}")
        proc = evaluator._run_validator_process(
            # -B: never write ``__pycache__`` into the staged bundle or the
            # candidate copy. A bytecode file appearing in the bundle would be
            # a new file, and every new file counts as tampering.
            [sys.executable, "-I", "-B", "-c", *argv],
            cwd=cwd,
            timeout_sec=float(timeout),
            env=env,
            stdin_text=stdin_text,
            python_script_bootstrap=False,
        )
        if proc.timed_out:
            return self.reject(f"{prefix}_timeout", f"{prefix} process timed out after {timeout}s")
        text = proc.stdout
        if len(text) > MAX_PROCESS_OUTPUT_CHARS:
            return self.reject(f"{prefix}_output_malformed", f"{prefix} output exceeds the limit")
        try:
            reply = json.loads(text, parse_constant=_reject_constant)
        except ValueError:
            return self.reject(
                f"{prefix}_failed" if proc.returncode else f"{prefix}_output_malformed",
                f"{prefix} process exited {proc.returncode} without a JSON reply",
            )
        if not isinstance(reply, dict) or type(reply.get("ok")) is not bool:
            return self.reject(f"{prefix}_output_malformed", f"{prefix} reply is not an object")
        if not reply["ok"]:
            return self.reject(f"{prefix}_failed", str(reply.get("error", "")))
        return reply

    def verifier_call(self, evaluator, mode, script, staged, payload, env, timeout):
        reply = self._launch(
            evaluator, [_VERIFIER_HARNESS, mode, str(script), str(staged)],
            staged, payload, env, timeout, "candidate" if mode == "interact" else "verifier",
        )
        if isinstance(reply, ReferenceVerificationResult):
            return reply
        if mode == "cases":
            self.interactive = reply.get("interactive") is True
        return reply.get("value")

    def candidate_call(self, evaluator, entry, entrypoint, cwd, cases, env, timeout):
        if self.interactive:
            # Only the pinned driver sees the full cases. Its child shares the
            # candidate phase's process group/job and wall-clock deadline.
            staged = self.staged_root
            assert staged is not None
            payload = {
                "cases": cases, "workspace": str(cwd),
                "entry": str(entry), "entrypoint": entrypoint,
            }
            outputs = self.verifier_call(
                evaluator, "interact", staged / self.pin.verifier, staged, payload, env, timeout,
            )
            if isinstance(outputs, ReferenceVerificationResult):
                return outputs
        else:
            reply = self._launch(
                evaluator, [_CANDIDATE_HARNESS, str(entry), entrypoint],
                cwd, cases, env, timeout, "candidate",
            )
            if isinstance(reply, ReferenceVerificationResult):
                return reply
            outputs = reply.get("outputs")
        if not isinstance(outputs, list) or len(outputs) != len(cases):
            return self.reject(
                "candidate_output_malformed", "candidate must return one output per case"
            )
        return outputs


def read_reference_verification_record(record: object) -> dict:
    """Read a saved verification record of any supported version.

    Returns ``{"schema", "status", "receipt_digest", "acceptance_usable"}``.
    v1 records predate execution binding: they stay readable but are never
    acceptance-usable. For v2 the receipt digest is recomputed from the
    record, so an edited identity field makes the record unusable.
    """
    if not isinstance(record, dict):
        raise ValueError("reference verification record must be an object")
    schema = record.get("schema")
    status = record.get("status")
    if status not in (STATUS_COMPLETED, STATUS_REJECTED):
        raise ValueError(f"unknown reference verification status: {status!r}")
    if schema == REFERENCE_VERIFICATION_SCHEMA_V1:
        return {
            "schema": schema,
            "status": status,
            "receipt_digest": None,
            "acceptance_usable": False,
            "unusable_reason": "legacy_receipt_without_execution_identity",
        }
    if schema != REFERENCE_VERIFICATION_SCHEMA:
        raise ValueError(f"unsupported reference verification schema: {schema!r}")
    execution = record.get("execution")
    if not isinstance(execution, dict):
        raise ValueError("v2 reference verification record needs an execution object")
    identity = {
        "schema": REFERENCE_RECEIPT_SCHEMA,
        "reference_digest": record.get("reference_digest"),
        "candidate_digest": record.get("candidate_digest"),
        "primary_file": execution.get("primary_file"),
        "entrypoint": execution.get("entrypoint"),
        "verifier_path": execution.get("verifier_path"),
        "verifier_sha256": execution.get("verifier_sha256"),
        "case_count": execution.get("case_count"),
    }
    digest = _receipt_digest(identity)
    case_count = identity["case_count"]
    reason = None
    if record.get("receipt_digest") != digest:
        reason = "receipt_digest_mismatch"
    elif status != STATUS_COMPLETED or record.get("is_valid") is not True:
        reason = "not_a_passing_verification"
    elif (
        isinstance(case_count, bool) or not isinstance(case_count, int) or case_count < 1
        or any(not isinstance(identity[key], str) for key in (
            "reference_digest", "candidate_digest", "primary_file", "entrypoint",
            "verifier_path", "verifier_sha256"))
    ):
        reason = "execution_identity_incomplete"
    result = {
        "schema": schema,
        "status": status,
        "receipt_digest": digest,
        "acceptance_usable": reason is None,
    }
    if reason is not None:
        result["unusable_reason"] = reason
    return result


def _receipt_digest(identity: dict) -> str:
    canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _finite_float(value: object) -> float | None:
    """Return ``value`` as a finite float, or None. Huge ints do not raise."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _reject_constant(token: str) -> float:
    raise ValueError(f"non-finite JSON constant {token}")


def _bounded(text: str) -> str:
    return str(text)[:_DETAIL_MAX_CHARS]


def _files_digest(files: Iterable[ReferenceFile]) -> str:
    hasher = hashlib.sha256()
    for item in sorted(files, key=lambda entry: entry.path):
        hasher.update(item.path.encode("utf-8") + b"\0" + item.sha256.encode("ascii") + b"\n")
    return hasher.hexdigest()


def _hash_tree(root: Path) -> tuple[ReferenceFile, ...]:
    if is_path_link(root):
        raise ReferenceBundleError("reference_link", "reference bundle root must not be a link")
    if not root.is_dir():
        raise ReferenceBundleError("reference_missing", "reference bundle root is not a directory")
    files: list[ReferenceFile] = []
    total = 0
    pending = [root]
    while pending:
        current = pending.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda entry: entry.name)
        except OSError as exc:
            raise ReferenceBundleError("reference_missing", f"cannot list bundle: {exc}") from exc
        for entry in entries:
            path = Path(entry.path)
            if is_path_link(path):
                raise ReferenceBundleError(
                    "reference_link", f"reference bundle holds a link: {path.relative_to(root).as_posix()}"
                )
            if entry.is_dir(follow_symlinks=False):
                pending.append(path)
                continue
            if not entry.is_file(follow_symlinks=False):
                raise ReferenceBundleError(
                    "reference_link", f"reference bundle holds a special file: {entry.name}"
                )
            if len(files) >= MAX_REFERENCE_FILES:
                raise ReferenceBundleError("reference_too_large", "reference bundle has too many files")
            digest, size = _hash_file(path)
            total += size
            if total > MAX_REFERENCE_BYTES:
                raise ReferenceBundleError("reference_too_large", "reference bundle is too large")
            files.append(ReferenceFile(path.relative_to(root).as_posix(), digest, size))
    return tuple(sorted(files, key=lambda item: item.path))


def _hash_file(path: Path) -> tuple[str, int]:
    hasher = hashlib.sha256()
    size = 0
    try:
        with path.open("rb") as handle:
            while chunk := handle.read(_HASH_CHUNK):
                hasher.update(chunk)
                size += len(chunk)
    except OSError as exc:
        raise ReferenceBundleError("reference_missing", f"cannot read bundle file: {exc}") from exc
    return hasher.hexdigest(), size


def _canonical(path: Path) -> Path:
    return Path(os.path.normcase(os.path.realpath(path)))


def _overlaps(a: Path, b: Path) -> bool:
    left, right = _canonical(a), _canonical(b)
    return left == right or left in right.parents or right in left.parents
