from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
from contextlib import contextmanager

from libreevolve.tools.git_identity_capture import (
    GitIdentityCaptureError, _capture, capture_git_identity,
)
from pathlib import Path
from typing import Any, NoReturn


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
        Path("setup.py"),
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
    count = record.get("artifact_count")
    if type(count) is not int or count != len(artifacts):
        issues.append("artifact_count must match artifacts length")
    kinds = set()
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            issues.append("artifact entries must be objects")
            continue
        kind = artifact.get("kind")
        if isinstance(kind, str):
            kinds.add(kind)
        if not isinstance(artifact.get("filename"), str) or not artifact["filename"]:
            issues.append("artifact filename must be a non-empty string")
        if not isinstance(kind, str) or kind not in {"wheel", "sdist"}:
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


def compare_release_artifact_provenance(
    first: object, second: object, source_date_epoch: int,
) -> dict[str, Any]:
    """Compare v1 records; the epoch is the caller's declaration for both builds.

    Records do not capture the build environment. Matching records therefore do
    not establish that the declared epoch was actually used, or that untracked
    inputs and build tools were identical.
    """
    if type(source_date_epoch) is not int or source_date_epoch < 0:
        raise ValueError("SOURCE_DATE_EPOCH must be a non-negative integer")
    inventories = []
    sources = []
    for label, record in (("first", first), ("second", second)):
        if validate_release_artifact_provenance(record):
            raise ValueError(f"{label} provenance is invalid")
        assert isinstance(record, dict)
        source = record["source"]
        commit = source.get("git_commit")
        hashes = source["source_file_sha256"]
        if (not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit)
                or source.get("tracked_files_dirty") is not False
                or any(not isinstance(k, str) or not isinstance(v, str)
                       or not re.fullmatch(r"[0-9a-f]{64}", v) for k, v in hashes.items())):
            raise ValueError(f"{label} source identity is invalid or dirty")
        inventory = {}
        for artifact in record["artifacts"]:
            name = artifact["filename"]
            if (name in (".", "..") or "/" in name or "\\" in name
                    or any(ord(char) < 32 or ord(char) == 127 for char in name)
                    or name in inventory
                    or not re.fullmatch(r"[0-9a-f]{64}", artifact["sha256"])
                    or type(artifact["size_bytes"]) is not int
                    or not name.endswith(".whl" if artifact["kind"] == "wheel" else ".tar.gz")):
                raise ValueError(f"{label} artifact inventory is invalid")
            inventory[name] = artifact
        inventories.append(inventory)
        sources.append((commit, hashes))
    if sources[0] != sources[1]:
        raise ValueError("source identities differ")
    left, right = inventories
    differences = []
    for name in sorted(left.keys() | right.keys()):
        if name not in left:
            differences.append(f"{name}: only in second")
        elif name not in right:
            differences.append(f"{name}: only in first")
        else:
            if left[name]["size_bytes"] != right[name]["size_bytes"]:
                differences.append(f"{name}: size differs")
            if left[name]["sha256"] != right[name]["sha256"]:
                differences.append(f"{name}: sha256 differs")
    return {"match": not differences, "differences": differences}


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write release artifact provenance JSON.")
    parser.add_argument("--root", default=".", help="Project root.")
    parser.add_argument("--dist", default=None, help="Distribution artifact directory.")
    parser.add_argument(
        "--output",
        default="dist/release_artifact_provenance.json",
        help="Output JSON path.",
    )
    parser.add_argument("--compare-dist", help="Compare with a second artifact directory using saved records.")
    parser.add_argument("--source-date-epoch", type=int, help="Epoch declared for both builds.")
    args = parser.parse_args(argv)
    if args.compare_dist is not None:
        try:
            root = Path(args.root)
            first = _load_and_verify_directory(root, args.dist or "dist", args.source_date_epoch)
            second = _load_and_verify_directory(root, args.compare_dist, args.source_date_epoch)
            result = compare_release_artifact_provenance(first, second, args.source_date_epoch)
        except OSError:
            parser.error("Unable to read comparison artifacts or provenance")
        except ValueError as exc:
            parser.error(str(exc))
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result["match"] else 1
    if args.source_date_epoch is not None:
        parser.error("--source-date-epoch requires --compare-dist")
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


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Invalid comparison provenance JSON")
        result[key] = value
    return result


def _reject_json_constant(_token: str) -> NoReturn:
    raise ValueError("Invalid comparison provenance JSON")


def _load_and_verify_directory(root: Path, dist: str, epoch: int) -> dict[str, Any]:
    directory = Path(dist)
    if not directory.is_absolute():
        directory = root / directory
    try:
        with _open_comparison_file(directory / "release_artifact_provenance.json") as handle:
            record = json.loads(handle.read().decode("utf-8"),
                                object_pairs_hook=_unique_json_object,
                                parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        raise ValueError("Invalid comparison provenance JSON") from None
    compare_release_artifact_provenance(record, record, epoch)
    actual = [_comparison_artifact_record(path) for path in sorted(
        [*directory.glob("*.whl"), *directory.glob("*.tar.gz")]
    )]
    fields = ("filename", "kind", "size_bytes", "sha256")
    saved = [tuple(item[field] for field in fields) for item in record["artifacts"]]
    observed = [tuple(item[field] for field in fields) for item in actual]
    if sorted(saved) != sorted(observed):
        raise ValueError("Artifact inventory does not match saved provenance")
    return record


@contextmanager
def _open_comparison_file(path: Path):
    """Open only regular files, without blocking if the path changes to a FIFO."""
    if not stat.S_ISREG(path.stat().st_mode):
        raise OSError("Comparison input is not a regular file")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("Comparison input is not a regular file")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            yield handle
    finally:
        if fd != -1:
            os.close(fd)


def _comparison_artifact_record(path: Path) -> dict[str, Any]:
    with _open_comparison_file(path) as handle:
        size = os.fstat(handle.fileno()).st_size
        digest = hashlib.sha256()
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return {
        "filename": path.name,
        "kind": "sdist" if path.name.endswith(".tar.gz") else "wheel",
        "size_bytes": size,
        "sha256": digest.hexdigest(),
    }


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
