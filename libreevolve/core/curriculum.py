"""Prepare search curricula in memory or execute sequential best-program phases."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import copy, deepcopy
from dataclasses import dataclass, field, fields
from math import isfinite
from pathlib import Path
from typing import Literal
import unicodedata

from libreevolve.core.best_artifacts import (
    STATIC_WORKSPACE_MANIFEST_NAME,
    best_artifact_validator_boundary_binding,
)
from libreevolve.core.budget import validate_restored_budget_snapshot
from libreevolve.core.candidate import (
    CandidateWorkspace,
    candidate_path_collision_key,
    materialized_tree_digests,
    workspace_file_digests,
    workspace_tree_sha256,
)
from libreevolve.core.config import Config, ConfigError
from libreevolve.core.evidence_partition import (
    is_held_out_metric_name,
    require_public_paths,
    verify_prompt_material,
    verify_seed_workspaces,
)
from libreevolve.core.export_validator_boundary import (
    VALIDATOR_BOUNDARY_BINDING_FIELD,
    require_matching_binding,
)
from libreevolve.core.jsonl import strict_json_dump
from libreevolve.core.loop import VALID_THRESHOLD, evolve
from libreevolve.core.path_utils import is_path_link, is_windows_reserved_name, linked_existing_ancestor
from libreevolve.core.runtime_restore import _snapshot_from_manifest, read_run_manifest
from libreevolve.core.seed_policy import ALPHAEVOLVE_STRICT
from libreevolve.population.program import Program
from libreevolve.problems.loader import Problem, pin_seed_workspaces


HandoffMode = Literal["best_program", "top_k_archive", "best_construction"]
_HANDOFF_MODES = frozenset({"best_program", "top_k_archive", "best_construction"})


@dataclass
class CurriculumPhaseSpec:
    """A phase's name, Config overrides, and eventual handoff mode."""

    name: str
    config_overrides: Mapping[str, object] = field(default_factory=dict)
    handoff_mode: HandoffMode = "best_program"


@dataclass(frozen=True)
class PreparedCurriculumPhase:
    """Validated phase metadata and its independently owned configuration."""

    name: str
    directory: str
    handoff_mode: HandoffMode
    config: Config


def _directory_key(name: object) -> str:
    if not isinstance(name, str) or not name or name in {".", ".."}:
        raise ValueError("phase name must be a nonempty directory component")
    if name != name.strip() or name.endswith(".") or any(
        char in '<>:"/\\|?*' or unicodedata.category(char).startswith("C")
        for char in name
    ):
        raise ValueError(f"unsafe phase directory name: {name!r}")
    try:
        too_long = len(name.encode("utf-8")) > 255
    except UnicodeEncodeError as exc:
        raise ValueError("phase name must be valid Unicode") from exc
    normalized = unicodedata.normalize("NFKC", name)
    if too_long or is_windows_reserved_name(normalized):
        raise ValueError(f"unsafe phase directory name: {name!r}")
    return candidate_path_collision_key(normalized)


