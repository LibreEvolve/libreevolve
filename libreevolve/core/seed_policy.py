"""Initial-program (seed) policy: validity enforcement, island plan, origins.

Three pieces decide how generation zero starts:

* ``initial_program_validity_policy``: ``permissive_baseline`` (default)
  logs invalid seeds and evolves anyway; ``alphaevolve_strict`` stops the run
  after seed evaluation, before any mutation prompt or LLM call, when a seed
  fails evaluator validity, lacks a declared metric, or was edited after its
  digest was pinned. :func:`require_valid_initial_programs` raises the typed
  :class:`InitialProgramValidityError`; :func:`initial_program_validity_exit`
  turns it into the manifest ``runtime.initial_program_validity`` record.
  Under strict, each seed is classified before admission and a rejected seed
  never enters the archive (:func:`strict_rejects_seed`); a strict stop then
  returns no best program, exports nothing and emits
  :class:`InitialProgramValidityWarning`, so ``libreevolve run`` exits
  non-zero. Rejected seeds stay inspectable in ``history.jsonl`` and
  ``failure_history.jsonl``.
* ``seed_island_assignment``: ``admission_round_robin`` (default) keeps the
  island model's rotation, which only advances on a search-state change.
  ``seed_index_modulo`` pins seed ``i`` to island ``i % n_islands``
  regardless of earlier admission outcomes. The pin travels in program
  metadata under :data:`SEED_ISLAND_METADATA_KEY`, so archive event replay
  and resume rebuild the same placement from ``history.jsonl``. Island 0 is
  the ``star`` topology hub, so the first seed always lands on the hub.
* ``seed_idea_origins``: optional per-seed ``seed_idea_origin`` labels
  (``simple_baseline``, ``random_construction``, ``researcher_hint``). One
  label applies to every seed; otherwise give exactly one per seed. Labels
  are merged into the seed source records, which the manifest
  (``seed_sources``) and every seed history row carry.

Seed validity is judged on the evaluator's public metrics only: held-out
cases never reach seed evaluation, prompts or this decision.

This module imports nothing from the loop, the database or the loader, so
``core.config`` can use its constants without an import cycle.
"""
from __future__ import annotations

import warnings
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

PERMISSIVE_BASELINE = "permissive_baseline"
ALPHAEVOLVE_STRICT = "alphaevolve_strict"
INITIAL_PROGRAM_VALIDITY_POLICIES: frozenset[str] = frozenset(
    {PERMISSIVE_BASELINE, ALPHAEVOLVE_STRICT}
)
STRICT_STOP_REASON = "invalid_initial_programs"

SEED_IDEA_ORIGIN_CHOICES: tuple[str, ...] = (
    "simple_baseline",
    "random_construction",
    "researcher_hint",
)

ADMISSION_ROUND_ROBIN = "admission_round_robin"
SEED_INDEX_MODULO = "seed_index_modulo"
SEED_ISLAND_ASSIGNMENTS: frozenset[str] = frozenset(
    {ADMISSION_ROUND_ROBIN, SEED_INDEX_MODULO}
)
SEED_ISLAND_METADATA_KEY = "seed_island_assignment"


class InitialProgramValidityError(RuntimeError):
    """``alphaevolve_strict`` refused to evolve from the evaluated seeds."""

    def __init__(self, report_record: Mapping[str, object]):
        self.report_record = dict(report_record)
        codes = list(self.report_record.get("failure_codes") or [])
        seed_count = self.report_record.get("seed_count")
        self.failure_codes: tuple[str, ...] = tuple(str(code) for code in codes)
        detail = ", ".join(self.failure_codes) if self.failure_codes else "no seeds"
        super().__init__(
            f"{ALPHAEVOLVE_STRICT} stopped before mutation: "
            f"{seed_count} seed(s) checked, failures: {detail}"
        )


STRICT_SEED_REJECTION_REASON = "strict_seed_policy_rejected"


class InitialProgramValidityWarning(UserWarning):
    """A strict-policy run stopped without a best program to export."""


def strict_rejects_seed(policy: str, validation: object) -> bool:
    """True when ``alphaevolve_strict`` must keep this seed out of the archive.

    A rejected seed is still evaluated, written to history and to the seed
    failure stream as evidence, but never admitted, promoted or exported.
    ``permissive_baseline`` admits seeds exactly as before.
    """
    return policy == ALPHAEVOLVE_STRICT and getattr(validation, "ok") is not True


def strict_seed_rejection_event(program_id: str, code: str) -> dict[str, object]:
    """Admission-shaped rejection for a seed the strict policy refused.

    It mirrors ``ProgramDatabase.admit()``'s pre-archive rejections so the
    seed failure record stays readable, but it is never written to
    ``archive_events.jsonl``: the archive never saw the seed.
    """
    return {
        "program_id": program_id,
        "admitted": False,
        "reason": STRICT_SEED_REJECTION_REASON,
        "seed_validation_code": code,
        "island_id": None,
        "cell": None,
        "descriptors": {},
        "previous_occupant_id": None,
        "cell_replaced": False,
        "entered_cell": False,
        "entered_elite": False,
        "cell_admitted": False,
        "elite_retained": False,
        "search_state_changed": False,
        "sampling_eligible": False,
        "displaced_elite_ids": [],
    }


def warn_initial_program_validity_stop(record: Mapping[str, object]) -> None:
    """Warn that a strict stop left the run without an exported best program."""
    warnings.warn(
        f"{record.get('message')}. No best program was promoted or exported; "
        "see manifest runtime.initial_program_validity and "
        "failure_history.jsonl.",
        InitialProgramValidityWarning,
        stacklevel=3,
    )


