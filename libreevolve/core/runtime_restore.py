"""Validate a saved run before restoring its runtime state, and plan the restore.

``--restore-runtime-from-manifest`` resumes a run from its ``manifest.json``
and its controller checkpoint. Before any state is restored, this module
checks that the saved run and the current invocation describe the same search,
and it fails closed with a typed, actionable diagnostic when they do not.

:func:`plan_runtime_restore` runs the checks in a fixed order and returns a
:class:`RuntimeRestorePlan`. Nothing is restored until every check has passed:

1. **Manifest.** ``manifest.json`` is read as strict JSON (duplicate names and
   non-finite constants are rejected).
2. **Compatibility**, compared before any restorable state is read:

   * the problem hash, recomputed from the manifest's recorded problem file
     list (whose own ``tree_hash`` must still match it) and from the live
     problem directory. Files under ``held_out/`` are left out on both sides,
     so held-out evidence never affects restore identity; so are files in the
     Codex lane's scratch ``.codex-alpha-workspace/``;
   * the metric schema (the problem's ``objective_schema``), which may not
     declare a held-out-labeled metric;
   * the number of configured LLM backends, the run seed, and the budget
     limits.

3. **Restorable state**, only after step 2 passes:

   * the ``libreevolve.controller_checkpoint.v2`` record (#606, #633; a v1
     checkpoint fails closed with ``checkpoint_unsupported_schema``), loaded by
     :func:`~libreevolve.core.controller_checkpoint.load_controller_checkpoint`.
     If the manifest names the checkpoint's run fingerprint, the checkpoint
     must exist and match it;
   * the archive, replayed from ``archive_events.jsonl`` and ``history.jsonl``
     by :class:`~libreevolve.core.archive_event_replay.ArchiveEventReplayEngine`
     (#574). Seed island pins in history (#620) are rebuilt by the replay. The
     result must be ``verified``;
   * the budget. The consumed LLM and evaluator counters and the prior
     wall-clock segments are pre-applied to a fresh :class:`RunBudget`.

**Budgets that hold.** The budget is rebuilt from the latest budget record of
the checkpoint and the manifest. Each consumed counter is the larger of the
two, so work done after the last checkpoint is still charged. The prior
runtime is carried forward as ``prior_runtime_seconds``, with its resume
segments. If the later record has a lower counter than the earlier one, the
run is rejected as tampered. Outstanding work is taken off the reported
evaluation headroom the way the controller charges it on resume:

* ``uncertain_evaluations``: candidates (or seeds) with an unresolved
  ``dispatch`` and no persisted result. The evaluation may have run, so the
  controller journals it ``lost`` and charges it as consumed before resuming.
* ``pending_resubmissions``: pending candidates never dispatched, which need
  room to be evaluated after resume.
* ``open_proposal_intents``: LLM calls whose intent was journaled but whose
  proposal was not. They are already in the checkpoint's counters, because
  the intent charges the call; they are reported, not charged again.

Boundaries, stated plainly:

* This validates and plans a restore; it does not run the search. Driving the
  resumed loop is the job of the ``evolve`` resume entry point and the CLI.
* A pre-applied budget suits a loop that does not replay the journal through
  the budget. :class:`~libreevolve.core.controller_checkpoint.CheckpointedGenerationController`
  rebuilds its counters by replay, so it takes the checkpoint directly.
* A digest catches accidental or naive edits. Anyone who can rewrite every
  artifact consistently can forge a run. This is not a signature.
* Local subprocess execution is not a security sandbox.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import json
import math
from pathlib import Path
import random
from typing import Any

from libreevolve.core.archive_event_replay import (
    ArchiveEventReplayEngine,
    ArchiveEventReplayError,
)
from libreevolve.core.budget import (
    BudgetSnapshotError,
    RunBudget,
    validate_restored_budget_snapshot,
)
from libreevolve.core.config import Config
from libreevolve.core.controller_checkpoint import (
    CONTROLLER_RNG_STATE_SCHEMA,
    ControllerCheckpoint,
    ControllerCheckpointCorruptError,
    ControllerCheckpointError,
    ControllerCheckpointMismatchError,
    ControllerCheckpointMissingError,
    controller_checkpoint_path,
    load_controller_checkpoint,
    restore_rng_state,
)
from libreevolve.core.database import validate_objective_schema
from libreevolve.core.evidence_partition import HELD_OUT_DIRNAME, is_held_out_metric_name
from libreevolve.core.jsonl import reject_duplicate_json_object_names
from libreevolve.core.provenance import is_interpreter_artifact_path, problem_provenance


RUNTIME_RESTORE_PLAN_SCHEMA = "libreevolve.runtime_restore_plan.v1"
RUNTIME_RESTORE_IDENTITY_SCHEMA = "libreevolve.runtime_restore_identity.v1"
RUNTIME_RESTORE_DIAGNOSTIC_SCHEMA = "libreevolve.runtime_restore_diagnostic.v1"
PROBLEM_RESTORE_HASH_SCHEMA = "libreevolve.problem_restore_hash.v1"
RUNTIME_RESTORE_APPLIED_SCHEMA = "libreevolve.runtime_restore_applied.v1"

KIND_INCOMPATIBLE = "incompatible"
KIND_TAMPERED = "tampered"

RNG_SOURCE_CHECKPOINT = "controller_checkpoint"
RNG_SOURCE_MANIFEST = "manifest_runtime_rng"

BUDGET_SOURCE_CHECKPOINT = "controller_checkpoint"
BUDGET_SOURCE_MANIFEST = "manifest_runtime"

_BUDGET_SNAPSHOT_FIELDS = ("wall_clock", "limits", "consumed", "stop_reason")
#: Fields evolve()'s ``_mark_runtime_wall_clock_status`` adds to the manifest's
#: wall clock when a run completes or aborts.
_WALL_CLOCK_STATUS_ANNOTATIONS = frozenset({"final_status", "completed_at", "aborted_at"})
#: The Codex OAuth lane's scratch working directory, which ``libreevolve init``
#: creates inside the problem directory (``libreevolve.alpha._CODEX_CWD_NAME``).
#: The provider writes there during a run, so it is not problem identity.
CODEX_WORKSPACE_DIRNAME = ".codex-alpha-workspace"
#: Top-level problem directories left out of restore identity.
RESTORE_IDENTITY_EXCLUDED_DIRS = frozenset({HELD_OUT_DIRNAME, CODEX_WORKSPACE_DIRNAME})
_MAX_DIAGNOSTIC_ITEMS = 8


# --------------------------------------------------------------------- errors


class RuntimeRestoreError(ValueError):
    """A restore was refused; ``code`` is stable and ``remedy`` says what to do."""

    kind = KIND_TAMPERED

    def __init__(
        self,
        message: str,
        *,
        code: str,
        remedy: str,
        expected: object = None,
        actual: object = None,
    ) -> None:
        super().__init__(f"{code}: {message}. {remedy}")
        self.code = code
        self.message = message
        self.remedy = remedy
        self.expected = expected
        self.actual = actual

    def diagnostic(self) -> dict:
        """Return a strict-JSON diagnostic record for logs and CLI output."""

        return {
            "schema": RUNTIME_RESTORE_DIAGNOSTIC_SCHEMA,
            "kind": self.kind,
            "code": self.code,
            "message": self.message,
            "remedy": self.remedy,
            "expected": _json_safe(self.expected),
            "actual": _json_safe(self.actual),
        }


class RuntimeRestoreIncompatibleError(RuntimeRestoreError):
    """The saved run describes a different search than the current invocation."""

    kind = KIND_INCOMPATIBLE


class RuntimeRestoreTamperError(RuntimeRestoreError):
    """A saved artifact is missing, malformed, inconsistent or was edited."""

    kind = KIND_TAMPERED


_REMEDY_SAME_INPUTS = (
    "Resume with the same problem directory, configuration and backends that "
    "started the run, or start a new run instead of resuming"
)
_REMEDY_TAMPER = (
    "Do not resume from this run directory: restore its artifacts from a "
    "backup, or start a new run"
)


def _incompatible(code: str, message: str, *, expected: object, actual: object) -> RuntimeRestoreIncompatibleError:
    return RuntimeRestoreIncompatibleError(
        message, code=code, remedy=_REMEDY_SAME_INPUTS, expected=expected, actual=actual
    )


def _tampered(
    code: str,
    message: str,
    *,
    expected: object = None,
    actual: object = None,
    remedy: str = _REMEDY_TAMPER,
) -> RuntimeRestoreTamperError:
    return RuntimeRestoreTamperError(
        message, code=code, remedy=remedy, expected=expected, actual=actual
    )


# ------------------------------------------------------------------ canonical


def _canonical_sha256(value: object) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _tree_records_sha256(records: Sequence[Mapping[str, Any]]) -> str:
    # Same encoding as provenance._hash_records, so a recorded tree_hash can be
    # rechecked from the recorded file list.
    payload = json.dumps(list(records), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _json_safe(value: object) -> object:
    try:
        return json.loads(json.dumps(value, sort_keys=True, allow_nan=False))
    except (TypeError, ValueError):
        return repr(value)[:200]


def _reject_json_constant(name: str) -> object:
    raise ValueError(f"non-finite JSON constant {name}")


def _finite_json_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("non-finite JSON number")
    return result


# ------------------------------------------------------------------- identity


def _excluded_from_identity(record: Mapping[str, Any]) -> bool:
    for key in ("path", "filesystem_path"):
        value = record.get(key)
        if isinstance(value, str):
            head = value.replace("\\", "/").split("/", 1)[0]
            if head in RESTORE_IDENTITY_EXCLUDED_DIRS:
                return True
            # Manifests written before interpreter artefacts were ignored can
            # carry __pycache__ skipped records; drop them so those runs still
            # compare equal to a live tree that no longer records them.
            if is_interpreter_artifact_path(value):
                return True
    return False


def problem_restore_hash(provenance: object, *, label: str = "problem provenance") -> str:
    """Return the restore identity hash of a ``problem_provenance`` record.

    The hash covers the public file records (path, SHA-256 and size) and the
    public skipped-file diagnostics. Records under ``held_out/`` are left out,
    so held-out evidence never changes restore identity, and so are records
    under the Codex lane's scratch ``.codex-alpha-workspace/``, and interpreter
    artefacts such as ``__pycache__/`` and ``*.pyc``. The record's own
    ``tree_hash`` must match its file list; a mismatch means it was edited.
    """

    if not isinstance(provenance, Mapping):
        raise _tampered(
            "problem_identity_unrecorded",
            f"{label} is missing, so the problem cannot be compared",
            remedy="Only runs whose manifest records provenance.problem can be resumed",
        )
    files = provenance.get("files")
    skipped = provenance.get("skipped", [])
    if not isinstance(files, list) or not isinstance(skipped, list) or not all(
        isinstance(item, Mapping) for item in [*files, *skipped]
    ):
        raise _tampered(
            "problem_identity_malformed", f"{label} file records are malformed"
        )
    recorded_tree_hash = provenance.get("tree_hash")
    if recorded_tree_hash != _tree_records_sha256(files):
        raise _tampered(
            "problem_identity_digest_mismatch",
            f"{label} tree_hash does not match its own file list",
            expected=recorded_tree_hash,
            actual=_tree_records_sha256(files),
        )
    public_files = [dict(item) for item in files if not _excluded_from_identity(item)]
    public_skipped = [dict(item) for item in skipped if not _excluded_from_identity(item)]
    return _canonical_sha256(
        {
            "schema": PROBLEM_RESTORE_HASH_SCHEMA,
            "files": public_files,
            "skipped": public_skipped,
        }
    )


def live_problem_restore_hash(problem_dir: str | Path, run_dir: str | Path) -> str:
    """Hash the live problem directory the way :func:`problem_restore_hash` does."""

    record = problem_provenance(Path(problem_dir), generated_roots=[Path(run_dir)])
    return problem_restore_hash(record, label="live problem directory")


def metric_schema_sha256(objective_schema: object) -> str:
    """Canonical SHA-256 of a problem ``objective_schema``, normalized as the
    database records it in ``manifest.json``. Raises ``ValueError`` if invalid."""

    return _canonical_sha256(_json_safe(validate_objective_schema(objective_schema)))


def _metric_names(objective_schema: object) -> list[str]:
    if not isinstance(objective_schema, Mapping):
        return []
    metrics = objective_schema.get("metrics")
    if not isinstance(metrics, list):
        return []
    return [
        str(item.get("name")) for item in metrics if isinstance(item, Mapping)
    ]


@dataclass(frozen=True)
class RuntimeRestoreIdentity:
    """What a resumed run must share with the run that wrote the manifest."""

    problem_restore_sha256: str
    metric_schema_sha256: str
    backend_count: int
    seed: int | None

    def to_record(self) -> dict:
        record = {
            "schema": RUNTIME_RESTORE_IDENTITY_SCHEMA,
            "problem_restore_sha256": self.problem_restore_sha256,
            "metric_schema_sha256": self.metric_schema_sha256,
            "backend_count": self.backend_count,
            "seed": self.seed,
        }
        return {**record, "sha256": _canonical_sha256(record)}


# ------------------------------------------------------------------- manifest


def read_run_manifest(run_dir: str | Path) -> dict:
    """Strictly read ``run_dir/manifest.json``; fail closed with a typed error."""

    path = Path(run_dir) / "manifest.json"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise _tampered(
            "manifest_missing",
            "the run directory has no manifest.json",
            remedy="Pass the directory of a run started by libreevolve run",
        ) from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise _tampered("manifest_unreadable", f"manifest.json is unreadable ({type(exc).__name__})") from exc
    try:
        manifest = json.loads(
            text,
            object_pairs_hook=reject_duplicate_json_object_names,
            parse_constant=_reject_json_constant,
            parse_float=_finite_json_float,
        )
    except (ValueError, OverflowError, RecursionError):
        raise _tampered("manifest_malformed", "manifest.json is not strict JSON") from None
    if not isinstance(manifest, dict):
        raise _tampered("manifest_malformed", "manifest.json is not a JSON object")
    for section in ("config", "problem"):
        if not isinstance(manifest.get(section), dict):
            raise _tampered(
                "manifest_malformed", f"manifest.json has no {section!r} object"
            )
    return manifest


def _manifest_runtime(manifest: Mapping[str, Any]) -> Mapping[str, Any]:
    runtime = manifest.get("runtime")
    return runtime if isinstance(runtime, Mapping) else {}


def recorded_restore_identity(manifest: Mapping[str, Any]) -> RuntimeRestoreIdentity:
    """Read the restore identity a saved manifest records."""

    config = manifest["config"]
    problem = manifest["problem"]
    provenance = manifest.get("provenance")
    problem_record = provenance.get("problem") if isinstance(provenance, Mapping) else None
    objective_schema = problem.get("objective_schema")
    if not isinstance(objective_schema, Mapping):
        raise _tampered(
            "metric_schema_unrecorded", "manifest problem.objective_schema is missing"
        )
    leaked = sorted(name for name in _metric_names(objective_schema) if is_held_out_metric_name(name))
    if leaked:
        raise _tampered(
            "held_out_metric_in_manifest",
            f"{len(leaked)} manifest search metric(s) carry a held-out label",
            actual=leaked[:_MAX_DIAGNOSTIC_ITEMS],
        )
    backends = config.get("backends")
    if not isinstance(backends, list):
        raise _tampered("backends_unrecorded", "manifest config.backends is not a list")
    seed = config.get("seed")
    if seed is not None and (isinstance(seed, bool) or not isinstance(seed, int)):
        raise _tampered("manifest_malformed", "manifest config.seed is not an integer")
    try:
        recorded_metric_sha256 = metric_schema_sha256(objective_schema)
    except ValueError as exc:
        raise _tampered(
            "metric_schema_malformed", f"manifest problem.objective_schema is invalid: {exc}"
        ) from exc
    return RuntimeRestoreIdentity(
        problem_restore_sha256=problem_restore_hash(problem_record, label="manifest provenance.problem"),
        metric_schema_sha256=recorded_metric_sha256,
        backend_count=len(backends),
        seed=seed,
    )


def live_restore_identity(
    config: Config, *, objective_schema: object, problem_dir: str | Path, run_dir: str | Path
) -> RuntimeRestoreIdentity:
    """Compute the restore identity of the current invocation."""

    try:
        live_metric_sha256 = metric_schema_sha256(objective_schema)
    except ValueError as exc:
        raise _incompatible(
            "metric_schema_invalid",
            f"the problem's metric schema is invalid: {exc}",
            expected="a valid objective_schema",
            actual=_metric_names(objective_schema),
        ) from exc
    return RuntimeRestoreIdentity(
        problem_restore_sha256=live_problem_restore_hash(problem_dir, run_dir),
        metric_schema_sha256=live_metric_sha256,
        backend_count=len(config.backends),
        seed=config.seed,
    )


def validate_restore_compatibility(
    manifest: Mapping[str, Any],
    config: Config,
    *,
    objective_schema: object,
    problem_dir: str | Path,
    run_dir: str | Path,
) -> RuntimeRestoreIdentity:
    """Check problem hash, metric schema, backend count, seed and budget limits.

    Reads only the manifest's identity fields and the live problem; no
    restorable state (checkpoint, archive, RNG, budget counters) is touched.
    Returns the shared identity or raises :class:`RuntimeRestoreError`.
    """

    recorded = recorded_restore_identity(manifest)
    live = live_restore_identity(
        config, objective_schema=objective_schema, problem_dir=problem_dir, run_dir=run_dir
    )
    if recorded.problem_restore_sha256 != live.problem_restore_sha256:
        raise _incompatible(
            "problem_hash_mismatch",
            "the problem directory's public files differ from the saved run's",
            expected=recorded.problem_restore_sha256,
            actual=live.problem_restore_sha256,
        )
    if recorded.metric_schema_sha256 != live.metric_schema_sha256:
        raise _incompatible(
            "metric_schema_mismatch",
            "the problem's metric schema differs from the saved run's",
            expected=_metric_names(manifest["problem"].get("objective_schema")),
            actual=_metric_names(objective_schema),
        )
    if recorded.backend_count != live.backend_count:
        raise _incompatible(
            "backend_count_mismatch",
            f"the saved run used {recorded.backend_count} LLM backend(s); "
            f"this configuration has {live.backend_count}",
            expected=recorded.backend_count,
            actual=live.backend_count,
        )
    if recorded.seed != live.seed:
        raise _incompatible(
            "seed_mismatch",
            "the configured seed differs from the saved run's",
            expected=recorded.seed,
            actual=live.seed,
        )
    _validate_limits(manifest, config)
    return live


def _effective_limits(config: Config) -> dict:
    return RunBudget.from_config(config).snapshot()["limits"]


def _validate_limits(manifest: Mapping[str, Any], config: Config) -> None:
    runtime_limits = _manifest_runtime(manifest).get("limits")
    if runtime_limits is None:
        return
    current = _effective_limits(config)
    if runtime_limits != current:
        changed = sorted(
            key
            for key in set(current) | set(runtime_limits if isinstance(runtime_limits, Mapping) else {})
            if not isinstance(runtime_limits, Mapping) or runtime_limits.get(key) != current.get(key)
        )
        raise _incompatible(
            "budget_limits_mismatch",
            "the configured budget limits differ from the saved run's: "
            + ", ".join(changed[:_MAX_DIAGNOSTIC_ITEMS]),
            expected={key: runtime_limits.get(key) for key in changed} if isinstance(runtime_limits, Mapping) else runtime_limits,
            actual={key: current.get(key) for key in changed},
        )


# --------------------------------------------------------------------- budget


def _snapshot_from_manifest(manifest: Mapping[str, Any]) -> dict | None:
    runtime = _manifest_runtime(manifest)
    present = [name for name in _BUDGET_SNAPSHOT_FIELDS if name in runtime]
    if not present:
        return None
    if len(present) != len(_BUDGET_SNAPSHOT_FIELDS):
        raise _tampered(
            "budget_snapshot_malformed",
            "manifest runtime has a partial budget snapshot",
            expected=list(_BUDGET_SNAPSHOT_FIELDS),
            actual=present,
        )
    snapshot = {name: runtime[name] for name in _BUDGET_SNAPSHOT_FIELDS}
    wall_clock = snapshot["wall_clock"]
    if isinstance(wall_clock, Mapping):
        # evolve() annotates the final manifest's wall clock with its terminal
        # status; those fields are not part of the budget snapshot.
        snapshot["wall_clock"] = {
            key: value
            for key, value in wall_clock.items()
            if key not in _WALL_CLOCK_STATUS_ANNOTATIONS
        }
    return snapshot


def _validated_snapshot(snapshot: object, source: str) -> dict:
    try:
        return validate_restored_budget_snapshot(snapshot)
    except BudgetSnapshotError as exc:
        raise _tampered(
            "budget_snapshot_malformed", f"{source} budget snapshot is invalid: {exc}"
        ) from exc


def _counter_items(consumed: Mapping[str, Any]) -> dict[str, float]:
    items: dict[str, float] = {}
    for name, value in consumed.items():
        if isinstance(value, Mapping):
            for role, role_value in value.items():
                items[f"{name}.{role}"] = role_value
        else:
            items[name] = value
    return items


def _merge_consumed(earlier: Mapping[str, Any], later: Mapping[str, Any]) -> tuple[dict, list[str]]:
    """Return the per-counter maximum and the counters that went backwards."""

    regressions = [
        name
        for name, value in _counter_items(earlier).items()
        if _counter_items(later).get(name, 0) < value
    ]
    merged: dict[str, Any] = {}
    for name in set(earlier) | set(later):
        a, b = earlier.get(name), later.get(name)
        if isinstance(a, Mapping) or isinstance(b, Mapping):
            a = a or {}
            b = b or {}
            merged[name] = {role: max(a.get(role, 0), b.get(role, 0)) for role in sorted(set(a) | set(b))}
        else:
            merged[name] = max(a or 0, b or 0)
    return merged, sorted(regressions)


@dataclass(frozen=True)
class BudgetPreApplication:
    """The budget a resumed run starts from, and how it was derived."""

    budget: RunBudget
    sources: tuple[str, ...]
    consumed: dict
    post_checkpoint_consumption: dict
    prior_runtime_seconds: float
    prior_resume_segments: tuple[dict, ...]
    uncertain_evaluations: int
    pending_resubmissions: int
    open_proposal_intents: int
    headroom: dict
    exhausted_limits: tuple[str, ...]

    def to_record(self) -> dict:
        return {
            "sources": list(self.sources),
            "consumed": _json_safe(self.consumed),
            "post_checkpoint_consumption": _json_safe(self.post_checkpoint_consumption),
            "prior_runtime_seconds": self.prior_runtime_seconds,
            "prior_resume_segment_count": len(self.prior_resume_segments),
            "uncertain_evaluations": self.uncertain_evaluations,
            "pending_resubmissions": self.pending_resubmissions,
            "open_proposal_intents": self.open_proposal_intents,
            "headroom": _json_safe(self.headroom),
            "exhausted_limits": list(self.exhausted_limits),
        }


@dataclass(frozen=True)
class OutstandingWork:
    """Work a checkpoint left open, as the controller charges it on resume."""

    uncertain_evaluations: int = 0
    pending_resubmissions: int = 0
    open_proposal_intents: int = 0


_KIND_PROPOSAL = "proposal"
_KIND_PROPOSAL_INTENT = "proposal_intent"
_KIND_DISPATCH = "dispatch"
_KIND_DISPATCH_RESOLVED = "dispatch_resolved"
_KIND_SEED = "seed"
_KIND_ADMISSION = "admission"


def outstanding_work(checkpoint: ControllerCheckpoint | None) -> OutstandingWork:
    """Count a v2 checkpoint's open dispatches, undispatched pending work and intents."""

    if checkpoint is None:
        return OutstandingWork()
    journal = checkpoint.journal
    pending_without_result = [item for item in checkpoint.pending if item.result is None]
    open_intents = 0
    for event in journal:
        kind = event.get("kind")
        if kind == _KIND_PROPOSAL_INTENT:
            open_intents += 1
        elif kind == _KIND_PROPOSAL and open_intents:
            open_intents -= 1
    open_dispatch: set[str] = set()
    for event in journal:
        kind = event.get("kind")
        candidate = event.get("candidate_id")
        if kind == _KIND_DISPATCH:
            open_dispatch.add(candidate)
        elif kind in (_KIND_DISPATCH_RESOLVED, _KIND_SEED, _KIND_ADMISSION):
            open_dispatch.discard(candidate)
    with_result = {item.candidate_id for item in checkpoint.pending if item.result is not None}
    uncertain = len(open_dispatch - with_result)
    resubmissions = sum(
        1 for item in pending_without_result if item.candidate_id not in open_dispatch
    )
    return OutstandingWork(
        uncertain_evaluations=uncertain,
        pending_resubmissions=resubmissions,
        open_proposal_intents=open_intents,
    )


