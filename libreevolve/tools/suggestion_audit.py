"""Read-only selection of saved workspaces for a future independent audit.

The groups reflect recorded admission decisions, not a fresh correctness verdict.
Failure rows contain redacted diagnostics and are never replayed as workspaces.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import random

from libreevolve.core.candidate import CandidateWorkspace, workspace_file_digests
from libreevolve.core.database import _program_from_history_record, load_failure_history_records
from libreevolve.core.jsonl import iter_strict_jsonl_objects
from libreevolve.problems.abstractions import workspace_sha256


@dataclass(frozen=True)
class AuditCandidate:
    program_id: str
    workspace: CandidateWorkspace = field(repr=False, compare=False)


@dataclass(frozen=True)
class AuditSample:
    admitted: tuple[AuditCandidate, ...]
    rejected: tuple[AuditCandidate, ...]
    coverage: dict[str, int]


def _decision(record: dict, pid: str) -> tuple[bool, str, bool] | None:
    if record is None:
        return None
    if not isinstance(record, dict) or record.get("program_id") != pid:
        raise ValueError("inconsistent admission identity")
    admitted, reason, valid = (record.get("admitted"), record.get("reason"),
                                record.get("evaluation_is_valid"))
    if not isinstance(admitted, bool) or not isinstance(valid, bool) or not isinstance(reason, str) or not reason:
        raise ValueError("invalid admission decision")
    if admitted and (not valid or reason in {"invalid_evaluation", "below_threshold", "non_finite_fitness", "invalid_fitness_type"}):
        raise ValueError("contradictory admission decision")
    if (reason == "invalid_evaluation") != (not valid):
        raise ValueError("contradictory evaluator decision")
    return admitted, reason, valid


def _check_digest(record: dict, workspace: CandidateWorkspace) -> None:
    metadata = record.get("metadata", {})
    evaluation = record.get("evaluation", {})
    containers = [metadata, evaluation.get("metadata", {}) if isinstance(evaluation, dict) else {}]
    for container in containers:
        if not isinstance(container, dict):
            continue
        cache = container.get("evaluation_cache")
        if isinstance(cache, dict) and "workspace_sha256" in cache:
            if cache["workspace_sha256"] != workspace_sha256(workspace):
                raise ValueError("workspace digest mismatch")


def sample_run(run_dir: str | Path, *, k: int, seed: int) -> AuditSample:
    """Select up to ``k`` workspaces per group using private seeded randomness.

    Counts are unique identities except for the explicitly named record counts
    and overlaps. Missing snapshots and unclassified records are excluded.
    Inconsistent records abort the entire read without modifying the run.
    """
    if isinstance(k, bool) or not isinstance(k, int) or k < 0:
        raise ValueError("k must be a non-negative integer")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an integer")
    root = Path(run_dir)
    history_path = root / "history.jsonl"
    failure_path = root / "failure_history.jsonl"
    if not history_path.exists() and not failure_path.exists():
        raise ValueError("run has no history streams")
    history = (list(iter_strict_jsonl_objects(history_path, stream_name="history.jsonl"))
               if history_path.exists() else [])
    failures = load_failure_history_records(failure_path) if failure_path.exists() else []
    indexed = {}
    for index, row in enumerate(history, 1):
        program = _program_from_history_record(row, line_label=str(index))
        if program.id in indexed:
            raise ValueError("duplicate history identity")
        indexed[program.id] = (row, program)
    failure_index = {row["program_id"]: row for row in failures}
    coverage = {key: 0 for key in ("history_records", "failure_records", "overlapping_records", "admitted", "rejected", "archive_competition", "generation_failure", "missing_workspace", "unclassified", "sampled_admitted", "sampled_rejected")}
    coverage["history_records"] = len(history)
    coverage["failure_records"] = len(failures)
    coverage["overlapping_records"] = len(indexed.keys() & failure_index.keys())
    groups: dict[str, list[AuditCandidate]] = {"admitted": [], "rejected": []}
    for pid in sorted(indexed.keys() | failure_index.keys()):
        pair = indexed.get(pid)
        failure = failure_index.get(pid)
        row, program = pair if pair else (None, None)
        h_decision = _decision(row.get("metadata", {}).get("archive_admission"), pid) if row else None
        f_decision = _decision(failure.get("archive_admission"), pid) if failure else None
        if pair and failure:
            if program.parent_id != failure.get("parent_id") or program.generation != failure.get("generation"):
                raise ValueError("conflicting program identity")
            if (h_decision != f_decision or
                row.get("metadata", {}).get("archive_admission") != failure.get("archive_admission")):
                raise ValueError("conflicting admission records")
        decision = h_decision or f_decision
        if failure and decision:
            if failure.get("admission_reason", decision[1]) != decision[1] or failure.get("is_valid", decision[2]) != decision[2]:
                raise ValueError("conflicting failure decision")
        if row and decision:
            saved_valid = program.evaluation.get("is_valid")
            if saved_valid is not None and saved_valid is not decision[2]:
                raise ValueError("conflicting evaluation decision")
        workspace = None
        if row and (bool(row.get("files")) or "code" in row):
            workspace = program.workspace()
            if "code" in row and row["code"] != workspace.code:
                raise ValueError("conflicting workspace snapshot")
            _check_digest(row, workspace)
            seed_record = failure.get("seed_workspace") if failure else None
            if seed_record is not None:
                if not isinstance(seed_record, dict) or not isinstance(seed_record.get("files"), list):
                    raise ValueError("invalid seed workspace evidence")
                digests = workspace_file_digests(workspace)
                entries = seed_record["files"]
                if (seed_record.get("primary_file") != workspace.primary_file
                    or seed_record.get("file_count") != len(workspace.files)
                    or len(entries) != len(workspace.files)):
                    raise ValueError("conflicting seed workspace evidence")
                seen = set()
                for entry in entries:
                    if not isinstance(entry, dict) or entry.get("path") not in workspace.files:
                        raise ValueError("conflicting seed workspace evidence")
                    path = entry["path"]
                    if path in seen or entry.get("sha256") != digests[path]:
                        raise ValueError("conflicting seed workspace digest")
                    seen.add(path)
        if decision is None:
            coverage["generation_failure" if failure else "unclassified"] += 1
            continue
        admitted, reason, _valid = decision
        if not admitted and reason not in {"invalid_evaluation", "below_threshold", "non_finite_fitness", "invalid_fitness_type"}:
            coverage["archive_competition"] += 1
            continue
        if workspace is None:
            coverage["missing_workspace"] += 1
            continue
        group = "admitted" if admitted else "rejected"
        coverage[group] += 1
        groups[group].append(AuditCandidate(pid, workspace))
    rng = random.Random(seed)
    selected = {group: tuple(rng.sample(items, min(k, len(items)))) for group, items in groups.items()}
    for group, items in selected.items():
        coverage["sampled_" + group] = len(items)
    return AuditSample(selected["admitted"], selected["rejected"], coverage)
