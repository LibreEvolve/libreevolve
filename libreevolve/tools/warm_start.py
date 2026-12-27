"""Read clean workspace inputs from local run histories, without evaluating them."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import stat
from collections.abc import Iterable

from libreevolve.core.candidate import (
    CandidateWorkspace,
    find_candidate_path_collision,
    validate_workspace_evolve_blocks,
)
from libreevolve.core.path_utils import is_path_link, linked_existing_ancestor
from libreevolve.population.program import validate_program_identity

MAX_HISTORY_BYTES = 64 * 1024 * 1024
MAX_RECORD_BYTES = 24 * 1024 * 1024


@dataclass(frozen=True)
class WarmStartCandidate:
    """A workspace and its source; historic evaluation is deliberately absent."""

    workspace: CandidateWorkspace
    source_run: str
    source_program_id: str


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _workspace(row: dict) -> CandidateWorkspace:
    files = row.get("files")
    primary = row.get("primary_file", "main.py")
    if files is None:
        code = row.get("code")
        if not isinstance(code, str) or not isinstance(primary, str):
            raise ValueError("missing workspace")
        files = {primary: code}
    if not isinstance(files, dict) or not files:
        raise ValueError("missing workspace files")
    if "code" in row and (not isinstance(primary, str) or row["code"] != files.get(primary)):
        raise ValueError("inconsistent primary code")
    policy = row.get("workspace_path_policy", {})
    if not isinstance(policy, dict):
        raise ValueError("invalid workspace path policy")
    static = row.get("static_files", [])
    if not isinstance(static, list):
        raise ValueError("invalid static files")
    clean_static = []
    for item in static:
        if not isinstance(item, dict) or "source_copy_path" in item or "content_b64" not in item:
            raise ValueError("static file must have embedded content")
        clean_static.append({k: item[k] for k in (
            "path", "kind", "sha256", "bytes", "content_b64", "mutation_policy"
        ) if k in item})
    workspace = CandidateWorkspace(
        files, primary, allowed_reserved_paths=policy.get("allowed_reserved_paths", ()),
        static_files=clean_static,
    )
    paths = [*workspace.files, *(str(item["path"]) for item in workspace.static_files)]
    if find_candidate_path_collision(paths) or validate_workspace_evolve_blocks(workspace.files):
        raise ValueError("invalid workspace paths or evolve blocks")
    return workspace


def load_warm_start_candidates(
    run_dirs: Iterable[str | os.PathLike[str]], top_k: int = 5,
) -> list[WarmStartCandidate]:
    """Select unique historically valid workspaces, highest fitness first.

    Ties use the source run path, program id, then workspace representation.
    Malformed records are ignored. Linked paths, non-regular histories and
    histories exceeding the byte or record limits raise ValueError. Sources
    must be stable while read. Every result needs fresh target evaluation.
    """
    if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k < 1:
        raise ValueError("top_k must be a positive integer")
    ranked = []
    for directory in run_dirs:
        run = Path(directory).absolute()
        history = run / "history.jsonl"
        if is_path_link(run) or linked_existing_ancestor(run) or is_path_link(history):
            raise ValueError("linked run or history path")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(history, flags)
        except OSError as exc:
            raise ValueError("cannot open history") from exc
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_HISTORY_BYTES:
                raise ValueError("history is not a bounded regular file")
            total = 0
            while line := stream.readline(MAX_RECORD_BYTES + 1):
                total += len(line)
                if len(line) > MAX_RECORD_BYTES or total > MAX_HISTORY_BYTES:
                    raise ValueError("history exceeds read limits")
                try:
                    row = json.loads(line, object_pairs_hook=_unique_object)
                    if not isinstance(row, dict):
                        continue
                    score = row.get("fitness")
                    if isinstance(score, bool) or not isinstance(score, (int, float)):
                        continue
                    score = float(score)
                    if not math.isfinite(score) or not isinstance(row.get("evaluation"), dict):
                        continue
                    if row["evaluation"].get("is_valid") is not True:
                        continue
                    program_id = row.get("id")
                    validate_program_identity(program_id)
                    workspace = _workspace(row)
                    key = json.dumps(workspace.to_dict(), sort_keys=True, ensure_ascii=True,
                                     separators=(",", ":"))
                    ranked.append((-score, str(run), program_id, key, workspace))
                except (ValueError, TypeError, OverflowError, UnicodeError, RecursionError):
                    continue
    ranked.sort(key=lambda item: item[:4])
    selected = []
    seen = set()
    for _, run, program_id, key, workspace in ranked:
        if key in seen:
            continue
        seen.add(key)
        selected.append(WarmStartCandidate(workspace, run, program_id))
        if len(selected) == top_k:
            break
    return selected