_HEADROOM_LIMITS = {
    "max_generations": "generations_started",
    "max_evaluations": "evaluations",
    "max_evaluator_seconds": "evaluator_seconds",
    "max_runtime_seconds": "runtime_seconds",
    "max_llm_calls": "llm_calls",
    "max_llm_provider_attempts": "llm_provider_attempts",
    "max_llm_tokens": "llm_tokens",
    "max_llm_cost_microusd": "llm_cost_microusd",
    "max_llm_seconds": "llm_seconds",
    "max_evaluator_subprocess_attempts": "evaluator_subprocess_attempts",
    "max_evaluator_stage_samples": "evaluator_stage_samples",
    "max_evaluator_retry_attempts": "evaluator_retry_attempts",
    "max_evaluator_timeouts": "evaluator_timeouts",
}


def pre_apply_budget(
    config: Config,
    *,
    manifest_snapshot: object | None,
    checkpoint: ControllerCheckpoint | None,
) -> BudgetPreApplication:
    """Rebuild the budget from the checkpoint and/or the manifest runtime.

    Each consumed counter is the larger of the two records, so work done after
    the last checkpoint stays charged. The wall clock (prior runtime and resume
    segments) comes from the later record. Limits must equal ``config``'s.
    """

    records: list[tuple[str, dict]] = []
    if checkpoint is not None:
        snapshot = _validated_snapshot(checkpoint.budget_snapshot, "checkpoint")
        counters = dict(snapshot["consumed"])
        counters.pop("runtime_seconds", None)
        if counters != checkpoint.budget_counters:
            raise _tampered(
                "checkpoint_budget_inconsistent",
                "checkpoint budget counters do not match its budget snapshot",
            )
        records.append((BUDGET_SOURCE_CHECKPOINT, snapshot))
    if manifest_snapshot is not None:
        records.append((BUDGET_SOURCE_MANIFEST, _validated_snapshot(manifest_snapshot, "manifest")))
    if not records:
        raise _tampered(
            "budget_unrecorded",
            "neither a controller checkpoint nor the manifest records a budget snapshot",
            remedy="Only runs that saved a budget snapshot can be resumed with budgets that hold",
        )
    current_limits = _effective_limits(config)
    for source, snapshot in records:
        if snapshot["limits"] != current_limits:
            raise _incompatible(
                "budget_limits_mismatch",
                f"the {source} budget limits differ from the configured limits",
                expected=snapshot["limits"],
                actual=current_limits,
            )
    records.sort(key=lambda item: item[1]["wall_clock"]["updated_at"])
    earliest = records[0][1]
    latest = records[-1][1]
    consumed, regressions = _merge_consumed(earliest["consumed"], latest["consumed"])
    if regressions:
        raise _tampered(
            "budget_counter_regression",
            f"the later budget record ({records[-1][0]}) has lower counters than "
            f"the earlier one ({records[0][0]})",
            actual=regressions[:_MAX_DIAGNOSTIC_ITEMS],
        )
    merged_snapshot = {
        "wall_clock": latest["wall_clock"],
        "limits": latest["limits"],
        "consumed": consumed,
        "stop_reason": None,
    }
    try:
        budget = RunBudget.from_restored_snapshot(config, merged_snapshot)
    except BudgetSnapshotError as exc:
        raise _tampered("budget_snapshot_malformed", f"merged budget snapshot is invalid: {exc}") from exc
    post_checkpoint: dict = {}
    if checkpoint is not None:
        base = _counter_items(dict(records)[BUDGET_SOURCE_CHECKPOINT]["consumed"])
        for name, value in _counter_items(consumed).items():
            delta = value - base.get(name, 0)
            if delta > 0:
                post_checkpoint[name] = delta
    outstanding = outstanding_work(checkpoint)
    reruns = outstanding.uncertain_evaluations + outstanding.pending_resubmissions
    headroom: dict[str, float] = {}
    exhausted: list[str] = []
    for limit_name, counter in _HEADROOM_LIMITS.items():
        limit = current_limits.get(limit_name)
        if limit is None:
            continue
        used = consumed.get(counter, 0)
        if counter == "evaluations":
            used += reruns
        remaining = limit - used
        headroom[limit_name] = remaining
        if remaining <= 0:
            exhausted.append(limit_name)
    return BudgetPreApplication(
        budget=budget,
        sources=tuple(source for source, _ in records),
        consumed=consumed,
        post_checkpoint_consumption=post_checkpoint,
        prior_runtime_seconds=budget.prior_runtime_seconds,
        prior_resume_segments=tuple(dict(item) for item in budget.prior_resume_segments),
        uncertain_evaluations=outstanding.uncertain_evaluations,
        pending_resubmissions=outstanding.pending_resubmissions,
        open_proposal_intents=outstanding.open_proposal_intents,
        headroom=headroom,
        exhausted_limits=tuple(exhausted),
    )