def prepare_curriculum(
    base_config: Config, phases: Sequence[CurriculumPhaseSpec]
) -> list[PreparedCurriculumPhase]:
    """Validate all phases and return independent configurations in order.

    Each override is applied to the original base, never to the preceding
    phase. Run IDs are not inherited: each phase gets a fresh Config default
    unless it specifies a unique run_id. No filesystem access or execution
    is performed.
    """
    if not isinstance(base_config, Config):
        raise TypeError("base_config must be a Config")
    if not isinstance(phases, Sequence) or isinstance(phases, (str, bytes)) or not phases:
        raise ValueError("curriculum must contain an ordered nonempty phase list")
    config_fields = {item.name for item in fields(Config) if item.init}
    prepared = []
    used_names = set()
    used_run_ids: set[str] = set()
    for phase in phases:
        if not isinstance(phase, CurriculumPhaseSpec):
            raise ValueError("each phase must be a CurriculumPhaseSpec")
        key = _directory_key(phase.name)
        if key in used_names:
            raise ValueError(f"duplicate or colliding phase name: {phase.name!r}")
        used_names.add(key)
        if not isinstance(phase.handoff_mode, str) or phase.handoff_mode not in _HANDOFF_MODES:
            raise ValueError(f"invalid handoff mode: {phase.handoff_mode!r}")
        if not isinstance(phase.config_overrides, Mapping):
            raise ValueError("config_overrides must be a mapping")
        unknown = set(phase.config_overrides) - config_fields
        if unknown:
            raise ConfigError(f"unknown config options: {sorted(map(str, unknown))}")
        values = {
            name: deepcopy(getattr(base_config, name)) for name in config_fields if name != "run_id"
        }
        values.update(deepcopy(dict(phase.config_overrides)))
        config = Config(**values)
        if config.run_id in used_run_ids:
            raise ConfigError(f"duplicate phase run_id: {config.run_id!r}")
        used_run_ids.add(config.run_id)
        prepared.append(PreparedCurriculumPhase(phase.name, phase.name, phase.handoff_mode, config))
    return prepared


_MANIFEST = "curriculum_manifest.json"


def _verified_result(
    problem: Problem, run_dir: Path, best: Program, *, run_id: str
) -> tuple[CandidateWorkspace, dict]:
    """Bind the in-memory winner and its accounting to a completed run."""
    if any(is_path_link(path) for path in (run_dir, run_dir / "manifest.json", run_dir / "history.jsonl")):
        raise ValueError("linked phase artifacts are not allowed")
    manifest = read_run_manifest(run_dir)
    runtime = manifest.get("runtime")
    if (
        manifest["config"].get("problem_name") != run_dir.name
        or manifest["config"].get("run_id") != run_id
        or not isinstance(runtime, dict)
        or runtime.get("status") != "completed"
    ):
        raise ValueError("missing or mismatched completed phase manifest")
    snapshot = validate_restored_budget_snapshot(_snapshot_from_manifest(manifest))
    export = runtime.get("best_artifact_export")
    if not isinstance(export, dict) or export.get("status") != "completed":
        raise ValueError("phase best-program export did not complete")
    binding = best_artifact_validator_boundary_binding(best, run_dir)
    if binding is None:
        raise ValueError("phase has no validator boundary binding")
    require_matching_binding(export.get(VALIDATOR_BOUNDARY_BINDING_FIELD), binding)
    workspace = best.workspace()
    saved = run_dir / "best_workspace"
    actual = materialized_tree_digests(saved)
    if workspace.static_files:
        # The export adds a metadata sidecar. Only the program's own static
        # records are used, never metadata read back from that sidecar.
        actual.pop(STATIC_WORKSPACE_MANIFEST_NAME, None)
    if actual != workspace_file_digests(workspace):
        raise ValueError("phase best_workspace differs from the evaluated winner")
    verify_seed_workspaces(problem.held_out, saved, [workspace])
    return workspace, snapshot["consumed"]


def _warm_start(problem: Problem, workspace: CandidateWorkspace) -> Problem:
    # Keep the original problem's frozen objective and evaluator contracts, not
    # the previous seeds' source records, pins, scores or evaluation metadata.
    seeded = copy(problem)
    seeded.initial_programs = []
    seeded.initial_workspaces = [workspace]
    seeded.initial_workspace_sources = []
    seeded.initial_workspace_skipped = []
    seeded.initial_workspace_policy = {}
    seeded.seed_pins = pin_seed_workspaces([workspace])
    verify_prompt_material(seeded.held_out, seeded.prompt_material())
    return seeded


def _add_consumed(total: dict, consumed: Mapping[str, int | float | dict]) -> None:
    """Sum validated RunBudget counters, including the per-role breakdowns."""
    for key, value in consumed.items():
        if isinstance(value, dict):
            _add_consumed(total.setdefault(key, {}), value)
        else:
            total[key] = total.get(key, 0) + value


