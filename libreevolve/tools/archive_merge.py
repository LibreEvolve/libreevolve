"""Read-only validation and grouping of completed archive inputs.

This internal stage does not construct a merged archive or execute candidates.
It requires producer-recorded workspace digests; older runs without them cannot
prove that their history workspaces still match the evaluated candidates.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Sequence

from libreevolve.core.archive_event_replay import (
    ArchiveEventReplayEngine,
    load_archive_event_records,
    load_history_program_snapshots,
)
from libreevolve.core.config import Config
from libreevolve.core.candidate import workspace_file_digests
from libreevolve.core.database import _program_from_history_record
from libreevolve.core.workspace_retention import (
    WorkspaceRetentionError,
    load_candidate_workspace_entry,
)
from libreevolve.core.jsonl import iter_strict_jsonl_objects
from libreevolve.core.runtime_restore import (
    metric_schema_sha256,
    problem_restore_hash,
    read_run_manifest,
)
from libreevolve.population.program import Program
from libreevolve.problems.abstractions import workspace_sha256


class ArchiveMergeInputError(ValueError):
    """Input artifacts do not establish a compatible completed run."""


@dataclass(frozen=True)
class ProgramSource:
    source_run_id: str
    source_program_id: str
    program: Program


@dataclass(frozen=True)
class WorkspaceGroup:
    workspace_sha256: str
    sources: tuple[ProgramSource, ...]


@dataclass(frozen=True)
class ArchiveMergeInputs:
    groups: tuple[WorkspaceGroup, ...]


_ARCHIVE_FIELDS = (
    "n_islands", "migration_interval", "migration_ratio", "map_elites_bins",
    "map_elites_complexity_max_chars", "map_elites_descriptor_axes",
    "elite_archive_size", "archive_replacement_policy", "pareto_cell_front_size",
    "pareto_epsilon", "parent_selection_strategy",
)
_EVALUATOR_FIELDS = (
    "eval_stages", "eval_timeout_sec", "validator_env_allowlist",
    "validator_network_policy", "evaluator_data_include", "evaluator_data_exclude",
    "evaluator_stdin",
)
_HASH = re.compile(r"[0-9a-f]{64}\Z")


def _hash(value: object) -> bool:
    return isinstance(value, str) and _HASH.fullmatch(value) is not None


def _required(mapping: dict, keys: tuple[str, ...]) -> dict:
    if any(key not in mapping for key in keys):
        raise ArchiveMergeInputError("required configuration evidence is missing")
    return {key: mapping[key] for key in keys}


def _read_run(path: Path):
    manifest = read_run_manifest(path)
    config, problem = manifest["config"], manifest["problem"]
    runtime = manifest.get("runtime")
    if not isinstance(runtime, dict) or runtime.get("status") != "completed":
        raise ArchiveMergeInputError("run is not completed")
    history = runtime.get("history")
    if not isinstance(history, dict):
        raise ArchiveMergeInputError("run history evidence is missing")
    run_id = config.get("run_id")
    name = config.get("problem_name")
    if not isinstance(run_id, str) or not run_id or not isinstance(name, str) or not name:
        raise ArchiveMergeInputError("run or problem identity is missing")
    provenance = manifest.get("provenance")
    if not isinstance(provenance, dict) or not isinstance(provenance.get("problem"), dict):
        raise ArchiveMergeInputError("problem provenance is missing")
    problem_record = provenance["problem"]
    if not problem_record.get("files") or problem_record.get("skipped"):
        raise ArchiveMergeInputError("problem provenance is incomplete")
    identity = problem_restore_hash(problem_record)
    schema = problem.get("objective_schema")
    metric_hash = metric_schema_sha256(schema)
    evaluators = problem.get("evaluator_sources")
    if not isinstance(evaluators, list) or not evaluators:
        raise ArchiveMergeInputError("evaluator evidence is missing")
    for source in evaluators:
        if not isinstance(source, dict) or source.get("status") != "ok" or not _hash(source.get("sha256")):
            raise ArchiveMergeInputError("evaluator evidence is incomplete")
        for key in ("companion_sources", "declared_data_sources"):
            evidence = source.get(key)
            if (not isinstance(evidence, dict) or evidence.get("skipped") != []
                    or not _hash(evidence.get("aggregate_sha256"))
                    or not isinstance(evidence.get("files"), list)
                    or any(not isinstance(item, dict) or item.get("status") != "ok"
                           or not _hash(item.get("sha256")) for item in evidence["files"])):
                raise ArchiveMergeInputError("evaluator dependencies are incomplete")
    archive = _required(config, _ARCHIVE_FIELDS)
    evaluator_config = _required(config, _EVALUATOR_FIELDS)
    state = history.get("archive_state")
    commitment = history.get("archive_admission_stream_commitment")
    if not isinstance(state, dict) or not isinstance(commitment, dict):
        raise ArchiveMergeInputError("archive replay evidence is missing")
    topology = state.get("topology_policy")
    if not isinstance(topology, dict) or not isinstance(topology.get("migration_topology"), str):
        raise ArchiveMergeInputError("archive topology evidence is missing")
    archive["migration_topology"] = topology["migration_topology"]
    replay_config = Config(**archive)
    programs = load_history_program_snapshots(path / "history.jsonl")
    rows = list(iter_strict_jsonl_objects(path / "history.jsonl", stream_name="history.jsonl"))
    count = history.get("programs_logged")
    if type(count) is not int or count != len(programs) or len(rows) != count:
        raise ArchiveMergeInputError("history count differs from manifest")
    events = load_archive_event_records(path / "archive_events.jsonl")
    report = ArchiveEventReplayEngine(replay_config, metric_order=[m["name"] for m in schema["metrics"]]).replay(
        events, programs, expected_state=state, admission_stream_commitment=commitment
    )
    if report["status"] != "verified":
        raise ArchiveMergeInputError("archive replay is not verified")
    admissions = {}
    for event in events:
        if event.get("event_type") == "admission":
            pid = event["program_id"]
            if pid in admissions:
                raise ArchiveMergeInputError("conflicting program identifiers in admission stream")
            admissions[pid] = event
    sources = []
    contracts = set()
    for row in rows:
        program = programs[row["id"]]
        if _program_from_history_record(row, line_label="history") != program:
            raise ArchiveMergeInputError("history changed while reading")
        if row.get("code") != program.code or row.get("files") != program.files:
            raise ArchiveMergeInputError("conflicting workspace representations")
        event = admissions.get(program.id)
        if event is None:
            raise ArchiveMergeInputError("history program has no admission evidence")
        if event.get("archive_sequence") is None:
            continue
        cache = program.metadata.get("evaluation_cache")
        if not isinstance(cache, dict):
            raise ArchiveMergeInputError("workspace digest evidence is missing")
        digest = workspace_sha256(program.workspace())
        if cache.get("workspace_sha256") != digest:
            raise ArchiveMergeInputError("workspace digest does not match history")
        store_entry = path / "candidate_workspaces" / program.id
        if store_entry.exists() or store_entry.is_symlink():
            try:
                entry = load_candidate_workspace_entry(path, program.id)
            except (WorkspaceRetentionError, OSError) as exc:
                raise ArchiveMergeInputError("retained workspace is invalid") from exc
            if (entry.get("primary_file") != program.primary_file
                    or entry["file_digests"] != workspace_file_digests(program.workspace())):
                raise ArchiveMergeInputError("retained workspace differs from history")
        contract = cache.get("evaluator_contract_sha256")
        if not _hash(contract):
            raise ArchiveMergeInputError("evaluator contract digest is missing")
        contracts.add(contract)
        sources.append((digest, ProgramSource(run_id, program.id, program)))
    if len(contracts) != 1:
        raise ArchiveMergeInputError("evaluator contract evidence is missing or conflicting")
    compatibility = (name, identity, metric_hash, evaluators, evaluator_config, archive, next(iter(contracts)))
    return run_id, compatibility, sources


def load_archive_merge_inputs(run_dirs: Sequence[str | Path]) -> ArchiveMergeInputs:
    """Verify completed run artifacts and group eligible snapshots by workspace.

    The result retains every run-local identifier, even when IDs collide across
    runs. This function only reads saved artifacts and never imports candidates.
    """
    if isinstance(run_dirs, (str, bytes)) or len(run_dirs) < 2:
        raise ArchiveMergeInputError("at least two distinct runs are required")
    paths = [Path(path).resolve(strict=True) for path in run_dirs]
    if len(set(paths)) != len(paths):
        raise ArchiveMergeInputError("run directories must be distinct")
    ids = set()
    compatibility = None
    groups: dict[str, list[ProgramSource]] = {}
    for path in paths:
        run_id, current, sources = _read_run(path)
        if run_id in ids:
            raise ArchiveMergeInputError("run identifiers must be distinct")
        ids.add(run_id)
        if compatibility is not None and current != compatibility:
            raise ArchiveMergeInputError("run contracts or archive settings differ")
        compatibility = current
        for digest, source in sources:
            groups.setdefault(digest, []).append(source)
    return ArchiveMergeInputs(tuple(WorkspaceGroup(digest, tuple(sources)) for digest, sources in sorted(groups.items())))
