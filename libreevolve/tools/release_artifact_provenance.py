from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
import subprocess

from libreevolve.tools.git_identity_capture import (
    GitIdentityCaptureError, _capture, capture_git_identity,
)
from libreevolve.core.path_utils import is_path_link
from pathlib import Path
from typing import Any


RELEASE_ARTIFACT_PROVENANCE_SCHEMA = "libreevolve.release_artifact_provenance.v1"


def collect_release_artifact_provenance(
    root: str | Path = ".",
    dist_dir: str | Path | None = None,
) -> dict[str, Any]:
    project_root = Path(root).resolve()
    artifact_dir = project_root / "dist" if dist_dir is None else Path(dist_dir)
    if not artifact_dir.is_absolute():
        artifact_dir = project_root / artifact_dir
    artifact_dir = artifact_dir.resolve()
    artifacts = [
        _artifact_record(path)
        for path in sorted(
            [
                *artifact_dir.glob("*.whl"),
                *artifact_dir.glob("*.tar.gz"),
            ]
        )
    ]
    source_files = [
        Path("pyproject.toml"),
        Path("MANIFEST.in"),
        Path(".github/workflows/tests.yml"),
    ]
    source_hashes = {
        path.as_posix(): _file_hash(project_root / path)
        for path in source_files
        if (project_root / path).is_file()
    }
    try:
        git_commit = capture_git_identity(project_root)
    except GitIdentityCaptureError as exc:
        raise ValueError(f"Unable to determine Git identity: {exc}") from None
    tracked_status = _tracked_status(project_root)

    return {
        "schema": RELEASE_ARTIFACT_PROVENANCE_SCHEMA,
        "dist_dir": _relative_or_absolute(artifact_dir, project_root),
        "artifact_count": len(artifacts),
        "artifacts": artifacts,
        "source": {
            "git_commit": git_commit,
            "tracked_files_dirty": bool(tracked_status),
            "source_file_sha256": source_hashes,
        },
    }


def validate_release_artifact_provenance(record: object) -> list[str]:
    if not isinstance(record, dict):
        return ["record must be a JSON object"]
    issues: list[str] = []
    if record.get("schema") != RELEASE_ARTIFACT_PROVENANCE_SCHEMA:
        issues.append("invalid schema")
    artifacts = record.get("artifacts")
    if not isinstance(artifacts, list):
        issues.append("artifacts must be a list")
        artifacts = []
    if record.get("artifact_count") != len(artifacts):
        issues.append("artifact_count must match artifacts length")
    kinds = set()
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            issues.append("artifact entries must be objects")
            continue
        kinds.add(artifact.get("kind"))
        if not isinstance(artifact.get("filename"), str) or not artifact["filename"]:
            issues.append("artifact filename must be a non-empty string")
        if artifact.get("kind") not in {"wheel", "sdist"}:
            issues.append("artifact kind must be wheel or sdist")
        if not isinstance(artifact.get("size_bytes"), int) or artifact["size_bytes"] <= 0:
            issues.append("artifact size_bytes must be positive")
        digest = artifact.get("sha256")
        if not isinstance(digest, str) or len(digest) != 64:
            issues.append("artifact sha256 must be a hex digest")
    if not {"wheel", "sdist"}.issubset(kinds):
        issues.append("provenance must include at least one wheel and one sdist")
    source = record.get("source")
    if not isinstance(source, dict):
        issues.append("source must be an object")
    else:
        hashes = source.get("source_file_sha256")
        if not isinstance(hashes, dict):
            issues.append("source.source_file_sha256 must be an object")
        else:
            for required in ("pyproject.toml", "MANIFEST.in"):
                digest = hashes.get(required)
                if not isinstance(digest, str) or len(digest) != 64:
                    issues.append(f"source hash missing for {required}")
    return issues


