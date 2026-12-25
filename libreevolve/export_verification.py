"""Export a finished run's best artifact and verify it independently.

Two steps, meant to run in **different processes**:

1. :func:`export_best_artifact` copies a completed run's ``best_workspace``
   plus the run's ``manifest.json`` and ``history.jsonl`` into a new export
   directory and writes ``export_manifest.json``
   (:data:`EXPORT_MANIFEST_SCHEMA`). The export manifest records each
   exported file's SHA-256, the canonical workspace digest, the digests of
   the copied run records, the best program's lineage back to its seed and
   the score the run claimed.
2. :func:`verify_export` (or ``python -I -m libreevolve.export_verification
   verify ...``) reads only the export directory, the problem directory and a
   reference bundle. It never imports or reads the optimization loop's
   in-memory state. It recomputes every digest, checks the copied run
   manifest and the lineage, recomputes the seed digest from the problem
   directory, and rescores the exported workspace with the hash-pinned
   reference verifier (:mod:`libreevolve.core.reference_verifier`). The result
   is a receipt (:data:`EXPORT_RECEIPT_SCHEMA`) with ``status`` ``passed`` or
   ``failed`` and, on failure, exactly one reason from
   :class:`ExportVerificationFailure`.

Both export and verification also bind the best program to the run's
validator boundary (#658, :mod:`libreevolve.core.export_validator_boundary`):
the export manifest's optional ``validator_boundary_binding`` field records
the validator execution policy, evaluator source bundle, validator file and
evaluation result the export is bound to, and verification recomputes it from
the copied run records and the problem directory.

Both schemas are new versioned records. They do not change any of the frozen
cross-tier formats in ``docs/adr/alphaevolve_data_contracts.md``.

Honesty boundary: a passing receipt says the exported bytes match the export
manifest, the copied run records are self-consistent, the seed bytes match
the problem directory, and the pinned reference verifier scored the exported
workspace at the claimed score. It does not say how the run produced the
candidate (live or scripted model), that the run records were not forged as
a whole by someone able to rewrite every file consistently, or that the
candidate is safe: the reference check runs it in local host subprocesses,
which are **not a security sandbox**.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Sequence

EXPORT_MANIFEST_SCHEMA = "libreevolve.verified_export_manifest.v1"
EXPORT_RECEIPT_SCHEMA = "libreevolve.export_verification_receipt.v1"

WORKSPACE_DIR = "workspace"
RUN_RECORDS_DIR = "run"
EXPORT_MANIFEST_NAME = "export_manifest.json"
RUN_MANIFEST_NAME = "manifest.json"
RUN_HISTORY_NAME = "history.jsonl"
#: Optional export-manifest field; see :mod:`libreevolve.core.export_validator_boundary`.
VALIDATOR_BOUNDARY_BINDING_FIELD = "validator_boundary_binding"

DEFAULT_SCORE_TOLERANCE = 1e-9
MAX_EXPORT_FILES = 1_000
MAX_EXPORT_FILE_BYTES = 16 * 1024 * 1024
MAX_LINEAGE_DEPTH = 100_000
BOUNDARY = "local_host_subprocesses_not_a_security_sandbox"

_SHA256_HEX = frozenset("0123456789abcdef")


class ExportVerificationFailure(str, Enum):
    """Typed reasons an export fails independent verification."""

    EXPORT_MANIFEST_MALFORMED = "export_manifest_malformed"
    ARTIFACT_DIGEST_MISMATCH = "artifact_digest_mismatch"
    RUN_MANIFEST_DIGEST_MISMATCH = "run_manifest_digest_mismatch"
    RUN_HISTORY_DIGEST_MISMATCH = "run_history_digest_mismatch"
    MANIFEST_INCONSISTENT = "manifest_inconsistent"
    LINEAGE_INCONSISTENT = "lineage_inconsistent"
    SEED_DIGEST_MISMATCH = "seed_digest_mismatch"
    REFERENCE_PIN_MISMATCH = "reference_pin_mismatch"
    REFERENCE_REJECTED = "reference_rejected"
    REFERENCE_INVALID = "reference_invalid"
    SCORE_MISMATCH = "score_mismatch"
    VALIDATOR_BOUNDARY_MISMATCH = "validator_boundary_mismatch"


class ExportError(ValueError):
    """The run cannot be exported. ``reason`` is a short typed label."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class _Failed(Exception):
    def __init__(self, reason: ExportVerificationFailure, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


# --------------------------------------------------------------------------
# Shared helpers


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(64 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def workspace_tree_hash(files: dict[str, str]) -> str:
    """The ``best_workspace_file_paths_and_sha256`` tree hash the run records.

    ``files`` maps posix relative paths to file SHA-256 digests. The encoding
    matches ``libreevolve.core.best_artifacts``.
    """
    digest = hashlib.sha256()
    for rel in sorted(files):
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(files[rel].encode("ascii"))
        digest.update(b"\0")
    return digest.hexdigest()


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and set(value) <= _SHA256_HEX


def _is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction and is_junction())


def _tree_files(root: Path) -> dict[str, Path]:
    """``{posix_rel: path}`` for every file under ``root``; links are refused."""
    if _is_link(root) or not root.is_dir():
        raise ValueError(f"{root.name!r} is not a plain directory")
    found: dict[str, Path] = {}
    for current, dirnames, filenames in os.walk(root):
        current_path = Path(current)
        for name in sorted(dirnames + filenames):
            path = current_path / name
            if _is_link(path):
                raise ValueError(f"link in exported tree: {path.relative_to(root).as_posix()}")
        for name in filenames:
            path = current_path / name
            found[path.relative_to(root).as_posix()] = path
            if len(found) > MAX_EXPORT_FILES:
                raise ValueError("exported tree has too many files")
    return found


def _read_text_file(path: Path) -> str:
    if path.stat().st_size > MAX_EXPORT_FILE_BYTES:
        raise ValueError(f"{path.name!r} is larger than the export limit")
    return path.read_bytes().decode("utf-8")


def _load_json_object(path: Path) -> dict:
    value = json.loads(_read_text_file(path), parse_constant=_reject_constant)
    if not isinstance(value, dict):
        raise ValueError(f"{path.name!r} must hold a JSON object")
    return value


def _reject_constant(token: str) -> float:
    raise ValueError(f"non-finite JSON constant {token!r}")


def _load_history(path: Path) -> list[dict]:
    rows = []
    for number, line in enumerate(_read_text_file(path).splitlines(), start=1):
        if not line.strip():
            continue
        row = json.loads(line, parse_constant=_reject_constant)
        if not isinstance(row, dict):
            raise ValueError(f"history line {number} is not a JSON object")
        rows.append(row)
    return rows


def _finite(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _canonical_workspace_sha256(files: dict[str, str], primary_file: str) -> str:
    from libreevolve.core.candidate import CandidateWorkspace
    from libreevolve.problems.abstractions import workspace_sha256

    return workspace_sha256(CandidateWorkspace(dict(files), primary_file))


def _lineage(rows_by_id: dict[str, dict], best_id: str) -> list[str]:
    """Program ids from the seed to ``best_id`` following ``parent_id``."""
    chain: list[str] = []
    seen: set[str] = set()
    current: str | None = best_id
    while current is not None:
        if current in seen or len(chain) > MAX_LINEAGE_DEPTH:
            raise ValueError(f"lineage cycle at {current!r}")
        row = rows_by_id.get(current)
        if row is None:
            raise ValueError(f"lineage names program {current!r}, which is not in history")
        seen.add(current)
        chain.append(current)
        parent = row.get("parent_id")
        if parent is not None and not isinstance(parent, str):
            raise ValueError(f"program {current!r} has a malformed parent_id")
        current = parent
    chain.reverse()
    return chain


def _seed_index(row: dict) -> int:
    metadata = row.get("metadata")
    if not isinstance(metadata, dict) or metadata.get("candidate_type") != "seed":
        raise ValueError(f"lineage root {row.get('id')!r} is not a seed program")
    index = metadata.get("seed_index")
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        raise ValueError(f"seed {row.get('id')!r} has no valid seed_index")
    return index


def _row_files(row: dict) -> tuple[dict[str, str], str]:
    files = row.get("files")
    primary = row.get("primary_file")
    if (
        not isinstance(files, dict)
        or not files
        or not isinstance(primary, str)
        or primary not in files
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in files.items())
    ):
        raise ValueError(f"program {row.get('id')!r} has no text workspace in history")
    return dict(files), primary


def _primary_metric(run_manifest: dict) -> str:
    schema = (run_manifest.get("problem") or {}).get("objective_schema") or {}
    metric = schema.get("primary_metric")
    if not isinstance(metric, str) or not metric:
        raise ValueError("run manifest has no problem.objective_schema.primary_metric")
    return metric


# --------------------------------------------------------------------------
# Export


@dataclass(frozen=True)
class ExportResult:
    destination: Path
    manifest: dict


def export_best_artifact(run_dir: str | os.PathLike[str], destination: str | os.PathLike[str]) -> ExportResult:
    """Copy a completed run's best workspace and run records to ``destination``.

    ``destination`` must not exist. The run must have finished with
    ``runtime.status == "completed"`` and a completed best-artifact export,
    and the on-disk ``best_workspace`` must equal both the run manifest's
    recorded tree hash and the best program's files in ``history.jsonl``.
    Raises :class:`ExportError` otherwise; nothing is left at ``destination``.
    """
    run_path = Path(run_dir)
    dest = Path(destination)
    if dest.exists() or _is_link(dest):
        raise ExportError("destination_exists", "export destination already exists")
    try:
        run_manifest = _load_json_object(run_path / RUN_MANIFEST_NAME)
        history = _load_history(run_path / RUN_HISTORY_NAME)
        workspace_paths = _tree_files(run_path / "best_workspace")
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise ExportError("run_unreadable", f"run records are unreadable: {exc}") from exc
    runtime = run_manifest.get("runtime") or {}
    if runtime.get("status") != "completed":
        raise ExportError("run_not_completed", f"run status is {runtime.get('status')!r}")
    best_export = runtime.get("best_artifact_export") or {}
    if best_export.get("status") != "completed":
        raise ExportError("best_export_not_completed", "the run did not finish its best-artifact export")
    recorded_tree = ((best_export.get("paths") or {}).get("best_workspace") or {}).get("tree_hash")

    file_digests = {rel: sha256_file(path) for rel, path in workspace_paths.items()}
    if recorded_tree != workspace_tree_hash(file_digests):
        raise ExportError("best_workspace_changed", "best_workspace differs from the run manifest's tree hash")
    try:
        files = {rel: _read_text_file(path) for rel, path in workspace_paths.items()}
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise ExportError("best_workspace_unreadable", f"best_workspace is not text: {exc}") from exc

    rows_by_id = {row["id"]: row for row in history if isinstance(row.get("id"), str)}
    matches = []
    for row in history:
        try:
            row_files, row_primary = _row_files(row)
        except ValueError:
            continue
        if row_files == files and row.get("is_valid", True) is not False:
            matches.append((row, row_primary))
    if not matches:
        raise ExportError("best_not_in_history", "no history program has the best_workspace files")
    best_row, primary_file = max(matches, key=lambda item: _finite(item[0].get("fitness")) or -math.inf)
    try:
        lineage = _lineage(rows_by_id, best_row["id"])
        seed_row = rows_by_id[lineage[0]]
        seed_index = _seed_index(seed_row)
        seed_files, seed_primary = _row_files(seed_row)
        metric = _primary_metric(run_manifest)
    except ValueError as exc:
        raise ExportError("lineage_unreadable", str(exc)) from exc
    claimed = _finite((best_row.get("metrics") or {}).get(metric))
    if claimed is None:
        raise ExportError("score_missing", f"best program has no finite {metric!r} metric")
    binding = _export_validator_boundary_binding(
        run_path, run_manifest, history, best_row, best_export
    )

    manifest = {
        "schema": EXPORT_MANIFEST_SCHEMA,
        "problem_name": (run_manifest.get("config") or {}).get("problem_name"),
        "best_program_id": best_row["id"],
        "best_generation": best_row.get("generation"),
        "fitness": _finite(best_row.get("fitness")),
        "primary_metric": metric,
        "claimed_score": claimed,
        "primary_file": primary_file,
        "files": dict(sorted(file_digests.items())),
        "workspace_sha256": _canonical_workspace_sha256(files, primary_file),
        "best_workspace_tree_hash": recorded_tree,
        "run_manifest_sha256": sha256_file(run_path / RUN_MANIFEST_NAME),
        "run_history_sha256": sha256_file(run_path / RUN_HISTORY_NAME),
        "lineage": lineage,
        "seed": {
            "program_id": seed_row["id"],
            "seed_index": seed_index,
            "workspace_sha256": _canonical_workspace_sha256(seed_files, seed_primary),
        },
        VALIDATOR_BOUNDARY_BINDING_FIELD: binding,
    }
    staging = dest.with_name(dest.name + ".partial")
    if staging.exists() or _is_link(staging):
        raise ExportError("destination_exists", "an earlier partial export is in the way")
    try:
        (staging / WORKSPACE_DIR).mkdir(parents=True)
        for rel, path in workspace_paths.items():
            target = staging / WORKSPACE_DIR / Path(*rel.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
        (staging / RUN_RECORDS_DIR).mkdir()
        for name in (RUN_MANIFEST_NAME, RUN_HISTORY_NAME):
            shutil.copyfile(run_path / name, staging / RUN_RECORDS_DIR / name)
        (staging / EXPORT_MANIFEST_NAME).write_text(
            json.dumps(manifest, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8"
        )
        os.replace(staging, dest)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return ExportResult(destination=dest, manifest=manifest)


def _export_validator_boundary_binding(
    run_path: Path, run_manifest: dict, history: list[dict], best_row: dict, best_export: dict
) -> dict:
    """Recompute the best program's validator-boundary binding (#658).

    The fresh recomputation is the authority. A binding the run recorded at
    finalization must equal it. Raises :class:`ExportError` with a reason from
    :data:`~libreevolve.core.export_validator_boundary.VALIDATOR_BOUNDARY_BINDING_REASONS`.
    """
    from libreevolve.core.export_validator_boundary import (
        ValidatorBoundaryBindingError,
        compute_validator_boundary_binding,
        require_matching_binding,
    )

    try:
        binding = compute_validator_boundary_binding(
            run_path, run_manifest, history, best_row["id"]
        )
        if VALIDATOR_BOUNDARY_BINDING_FIELD in best_export:
            require_matching_binding(best_export[VALIDATOR_BOUNDARY_BINDING_FIELD], binding)
    except ValidatorBoundaryBindingError as exc:
        raise ExportError(exc.reason, str(exc)) from exc
    return binding


# --------------------------------------------------------------------------
# Independent verification


def verify_export(
    export_dir: str | os.PathLike[str],
    problem_dir: str | os.PathLike[str],
    reference_root: str | os.PathLike[str],
    *,
    entrypoint: str,
    verifier: str = "verify.py",
    expected_reference_digest: str | None = None,
    expected_seed_sha256: str | None = None,
    score_tolerance: float = DEFAULT_SCORE_TOLERANCE,
) -> dict:
    """Independently verify an export. Never raises for a bad export.

    Returns a receipt dict (:data:`EXPORT_RECEIPT_SCHEMA`). Checks stop at
    the first failure, which sets ``reason``.
    """
    if isinstance(score_tolerance, bool) or not isinstance(score_tolerance, (int, float)) or not (
        math.isfinite(score_tolerance) and score_tolerance >= 0
    ):
        raise ValueError("score_tolerance must be a finite number >= 0")
    export_path = Path(export_dir)
    checks: list[dict] = []
    receipt: dict = {
        "schema": EXPORT_RECEIPT_SCHEMA,
        "status": "failed",
        "reason": None,
        "detail": "",
        "checks": checks,
        "export": {},
        "seed": {},
        "validator_boundary": None,
        "reference": None,
        "claimed_score": None,
        "recomputed_score": None,
        "score_tolerance": float(score_tolerance),
        "verifier_process": {
            "pid": os.getpid(),
            "python": sys.version.split()[0],
            "isolated_mode": bool(sys.flags.isolated),
        },
        "boundary": BOUNDARY,
    }

    def passed(name: str, detail: str = "") -> None:
        checks.append({"check": name, "passed": True, "detail": detail})

    try:
        export_manifest = _check_export_manifest(export_path)
        passed("export_manifest", EXPORT_MANIFEST_SCHEMA)
        receipt["export"] = {
            "best_program_id": export_manifest["best_program_id"],
            "primary_file": export_manifest["primary_file"],
            "workspace_sha256": export_manifest["workspace_sha256"],
            "files": dict(export_manifest["files"]),
        }
        receipt["claimed_score"] = export_manifest["claimed_score"]

        files = _check_artifact(export_path, export_manifest)
        passed("artifact_digests", f"{len(files)} file(s) and workspace_sha256 match")

        run_manifest, history = _check_run_records(export_path, export_manifest)
        passed("run_record_digests", "manifest.json and history.jsonl match their digests")

        _check_manifest_consistency(run_manifest, export_manifest)
        passed("run_manifest_consistency", "completed run; best_workspace tree hash matches")

        rows_by_id = _check_lineage(history, export_manifest, files)
        passed("lineage", " -> ".join(export_manifest["lineage"]))

        receipt["validator_boundary"] = _check_validator_boundary(
            export_path, Path(problem_dir), run_manifest, history, export_manifest
        )
        passed("validator_boundary", receipt["validator_boundary"]["evaluator_bundle_sha256"])

        receipt["seed"] = _check_seed(
            Path(problem_dir), rows_by_id, export_manifest, expected_seed_sha256
        )
        passed("seed_digest", receipt["seed"]["workspace_sha256"])

        result = _check_reference(
            export_path,
            reference_root,
            verifier,
            entrypoint,
            files,
            export_manifest["primary_file"],
            expected_reference_digest,
            receipt,
        )
        passed("reference_verification", f"receipt {result.receipt_digest}")

        recomputed = result.score
        receipt["recomputed_score"] = recomputed
        claimed = export_manifest["claimed_score"]
        if recomputed is None or abs(recomputed - claimed) > score_tolerance:
            raise _Failed(
                ExportVerificationFailure.SCORE_MISMATCH,
                f"reference score {recomputed!r} differs from claimed {claimed!r}",
            )
        passed("score", f"recomputed {recomputed!r} == claimed {claimed!r}")
    except _Failed as failure:
        checks.append({"check": failure.reason.value, "passed": False, "detail": failure.detail})
        receipt["reason"] = failure.reason.value
        receipt["detail"] = failure.detail
        return receipt
    receipt["status"] = "passed"
    return receipt


def _check_export_manifest(export_path: Path) -> dict:
    fail = ExportVerificationFailure.EXPORT_MANIFEST_MALFORMED
    try:
        manifest = _load_json_object(export_path / EXPORT_MANIFEST_NAME)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise _Failed(fail, f"cannot read export manifest: {exc}") from exc
    if manifest.get("schema") != EXPORT_MANIFEST_SCHEMA:
        raise _Failed(fail, f"unsupported export manifest schema {manifest.get('schema')!r}")
    files = manifest.get("files")
    seed = manifest.get("seed")
    lineage = manifest.get("lineage")
    problems = []
    if not isinstance(files, dict) or not files or not all(
        isinstance(k, str) and _is_sha256(v) for k, v in files.items()
    ):
        problems.append("files")
    if not isinstance(manifest.get("primary_file"), str) or manifest.get("primary_file") not in (files or {}):
        problems.append("primary_file")
    for key in ("workspace_sha256", "best_workspace_tree_hash", "run_manifest_sha256", "run_history_sha256"):
        if not _is_sha256(manifest.get(key)):
            problems.append(key)
    if not isinstance(manifest.get("best_program_id"), str):
        problems.append("best_program_id")
    if _finite(manifest.get("claimed_score")) is None:
        problems.append("claimed_score")
    if not isinstance(manifest.get("primary_metric"), str):
        problems.append("primary_metric")
    if not isinstance(lineage, list) or not lineage or not all(isinstance(i, str) for i in lineage):
        problems.append("lineage")
    if (
        not isinstance(seed, dict)
        or not isinstance(seed.get("program_id"), str)
        or not _is_sha256(seed.get("workspace_sha256"))
        or isinstance(seed.get("seed_index"), bool)
        or not isinstance(seed.get("seed_index"), int)
    ):
        problems.append("seed")
    if problems:
        raise _Failed(fail, "malformed export manifest fields: " + ", ".join(problems))
    return manifest


def _check_artifact(export_path: Path, export_manifest: dict) -> dict[str, str]:
    fail = ExportVerificationFailure.ARTIFACT_DIGEST_MISMATCH
    try:
        paths = _tree_files(export_path / WORKSPACE_DIR)
        digests = {rel: sha256_file(path) for rel, path in paths.items()}
    except (OSError, ValueError) as exc:
        raise _Failed(fail, f"cannot read exported workspace: {exc}") from exc
    expected = export_manifest["files"]
    if set(digests) != set(expected):
        raise _Failed(fail, f"exported files {sorted(digests)} differ from manifest {sorted(expected)}")
    changed = sorted(rel for rel in digests if digests[rel] != expected[rel])
    if changed:
        raise _Failed(fail, f"exported file bytes changed: {changed}")
    if workspace_tree_hash(digests) != export_manifest["best_workspace_tree_hash"]:
        raise _Failed(fail, "exported tree hash differs from the recorded best_workspace tree hash")
    try:
        files = {rel: _read_text_file(path) for rel, path in paths.items()}
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise _Failed(fail, f"exported workspace is not text: {exc}") from exc
    try:
        canonical = _canonical_workspace_sha256(files, export_manifest["primary_file"])
    except ValueError as exc:
        raise _Failed(fail, f"exported workspace is not a valid candidate workspace: {exc}") from exc
    if canonical != export_manifest["workspace_sha256"]:
        raise _Failed(fail, "canonical workspace_sha256 differs from the export manifest")
    return files


def _check_run_records(export_path: Path, export_manifest: dict) -> tuple[dict, list[dict]]:
    records = export_path / RUN_RECORDS_DIR
    for name, key, reason in (
        (RUN_MANIFEST_NAME, "run_manifest_sha256", ExportVerificationFailure.RUN_MANIFEST_DIGEST_MISMATCH),
        (RUN_HISTORY_NAME, "run_history_sha256", ExportVerificationFailure.RUN_HISTORY_DIGEST_MISMATCH),
    ):
        path = records / name
        try:
            if _is_link(path) or not path.is_file():
                raise ValueError("missing or not a plain file")
            actual = sha256_file(path)
        except (OSError, ValueError) as exc:
            raise _Failed(reason, f"cannot read run record {name}: {exc}") from exc
        if actual != export_manifest[key]:
            raise _Failed(reason, f"run record {name} differs from its recorded digest")
    try:
        return _load_json_object(records / RUN_MANIFEST_NAME), _load_history(records / RUN_HISTORY_NAME)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise _Failed(ExportVerificationFailure.MANIFEST_INCONSISTENT, f"run records do not parse: {exc}") from exc


def _check_manifest_consistency(run_manifest: dict, export_manifest: dict) -> None:
    fail = ExportVerificationFailure.MANIFEST_INCONSISTENT
    runtime = run_manifest.get("runtime")
    if not isinstance(runtime, dict) or runtime.get("status") != "completed":
        raise _Failed(fail, "run manifest does not record a completed run")
    best_export = runtime.get("best_artifact_export") or {}
    if best_export.get("status") != "completed":
        raise _Failed(fail, "run manifest does not record a completed best-artifact export")
    tree = ((best_export.get("paths") or {}).get("best_workspace") or {}).get("tree_hash")
    if tree != export_manifest["best_workspace_tree_hash"]:
        raise _Failed(fail, "run manifest best_workspace tree hash differs from the export")
    try:
        metric = _primary_metric(run_manifest)
    except ValueError as exc:
        raise _Failed(fail, str(exc)) from exc
    if metric != export_manifest["primary_metric"]:
        raise _Failed(fail, f"primary metric {metric!r} differs from the export's")
    problem_name = (run_manifest.get("config") or {}).get("problem_name")
    if problem_name != export_manifest.get("problem_name"):
        raise _Failed(fail, "run manifest problem_name differs from the export's")


def _check_lineage(history: list[dict], export_manifest: dict, files: dict[str, str]) -> dict[str, dict]:
    fail = ExportVerificationFailure.LINEAGE_INCONSISTENT
    rows_by_id: dict[str, dict] = {}
    for row in history:
        program_id = row.get("id")
        if not isinstance(program_id, str):
            raise _Failed(fail, "history row without a string id")
        if program_id in rows_by_id:
            raise _Failed(fail, f"duplicate history id {program_id!r}")
        rows_by_id[program_id] = row
    best_id = export_manifest["best_program_id"]
    try:
        chain = _lineage(rows_by_id, best_id)
        best_files, best_primary = _row_files(rows_by_id[best_id])
        _seed_index(rows_by_id[chain[0]])
    except ValueError as exc:
        raise _Failed(fail, str(exc)) from exc
    if chain != export_manifest["lineage"]:
        raise _Failed(fail, f"history lineage {chain} differs from the export's")
    if chain[0] != export_manifest["seed"]["program_id"]:
        raise _Failed(fail, "lineage root is not the export's seed program")
    for parent, child in zip(chain, chain[1:]):
        recorded = rows_by_id[child].get("lineage")
        if isinstance(recorded, list) and recorded and recorded[-1] != parent:
            raise _Failed(fail, f"program {child!r} records a different parent lineage")
        parent_gen, child_gen = rows_by_id[parent].get("generation"), rows_by_id[child].get("generation")
        if not (isinstance(parent_gen, int) and isinstance(child_gen, int) and parent_gen < child_gen):
            raise _Failed(fail, f"generation does not increase from {parent!r} to {child!r}")
    if best_files != files or best_primary != export_manifest["primary_file"]:
        raise _Failed(fail, "history files for the best program differ from the exported workspace")
    metric = export_manifest["primary_metric"]
    recorded_score = _finite((rows_by_id[best_id].get("metrics") or {}).get(metric))
    if recorded_score != export_manifest["claimed_score"]:
        raise _Failed(fail, "history score for the best program differs from the export's claim")
    return rows_by_id


def _check_validator_boundary(
    export_path: Path,
    problem_dir: Path,
    run_manifest: dict,
    history: list[dict],
    export_manifest: dict,
) -> dict:
    """Recompute the validator-boundary binding from the copied run records."""
    from libreevolve.core.export_validator_boundary import (
        ValidatorBoundaryBindingError,
        compute_validator_boundary_binding,
        problem_validator_sha256,
        require_matching_binding,
    )

    fail = ExportVerificationFailure.VALIDATOR_BOUNDARY_MISMATCH
    recorded = export_manifest.get(VALIDATOR_BOUNDARY_BINDING_FIELD)
    if not isinstance(recorded, dict):
        raise _Failed(fail, "validator_boundary_binding_mismatch: export manifest has no binding")
    try:
        computed = compute_validator_boundary_binding(
            export_path / RUN_RECORDS_DIR,
            run_manifest,
            history,
            export_manifest["best_program_id"],
        )
        require_matching_binding(recorded, computed)
        best_export = (run_manifest.get("runtime") or {}).get("best_artifact_export") or {}
        if VALIDATOR_BOUNDARY_BINDING_FIELD in best_export:
            require_matching_binding(best_export[VALIDATOR_BOUNDARY_BINDING_FIELD], computed)
        validator_sha256 = problem_validator_sha256(problem_dir, computed.get("validator"))
    except ValidatorBoundaryBindingError as exc:
        raise _Failed(fail, str(exc)) from exc
    return {
        "verified": True,
        "schema": computed["schema"],
        "validator_execution_policy_sha256": computed["validator_execution_policy_sha256"],
        "evaluator_bundle_sha256": computed["evaluator_bundle_sha256"],
        "problem_validator_sha256": validator_sha256,
        "problem_validator_checked": validator_sha256 is not None,
    }


def _check_seed(
    problem_dir: Path,
    rows_by_id: dict[str, dict],
    export_manifest: dict,
    expected_seed_sha256: str | None,
) -> dict:
    fail = ExportVerificationFailure.SEED_DIGEST_MISMATCH
    seed = export_manifest["seed"]
    try:
        seed_files, seed_primary = _row_files(rows_by_id[seed["program_id"]])
        recorded = _canonical_workspace_sha256(seed_files, seed_primary)
    except ValueError as exc:
        raise _Failed(fail, f"seed program in history is unreadable: {exc}") from exc
    if recorded != seed["workspace_sha256"]:
        raise _Failed(fail, "seed history record differs from the export's seed digest")
    from libreevolve.problems.abstractions import problem_seed_workspace, workspace_sha256
    from libreevolve.problems.loader import SeedDigestError, load_problem

    try:
        problem = load_problem(problem_dir)
        current = workspace_sha256(problem_seed_workspace(problem, seed["seed_index"]))
    except SeedDigestError as exc:
        raise _Failed(fail, f"problem seed policy rejected the seed: {exc.code}") from exc
    except (OSError, ValueError) as exc:
        raise _Failed(fail, f"cannot recompute the problem seed digest: {exc}") from exc
    if current != recorded:
        raise _Failed(fail, "the problem directory's seed no longer matches the run's seed")
    if expected_seed_sha256 is not None and expected_seed_sha256 != current:
        raise _Failed(fail, "seed digest differs from the expected pinned digest")
    return {
        "program_id": seed["program_id"],
        "seed_index": seed["seed_index"],
        "workspace_sha256": current,
        "expected_sha256_checked": expected_seed_sha256 is not None,
    }


def _check_reference(
    export_path: Path,
    reference_root: str | os.PathLike[str],
    verifier: str,
    entrypoint: str,
    files: dict[str, str],
    primary_file: str,
    expected_reference_digest: str | None,
    receipt: dict,
):
    from libreevolve.core.candidate import CandidateWorkspace
    from libreevolve.core.reference_verifier import (
        ReferenceBundleError,
        pin_reference_bundle,
        run_reference_verification,
    )

    try:
        pin = pin_reference_bundle(reference_root, verifier)
    except ReferenceBundleError as exc:
        raise _Failed(
            ExportVerificationFailure.REFERENCE_REJECTED, f"{exc.reason}: {exc}"
        ) from exc
    except OSError as exc:
        raise _Failed(ExportVerificationFailure.REFERENCE_REJECTED, f"reference_missing: {exc}") from exc
    if expected_reference_digest is not None and pin.digest != expected_reference_digest:
        raise _Failed(
            ExportVerificationFailure.REFERENCE_PIN_MISMATCH,
            "reference bundle digest differs from the expected pin",
        )
    result = run_reference_verification(
        CandidateWorkspace(dict(files), primary_file),
        pin,
        entrypoint=entrypoint,
        forbidden_roots=[export_path],
    )
    record = result.to_dict()
    record.pop("integrity_checks", None)
    record["pin_digest"] = pin.digest
    record["expected_pin_checked"] = expected_reference_digest is not None
    receipt["reference"] = record
    if result.status != "completed":
        raise _Failed(
            ExportVerificationFailure.REFERENCE_REJECTED, f"{result.reason}: {result.detail}"
        )
    if not result.passed:
        raise _Failed(ExportVerificationFailure.REFERENCE_INVALID, "reference verifier marked the export invalid")
    return result


# --------------------------------------------------------------------------
# Command line (a ``tools/`` or ``python -m`` entry; not wired into cli.py)


def _write_json_atomic(path: Path, payload: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m libreevolve.export_verification")
    sub = parser.add_subparsers(dest="command", required=True)
    export = sub.add_parser("export", help="Export a completed run's best artifact.")
    export.add_argument("run_dir", type=Path)
    export.add_argument("destination", type=Path)
    verify = sub.add_parser("verify", help="Independently verify an export.")
    verify.add_argument("--export", dest="export_dir", type=Path, required=True)
    verify.add_argument("--problem", dest="problem_dir", type=Path, required=True)
    verify.add_argument("--reference", dest="reference_root", type=Path, required=True)
    verify.add_argument("--verifier", default="verify.py")
    verify.add_argument("--entrypoint", required=True)
    verify.add_argument("--expect-reference-digest", default=None)
    verify.add_argument("--expect-seed-sha256", default=None)
    verify.add_argument("--receipt", type=Path, required=True, help="New receipt JSON path.")
    args = parser.parse_args(argv)
    if args.command == "export":
        try:
            result = export_best_artifact(args.run_dir, args.destination)
        except ExportError as exc:
            print(f"export failed [{exc.reason}]: {exc}", file=sys.stderr)
            return 1
        print(json.dumps({"export": str(result.destination), "best_program_id": result.manifest["best_program_id"]}))
        return 0
    if args.receipt.exists():
        print("receipt path already exists", file=sys.stderr)
        return 2
    receipt = verify_export(
        args.export_dir,
        args.problem_dir,
        args.reference_root,
        entrypoint=args.entrypoint,
        verifier=args.verifier,
        expected_reference_digest=args.expect_reference_digest,
        expected_seed_sha256=args.expect_seed_sha256,
    )
    _write_json_atomic(args.receipt, receipt)
    print(json.dumps({"status": receipt["status"], "reason": receipt["reason"]}))
    return 0 if receipt["status"] == "passed" else 1


if __name__ == "__main__":  # pragma: no cover - exercised through subprocess tests
    raise SystemExit(main())
