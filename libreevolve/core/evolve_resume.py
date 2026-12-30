"""Generation-boundary checkpoints and resume bundles for ``evolve()`` (#252).

``evolve(controller_checkpoint=True)`` writes a #606/#633 ``ControllerCheckpoint``
(``libreevolve.controller_checkpoint.v2``) to
``checkpoints/controller_checkpoint.json`` at the top of every generation,
after the previous generation's candidates are all admitted. The checkpoint
journal holds every seed and every proposal step with its evaluation result,
and the run RNG, budget counters and LLM scheduler state at that boundary.

:func:`load_evolve_resume_bundle` reads that checkpoint back together with the
run's ``history.jsonl`` and ``failure_history.jsonl`` and checks that they
agree. ``evolve(resume_from=bundle)`` then continues the run in a *new* run
directory: restored programs are re-admitted in journal order (so the new
run's ``archive_events.jsonl`` and ``history.jsonl`` replay on their own),
evaluations already done are served from the rebuilt evaluation cache, and
the RNG, budget and scheduler come back through
``restore_run_state_from_controller_checkpoint``.

This is a state-continuation resume, not a trace replay. Surfaces listed in
:data:`EVOLVE_RESUME_UNSUPPORTED_SURFACES` start fresh in the resumed run.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import copy
import dataclasses
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import random
import threading
from typing import Any, Callable

from libreevolve.core.async_coordinator import STATUS_EVALUATED
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.controller_checkpoint import (
    CONTROLLER_CHECKPOINT_SCHEMA,
    JOURNAL_ADMISSION,
    JOURNAL_DISPATCH,
    JOURNAL_GENERATION_COMPLETE,
    JOURNAL_PROPOSAL,
    JOURNAL_PROPOSAL_INTENT,
    JOURNAL_SEED,
    STEP_STATUS_LLM_MUTATION_FAILED,
    STEP_STATUS_PROMPT_GUARD_BLOCKED,
    ControllerCheckpoint,
    ControllerCursor,
    controller_checkpoint_path,
    evaluation_result_from_record,
    evaluation_result_record,
    load_controller_checkpoint,
    serialize_rng_state,
    write_controller_checkpoint,
)
from libreevolve.core.evaluator import EvaluationResult
from libreevolve.core.jsonl import StrictJsonlError, strict_json_loads_object
from libreevolve.core.prompt_guards import PROMPT_HOLDOUT_LEAK_ERROR
from libreevolve.population.program import Program
from libreevolve.llm.prompt_roles import validate_prompt_role_label

EVOLVE_RESUME_FINGERPRINT_SCHEMA = "libreevolve.evolve_resume_fingerprint.v1"
EVOLVE_RESUME_BUNDLE_SCHEMA = "libreevolve.evolve_resume_bundle.v1"
EVOLVE_RESUME_RUNTIME_SCHEMA = "libreevolve.evolve_resume.v1"
EVOLVE_CONTROLLER_CHECKPOINT_RUNTIME_SCHEMA = "libreevolve.evolve_controller_checkpoint.v1"
EVOLVE_DISPATCH_INTENT_SCHEMA = "libreevolve.evolve_dispatch_intent.v1"
EVOLVE_DISPATCH_INTENT_FILENAME = "evolve_dispatch_intents.jsonl"

#: Config fields that name where a run is written, not what it computes.
#: A resumed run must write to a new run directory, so these may differ.
RESUME_LOCATION_CONFIG_FIELDS = frozenset(
    {"log_dir", "problem_name", "run_id", "run_collision_policy"}
)

#: Parent strategies the checkpoint journal can record.
CHECKPOINT_PARENT_STRATEGIES = frozenset({"mixed", "explore", "exploit"})

#: State the resumed run does not restore; it starts fresh.
EVOLVE_RESUME_UNSUPPORTED_SURFACES = (
    "prompt_database_bandit_statistics",
    "prompt_sampler_child_observations",
    "llm_backend_reward_history",
    "database_failure_stream",
    "plugin_state",
    "meta_prompt_controller",
    "cross_generation_lookahead",
    "mid_generation_results",
    "llm_tokens_cost_and_seconds_of_uncertain_work",
    "detailed_evaluator_budgets_of_uncertain_work",
)

_EVALUATION_CACHE_METADATA_KEY = "evaluation_cache"


class EvolveResumeError(ValueError):
    """A checkpoint or resume bundle cannot be used for this ``evolve`` call."""

    def __init__(self, message: str, *, code: str = "resume_invalid") -> None:
        super().__init__(message)
        self.code = code


# ----------------------------------------------------------------- identity


def _canonical_sha256(value: object) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def evolve_run_fingerprint(
    config: object,
    *,
    seed_workspace_sha256: Sequence[str],
    evaluation_cache_contract_sha256: str,
) -> str:
    """Return the identity a checkpoint and a resuming ``evolve`` call share.

    It covers config fields except :data:`RESUME_LOCATION_CONFIG_FIELDS` and
    the two unset resurfacing names, plus the seed workspaces and evaluator
    contract, so a resume with a changed search setting, seed or evaluator is
    refused.
    """

    if not dataclasses.is_dataclass(config) or isinstance(config, type):
        raise TypeError("config must be a Config dataclass instance")
    record = {
        field.name: getattr(config, field.name)
        for field in dataclasses.fields(config)
        if field.name not in RESUME_LOCATION_CONFIG_FIELDS
    }
    # These optional fields did not exist in older v1 checkpoints. Preserve
    # their identity when both retain the original behaviour.
    if record.get("resurface_feedback_name") is None and record.get("resurface_descriptor_name") is None:
        record.pop("resurface_feedback_name", None)
        record.pop("resurface_descriptor_name", None)
    # Before descriptor modes, v1 always meant the default mode. Keep exactly
    # that encoding for it; every opt-in mode and the axes remain significant.
    if record.get("map_elites_descriptor_mode") == "default":
        del record["map_elites_descriptor_mode"]
    return _canonical_sha256(
        {
            "schema": EVOLVE_RESUME_FINGERPRINT_SCHEMA,
            "config": record,
            "seed_workspace_sha256": list(seed_workspace_sha256),
            "evaluation_cache_contract_sha256": evaluation_cache_contract_sha256,
        }
    )


def validate_resume_options(
    config: Any,
    *,
    controller_checkpoint: bool,
    resume_from: "EvolveResumeBundle | None",
    run_dir: Path,
    lookahead_window: int,
) -> None:
    """Refuse checkpoint/resume settings this release cannot honour."""

    if not isinstance(controller_checkpoint, bool):
        raise TypeError("controller_checkpoint must be a bool")
    if resume_from is not None and not isinstance(resume_from, EvolveResumeBundle):
        raise TypeError("resume_from must be an EvolveResumeBundle or None")
    if not controller_checkpoint and resume_from is None:
        return
    if lookahead_window > 1:
        raise EvolveResumeError(
            "controller checkpoints and resume need async_generation_window 1: "
            "cross-generation lookahead keeps candidates pending across generations",
            code="lookahead_unsupported",
        )
    if int(getattr(config, "meta_prompt_interval", 0)) > 0:
        raise EvolveResumeError(
            "controller checkpoints and resume do not support meta_prompt_interval > 0: "
            "meta-prompt controller state is not checkpointed",
            code="meta_prompt_unsupported",
        )
    if config.parent_selection_strategy not in CHECKPOINT_PARENT_STRATEGIES:
        raise EvolveResumeError(
            "controller checkpoints record only the mixed, explore and exploit "
            f"parent strategies, not {config.parent_selection_strategy!r}",
            code="parent_strategy_unsupported",
        )
    if resume_from is not None:
        source = Path(resume_from.source_run_dir).resolve(strict=False)
        if source == Path(run_dir).resolve(strict=False):
            raise EvolveResumeError(
                "a resumed run must write to a new run directory, not its source",
                code="resume_same_run_dir",
            )
        if resume_from.proposals_per_generation != config.proposals_per_generation:
            raise EvolveResumeError(
                "resume bundle proposals_per_generation differs from config",
                code="fingerprint_mismatch",
            )


# ---------------------------------------------------------- dispatch intents


def dispatch_intent_path(run_dir: str | Path) -> Path:
    return controller_checkpoint_path(run_dir).parent / EVOLVE_DISPATCH_INTENT_FILENAME


class EvolveDispatchIntentLog:
    """Durable record of LLM requests and evaluations started since the last checkpoint.

    Each row is appended and ``fsync``-ed *before* the request or evaluation
    is dispatched, and the log is emptied after every checkpoint write. A
    resume charges every row as uncertain work, so work a crash left after
    the checkpoint (finished, unflushed or never sent) counts against the
    limits exactly once or more, never zero times. Thread safe: evaluator
    workers append from their own threads.
    """

    def __init__(self, run_dir: Path) -> None:
        self.path = dispatch_intent_path(run_dir)
        self._lock = threading.Lock()
        self._sequence = 0
        self.rows_written = 0
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)

    def _append(self, row: dict) -> None:
        with self._lock:
            self._sequence += 1
            record = {"schema": EVOLVE_DISPATCH_INTENT_SCHEMA, "sequence": self._sequence, **row}
            line = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
            self.rows_written += 1

    def record_llm_request(self, *, step: int, role: str, reserved_calls: int) -> None:
        if reserved_calls <= 0:
            return
        self._append(
            {
                "kind": "llm_request",
                "step": int(step),
                "role": role,
                "llm_calls": int(reserved_calls),
                "llm_provider_attempts": int(reserved_calls),
            }
        )

    def wrap_evaluate(self, evaluate: Callable[..., Any]) -> Callable[..., Any]:
        def evaluate_with_intent(*args: Any, **kwargs: Any) -> Any:
            self._append({"kind": "evaluation", "evaluations": 1})
            return evaluate(*args, **kwargs)

        return evaluate_with_intent


def load_dispatch_intent_charges(path: Path) -> dict:
    """Sum the uncertain charges in a dispatch intent log.

    A final line without a newline was being written when the run stopped;
    its row was not yet durable, so its work was never dispatched.
    """

    charges, _ = _read_dispatch_intents(path, required=False)
    return charges


def _read_dispatch_intents(path: Path, *, required: bool) -> tuple[dict[str, int], set[int]]:
    """Read counters and actual dispatched steps from the same durable prefix."""
    charges = {"evaluations": 0, "llm_calls": 0, "llm_provider_attempts": 0}
    mutation_steps: set[int] = set()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        if not required:
            return charges, mutation_steps
        # An empty log is a valid checkpoint boundary. A missing log might
        # instead mean that the backup omitted outstanding work.
        raise _bundle_error("dispatch intent log is missing", "checkpoint_source_mismatch") from exc
    except (OSError, UnicodeError) as exc:
        raise _bundle_error("dispatch intent log is unreadable", "intent_log_corrupt") from exc
    lines = text.split("\n")
    complete = lines[:-1]  # the last element is "" or a torn row
    previous_sequence: int | None = None
    for number, line in enumerate(complete, start=1):
        def corrupt(detail: str) -> EvolveResumeError:
            return _bundle_error(
                f"dispatch intent line {number} {detail}", "intent_log_corrupt"
            )

        try:
            row = strict_json_loads_object(line, source="dispatch intent")
        except StrictJsonlError as exc:
            raise corrupt("is not a valid JSON object") from exc
        if row.get("schema") != EVOLVE_DISPATCH_INTENT_SCHEMA:
            raise corrupt("has an unsupported schema")
        sequence = row.get("sequence")
        if (type(sequence) is not int or sequence < 1 or
                (previous_sequence is not None and sequence != previous_sequence + 1)):
            raise corrupt("has an invalid sequence")
        previous_sequence = sequence
        kind = row.get("kind")
        if kind == "llm_request":
            if set(row) != {
                "schema", "sequence", "kind", "step", "role",
                "llm_calls", "llm_provider_attempts",
            }:
                raise corrupt("has invalid request fields")
            step, calls, attempts = row["step"], row["llm_calls"], row["llm_provider_attempts"]
            if type(step) is not int or step < 0:
                raise corrupt("has an invalid step")
            try:
                validate_prompt_role_label(row["role"])
            except ValueError as exc:
                raise corrupt("has an invalid role") from exc
            if (type(calls) is not int or type(attempts) is not int or
                    calls <= 0 or calls != attempts):
                raise corrupt("has invalid request reservations")
            charges["llm_calls"] += calls
            charges["llm_provider_attempts"] += attempts
            if row["role"] == "mutation":
                mutation_steps.add(step)
        elif kind == "evaluation":
            if (set(row) != {"schema", "sequence", "kind", "evaluations"} or
                    type(row["evaluations"]) is not int or row["evaluations"] != 1):
                raise corrupt("has invalid evaluation fields")
            charges["evaluations"] += 1
        else:
            raise corrupt("has an unsupported kind")
    return charges, mutation_steps


# ----------------------------------------------------------------- recorder


@dataclass
class _Step:
    candidate_id: str
    parent_id: str
    strategy: str
    workspace: dict
    status: str
    result: dict | None


class EvolveCheckpointRecorder:
    """Collect ``evolve`` seeds and steps and write generation-boundary checkpoints.

    Steps may finish out of order (an async window admits after later
    proposals were prepared, and a skipped step is recorded at once), so they
    are buffered by step index and journaled in step order at each boundary.
    Main thread only.
    """

    def __init__(
        self,
        run_dir: Path,
        *,
        run_fingerprint: str,
        seed_count: int,
        total_steps: int,
        proposals_per_generation: int,
        resumed_from: ControllerCheckpoint | None = None,
    ) -> None:
        self.path = controller_checkpoint_path(run_dir)
        self.run_fingerprint = run_fingerprint
        self.seed_count = int(seed_count)
        self.total_steps = int(total_steps)
        self.proposals_per_generation = int(proposals_per_generation)
        self._journal: list[dict] = []
        self._seeds_completed = 0
        self._next_step = 0
        self._generations = 0
        if resumed_from is not None:
            self._journal = [dict(event) for event in resumed_from.journal]
            self._seeds_completed = resumed_from.cursor.seeds_completed
            self._next_step = resumed_from.cursor.next_step
            self._generations = resumed_from.cursor.generations_completed
        self._strategies: dict[int, str] = {}
        self._steps: dict[int, _Step] = {}
        self.checkpoints_written = 0
        self.intents = EvolveDispatchIntentLog(run_dir)
        self.record: dict = {
            "schema": EVOLVE_CONTROLLER_CHECKPOINT_RUNTIME_SCHEMA,
            "checkpoint_schema": CONTROLLER_CHECKPOINT_SCHEMA,
            "path": "/".join(self.path.parts[-2:]),
            "run_fingerprint": run_fingerprint,
            "checkpoints_written": 0,
            "last_generations_completed": None,
            "last_next_step": None,
            "dispatch_intent_schema": EVOLVE_DISPATCH_INTENT_SCHEMA,
            "dispatch_intent_path": "/".join(dispatch_intent_path(run_dir).parts[-2:]),
        }

    def record_seed(
        self,
        index: int,
        candidate_id: str,
        workspace: CandidateWorkspace,
        result: EvaluationResult,
    ) -> None:
        self._journal.append({"kind": JOURNAL_DISPATCH, "candidate_id": candidate_id})
        self._journal.append(
            {
                "kind": JOURNAL_SEED,
                "index": int(index),
                "candidate_id": candidate_id,
                "workspace": workspace.to_dict(),
                "result": evaluation_result_record(result),
            }
        )
        self._seeds_completed += 1

    def note_strategy(self, step: int, strategy: str) -> None:
        if strategy not in {"explore", "exploit"}:
            raise EvolveResumeError(
                f"step {step} used parent strategy {strategy!r}, which the checkpoint "
                "journal cannot record",
                code="parent_strategy_unsupported",
            )
        self._strategies[int(step)] = strategy

    def record_step(
        self,
        step: int,
        *,
        candidate_id: str,
        parent_id: str,
        workspace: CandidateWorkspace,
        status: str,
        result: EvaluationResult | None,
    ) -> None:
        step = int(step)
        if step in self._steps or step < self._next_step:
            raise EvolveResumeError(f"checkpoint step {step} was recorded twice")
        if (status == STATUS_EVALUATED) != (result is not None):
            raise EvolveResumeError("only an evaluated step carries a result")
        self._steps[step] = _Step(
            candidate_id=candidate_id,
            parent_id=parent_id,
            strategy=self._strategies.pop(step, "exploit"),
            workspace=workspace.to_dict(),
            status=status,
            result=None if result is None else evaluation_result_record(result),
        )

    def write(
        self,
        *,
        generations_completed: int,
        rng: random.Random,
        budget: Any,
        scheduler_state: Mapping[str, object] | None,
    ) -> Path:
        """Journal every step before ``generations_completed`` and write a checkpoint."""

        boundary = int(generations_completed) * self.proposals_per_generation
        while self._next_step < boundary:
            step = self._steps.pop(self._next_step, None)
            if step is None:
                raise EvolveResumeError(
                    f"checkpoint step {self._next_step} finished without a record",
                    code="journal_incomplete",
                )
            # v2 journal shape: intent before the proposal, dispatch before
            # the admission. A skipped step's dispatch resolves at admission
            # with no result, as a cache hit's does with one.
            self._journal.append(
                {
                    "kind": JOURNAL_PROPOSAL_INTENT,
                    "step": self._next_step,
                    "parent_id": step.parent_id,
                    "strategy": step.strategy,
                }
            )
            self._journal.append(
                {
                    "kind": JOURNAL_PROPOSAL,
                    "step": self._next_step,
                    "candidate_id": step.candidate_id,
                    "parent_id": step.parent_id,
                    "strategy": step.strategy,
                    "workspace": step.workspace,
                }
            )
            self._journal.append({"kind": JOURNAL_DISPATCH, "candidate_id": step.candidate_id})
            self._journal.append(
                {
                    "kind": JOURNAL_ADMISSION,
                    "step": self._next_step,
                    "candidate_id": step.candidate_id,
                    "status": step.status,
                    "result": step.result,
                }
            )
            self._next_step += 1
            if self._next_step % self.proposals_per_generation == 0:
                self._generations += 1
                self._journal.append(
                    {"kind": JOURNAL_GENERATION_COMPLETE, "generation": self._generations}
                )
        checkpoint = ControllerCheckpoint(
            run_fingerprint=self.run_fingerprint,
            cursor=ControllerCursor(
                seed_count=self.seed_count,
                seeds_completed=self._seeds_completed,
                next_step=self._next_step,
                total_steps=self.total_steps,
                proposals_per_generation=self.proposals_per_generation,
                generations_completed=self._generations,
            ),
            journal=tuple(self._journal),
            pending=(),
            rng_state=serialize_rng_state(rng),
            budget_snapshot=budget.snapshot(),
            budget_counters=budget.consumed_counters(),
            scheduler_state=None if scheduler_state is None else dict(scheduler_state),
        )
        path = write_controller_checkpoint(self.path, checkpoint)
        # Work up to here is in the checkpoint's counters. A crash before this
        # reset charges it twice on resume: conservative, never under.
        self.intents.reset()
        self.checkpoints_written += 1
        self.record["checkpoints_written"] = self.checkpoints_written
        self.record["last_generations_completed"] = self._generations
        self.record["last_next_step"] = self._next_step
        return path


# ------------------------------------------------------------------- bundle


@dataclass(frozen=True)
class RestoredEntry:
    """One seed or evaluated step to re-admit, in journal order."""

    kind: str  # "seed" or "generated"
    index: int  # seed index or proposal step
    program: Program
    workspace: CandidateWorkspace
    result: EvaluationResult

    @property
    def evaluation_cache_stored(self) -> bool:
        cache = self.result.metadata.get(_EVALUATION_CACHE_METADATA_KEY)
        return isinstance(cache, Mapping) and cache.get("status") == "stored"

    def cacheable_result(self) -> EvaluationResult:
        """The result as the evaluation cache stored it (without its cache record)."""

        result = copy.deepcopy(self.result)
        result.metadata.pop(_EVALUATION_CACHE_METADATA_KEY, None)
        return result


@dataclass(frozen=True)
class EvolveResumeBundle:
    """A validated checkpoint plus the programs and failures it covers."""

    source_run_dir: Path
    checkpoint: ControllerCheckpoint
    entries: tuple[RestoredEntry, ...]
    failure_records: tuple[dict, ...]
    validation: dict
    uncertain_charges: dict = dataclasses.field(default_factory=dict)
    # The source run's candidate status ledger (#325), present only when it
    # ran a non-default candidate status policy; the resume verifies its
    # replayed admissions against it.
    candidate_status_ledger: dict | None = None

    @property
    def run_fingerprint(self) -> str:
        return self.checkpoint.run_fingerprint

    @property
    def generations_completed(self) -> int:
        return self.checkpoint.cursor.generations_completed

    @property
    def proposals_per_generation(self) -> int:
        return self.checkpoint.cursor.proposals_per_generation

    @property
    def start_step(self) -> int:
        return self.checkpoint.cursor.next_step

    def runtime_record(
        self,
        *,
        llm_scheduler_restored: bool,
        evaluation_cache_entries_restored: int,
        migration_rounds_replayed: int,
    ) -> dict:
        restored = ["run_rng", "run_budget"]
        if self.entries:
            restored += ["archive_admissions", "history_programs"]
        if evaluation_cache_entries_restored:
            restored.append("evaluation_cache")
        if self.failure_records:
            restored.append("adaptive_mutation_recent_failures")
        if migration_rounds_replayed:
            restored.append("migration_rounds")
        if llm_scheduler_restored:
            restored.append("llm_scheduler")
        return {
            "schema": EVOLVE_RESUME_RUNTIME_SCHEMA,
            "resume_kind": "generation_boundary_state_continuation",
            "source_run_dir_name": self.source_run_dir.name,
            "checkpoint_schema": CONTROLLER_CHECKPOINT_SCHEMA,
            "run_fingerprint": self.run_fingerprint,
            "generations_completed": self.generations_completed,
            "start_step": self.start_step,
            "seeds_restored": self.validation["seeds_restored"],
            "candidates_restored": self.validation["candidates_restored"],
            "skipped_steps_restored": self.validation["skipped_steps_restored"],
            "failure_records_restored": len(self.failure_records),
            "evaluation_cache_entries_restored": int(evaluation_cache_entries_restored),
            "migration_rounds_replayed": int(migration_rounds_replayed),
            "llm_scheduler_restored": bool(llm_scheduler_restored),
            "uncertain_charges": dict(self.uncertain_charges),
            "restored_surfaces": restored,
            "unsupported_surfaces": list(EVOLVE_RESUME_UNSUPPORTED_SURFACES),
            "trace_replay": False,
        }


def _bundle_error(message: str, code: str) -> EvolveResumeError:
    return EvolveResumeError(f"resume bundle is invalid: {message}", code=code)


def _recorded_work(path: Path) -> dict[str, int]:
    """Count completed operations, including any not yet in program history."""
    from libreevolve.core.budget_contract import validate_controller_budget_event
    from libreevolve.core.jsonl import iter_strict_jsonl_objects

    totals = {"evaluations": 0, "llm_calls": 0, "llm_provider_attempts": 0}
    try:
        for row in iter_strict_jsonl_objects(path):
            event = validate_controller_budget_event(row)
            if event["kind"] in ("seed_evaluation", "candidate_evaluation"):
                totals["evaluations"] += 1
            elif event["kind"] == "llm_call":
                totals["llm_calls"] += 1
                totals["llm_provider_attempts"] += event.get("provider_attempts", 0)
    except (ValueError, OSError) as exc:
        raise _bundle_error("invalid controller budget event stream", "budget_events_corrupt") from exc
    return totals


def _check_source_progress(
    source: Path,
    checkpoint: ControllerCheckpoint,
    runtime: Mapping[str, Any],
    programs: Mapping[str, Program],
    failures: Sequence[Mapping[str, Any]],
    covered: set[str],
    charges: Mapping[str, int],
    mutation_steps: set[int],
) -> None:
    """Reject mixed backups before returning authority to run more work.

    The recorder commits each full generation before starting the next.
    Only one partial generation may follow the saved cursor. Intent rows may
    overestimate work (including a crash before log rotation), but a retry
    reservation for one proposal cannot cover a different proposal.
    """
    def mismatch(detail: str) -> EvolveResumeError:
        return _bundle_error(detail, "checkpoint_source_mismatch")

    cursor = checkpoint.cursor
    published = runtime.get("evolve_controller_checkpoint")
    if isinstance(published, Mapping):
        if published.get("run_fingerprint", checkpoint.run_fingerprint) != checkpoint.run_fingerprint:
            raise mismatch("manifest and checkpoint run fingerprints disagree")
        for field, saved in (
            ("last_next_step", cursor.next_step),
            ("last_generations_completed", cursor.generations_completed),
        ):
            reported = published.get(field)
            if reported is not None and (type(reported) is not int or reported > saved):
                raise mismatch(f"manifest {field} is inconsistent with the saved cursor")

    def check_budget(consumed: object) -> None:
        if not isinstance(consumed, Mapping):
            return
        for key, reserved in charges.items():
            value = consumed.get(key, 0)
            if type(value) is not int or value < 0:
                raise mismatch(f"invalid recorded counter for {key}")
            if value > checkpoint.budget_counters[key] + reserved:
                if key == "llm_provider_attempts":
                    # Adapter retries can consume several attempts per call.
                    # A call reservation alone cannot prove those are covered.
                    raise _bundle_error(
                        "provider attempts exceed durable reservations, possibly due to retries",
                        "insufficient_provider_reservation",
                    )
                raise mismatch(f"{key} exceeds checkpoint and dispatch reservations")

    check_budget(runtime.get("consumed"))
    events = source / "controller_budget_events.jsonl"
    if events.exists():
        # In a resumed run the stream may only cover later work, so this is
        # a lower bound. Cache-hit events never consume evaluations.
        check_budget(_recorded_work(events))
    generation = cursor.generations_completed + 1
    end = min(cursor.total_steps, cursor.next_step + cursor.proposals_per_generation)
    window = range(cursor.next_step, end)
    if any(step >= end for step in mutation_steps):
        raise mismatch("mutation intent is beyond the next generation")
    seen: set[int] = set()

    def check_step(step: object, *, dispatched: bool) -> None:
        if type(step) is not int or step not in window or step in seen:
            raise mismatch("history does not fit the next generation")
        if dispatched and step not in mutation_steps:
            raise mismatch("proposal after the checkpoint has no matching mutation intent")
        seen.add(step)

    for program_id, program in programs.items():
        if program_id in covered:
            continue
        batch = program.metadata.get("proposal_batch")
        if program.generation != generation or not isinstance(batch, Mapping):
            raise mismatch("program history is inconsistent with the saved generation")
        check_step(batch.get("loop_proposal_index"), dispatched=True)
        budget = program.metadata.get("budget")
        if isinstance(budget, Mapping):
            check_budget(budget.get("consumed"))

    for row in failures:
        program_id = row["program_id"]
        if program_id in covered or program_id in programs:
            continue
        # Failure-only rows omit proposal_batch. Their generated ID encodes
        # the generation, zero-based loop generation and proposal index.
        prefix = f"candidate-gen-{generation}-{generation - 1}-p"
        if row.get("generation") != generation or not program_id.startswith(prefix):
            raise mismatch("failure history is inconsistent with the saved generation")
        index = program_id[len(prefix):].partition("-")[0]
        if not index.isdecimal() or len(index) > len(str(cursor.proposals_per_generation)):
            raise mismatch("failure history has an invalid proposal index")
        check_step(
            cursor.next_step + int(index),
            dispatched=row.get("error") != PROMPT_HOLDOUT_LEAK_ERROR,
        )


def load_evolve_resume_bundle(
    run_dir: str | Path,
    *,
    run_fingerprint: str | None = None,
) -> EvolveResumeBundle:
    """Load and cross-check the checkpoint, history and failures of ``run_dir``.

    Raises the #606 ``ControllerCheckpointError`` subclasses for a missing,
    corrupt or mismatched checkpoint, and :class:`EvolveResumeError` when the
    checkpoint is not at a generation boundary or disagrees with the run's
    ``history.jsonl`` / ``failure_history.jsonl``. Nothing is written.
    """

    from libreevolve.core.archive_event_replay import (
        ArchiveEventReplayError,
        load_history_program_snapshots,
    )
    from libreevolve.core.database import HistoryRestoreError, load_failure_history_records

    from libreevolve.core.jsonl import load_strict_json_object

    source = Path(run_dir)
    checkpoint = load_controller_checkpoint(
        controller_checkpoint_path(source), run_fingerprint=run_fingerprint
    )
    runtime: Mapping[str, Any] = {}
    manifest_path = source / "manifest.json"
    if manifest_path.exists():
        try:
            manifest = load_strict_json_object(manifest_path, source="manifest.json")
        except (OSError, ValueError) as exc:
            raise _bundle_error(f"manifest.json is unreadable: {exc}", "manifest_unreadable") from exc
        if isinstance(manifest.get("runtime"), Mapping):
            runtime = manifest["runtime"]
        if runtime.get("status") == "completed":
            raise _bundle_error(
                "the source run completed; resuming it would repeat finished work",
                "source_run_completed",
            )
    cursor = checkpoint.cursor
    if checkpoint.pending:
        raise _bundle_error("checkpoint has pending candidates", "not_generation_boundary")
    if cursor.next_step != cursor.generations_completed * cursor.proposals_per_generation:
        raise _bundle_error("checkpoint is not at a generation boundary", "not_generation_boundary")
    try:
        programs = load_history_program_snapshots(source / "history.jsonl")
    except ArchiveEventReplayError as exc:
        raise _bundle_error(str(exc), "history_unreadable") from exc

    proposals: dict[str, Mapping[str, Any]] = {}
    entries: list[RestoredEntry] = []
    covered_ids: set[str] = set()
    skipped = 0
    for event in checkpoint.journal:
        kind = event["kind"]
        if kind == JOURNAL_SEED:
            entries.append(
                _restored_entry(
                    "seed",
                    event["index"],
                    event["candidate_id"],
                    event["workspace"],
                    event["result"],
                    programs,
                    parent_id=None,
                )
            )
            covered_ids.add(event["candidate_id"])
        elif kind == JOURNAL_PROPOSAL:
            proposals[event["candidate_id"]] = event
        elif kind == JOURNAL_ADMISSION:
            proposal = proposals[event["candidate_id"]]
            covered_ids.add(event["candidate_id"])
            if event["status"] != STATUS_EVALUATED:
                if event["candidate_id"] in programs:
                    raise _bundle_error(
                        f"skipped step {event['step']} has a history program",
                        "history_mismatch",
                    )
                skipped += 1
                continue
            entries.append(
                _restored_entry(
                    "generated",
                    event["step"],
                    event["candidate_id"],
                    proposal["workspace"],
                    event["result"],
                    programs,
                    parent_id=proposal["parent_id"],
                )
            )

    failure_path = source / "failure_history.jsonl"
    records: list[dict] = []
    if failure_path.exists():
        try:
            records = load_failure_history_records(failure_path)
        except HistoryRestoreError as exc:
            raise _bundle_error(str(exc), "failure_history_unreadable") from exc
    uncertain, mutation_steps = _read_dispatch_intents(dispatch_intent_path(source), required=True)
    _check_source_progress(
        source, checkpoint, runtime, programs, records, covered_ids, uncertain, mutation_steps
    )
    failures = [record for record in records if record.get("program_id") in covered_ids]
    seeds = sum(1 for entry in entries if entry.kind == "seed")
    validation = {
        "schema": EVOLVE_RESUME_BUNDLE_SCHEMA,
        "ok": True,
        "run_fingerprint": checkpoint.run_fingerprint,
        "generations_completed": cursor.generations_completed,
        "start_step": cursor.next_step,
        "seeds_restored": seeds,
        "candidates_restored": len(entries) - seeds,
        "skipped_steps_restored": skipped,
        "failure_records_restored": len(failures),
        "history_programs_after_checkpoint": len(set(programs) - covered_ids),
        "uncertain_charges": dict(uncertain),
        "unsupported_surfaces": list(EVOLVE_RESUME_UNSUPPORTED_SURFACES),
    }
    return EvolveResumeBundle(
        source_run_dir=source,
        checkpoint=checkpoint,
        entries=tuple(entries),
        failure_records=tuple(failures),
        validation=validation,
        uncertain_charges=dict(uncertain),
        candidate_status_ledger=_source_candidate_status_ledger(runtime),
    )


def _source_candidate_status_ledger(runtime: Mapping[str, Any]) -> dict | None:
    from libreevolve.population.candidate_status import (
        CandidateStatusError,
        CandidateStatusLedger,
        CandidateStatusPolicy,
    )

    record = runtime.get("candidate_status")
    if record is None:
        return None
    try:
        if not isinstance(record, Mapping) or not isinstance(record.get("ledger"), Mapping):
            raise CandidateStatusError("runtime candidate_status must hold a ledger mapping")
        ledger = record["ledger"]
        policy = CandidateStatusPolicy.from_record(ledger.get("policy"))
        CandidateStatusLedger.restore(ledger, policy)
    except CandidateStatusError as exc:
        raise _bundle_error(
            f"manifest candidate status ledger is malformed: {exc}",
            "candidate_status_unreadable",
        ) from exc
    return copy.deepcopy(dict(ledger))


def _restored_entry(
    kind: str,
    index: int,
    candidate_id: str,
    workspace_record: Mapping[str, Any],
    result_record: Mapping[str, Any],
    programs: Mapping[str, Program],
    *,
    parent_id: str | None,
) -> RestoredEntry:
    program = programs.get(candidate_id)
    if program is None:
        raise _bundle_error(
            f"journal candidate {candidate_id!r} is missing from history.jsonl",
            "history_mismatch",
        )
    workspace = CandidateWorkspace.from_dict(dict(workspace_record))
    result = evaluation_result_from_record(result_record)
    if program.workspace().to_dict() != workspace.to_dict():
        raise _bundle_error(
            f"history workspace of {candidate_id!r} differs from the journal",
            "history_mismatch",
        )
    if program.parent_id != parent_id:
        raise _bundle_error(
            f"history parent of {candidate_id!r} differs from the journal",
            "history_mismatch",
        )
    evaluation = program.evaluation if isinstance(program.evaluation, Mapping) else {}
    if not _same_score(program.fitness, result.fitness) or bool(
        evaluation.get("is_valid")
    ) != bool(result.is_valid):
        raise _bundle_error(
            f"history evaluation of {candidate_id!r} differs from the journal",
            "history_mismatch",
        )
    return RestoredEntry(
        kind=kind,
        index=int(index),
        program=program,
        workspace=workspace,
        result=result,
    )


def _same_score(left: object, right: object) -> bool:
    if left == right:
        return True
    return (
        isinstance(left, float)
        and isinstance(right, float)
        and left != left
        and right != right
    )


def restored_program(entry: RestoredEntry) -> Program:
    """A fresh copy of the entry's program, without its old admission record."""

    program = copy.deepcopy(entry.program)
    if isinstance(program.metadata, dict):
        program.metadata.pop("archive_admission", None)
        program.metadata.pop("failure_record", None)
        program.metadata["resume_restored"] = {
            "schema": EVOLVE_RESUME_RUNTIME_SCHEMA,
            "journal_kind": entry.kind,
            "journal_index": entry.index,
        }
    return program