def require_valid_initial_programs(report: object) -> None:
    """Raise :class:`InitialProgramValidityError` when ``report`` blocks evolution.

    ``report`` is a ``SeedValidationReport``; only its ``blocks_evolution``
    flag and ``to_record()`` are used.
    """
    if getattr(report, "blocks_evolution") is True:
        raise InitialProgramValidityError(report.to_record())  # type: ignore[attr-defined]


def initial_program_validity_exit(
    error: InitialProgramValidityError,
) -> dict[str, object]:
    """Return the manifest exit record for a strict-policy stop."""
    return {
        "policy": ALPHAEVOLVE_STRICT,
        "decision": "stopped_before_mutation",
        "stop_reason": STRICT_STOP_REASON,
        "error_type": type(error).__name__,
        "message": str(error),
        "failure_codes": list(error.failure_codes),
        "mutation_llm_calls": 0,
        "best_program_exported": False,
        "report": dict(error.report_record),
    }


def validate_seed_idea_origins(value: object) -> list[str]:
    """Validate the ``seed_idea_origins`` config value; raise ``ValueError``."""
    if not isinstance(value, (list, tuple)):
        raise ValueError("seed_idea_origins must be a list of origin labels")
    origins = list(value)
    for index, origin in enumerate(origins):
        if origin not in SEED_IDEA_ORIGIN_CHOICES:
            raise ValueError(
                f"seed_idea_origins[{index}] must be one of "
                f"{list(SEED_IDEA_ORIGIN_CHOICES)}, got {origin!r}"
            )
    return origins


@dataclass(frozen=True)
class SeedInitializationPlan:
    """Deterministic per-seed island pin and origin label for one run."""

    assignment: str
    n_islands: int
    topology: str
    island_ids: tuple[int | None, ...]
    origins: tuple[str | None, ...]

    def __post_init__(self) -> None:
        if self.assignment not in SEED_ISLAND_ASSIGNMENTS:
            raise ValueError(
                f"seed_island_assignment must be one of {sorted(SEED_ISLAND_ASSIGNMENTS)}"
            )
        if len(self.island_ids) != len(self.origins):
            raise ValueError("seed plan island_ids and origins must align")
        for island_id in self.island_ids:
            if island_id is not None and not 0 <= island_id < self.n_islands:
                raise ValueError("seed plan island_id must be a valid island index")

    @property
    def seed_count(self) -> int:
        return len(self.island_ids)

    def source_record(self, seed_index: int, source: Mapping[str, object]) -> dict:
        """Return ``source`` with this seed's configured ``seed_idea_origin``.

        A source that already declares a different origin is a conflict, not
        something to overwrite silently.
        """
        record = dict(source)
        origin = self.origins[seed_index] if seed_index < self.seed_count else None
        if origin is None:
            return record
        existing = record.get("seed_idea_origin")
        if existing not in (None, "unknown", origin):
            raise ValueError(
                f"seed {seed_index} declares seed_idea_origin {existing!r} but "
                f"config seed_idea_origins gives {origin!r}"
            )
        record["seed_idea_origin"] = origin
        return record

    def source_records(self, sources: Sequence[Mapping[str, object]]) -> list[dict]:
        return [self.source_record(index, source) for index, source in enumerate(sources)]

    def program_metadata(self, seed_index: int) -> dict:
        """Extra seed Program metadata: the island pin, when one applies."""
        island_id = self.island_ids[seed_index]
        if island_id is None:
            return {}
        return {
            SEED_ISLAND_METADATA_KEY: {
                "policy": self.assignment,
                "island_id": island_id,
                "n_islands": self.n_islands,
                "topology": self.topology,
            }
        }


def build_seed_initialization_plan(
    *,
    seed_count: int,
    n_islands: int,
    topology: str,
    assignment: str = ADMISSION_ROUND_ROBIN,
    origins: Sequence[str] = (),
) -> SeedInitializationPlan:
    """Build the plan; raise ``ValueError`` when origins do not fit the seeds."""
    if seed_count < 0:
        raise ValueError("seed_count must be non-negative")
    if n_islands < 1:
        raise ValueError("n_islands must be positive")
    labels = validate_seed_idea_origins(list(origins))
    if not labels:
        per_seed: tuple[str | None, ...] = (None,) * seed_count
    elif len(labels) == 1:
        per_seed = (labels[0],) * seed_count
    elif len(labels) == seed_count:
        per_seed = tuple(labels)
    else:
        raise ValueError(
            f"seed_idea_origins has {len(labels)} labels for {seed_count} seeds; "
            "give one label for all seeds or exactly one per seed"
        )
    if assignment == SEED_INDEX_MODULO:
        island_ids: tuple[int | None, ...] = tuple(
            index % n_islands for index in range(seed_count)
        )
    else:
        island_ids = (None,) * seed_count
    return SeedInitializationPlan(
        assignment=assignment,
        n_islands=n_islands,
        topology=topology,
        island_ids=island_ids,
        origins=per_seed,
    )


def pinned_seed_island(metadata: object, n_islands: int) -> int | None:
    """Return the island a seed is pinned to by its metadata, or ``None``."""
    if not isinstance(metadata, Mapping):
        return None
    pin = metadata.get(SEED_ISLAND_METADATA_KEY)
    if pin is None:
        return None
    if not isinstance(pin, Mapping):
        raise ValueError(f"{SEED_ISLAND_METADATA_KEY} metadata must be an object")
    island_id = pin.get("island_id")
    if type(island_id) is not int or not 0 <= island_id < n_islands:
        raise ValueError(
            f"{SEED_ISLAND_METADATA_KEY}.island_id must be an island index below {n_islands}"
        )
    return island_id