# ------------------------------------------------------------------------ rng


_SEED_UNSPECIFIED = object()


def _manifest_rng_record(
    manifest: Mapping[str, Any], *, expected_seed: object = _SEED_UNSPECIFIED
) -> dict | None:
    runtime = _manifest_runtime(manifest)
    if "rng" not in runtime:
        # Runs written before runtime RNG snapshots are supported may omit the
        # field altogether. Once evidence is present, malformed evidence must
        # not silently fall back to config.seed.
        return None
    record = runtime["rng"]
    if not isinstance(record, Mapping):
        raise _tampered("rng_state_malformed", "manifest runtime.rng is malformed")
    if record.get("status") != "snapshot":
        raise _tampered(
            "rng_status_inconsistent",
            "manifest runtime.rng has an unsupported snapshot status",
            expected="snapshot",
        )
    if "seed" in record:
        recorded_seed = record["seed"]
        if recorded_seed is not None and (
            isinstance(recorded_seed, bool) or not isinstance(recorded_seed, int)
        ):
            raise _tampered("rng_state_malformed", "manifest runtime.rng seed is malformed")
        if expected_seed is not _SEED_UNSPECIFIED and recorded_seed != expected_seed:
            raise _tampered(
                "rng_seed_mismatch",
                "manifest runtime.rng seed does not match the recorded run seed",
                expected=expected_seed,
                actual=recorded_seed,
            )
    state = record.get("state")
    if record.get("schema") != CONTROLLER_RNG_STATE_SCHEMA or not isinstance(state, Mapping):
        raise _tampered("rng_state_malformed", "manifest runtime.rng is malformed")
    if record.get("state_sha256") != _canonical_sha256(_json_safe(state)):
        raise _tampered("rng_state_digest_mismatch", "manifest runtime.rng digest does not match its state")
    converted = {
        "schema": CONTROLLER_RNG_STATE_SCHEMA,
        "version": state.get("version"),
        "internal_state": state.get("internal_state"),
        "gauss_next": state.get("gauss_next"),
    }
    converted["sha256"] = _canonical_sha256(converted)
    try:
        restore_rng_state(random.Random(), converted)
    except (ControllerCheckpointError, TypeError, ValueError) as exc:
        # Do not include state values in diagnostics. Exception strings from
        # validators can contain implementation details from malformed input.
        raise _tampered("rng_state_malformed", "manifest runtime.rng state is invalid") from exc
    return converted