def write_release_artifact_provenance(
    output: str | Path,
    root: str | Path = ".",
    dist_dir: str | Path | None = None,
) -> dict[str, Any]:
    record = collect_release_artifact_provenance(root=root, dist_dir=dist_dir)
    issues = validate_release_artifact_provenance(record)
    if issues:
        raise ValueError("; ".join(issues))
    output_path = Path(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return record



RUN_OUTPUT_ATTESTATION_SCHEMA = "libreevolve.run_output_attestation.v1"


def _run_path_valid(value: object) -> bool:
    if not isinstance(value, str) or not value or "\x00" in value:
        return False
    if any(part in ("", ".", "..") for part in value.split("/")):
        return False
    try:
        # POSIX undecodable filename bytes use Python's surrogateescape encoding.
        value.encode("utf-8", errors="surrogateescape")
    except UnicodeEncodeError:
        return False
    return True


def _run_aggregate(files: list[dict[str, Any]]) -> str:
    # Canonical JSON binds the complete ordered list, including paths and sizes.
    encoded = json.dumps(files, ensure_ascii=True, sort_keys=True,
                         separators=(",", ":")).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def collect_run_output_attestation(root: str | Path) -> dict[str, Any]:
    """Inventory a completed, unchanged run; file bytes are never normalized."""
    root_path = Path(root)
    try:
        if is_path_link(root_path) or not root_path.is_dir():
            raise ValueError("Run root must be a directory without links")
        paths = []
        walk_root = os.fsencode(root_path) if os.name == "posix" else str(root_path)
        for directory, dirs, names in os.walk(walk_root, followlinks=False,
                                               onerror=lambda _: _run_io_error()):
            for name in dirs + names:
                path = os.path.join(directory, name)
                info = os.lstat(path)
                if stat.S_ISLNK(info.st_mode) or (
                    os.name != "posix" and is_path_link(Path(path))
                ):
                    raise ValueError("Run contains a link")
                if stat.S_ISDIR(info.st_mode):
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("Run contains a link or non-regular file")
                if os.name == "posix":
                    # os.path.relpath can recode bytes under a legacy locale.
                    prefix = walk_root.rstrip(b"/") + b"/"
                    relative = path[len(prefix):].decode("utf-8", "surrogateescape")
                else:
                    relative = Path(os.path.relpath(path, walk_root)).as_posix()
                if not _run_path_valid(relative):
                    raise ValueError("Run contains an invalid path")
                paths.append((relative, path))
        files = []
        for relative, path in sorted(paths):
            digest = hashlib.sha256()
            size = 0
            with open(path, "rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("Run contains a link or non-regular file")
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    size += len(chunk)
                    digest.update(chunk)
            files.append({"path": relative, "size_bytes": size, "sha256": digest.hexdigest()})
        return {"schema": RUN_OUTPUT_ATTESTATION_SCHEMA, "files": files,
                "aggregate_sha256": _run_aggregate(files)}
    except (OSError, UnicodeError, RecursionError):
        raise ValueError("Unable to inventory run files") from None


def _run_io_error() -> None:
    raise ValueError("Unable to inventory run files")


def _receipt_outside_run(root: str | Path, receipt: str | Path) -> None:
    try:
        run_path = Path(root).resolve()
        receipt_path = Path(receipt).resolve()
        # A case-insensitive filesystem can preserve different spellings on resolve.
        if receipt_path.is_relative_to(run_path) or any(
            parent.samefile(run_path) for parent in receipt_path.parents
        ):
            raise ValueError("Receipt must be outside the run directory")
    except (OSError, RuntimeError):
        raise ValueError("Unable to locate receipt") from None


def write_run_output_attestation(root: str | Path, output: str | Path) -> dict[str, Any]:
    """Write a receipt outside the run, after completing the inventory."""
    _receipt_outside_run(root, output)
    record = collect_run_output_attestation(root)
    try:
        with Path(output).open("x", encoding="utf-8") as handle:
            handle.write(json.dumps(record, indent=2, sort_keys=True) + "\n")
    except (OSError, UnicodeError):
        raise ValueError("Unable to write receipt") from None
    return record


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate receipt key")
        result[key] = value
    return result


def _valid_run_receipt(record: object) -> bool:
    if not isinstance(record, dict) or set(record) != {"schema", "files", "aggregate_sha256"}:
        return False
    if record["schema"] != RUN_OUTPUT_ATTESTATION_SCHEMA or not isinstance(record["files"], list):
        return False
    def digest_valid(value: object) -> bool:
        return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None
    if not digest_valid(record["aggregate_sha256"]):
        return False
    previous = ""
    for entry in record["files"]:
        if not isinstance(entry, dict) or set(entry) != {"path", "size_bytes", "sha256"}:
            return False
        path = entry["path"]
        if not _run_path_valid(path) or path <= previous:
            return False
        if type(entry["size_bytes"]) is not int or entry["size_bytes"] < 0:
            return False
        if not digest_valid(entry["sha256"]):
            return False
        previous = path
    return record["aggregate_sha256"] == _run_aggregate(record["files"])


def verify_run_output_attestation(root: str | Path, receipt: str | Path) -> list[str]:
    """Compare a run to a trusted receipt; an empty list means it matches."""
    try:
        _receipt_outside_run(root, receipt)
        receipt_path = Path(receipt)
        if not receipt_path.is_file():
            return ["Unable to verify run receipt"]
        record = json.loads(receipt_path.read_text(encoding="utf-8"),
                            object_pairs_hook=_unique_json_object)
        if not _valid_run_receipt(record):
            return ["Invalid run receipt"]
        current = collect_run_output_attestation(root)
        return [] if current == record else ["Run inventory does not match receipt"]
    except (ValueError, OSError, UnicodeError, RecursionError):
        return ["Unable to verify run receipt"]


class _RunArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse's message may contain arbitrary arguments, including paths.
        self.exit(2, "Invalid run command arguments\n")


def _run_attestation_main(argv: list[str]) -> int:
    parser = _RunArgumentParser(description="Inventory or verify a completed run offline.")
    parser.add_argument("action", choices=("run-inventory", "run-verify"))
    parser.add_argument("root", help="Completed run directory")
    parser.add_argument("receipt", help="Receipt path outside the run directory")
    args = parser.parse_args(argv)
    # Python has already decoded argv. With codecs such as Big5, distinct
    # byte paths can now be identical, so re-encoding either operand is unsafe.
    if os.name == "posix" and (
        sys.getfilesystemencoding() not in {"utf-8", "ascii"}
        or sys.getfilesystemencodeerrors() != "surrogateescape"
    ):
        parser.exit(2, "Run paths require UTF-8 or ASCII on POSIX. Use python -X utf8.\n")
    if args.action == "run-inventory":
        try:
            write_run_output_attestation(args.root, args.receipt)
        except ValueError as exc:
            parser.exit(2, f"{exc}\n")
        print("Run receipt written")
        return 0
    issues = verify_run_output_attestation(args.root, args.receipt)
    if issues:
        print(issues[0], file=sys.stderr)
        return 1
    print("Run receipt verified")
    return 0

def main(argv: list[str] | None = None) -> int:
    args_list = sys.argv[1:] if argv is None else argv
    if args_list and args_list[0] in ("run-inventory", "run-verify"):
        return _run_attestation_main(args_list)
    parser = argparse.ArgumentParser(description="Write release artifact provenance JSON.")
    parser.add_argument("--root", default=".", help="Project root.")
    parser.add_argument("--dist", default=None, help="Distribution artifact directory.")
    parser.add_argument(
        "--output",
        default="dist/release_artifact_provenance.json",
        help="Output JSON path.",
    )
    args = parser.parse_args(args_list)
    try:
        record = write_release_artifact_provenance(
            output=Path(args.root) / args.output,
            root=args.root,
            dist_dir=args.dist,
        )
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(record, indent=2, sort_keys=True))
    return 0


def _artifact_record(path: Path) -> dict[str, Any]:
    return {
        "filename": path.name,
        "kind": "sdist" if path.name.endswith(".tar.gz") else "wheel",
        "size_bytes": path.stat().st_size,
        "sha256": _file_hash(path),
    }


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tracked_status(root: Path) -> bytes:
    """Capture the fixed tracked-status command completely, without exposing paths."""
    try:
        process = subprocess.Popen(
            ["git", "status", "--porcelain", "--untracked-files=no"],
            cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, start_new_session=(os.name == "posix"),
        )
    except OSError:
        raise ValueError("Unable to start Git status") from None
    try:
        return _capture(process, limit=1_000_000, timeout=5.0)
    except GitIdentityCaptureError as exc:
        raise ValueError("Unable to determine tracked source status with Git: " + str(exc)) from None


def _relative_or_absolute(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


if __name__ == "__main__":
    raise SystemExit(main())
