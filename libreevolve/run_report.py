"""Read and cross-check private general-report inputs without executing them."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
import os
from pathlib import Path

from libreevolve.core.best_artifacts import (
    STATIC_WORKSPACE_MANIFEST_NAME,
    require_completed_best_artifact_export,
    writes_best_py,
)
from libreevolve.core.candidate import CandidateWorkspace, workspace_file_digests
from libreevolve.core.jsonl import (
    iter_strict_jsonl_objects, load_strict_json_object, strict_json_loads_object,
)
from libreevolve.export_verification import (
    _export_validator_boundary_binding, _lineage, _seed_index, workspace_tree_hash,
)
from libreevolve.problems.abstractions import workspace_sha256


@dataclass(frozen=True)
class GeneralReportInputs:
    files: dict[str, bytes]
    primary_file: str
    best_program_id: str
    history_record: dict
    seed_record: dict
    seed_index: int
    seed_workspace_sha256: str
    tree_hash: str


def _link(path: Path) -> bool:
    junction = getattr(path, "is_junction", None)
    return path.is_symlink() or bool(junction and junction())


def _workspace(row: dict) -> CandidateWorkspace:
    files, primary = row.get("files"), row.get("primary_file")
    if not isinstance(files, dict) or not files or not isinstance(primary, str) or primary not in files:
        raise ValueError("history workspace is missing its primary")
    return CandidateWorkspace(files, primary,
                              allowed_reserved_paths=frozenset(row.get("allowed_reserved_paths", ())),
                              static_files=row.get("static_files", ()))


def _read_tree(root: Path) -> dict[str, bytes]:
    if _link(root) or not root.is_dir():
        raise ValueError("best workspace is not a plain directory")
    files = {}
    def fail(error):
        raise error
    for current, dirs, names in os.walk(root, onerror=fail):
        for name in dirs + names:
            path = Path(current) / name
            if _link(path):
                raise ValueError("link in best workspace")
            if name in names:
                if not path.is_file():
                    raise ValueError("non-file in best workspace")
                files[path.relative_to(root).as_posix()] = path.read_bytes()
    return files


def read_general_report_inputs(run_dir: str | Path) -> GeneralReportInputs:
    """Return verified saved bytes and lineage; raises on inconsistent inputs.

    This compares saved records, not the current problem directory or fresh
    evaluation results. Callers must pass these checked bytes to evaluation.
    """
    run = Path(run_dir)
    if any(_link(run / name) for name in ("manifest.json", "history.jsonl")):
        raise ValueError("linked run record")
    export = require_completed_best_artifact_export(run)
    try:
        manifest = load_strict_json_object(run / "manifest.json", source="manifest.json")
        if not isinstance(manifest.get("runtime"), dict) or manifest["runtime"].get("status") != "completed":
            raise ValueError("run is not completed")
        history = list(iter_strict_jsonl_objects(run / "history.jsonl", stream_name="history.jsonl"))
        paths = export["paths"]
        record = paths["best_workspace"]
        if (record.get("path") != "best_workspace" or record.get("kind") != "directory"
                or record.get("exists") is not True or record.get("present") is not True
                or record.get("is_symlink") is not False or record.get("is_junction") is not False
                or record.get("tree_hash_status") != "ok"
                or record.get("tree_hash_scope") != "best_workspace_file_paths_and_sha256"):
            raise ValueError("invalid workspace export record")
        files = _read_tree(run / "best_workspace")
        digests = {name: hashlib.sha256(raw).hexdigest() for name, raw in files.items()}
        tree = workspace_tree_hash(digests)
        if tree != record.get("tree_hash") or type(record.get("file_count")) is not int or len(files) != record["file_count"]:
            raise ValueError("best workspace inventory or hash mismatch")
        rows = {}
        for row in history:
            ident = row.get("id")
            if not isinstance(ident, str) or not ident or ident in rows:
                raise ValueError("missing or duplicate history identity")
            rows[ident] = row
        matches = []
        for row in history:
            try:
                workspace = _workspace(row)
                expected = workspace_file_digests(workspace)
                actual = {k: v for k, v in digests.items() if k != STATIC_WORKSPACE_MANIFEST_NAME}
                if expected != actual or row.get("is_valid", True) is False:
                    continue
                if workspace.static_files:
                    sidecar = strict_json_loads_object(files[STATIC_WORKSPACE_MANIFEST_NAME].decode("utf-8"), source="static workspace manifest")
                    expected_static = [{k: v for k, v in item.items() if k != "content_b64"} for item in workspace.static_files]
                    if sidecar.get("schema") != "libreevolve.static_workspace_files.v1" or sidecar.get("static_files") != expected_static:
                        continue
                elif STATIC_WORKSPACE_MANIFEST_NAME in files:
                    continue
                matches.append((row, workspace))
            except (ValueError, TypeError, KeyError):
                continue
        binding = export.get("validator_boundary_binding")
        if binding is not None:
            if not isinstance(binding, dict) or not isinstance(binding.get("best_program_id"), str):
                raise ValueError("invalid selected program binding")
            matches = [item for item in matches if item[0]["id"] == binding["best_program_id"]]
        else:
            def fitness(item):
                value = item[0].get("fitness")
                return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else -math.inf
            if matches:
                best = max(map(fitness, matches))
                matches = [item for item in matches if fitness(item) == best]
        if len(matches) != 1:
            raise ValueError("selected workspace conflicts with history")
        row, workspace = matches[0]
        if binding is not None:
            _export_validator_boundary_binding(run, manifest, history, row, export)
        primary = workspace.primary_file
        best_record = manifest.get("best_program")
        if best_record is not None and (not isinstance(best_record, dict) or ("primary_file" in best_record and best_record["primary_file"] != primary) or ("id" in best_record and best_record["id"] != row["id"])):
            raise ValueError("manifest best program conflicts with history")
        py_record = paths["best.py"]
        py_path = run / "best.py"
        if _link(py_path):
            raise ValueError("linked best.py")
        if writes_best_py(primary):
            raw = py_path.read_bytes()
            if (not py_path.is_file() or py_record.get("path") != "best.py" or py_record.get("kind") != "file" or py_record.get("exists") is not True or py_record.get("present") is not True or py_record.get("is_symlink") is not False or py_record.get("is_junction") is not False or py_record.get("bytes") != len(raw) or py_record.get("sha256") != hashlib.sha256(raw).hexdigest() or raw not in (files[primary], files[primary].replace(b"\n", b"\r\n"))):
                raise ValueError("best.py conflicts with workspace")
        elif py_path.exists() or py_record.get("kind") != "missing" or py_record.get("path") != "best.py":
            raise ValueError("unexpected best.py")
        chain = _lineage(rows, row["id"])
        seed = rows[chain[0]]
        index = _seed_index(seed)
        seed_workspace = _workspace(seed)
        if primary != seed_workspace.primary_file:
            raise ValueError("selected primary conflicts with seed")
        seed_hash = workspace_sha256(seed_workspace)
        sources = (manifest.get("problem") or {}).get("seed_sources")
        if sources is not None:
            if not isinstance(sources, list) or index >= len(sources) or not isinstance(sources[index], dict):
                raise ValueError("seed source missing")
            source = sources[index]
            if source.get("seed_index", index) != index or source.get("primary_file", seed_workspace.primary_file) != seed_workspace.primary_file or source.get("seed_sha256", seed_hash) != seed_hash:
                raise ValueError("seed source conflicts with history")
        return GeneralReportInputs(files, primary, row["id"], row, seed, index, seed_hash, tree)
    except (OSError, KeyError, TypeError, UnicodeError) as exc:
        raise ValueError("unreadable or malformed report inputs") from exc