# ----------------------------------------------------------------------- plan


@dataclass(frozen=True)
class RuntimeRestorePlan:
    """A validated restore: identity, checkpoint, archive replay and budget."""

    run_dir: Path
    identity: RuntimeRestoreIdentity
    checkpoint: ControllerCheckpoint | None
    rng_state: dict | None
    rng_source: str | None
    archive_replay: Mapping[str, Any]
    budget: BudgetPreApplication
    prior_status: str | None = None
    notes: tuple[str, ...] = field(default=())

    def restore_rng(self, config: Config) -> random.Random:
        """Return a run RNG set to the saved state (or ``Random(config.seed)``)."""

        rng = random.Random(config.seed)
        if self.rng_state is not None:
            restore_rng_state(rng, self.rng_state)
        return rng

    def restore_scheduler(self, llm: object | None) -> bool:
        """Restore the checkpoint's LLM scheduler state; ``True`` if restored."""

        state = None if self.checkpoint is None else self.checkpoint.scheduler_state
        if state is None:
            return False
        restore = getattr(llm, "restore_scheduler_state", None)
        if not callable(restore):
            raise _incompatible(
                "scheduler_state_unrestorable",
                "the checkpoint has LLM scheduler state but the configured LLM cannot restore it",
                expected="restore_scheduler_state",
                actual=type(llm).__name__,
            )
        restore(dict(state))
        return True

    def to_record(self) -> dict:
        record = {
            "schema": RUNTIME_RESTORE_PLAN_SCHEMA,
            "identity": self.identity.to_record(),
            "checkpoint": None
            if self.checkpoint is None
            else {
                "run_fingerprint": self.checkpoint.run_fingerprint,
                "cursor": self.checkpoint.cursor.to_record(),
                "pending_count": len(self.checkpoint.pending),
                "scheduler_state": self.checkpoint.scheduler_state is not None,
            },
            "rng_source": self.rng_source,
            "archive_replay": {
                key: _json_safe(self.archive_replay.get(key))
                for key in ("status", "event_count", "admission_event_count", "archive_state_match")
            },
            "budget": self.budget.to_record(),
            "prior_status": self.prior_status,
            "notes": list(self.notes),
        }
        return record