def run_curriculum(
    problem: Problem,
    phases: Sequence[CurriculumPhaseSpec],
    base_run_dir: str | Path,
    *,
    base_config: Config | None = None,
) -> dict[str, object]:
    """Run bounded searches under a new or empty directory and return their manifest.

    Uses normal ``evolve`` backends and independent limits per phase. Only
    ``best_program`` is executable: subsequent phases strictly re-evaluate the
    preceding winner as their sole seed. Deltas compare consecutive training
    fitness values, not held-out results. A partial manifest covers only the
    verified prefix if any phase raises or is cancelled.
    """
    if not isinstance(problem, Problem):
        raise TypeError("problem must be a Problem")
    if any(is_held_out_metric_name(metric["name"]) for metric in problem.metrics):
        raise ValueError("curriculum search cannot use held-out metrics")
    root = Path(base_run_dir).absolute()
    if is_path_link(root) or linked_existing_ancestor(root) is not None:
        raise ValueError("curriculum directory must not use links")
    require_public_paths(problem.problem_dir, [root], label="curriculum directory")
    prepared = prepare_curriculum(Config() if base_config is None else base_config, phases)
    for index, phase in enumerate(prepared):
        if phase.handoff_mode != "best_program":
            raise ValueError("run_curriculum supports only best_program handoffs")
        if _directory_key(phase.directory) == _directory_key(_MANIFEST):
            raise ValueError("phase directory collides with curriculum manifest")
        overrides = phases[index].config_overrides
        if {"log_dir", "problem_name"}.intersection(overrides):
            raise ValueError("curriculum owns log_dir and problem_name")
        phase.config.log_dir = str(root)
        phase.config.problem_name = phase.directory
        if index:
            if overrides.get("initial_program_validity_policy", ALPHAEVOLVE_STRICT) != ALPHAEVOLVE_STRICT:
                raise ValueError("curriculum handoffs require strict seed validation")
            phase.config.initial_program_validity_policy = ALPHAEVOLVE_STRICT
            if "seed_idea_origins" not in overrides:
                phase.config.seed_idea_origins = []
            elif len(phase.config.seed_idea_origins) > 1:
                raise ValueError("a best_program handoff has only one seed origin")
        phase.config.validate()

    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ValueError("curriculum directory must be empty")
    rows: list[dict[str, object]] = []
    total: dict = {}
    summary: dict[str, object] = {
        "schema": "libreevolve.curriculum.v1",
        "status": "partial",
        "phases": rows,
        "cumulative_consumed": total,
    }
    strict_json_dump(summary, root / _MANIFEST, indent=2)
    current = copy(problem)
    previous: float | None = None
    for index, phase in enumerate(prepared):
        run_dir = root / phase.directory
        run_dir.mkdir()  # Refuse existing entries, including dangling links.
        run_id = phase.config.run_id
        best = evolve(current, phase.config)
        if best is None or not isfinite(best.fitness) or best.fitness < VALID_THRESHOLD:
            raise ValueError(f"phase {phase.name!r} has no eligible winner")
        workspace, consumed = _verified_result(problem, run_dir, best, run_id=run_id)
        _add_consumed(total, consumed)
        rows.append({
            "name": phase.name,
            "run_id": run_id,
            "manifest": f"{phase.directory}/manifest.json",
            "handoff_mode": phase.handoff_mode,
            "seed_from": prepared[index - 1].name if index else None,
            "best_program_id": best.id,
            "workspace_tree_sha256": workspace_tree_sha256(workspace),
            "best_fitness": best.fitness,
            "score_delta": None if previous is None else best.fitness - previous,
            "consumed": consumed,
        })
        previous = best.fitness
        last = index == len(prepared) - 1
        summary["status"] = "completed" if last else "partial"
        strict_json_dump(summary, root / _MANIFEST, indent=2)
        if not last:
            current = _warm_start(problem, workspace)
    return summary
