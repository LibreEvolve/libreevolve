"""Read-only proposal diagnostics for saved engineering-preview runs.

The denominator is distinct non-seed attempts, not calls, retries or archive
visits. Acceptance means recorded admission, not eligibility or final retention.
Distance counts editable paths added, removed or changed versus the original
seed. It does not measure functional novelty or improvement in fitness.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from libreevolve.core.evidence_partition import count_held_out_labels
from libreevolve.core.jsonl import iter_strict_jsonl_objects
from libreevolve.population.failure_memory import classify_failure_category, record_has_held_out_label
from libreevolve.population.program import validate_program_identity


SCHEMA = "libreevolve.proposal_lifecycle_report.v1"
_OUTCOMES = ("diff_invalid", "syntax_error", "timeout", "runtime", "invariant",
             "accepted", "not_admitted", "other")
_RUNNER_OUTCOMES: dict[str, str] = {
    "candidate_runner_timeout": "timeout",
    "candidate_build_timeout": "timeout",
    "candidate_toolchain_probe_timeout": "timeout",
    "candidate_runner_run_failed": "runtime",
}


@dataclass
class _Summary:
    counts: Counter[str] = field(default_factory=Counter)
    measured: int = 0
    changed: int = 0
    paths: int = 0

    def add(self, outcome: str, distance: int | None) -> None:
        self.counts[outcome] += 1
        if distance is not None:
            self.measured += 1
            self.changed += int(distance > 0)
            self.paths += distance

    def report(self) -> dict[str, Any]:
        total = self.counts.total()
        return {
            "proposals": total,
            "counts": {key: self.counts[key] for key in _OUTCOMES},
            "rates": {key: self.counts[key] / total if total else None for key in _OUTCOMES},
            "distance_beyond_seed": {
                "measured": self.measured,
                "changed": self.changed,
                "mean_changed_files": self.paths / self.measured if self.measured else None,
            },
        }


def _files(row: dict) -> dict[str, str] | None:
    files = row.get("files")
    if files is None and isinstance(row.get("code"), str):
        files = {row.get("primary_file", "main.py"): row["code"]}
    if files is not None and (not isinstance(files, dict) or not all(
        isinstance(path, str) and isinstance(text, str) for path, text in files.items()
    )):
        raise ValueError("invalid history workspace")
    return files


def _object(row: dict, key: str) -> dict:
    value = row.get(key, {})
    if not isinstance(value, dict):
        raise ValueError(f"invalid {key} record")
    return value


def _backend_index(record: dict) -> int | None:
    slot = record.get("backend_idx")
    if slot is not None and (type(slot) is not int or slot < 0):
        raise ValueError("invalid backend index")
    return slot


def _proposal_backend(meta: dict, failure: dict) -> int | None:
    llm = _object(failure, "llm")
    slot = _backend_index(meta)
    if slot is None:
        slot = _backend_index(llm)
    if slot is not None:
        return slot

    # Use the proposal's call span, not failure_call: generation can fail
    # before recording a new call, leaving the previous proposal's last call.
    calls = llm.get("calls", [])
    if not isinstance(calls, list) or not all(isinstance(call, dict) for call in calls):
        raise ValueError("invalid llm calls")
    if llm.get("calls_truncated") or llm.get("call_count", len(calls)) != len(calls):
        return None
    slots = {_backend_index(call) for call in calls if call.get("role") == "mutation"}
    return slots.pop() if len(slots) == 1 else None


def _outcome(evaluation: dict, admission: dict, failure: dict) -> str:
    error = evaluation.get("error") or failure.get("error")
    diff = failure.get("diff_error")
    stages = evaluation.get("stages", [])
    if not isinstance(stages, list) or not all(isinstance(s, dict) for s in stages):
        raise ValueError("invalid evaluation stages")
    if admission.get("admitted") is True:
        if failure or evaluation.get("is_valid") is False:
            raise ValueError("admitted proposal conflicts with failure evidence")
        return "accepted"
    if diff == "llm_mutation_failed" or error == "llm_mutation_failed":
        return "other"
    if diff or error == "diff_invalid" or any(
        stage.get("name") == "diff" and stage.get("passed") is False for stage in stages
    ):
        return "diff_invalid"
    if evaluation.get("is_valid") is True and admission.get("admitted") is False:
        return "not_admitted"
    if error in ("syntax_error", "timeout", "runtime", "invariant"):
        return error
    if error in ("constraint_violation", "domain_invalid", "invariant_violation"):
        return "invariant"
    if error == "malformed_metrics":
        # The embedded evaluator wraps both exceptions and invalid return values.
        diagnostic = _object(_object(evaluation, "metadata"), "malformed_metrics")
        return "runtime" if diagnostic.get("reason") == "evaluate_raised" else "other"
    # Native runner failures can have empty stderr and only a structured stage code.
    codes = [error]
    codes.extend(stage.get("error") for stage in stages if stage.get("passed") is not True)
    for code in codes:
        if isinstance(code, str) and code in _RUNNER_OUTCOMES:
            return _RUNNER_OUTCOMES[code]
    category = classify_failure_category({"error": error, "evaluation": evaluation})
    if category == "compile":
        return "syntax_error"
    if category in ("timeout", "invariant", "runtime"):
        return category
    if error in ("subprocess_error", "runtime_error", "candidate_evaluate_error"):
        return "runtime"
    return "other"


def build_proposal_lifecycle_report(run_dir: str | Path) -> dict[str, Any]:
    """Join native JSONL streams by program ID, without executing saved code.

    History is in append order (parents before children). Missing parents or
    workspaces leave distance unmeasured, as do diff failures whose saved code
    can be the unmodified parent. A failure-only attempt still counts. Explicit
    candidate_family labels override the default family of a common root seed.
    """
    root = Path(run_dir)
    failures: dict[str, dict] = {}
    failure_path = root / "failure_history.jsonl"
    if failure_path.exists():
        for failure in iter_strict_jsonl_objects(failure_path):
            validate_program_identity(failure.get("program_id"), failure.get("parent_id"))
            pid = failure["program_id"]
            if pid in failures:
                raise ValueError("duplicate failure program id")
            failures[pid] = failure

    overall = _Summary()
    groups: dict[str, dict[str, _Summary]] = {
        name: defaultdict(_Summary) for name in ("candidate_family", "mutation_mode", "backend")
    }
    seeds: dict[str, dict[str, str] | None] = {}
    roots: dict[str, str | None] = {}

    def observe(row: dict, failure: dict, seed: str | None) -> None:
        meta = _object(row, "metadata")
        evaluation = _object(row, "evaluation") or _object(failure, "evaluation")
        family = meta.get("candidate_family") or failure.get("candidate_family")
        mode = meta.get("mutation_mode") or failure.get("mutation_mode")
        partitions = (row.get("partition"), meta.get("partition"), failure.get("partition"))
        if (record_has_held_out_label(failure)
                or count_held_out_labels((partitions, family, mode, seed, evaluation))):
            return
        for label in (family, mode):
            if label is not None:
                validate_program_identity(label)
        slot = _proposal_backend(meta, failure)
        admission = _object(meta, "archive_admission") or _object(failure, "archive_admission")
        outcome = _outcome(evaluation, admission, failure)
        distance = None
        original = seeds.get(seed) if seed is not None else None
        files = _files(row)
        if original is not None and files is not None and outcome != "diff_invalid":
            distance = sum(original.get(p) != files.get(p) for p in original.keys() | files.keys())
        overall.add(outcome, distance)
        family_key = family or (f"seed:{seed}" if seed else "unknown")
        backend_key = str(slot) if slot is not None else "unknown"
        groups["candidate_family"][family_key].add(outcome, distance)
        groups["mutation_mode"][mode or "unknown"].add(outcome, distance)
        groups["backend"][backend_key].add(outcome, distance)

    for row in iter_strict_jsonl_objects(root / "history.jsonl"):
        parent = row.get("parent_id")
        validate_program_identity(row.get("id"), parent)
        pid = row["id"]
        if pid in roots:
            raise ValueError("duplicate history program id")
        meta = _object(row, "metadata")
        failure = failures.pop(pid, _object(meta, "failure_record"))
        if failure.get("program_id", pid) != pid or failure.get("parent_id", parent) != parent:
            raise ValueError("failure identity conflicts with history")
        if parent is None and meta.get("candidate_type") != "generated":
            roots[pid] = pid
            seeds[pid] = _files(row)
            continue
        roots[pid] = roots.get(parent)
        observe(row, failure, roots[pid])

    for failure in failures.values():
        if failure.get("record_type") != "seed":
            observe({}, failure, roots.get(failure.get("parent_id")))

    return {
        "schema": SCHEMA,
        "overall": overall.report(),
        **{f"by_{name}": {key: stats.report() for key, stats in sorted(values.items())}
           for name, values in groups.items()},
    }