def _load_checkpoint(
    manifest: Mapping[str, Any], run_dir: Path, checkpoint_path: str | Path | None
) -> ControllerCheckpoint | None:
    recorded = _manifest_runtime(manifest).get("controller_checkpoint")
    fingerprint = recorded.get("run_fingerprint") if isinstance(recorded, Mapping) else None
    path = Path(checkpoint_path) if checkpoint_path is not None else controller_checkpoint_path(run_dir)
    try:
        return load_controller_checkpoint(path, run_fingerprint=fingerprint)
    except ControllerCheckpointMissingError as exc:
        if fingerprint is None and checkpoint_path is None:
            return None
        raise _tampered(
            "checkpoint_missing",
            "the manifest names a controller checkpoint that is not on disk"
            if fingerprint is not None
            else "the requested controller checkpoint does not exist",
            expected=fingerprint,
        ) from exc
    except ControllerCheckpointMismatchError as exc:
        raise _tampered(
            "checkpoint_fingerprint_mismatch",
            "the controller checkpoint belongs to a different run than the manifest",
            expected=fingerprint,
        ) from exc
    except ControllerCheckpointCorruptError as exc:
        raise _tampered(f"checkpoint_{exc.code}", f"the controller checkpoint is invalid: {exc}") from exc


def _replay_archive(config: Config, run_dir: Path, objective_schema: object) -> dict:
    engine = ArchiveEventReplayEngine(config, metric_order=_metric_names(objective_schema))
    try:
        result = engine.replay_run_dir(run_dir)
    except ArchiveEventReplayError as exc:
        raise _tampered(
            f"archive_{exc.code}", f"the archive does not replay from history: {exc}"
        ) from exc
    except (OSError, ValueError) as exc:
        raise _tampered("archive_replay_failed", f"the archive could not be replayed: {exc}") from exc
    if result.get("status") != "verified":
        raise _tampered(
            "archive_unverified",
            "the manifest does not commit to the archive state and admission stream",
            expected="verified",
            actual=result.get("status"),
            remedy="Only runs whose manifest records runtime.history archive evidence can be resumed",
        )
    return result


