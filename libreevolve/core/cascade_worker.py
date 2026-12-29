"""Build and evaluate local cascade jobs for a spawned process worker."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, TypedDict

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import CascadeEvaluator, EvaluationResult
from libreevolve.core.worker_pool import WorkerTask
from libreevolve.problems.loader import load_problem


class CascadeJob(TypedDict):
    """Data carried by ``WorkerTask.payload`` for one cascade evaluation."""

    problem_dir: str
    workspace: dict[str, Any]
    evaluator_options: dict[str, Any]
    diff_error: object


_JOB_FIELDS = {"problem_dir", "workspace", "evaluator_options", "diff_error"}
_PATH_OPTIONS = {"artifact_dir", "stdin_file"}
_LIST_ITEM_TYPES = {
    "stages": dict,
    "validator_env_allowlist": str,
    "artifact_include": str,
    "artifact_exclude": str,
    "data_include": str,
    "data_exclude": str,
    "descriptor_space": dict,
    "candidate_language_runners": dict,
    "candidate_build_systems": dict,
}
_OPTION_TYPES = {
    **dict.fromkeys(_LIST_ITEM_TYPES, (list, type(None))),
    **dict.fromkeys(_PATH_OPTIONS, (str, type(None))),
    "timeout_sec": (int, float),
    "artifact_max_files": (int,),
    "artifact_max_bytes": (int,),
    "artifact_redact_secrets": (bool,),
    "output_max_chars": (int,),
    "stdin_text": (str, type(None)),
    "validator_network_policy": (str,),
    "anti_cheat": (dict, type(None)),
    "descriptor_space": (dict, list, type(None)),
    "execution_boundary": (str, type(None)),
    "external_command_policy": (dict, type(None)),
}


def _copy_plain_value(value: object, field: str) -> Any:
    """Copy JSON-shaped data without coercing types or reordering mappings."""
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if type(value) is list:
        return [_copy_plain_value(item, field) for item in value]
    if type(value) is dict and all(type(key) is str for key in value):
        return {key: _copy_plain_value(item, field) for key, item in value.items()}
    raise ValueError(f"{field} must contain only finite plain data with string keys")


def _snapshot(value: object, field: str) -> Any:
    try:
        return _copy_plain_value(value, field)
    except RecursionError:
        raise ValueError(f"{field} must be acyclic and serializable") from None


def _local_path(value: object, field: str) -> Path:
    if type(value) is not str or not value.strip() or "\x00" in value or "://" in value:
        raise ValueError(f"{field} must be a non-empty local filesystem path")
    return Path(value)


def _copy_options(options: object, *, accept_paths: bool = False) -> dict[str, Any]:
    if type(options) is not dict or any(type(key) is not str for key in options):
        raise ValueError("evaluator_options must be a dictionary with string keys")
    copied: dict[str, Any] = {}
    for name, value in options.items():
        expected = _OPTION_TYPES.get(name)
        if expected is None:
            raise ValueError(f"unsupported evaluator option: {name!r}")
        if name in _PATH_OPTIONS and value is not None:
            if accept_paths and isinstance(value, Path):
                value = str(value)
            _local_path(value, name)
        if type(value) not in expected:
            raise ValueError(f"invalid value type for evaluator option {name!r}")
        if type(value) is list:
            item_type = _LIST_ITEM_TYPES[name]
            if any(type(item) is not item_type for item in value):
                raise ValueError(
                    f"invalid list item type for evaluator option {name!r}"
                )
        copied[name] = _snapshot(value, name)
    return copied


def build_cascade_job(
    problem_dir: str | Path,
    workspace: CandidateWorkspace,
    *,
    evaluator_options: dict[str, Any] | None = None,
    diff_error: object | None = None,
) -> CascadeJob:
    """Snapshot a local job before submitting it to the lease manager.

    Options use the evaluator's declarative constructor settings. Options and
    diff errors use plain JSON-shaped values, with ``Path`` also accepted for
    top-level local path fields. Callbacks, operation context, resource budgets
    and warm pools belong to the caller.
    """
    if isinstance(problem_dir, Path):
        problem_dir = str(problem_dir)
    directory = _local_path(problem_dir, "problem_dir")
    if type(workspace) is not CandidateWorkspace:
        raise ValueError("workspace must be a CandidateWorkspace")
    return {
        "problem_dir": str(directory.absolute()),
        "workspace": _snapshot(workspace.to_dict(), "workspace"),
        "evaluator_options": _copy_options(
            {} if evaluator_options is None else evaluator_options, accept_paths=True
        ),
        "diff_error": _snapshot(diff_error, "diff_error"),
    }


def evaluate_cascade_task(task: WorkerTask) -> EvaluationResult:
    """Load and evaluate one job in the child without admitting the candidate.

    Invalid job data raises a worker failure. A supplied diff error goes to
    the evaluator and returns its normal diff-stage result.
    """
    job = task.payload
    if (
        type(job) is not dict
        or any(type(key) is not str for key in job)
        or set(job) != _JOB_FIELDS
    ):
        raise ValueError("invalid cascade job fields")
    problem_dir = _local_path(job["problem_dir"], "problem_dir")
    if not problem_dir.is_absolute():
        raise ValueError("cascade job problem_dir must be absolute")
    options = _copy_options(job["evaluator_options"])
    diff_error = _snapshot(job["diff_error"], "diff_error")
    record = _snapshot(job["workspace"], "workspace")
    workspace = CandidateWorkspace.from_dict(record)
    if workspace.to_dict() != record:
        raise ValueError("cascade job workspace must be a canonical workspace record")

    if options.get("artifact_dir") is not None:
        options["artifact_dir"] = Path(options["artifact_dir"])
    evaluator = CascadeEvaluator(load_problem(problem_dir), **options)
    return evaluator.evaluate(workspace, diff_error)