def plan_runtime_restore(
    run_dir: str | Path,
    config: Config,
    *,
    objective_schema: object,
    problem_dir: str | Path,
    checkpoint_path: str | Path | None = None,
) -> RuntimeRestorePlan:
    """Validate ``run_dir`` for a runtime restore and return the plan.

    Compatibility (problem hash, metric schema, backend count, seed, budget
    limits) is checked before the checkpoint, archive or budget counters are
    read. Raises :class:`RuntimeRestoreIncompatibleError` or
    :class:`RuntimeRestoreTamperError`; never returns a partial plan.
    """

    if not isinstance(config, Config):
        raise TypeError("config must be a Config")
    run_path = Path(run_dir).resolve(strict=False)
    manifest = read_run_manifest(run_path)
    identity = validate_restore_compatibility(
        manifest,
        config,
        objective_schema=objective_schema,
        problem_dir=problem_dir,
        run_dir=run_path,
    )
    checkpoint = _load_checkpoint(manifest, run_path, checkpoint_path)
    archive = _replay_archive(config, run_path, objective_schema)
    budget = pre_apply_budget(
        config, manifest_snapshot=_snapshot_from_manifest(manifest), checkpoint=checkpoint
    )
    notes: list[str] = []
    if checkpoint is not None:
        rng_state, rng_source = dict(checkpoint.rng_state), RNG_SOURCE_CHECKPOINT
    else:
        rng_state = _manifest_rng_record(manifest, expected_seed=config.seed)
        rng_source = None if rng_state is None else RNG_SOURCE_MANIFEST
        if rng_state is None:
            notes.append("no saved RNG state; the run RNG restarts from config.seed")
    if budget.exhausted_limits:
        notes.append(
            "pre-applied consumption already reaches "
            + ", ".join(budget.exhausted_limits)
            + "; a resumed run stops at its first budget check"
        )
    status = _manifest_runtime(manifest).get("status")
    return RuntimeRestorePlan(
        run_dir=run_path,
        identity=identity,
        checkpoint=checkpoint,
        rng_state=rng_state,
        rng_source=rng_source,
        archive_replay=archive,
        budget=budget,
        prior_status=status if isinstance(status, str) else None,
        notes=tuple(notes),
    )


#: Progress counters a resume re-derives by running the interrupted generation
#: again; raising them would end the resumed run early and change its trace.
_PROGRESS_COUNTERS = frozenset({"generations_started", "generations_completed"})


def apply_runtime_restore_plan(
    budget: RunBudget,
    plan: RuntimeRestorePlan,
    *,
    source_run_dir: str | Path,
    checkpoint: ControllerCheckpoint,
) -> dict:
    """Carry a validated plan's consumption into a resumed run's budget.

    ``budget`` is the budget ``evolve`` rebuilt from ``checkpoint`` and charged
    with the dispatch-intent reservations. The plan must have been made from
    the same run directory and the same checkpoint record. Each consumed
    counter is then raised to the plan's value when that is larger, never
    summed, so work already reserved is not charged twice. Generation progress
    counters are left alone, because the resume runs the interrupted generation
    again. The prior runtime and its resume segments come from the plan when it
    saw more runtime than the checkpoint. Returns the
    ``libreevolve.runtime_restore_applied.v1`` record.
    """

    if not isinstance(plan, RuntimeRestorePlan):
        raise TypeError("plan must be a RuntimeRestorePlan")
    if not isinstance(budget, RunBudget):
        raise TypeError("budget must be a RunBudget")
    source = Path(source_run_dir).resolve(strict=False)
    if plan.run_dir != source:
        raise _tampered(
            "plan_source_mismatch",
            "the restore plan was made for a different run directory than the resume",
            remedy="Plan and resume the same source run directory",
        )
    if plan.checkpoint is None or (
        plan.checkpoint.to_record()["payload_sha256"] != checkpoint.to_record()["payload_sha256"]
    ):
        raise _tampered(
            "plan_checkpoint_mismatch",
            "the controller checkpoint changed between restore validation and resume",
        )
    raised: dict[str, dict] = {}
    for name, planned in plan.budget.consumed.items():
        if name in _PROGRESS_COUNTERS or name == "runtime_seconds":
            continue
        current = getattr(budget, name, None)
        if isinstance(planned, Mapping) and isinstance(current, dict):
            for role, value in planned.items():
                before = current.get(role, 0)
                if value > before:
                    current[role] = value
                    raised[f"{name}.{role}"] = {"from": before, "to": value}
        elif isinstance(current, (int, float)) and not isinstance(current, bool):
            if planned > current:
                setattr(budget, name, planned)
                raised[name] = {"from": current, "to": planned}
    runtime_before = budget.prior_runtime_seconds
    runtime_carried = plan.budget.prior_runtime_seconds > runtime_before
    if runtime_carried:
        budget.prior_runtime_seconds = plan.budget.prior_runtime_seconds
        budget.prior_resume_segments = [dict(item) for item in plan.budget.prior_resume_segments]
    try:
        budget.snapshot()
    except (BudgetSnapshotError, ValueError) as exc:
        raise _tampered(
            "budget_snapshot_malformed", f"the restored budget is invalid: {exc}"
        ) from exc
    return {
        "schema": RUNTIME_RESTORE_APPLIED_SCHEMA,
        "source_run_dir_name": source.name,
        "identity": plan.identity.to_record(),
        "archive_replay_status": plan.archive_replay.get("status"),
        "budget_sources": list(plan.budget.sources),
        "raised_counters": raised,
        "prior_runtime_seconds_carried": runtime_carried,
        "prior_resume_segment_count": len(budget.prior_resume_segments),
        "uncertain_evaluations": plan.budget.uncertain_evaluations,
        "pending_resubmissions": plan.budget.pending_resubmissions,
        "open_proposal_intents": plan.budget.open_proposal_intents,
    }


__all__ = [
    "RUNTIME_RESTORE_APPLIED_SCHEMA",
    "apply_runtime_restore_plan",
    "BUDGET_SOURCE_CHECKPOINT",
    "BUDGET_SOURCE_MANIFEST",
    "CODEX_WORKSPACE_DIRNAME",
    "BudgetPreApplication",
    "OutstandingWork",
    "KIND_INCOMPATIBLE",
    "KIND_TAMPERED",
    "RNG_SOURCE_CHECKPOINT",
    "RESTORE_IDENTITY_EXCLUDED_DIRS",
    "RNG_SOURCE_MANIFEST",
    "RUNTIME_RESTORE_DIAGNOSTIC_SCHEMA",
    "RUNTIME_RESTORE_PLAN_SCHEMA",
    "RuntimeRestoreError",
    "RuntimeRestoreIdentity",
    "RuntimeRestoreIncompatibleError",
    "RuntimeRestorePlan",
    "RuntimeRestoreTamperError",
    "live_problem_restore_hash",
    "live_restore_identity",
    "outstanding_work",
    "metric_schema_sha256",
    "plan_runtime_restore",
    "pre_apply_budget",
    "problem_restore_hash",
    "read_run_manifest",
    "recorded_restore_identity",
    "validate_restore_compatibility",
]
