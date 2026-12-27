"""Bounded failure memory with negative-sampling controls (issue #328).

:class:`NegativeFailureMemory` keeps a capped, deterministic store of failed
or invalid attempts read from ``failure_history.jsonl`` records, and samples a
bounded number of them into the prompt as "what not to do" examples.

* **Off by default.** :class:`NegativeSamplingPolicy` defaults to
  ``enabled=False``; a disabled memory stores nothing, samples nothing and
  renders nothing, so prompts and parent selection stay byte-identical.
* **Bounded.** ``capacity`` caps stored attempts; ``max_examples`` and
  ``max_prompt_chars`` cap the rendered section, which drops whole lines
  rather than truncating mid-line. Each feedback excerpt is capped too.
* **Deterministic.** Attempts are deduplicated by the mutation (code or diff)
  hash. Eviction is ``oldest`` (least recently seen) or ``least_frequent``,
  both with total tie-breaks. The only random source is a run-local
  ``random.Random(policy.seed)`` that only ``seeded_random`` selection
  advances; its state is saved in :meth:`NegativeFailureMemory.snapshot`.
* **Held-out exclusion.** A record whose error, diff error, evaluation
  summary, mutation text or changed files carry a held-out label (see
  :func:`~libreevolve.core.evidence_partition.count_held_out_labels`) or held-out
  text or paths (via an optional
  :class:`~libreevolve.core.prompt_guards.HoldoutLeakGuard`) is refused
  before anything is stored. The check fails closed: candidate code that
  merely names a ``holdout`` variable is excluded too. Restored snapshots are
  re-checked under the current guard.
* **Sanitized.** Every stored text field goes through secret redaction and
  the prompt-injection marker neutralizer.

Snapshots use the new ``libreevolve.negative_failure_memory.v1`` record; no
frozen cross-tier contract changes. Wiring the memory into the run loop's
checkpoint and config is a follow-up; until then a caller builds it from a
policy mapping and ``failure_history.jsonl`` (or a snapshot) and passes it to
``PromptSampler.build(negative_failure_memory=...)``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import random
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Literal, cast

from libreevolve.core.evidence_partition import count_held_out_labels
from libreevolve.core.prompt_guards import HoldoutLeakGuard
from libreevolve.core.redaction import redact_sensitive_text
from libreevolve.population.failure_memory import (
    FAILURE_CATEGORIES,
    classify_failure_category,
    exception_signature,
    failure_error_text,
    sanitize_failure_text,
)

NEGATIVE_FAILURE_MEMORY_SCHEMA = "libreevolve.negative_failure_memory.v1"
NEGATIVE_SAMPLING_RNG_SCHEMA = "libreevolve.negative_failure_memory.rng.v1"
NEGATIVE_SELECTION_SCHEMA = "libreevolve.negative_failure_selection.v1"
NEGATIVE_SAMPLING_HEADER = "[FAILED ATTEMPTS - what not to do]"

FailureReason = Literal["diff", "compile", "timeout", "invariant", "runtime", "invalid", "other"]
SelectionPolicy = Literal["recent", "frequent", "relevance", "seeded_random"]
EvictionPolicy = Literal["oldest", "least_frequent"]
RecordOutcome = Literal["added", "merged", "held_out_excluded", "skipped", "disabled"]

SELECTION_POLICIES: tuple[str, ...] = ("recent", "frequent", "relevance", "seeded_random")
EVICTION_POLICIES: tuple[str, ...] = ("oldest", "least_frequent")

MAX_CAPACITY = 4096
MAX_PROMPT_EXAMPLES = 16
MAX_PROMPT_CHARS = 8000
MIN_PROMPT_CHARS = len(NEGATIVE_SAMPLING_HEADER) + 2
MAX_FEEDBACK_CHARS = 1000
MAX_SIGNATURE_CHARS = 200
MAX_LINEAGE_IDS = 8
MAX_FILES = 8
MAX_ID_CHARS = 200
MAX_SEED = 2**63 - 1
_MT19937_STATE_LENGTH = 625

_POLICY_FIELDS = frozenset(
    {
        "enabled",
        "capacity",
        "max_examples",
        "max_prompt_chars",
        "max_feedback_chars",
        "selection",
        "eviction",
        "seed",
    }
)
# Fields of a failure record that can feed stored or rendered text; these are
# the fields scanned for held-out evidence.
_SCANNED_FIELDS = ("error", "diff_error", "evaluation", "mutation_text", "changed_files")


class NegativeSamplingStateError(ValueError):
    """A snapshot that cannot be restored under the given policy."""


def _positive_int(value: object, name: str, maximum: int, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer in [{minimum}, {maximum}]")
    return value


@dataclass(frozen=True)
class NegativeSamplingPolicy:
    """Config-declared controls for failure memory and negative sampling."""

    enabled: bool = False
    capacity: int = 128
    max_examples: int = 3
    max_prompt_chars: int = 2000
    max_feedback_chars: int = 240
    selection: SelectionPolicy = "recent"
    eviction: EvictionPolicy = "oldest"
    seed: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("enabled must be a boolean")
        _positive_int(self.capacity, "capacity", MAX_CAPACITY)
        _positive_int(self.max_examples, "max_examples", MAX_PROMPT_EXAMPLES)
        _positive_int(
            self.max_prompt_chars, "max_prompt_chars", MAX_PROMPT_CHARS, MIN_PROMPT_CHARS
        )
        _positive_int(self.max_feedback_chars, "max_feedback_chars", MAX_FEEDBACK_CHARS)
        if self.selection not in SELECTION_POLICIES:
            raise ValueError(f"selection must be one of {', '.join(SELECTION_POLICIES)}")
        if self.eviction not in EVICTION_POLICIES:
            raise ValueError(f"eviction must be one of {', '.join(EVICTION_POLICIES)}")
        _positive_int(self.seed, "seed", MAX_SEED, 0)

    @classmethod
    def from_mapping(cls, value: Mapping[str, object] | None) -> NegativeSamplingPolicy:
        """Parse a config mapping (for example a YAML section); ``None`` is the default."""
        if value is None:
            return cls()
        if not isinstance(value, Mapping):
            raise ValueError("negative sampling policy must be a mapping")
        unknown = sorted(str(key) for key in value if key not in _POLICY_FIELDS)
        if unknown:
            raise ValueError(f"unknown negative sampling policy fields: {', '.join(unknown)}")
        return cls(**{str(key): item for key, item in value.items()})  # type: ignore[arg-type]

    def to_record(self) -> dict:
        return {
            "enabled": self.enabled,
            "capacity": self.capacity,
            "max_examples": self.max_examples,
            "max_prompt_chars": self.max_prompt_chars,
            "max_feedback_chars": self.max_feedback_chars,
            "selection": self.selection,
            "eviction": self.eviction,
            "seed": self.seed,
        }


@dataclass
class FailedAttempt:
    """One deduplicated failed or invalid attempt."""

    dedup_key: str
    reason: FailureReason
    signature: str
    feedback_excerpt: str
    changed_files: tuple[str, ...] = ()
    program_ids: tuple[str, ...] = ()
    parent_ids: tuple[str, ...] = ()
    first_generation: int | None = None
    last_generation: int | None = None
    occurrence_count: int = 1
    first_sequence: int = 0
    last_sequence: int = 0

    def to_record(self) -> dict:
        return {
            "dedup_key": self.dedup_key,
            "reason": self.reason,
            "signature": self.signature,
            "feedback_excerpt": self.feedback_excerpt,
            "changed_files": list(self.changed_files),
            "program_ids": list(self.program_ids),
            "parent_ids": list(self.parent_ids),
            "first_generation": self.first_generation,
            "last_generation": self.last_generation,
            "occurrence_count": self.occurrence_count,
            "first_sequence": self.first_sequence,
            "last_sequence": self.last_sequence,
        }

    def render_line(self, max_chars: int) -> str:
        text = f"[{self.reason}] {self.signature}"
        if self.feedback_excerpt and self.feedback_excerpt != self.signature:
            text += f" -- feedback: {self.feedback_excerpt}"
        details = [f"seen {self.occurrence_count}x"]
        if self.changed_files:
            details.append("files: " + ", ".join(self.changed_files))
        text += f" ({'; '.join(details)})"
        return "- " + sanitize_failure_text(text, max_chars)


def _sha256_json(value: object) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _dedup_key(record: Mapping) -> str:
    digest = record.get("mutation_sha256")
    if isinstance(digest, str) and digest:
        return f"mutation_sha256:{sanitize_failure_text(digest, 128)}"
    text = record.get("mutation_text")
    text = text if isinstance(text, str) else ""
    return "mutation_text_sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _optional_id(value: object) -> str | None:
    if isinstance(value, str) and value:
        return sanitize_failure_text(value, MAX_ID_CHARS) or None
    return None


def _optional_generation(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _changed_files(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    files = sorted(
        {
            sanitize_failure_text(path.replace("\\", "/"), MAX_ID_CHARS)
            for path in value
            if isinstance(path, str) and path
        }
    )
    return tuple(files[:MAX_FILES])


def _append_bounded(existing: tuple[str, ...], value: str | None) -> tuple[str, ...]:
    if value is None or value in existing:
        return existing
    return (*existing, value)[-MAX_LINEAGE_IDS:]


def _has_held_out_evidence(texts: Iterable[str], guard: HoldoutLeakGuard | None) -> bool:
    for text in texts:
        if count_held_out_labels(text):
            return True
        if guard is not None and guard.active and guard.scan(text):
            return True
    return False


def _record_has_held_out_evidence(record: Mapping, guard: HoldoutLeakGuard | None) -> bool:
    scanned = {name: record.get(name) for name in _SCANNED_FIELDS}
    if count_held_out_labels(scanned):
        return True
    if guard is None or not guard.active:
        return False
    texts = [json.dumps(scanned, sort_keys=True, ensure_ascii=False, default=str)]
    texts.extend(value for value in scanned.values() if isinstance(value, str))
    texts.append(failure_error_text(record))
    return any(guard.scan(text) for text in texts)


def _serialize_rng(rng: random.Random) -> dict:
    version, internal_state, gauss_next = rng.getstate()
    state = {
        "schema": NEGATIVE_SAMPLING_RNG_SCHEMA,
        "version": version,
        "internal_state": list(internal_state),
        "gauss_next": gauss_next,
    }
    return {**state, "sha256": _sha256_json(state)}


def _restore_rng(record: object) -> random.Random:
    if not isinstance(record, Mapping):
        raise NegativeSamplingStateError("rng_state must be a mapping")
    state = {key: record.get(key) for key in ("schema", "version", "internal_state", "gauss_next")}
    if state["schema"] != NEGATIVE_SAMPLING_RNG_SCHEMA:
        raise NegativeSamplingStateError("rng_state schema is not supported")
    if record.get("sha256") != _sha256_json(state):
        raise NegativeSamplingStateError("rng_state digest does not match its content")
    version = state["version"]
    internal = state["internal_state"]
    gauss = state["gauss_next"]
    if isinstance(version, bool) or not isinstance(version, int):
        raise NegativeSamplingStateError("rng_state version must be an integer")
    if not isinstance(internal, list) or len(internal) != _MT19937_STATE_LENGTH:
        raise NegativeSamplingStateError("rng_state internal_state has the wrong length")
    for item in internal:
        if isinstance(item, bool) or not isinstance(item, int) or not 0 <= item < 2**32:
            raise NegativeSamplingStateError("rng_state internal_state value out of range")
    if gauss is not None and (
        isinstance(gauss, bool) or not isinstance(gauss, (int, float)) or not math.isfinite(gauss)
    ):
        raise NegativeSamplingStateError("rng_state gauss_next must be finite or null")
    rng = random.Random()
    try:
        rng.setstate((version, tuple(internal), None if gauss is None else float(gauss)))
    except (TypeError, ValueError) as exc:
        raise NegativeSamplingStateError(f"rng_state is invalid: {exc}") from exc
    return rng


def _workspace_paths(workspace: object) -> set[str]:
    files = getattr(workspace, "files", workspace)
    if not isinstance(files, Mapping):
        raise TypeError("workspace must be a mapping of path to text or expose .files")
    return {path.replace("\\", "/") for path in files if isinstance(path, str)}


@dataclass
class _Counters:
    sequence: int = 0
    evicted_count: int = 0
    duplicate_count: int = 0
    held_out_excluded_count: int = 0
    skipped_count: int = 0
    sample_draws: int = 0


class NegativeFailureMemory:
    """Capped, deduplicated failure store with seeded negative sampling."""

    def __init__(
        self,
        policy: NegativeSamplingPolicy | None = None,
        *,
        holdout_guard: HoldoutLeakGuard | None = None,
    ) -> None:
        policy = NegativeSamplingPolicy() if policy is None else policy
        if not isinstance(policy, NegativeSamplingPolicy):
            raise TypeError("policy must be a NegativeSamplingPolicy")
        if holdout_guard is not None and not isinstance(holdout_guard, HoldoutLeakGuard):
            raise TypeError("holdout_guard must be a HoldoutLeakGuard or None")
        self.policy = policy
        self.holdout_guard = holdout_guard
        self._entries: dict[str, FailedAttempt] = {}
        self._counters = _Counters()
        self._rng = random.Random(policy.seed)

    # -- construction ------------------------------------------------------

    @classmethod
    def from_failure_history(
        cls,
        path: str | Path,
        policy: NegativeSamplingPolicy,
        *,
        holdout_guard: HoldoutLeakGuard | None = None,
    ) -> NegativeFailureMemory:
        """Rebuild a memory from a validated ``failure_history.jsonl`` stream."""
        from libreevolve.core.database import load_failure_history_records

        memory = cls(policy, holdout_guard=holdout_guard)
        memory.extend(load_failure_history_records(path))
        return memory

    # -- recording ---------------------------------------------------------

    def __len__(self) -> int:
        return len(self._entries)

    def attempts(self) -> list[FailedAttempt]:
        """Stored attempts, oldest first by first sighting."""
        return sorted(
            self._entries.values(), key=lambda a: (a.first_sequence, a.dedup_key)
        )

    def stats(self) -> dict:
        return {
            "entry_count": len(self._entries),
            "capacity": self.policy.capacity,
            "sequence": self._counters.sequence,
            "evicted_count": self._counters.evicted_count,
            "duplicate_count": self._counters.duplicate_count,
            "held_out_excluded_count": self._counters.held_out_excluded_count,
            "skipped_count": self._counters.skipped_count,
            "sample_draws": self._counters.sample_draws,
        }

    def extend(self, records: Iterable[Mapping]) -> dict[str, int]:
        outcomes: dict[str, int] = {}
        for record in records:
            outcome = self.record(record)
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
        return dict(sorted(outcomes.items()))

    def record(self, record: Mapping) -> RecordOutcome:
        """Store one failure record; return what happened to it."""
        if not self.policy.enabled:
            return "disabled"
        if not isinstance(record, Mapping):
            self._counters.skipped_count += 1
            return "skipped"
        if _record_has_held_out_evidence(record, self.holdout_guard):
            self._counters.held_out_excluded_count += 1
            return "held_out_excluded"
        reason = cast(FailureReason, classify_failure_category(record))
        signature = sanitize_failure_text(exception_signature(record), MAX_SIGNATURE_CHARS)
        feedback = sanitize_failure_text(
            failure_error_text(record) or record.get("diff_error"),
            self.policy.max_feedback_chars,
        )
        if _has_held_out_evidence((signature, feedback), self.holdout_guard):
            self._counters.held_out_excluded_count += 1
            return "held_out_excluded"
        generation = _optional_generation(record.get("generation"))
        candidate = FailedAttempt(
            dedup_key=_dedup_key(record),
            reason=reason,
            signature=signature or "unspecified failure",
            feedback_excerpt=feedback,
            changed_files=_changed_files(record.get("changed_files")),
            program_ids=_append_bounded((), _optional_id(record.get("program_id"))),
            parent_ids=_append_bounded((), _optional_id(record.get("parent_id"))),
            first_generation=generation,
            last_generation=generation,
        )
        return self._merge(candidate)

    def _merge(self, candidate: FailedAttempt) -> RecordOutcome:
        self._counters.sequence += 1
        sequence = self._counters.sequence
        existing = self._entries.get(candidate.dedup_key)
        if existing is None:
            candidate.first_sequence = sequence
            candidate.last_sequence = sequence
            self._entries[candidate.dedup_key] = candidate
            self._enforce_capacity()
            return "added"
        self._counters.duplicate_count += 1
        existing.occurrence_count += candidate.occurrence_count
        existing.reason = candidate.reason
        existing.signature = candidate.signature
        if candidate.feedback_excerpt:
            existing.feedback_excerpt = candidate.feedback_excerpt
        existing.changed_files = tuple(
            sorted(set(existing.changed_files) | set(candidate.changed_files))[:MAX_FILES]
        )
        for program_id in candidate.program_ids:
            existing.program_ids = _append_bounded(existing.program_ids, program_id)
        for parent_id in candidate.parent_ids:
            existing.parent_ids = _append_bounded(existing.parent_ids, parent_id)
        generations = [
            value
            for value in (
                existing.first_generation,
                existing.last_generation,
                candidate.first_generation,
                candidate.last_generation,
            )
            if value is not None
        ]
        existing.first_generation = min(generations) if generations else None
        existing.last_generation = max(generations) if generations else None
        existing.last_sequence = sequence
        return "merged"

    def _eviction_key(self, attempt: FailedAttempt) -> tuple:
        if self.policy.eviction == "least_frequent":
            return (attempt.occurrence_count, attempt.last_sequence, attempt.dedup_key)
        return (attempt.last_sequence, attempt.dedup_key)

    def _enforce_capacity(self) -> None:
        while len(self._entries) > self.policy.capacity:
            victim = min(self._entries.values(), key=self._eviction_key)
            del self._entries[victim.dedup_key]
            self._counters.evicted_count += 1

    # -- sampling ----------------------------------------------------------

    def sample(
        self, workspace: object | None = None, *, advance_rng: bool = True
    ) -> list[FailedAttempt]:
        """Select up to ``policy.max_examples`` attempts for a prompt.

        ``recent`` and ``frequent`` rank deterministically; ``relevance``
        ranks by changed-file overlap with ``workspace`` (a path mapping or an
        object exposing ``files``), then recency; ``seeded_random`` draws
        without replacement from the run-local seeded source. During prompt
        packing, pass ``advance_rng=False`` to preview a draw without consuming
        it. Only a section that survives packing consumes the draw.
        """
        if not self.policy.enabled or not self._entries:
            return []
        limit = min(self.policy.max_examples, len(self._entries))
        entries = list(self._entries.values())
        if self.policy.selection == "seeded_random":
            ordered = sorted(entries, key=lambda a: a.dedup_key)
            if not advance_rng:
                return copy.copy(self._rng).sample(ordered, limit)
            self._counters.sample_draws += 1
            return self._rng.sample(ordered, limit)
        if self.policy.selection == "frequent":
            entries.sort(key=lambda a: (-a.occurrence_count, -a.last_sequence, a.dedup_key))
        elif self.policy.selection == "relevance":
            paths = _workspace_paths(workspace) if workspace is not None else set()

            def overlap(attempt: FailedAttempt) -> float:
                if not attempt.changed_files:
                    return 0.0
                return len(set(attempt.changed_files) & paths) / len(attempt.changed_files)

            entries.sort(key=lambda a: (-overlap(a), -a.last_sequence, a.dedup_key))
        else:
            entries.sort(key=lambda a: (-a.last_sequence, a.dedup_key))
        return entries[:limit]

    def render(self, attempts: Sequence[FailedAttempt]) -> str:
        """Render sampled attempts within ``policy.max_prompt_chars``; may be empty."""
        return self._render_with_shown(attempts)[0]

    def _render_with_shown(self, attempts: Sequence[FailedAttempt]) -> tuple[str, list[int]]:
        if not self.policy.enabled or not attempts:
            return "", []
        header = f"\n{NEGATIVE_SAMPLING_HEADER}\n"
        budget = self.policy.max_prompt_chars - len(header)
        line_cap = self.policy.max_feedback_chars + MAX_SIGNATURE_CHARS + 200
        lines: list[str] = []
        shown: list[int] = []
        for index, attempt in enumerate(list(attempts)[: self.policy.max_examples]):
            if not isinstance(attempt, FailedAttempt):
                raise TypeError("attempts must be FailedAttempt instances")
            line = attempt.render_line(line_cap) + "\n"
            if _has_held_out_evidence((line,), self.holdout_guard):
                continue
            if len(line) > budget:
                break
            lines.append(line)
            shown.append(index)
            budget -= len(line)
        if not lines:
            return "", []
        return header + "".join(lines), shown

    def prompt_metadata(self, attempts: Sequence[FailedAttempt], rendered: str) -> dict:
        """Describe the draw; probabilities apply before prompt rendering and packing.

        Empty attempts mean no committed draw (including discarded previews).
        Visibility is reported only when the supplied section matches rendering.
        """
        section, shown = self._render_with_shown(attempts)
        if not rendered or rendered != redact_sensitive_text(section):
            shown = []
        count = len(attempts)
        population = len(self._entries)
        inclusion = Fraction(1)
        ordered = Fraction(1)
        if count and self.policy.selection == "seeded_random":
            inclusion = Fraction(count, population)
            for offset in range(count):
                ordered /= population - offset

        def exact(value: Fraction) -> str:
            return f"{value.numerator}/{value.denominator}"

        return {
            "schema": NEGATIVE_FAILURE_MEMORY_SCHEMA,
            "policy": self.policy.to_record(),
            **self.stats(),
            "sampled_count": len(attempts),
            "sampled": [
                {
                    "dedup_key": attempt.dedup_key,
                    "reason": attempt.reason,
                    "program_ids": list(attempt.program_ids),
                    "parent_ids": list(attempt.parent_ids),
                    "occurrence_count": attempt.occurrence_count,
                }
                for attempt in attempts
            ],
            "rendered_chars": len(rendered),
            "holdout_guard_active": bool(self.holdout_guard and self.holdout_guard.active),
            "selection_diagnostic": {
                "schema": NEGATIVE_SELECTION_SCHEMA,
                "selection": self.policy.selection,
                "population_size": population,
                "sample_size": count,
                "ordered_sample_probability": float(ordered) if count else None,
                "ordered_sample_probability_exact": exact(ordered) if count else None,
                "sampled": [
                    {
                        "dedup_key": attempt.dedup_key,
                        "inclusion_probability": float(inclusion),
                        "inclusion_probability_exact": exact(inclusion),
                        "shown": index in shown,
                    }
                    for index, attempt in enumerate(attempts)
                ],
            },
        }

    # -- snapshot / restore -----------------------------------------------

    def snapshot(self) -> dict:
        """Return a strict-JSON snapshot including the sampler's RNG state."""
        body = {
            "schema": NEGATIVE_FAILURE_MEMORY_SCHEMA,
            "policy": self.policy.to_record(),
            "counters": {
                "sequence": self._counters.sequence,
                "evicted_count": self._counters.evicted_count,
                "duplicate_count": self._counters.duplicate_count,
                "held_out_excluded_count": self._counters.held_out_excluded_count,
                "skipped_count": self._counters.skipped_count,
                "sample_draws": self._counters.sample_draws,
            },
            "entries": [attempt.to_record() for attempt in self.attempts()],
            "rng_state": _serialize_rng(self._rng),
        }
        return {**body, "sha256": _sha256_json(body)}

    @classmethod
    def restore(
        cls,
        state: Mapping,
        policy: NegativeSamplingPolicy,
        *,
        holdout_guard: HoldoutLeakGuard | None = None,
    ) -> NegativeFailureMemory:
        """Rebuild a memory from :meth:`snapshot` output under the same policy.

        The digest, schema and policy must match. Entries are re-sanitized and
        re-checked for held-out evidence under ``holdout_guard``; an entry that
        fails the check is dropped and counted as held-out excluded.
        """
        if not isinstance(state, Mapping):
            raise NegativeSamplingStateError("negative failure memory state must be a mapping")
        if state.get("schema") != NEGATIVE_FAILURE_MEMORY_SCHEMA:
            raise NegativeSamplingStateError(
                f"unsupported negative failure memory schema: {state.get('schema')!r}"
            )
        body = {key: value for key, value in state.items() if key != "sha256"}
        if state.get("sha256") != _sha256_json(body):
            raise NegativeSamplingStateError("snapshot digest does not match its content")
        if state.get("policy") != policy.to_record():
            raise NegativeSamplingStateError(
                "snapshot was written under a different negative sampling policy"
            )
        entries = state.get("entries")
        if not isinstance(entries, list) or len(entries) > policy.capacity:
            raise NegativeSamplingStateError("snapshot entries must be a list within capacity")
        counters = state.get("counters")
        if not isinstance(counters, Mapping):
            raise NegativeSamplingStateError("snapshot counters must be a mapping")
        memory = cls(policy, holdout_guard=holdout_guard)
        for name in (
            "sequence",
            "evicted_count",
            "duplicate_count",
            "held_out_excluded_count",
            "skipped_count",
            "sample_draws",
        ):
            value = counters.get(name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise NegativeSamplingStateError(f"snapshot counter {name} is invalid")
            setattr(memory._counters, name, value)
        memory._rng = _restore_rng(state.get("rng_state"))
        for raw in entries:
            attempt = _attempt_from_record(raw, policy, memory._counters.sequence)
            texts = (attempt.signature, attempt.feedback_excerpt, *attempt.changed_files)
            if _has_held_out_evidence(texts, holdout_guard):
                memory._counters.held_out_excluded_count += 1
                continue
            if attempt.dedup_key in memory._entries:
                raise NegativeSamplingStateError("snapshot has duplicate dedup keys")
            memory._entries[attempt.dedup_key] = attempt
        return memory


def _string_tuple(value: object, name: str, limit: int) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise NegativeSamplingStateError(f"snapshot entry {name} must be a list of strings")
    if len(value) > limit:
        raise NegativeSamplingStateError(f"snapshot entry {name} exceeds {limit} items")
    return tuple(sanitize_failure_text(item, MAX_ID_CHARS) for item in value)


def _attempt_from_record(
    raw: object, policy: NegativeSamplingPolicy, sequence: int
) -> FailedAttempt:
    if not isinstance(raw, Mapping):
        raise NegativeSamplingStateError("snapshot entry must be a mapping")
    reason = raw.get("reason")
    if reason not in FAILURE_CATEGORIES:
        raise NegativeSamplingStateError(f"snapshot entry has unknown reason: {reason!r}")
    dedup_key = raw.get("dedup_key")
    signature = raw.get("signature")
    feedback = raw.get("feedback_excerpt")
    if not isinstance(dedup_key, str) or not dedup_key:
        raise NegativeSamplingStateError("snapshot entry dedup_key must be a string")
    if not isinstance(signature, str) or not isinstance(feedback, str):
        raise NegativeSamplingStateError("snapshot entry text fields must be strings")
    ints: dict[str, int] = {}
    for name in ("occurrence_count", "first_sequence", "last_sequence"):
        value = raw.get(name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise NegativeSamplingStateError(f"snapshot entry {name} is invalid")
        ints[name] = value
    if not ints["first_sequence"] <= ints["last_sequence"] <= sequence:
        raise NegativeSamplingStateError("snapshot entry sequences are out of order")
    return FailedAttempt(
        dedup_key=sanitize_failure_text(dedup_key, MAX_ID_CHARS),
        reason=cast(FailureReason, reason),
        signature=sanitize_failure_text(signature, MAX_SIGNATURE_CHARS),
        feedback_excerpt=sanitize_failure_text(feedback, policy.max_feedback_chars),
        changed_files=_string_tuple(raw.get("changed_files"), "changed_files", MAX_FILES),
        program_ids=_string_tuple(raw.get("program_ids"), "program_ids", MAX_LINEAGE_IDS),
        parent_ids=_string_tuple(raw.get("parent_ids"), "parent_ids", MAX_LINEAGE_IDS),
        first_generation=_optional_generation(raw.get("first_generation")),
        last_generation=_optional_generation(raw.get("last_generation")),
        **ints,
    )


__all__ = [
    "EVICTION_POLICIES",
    "FailedAttempt",
    "FailureReason",
    "MAX_CAPACITY",
    "MAX_PROMPT_CHARS",
    "MAX_PROMPT_EXAMPLES",
    "NEGATIVE_FAILURE_MEMORY_SCHEMA",
    "NEGATIVE_SAMPLING_HEADER",
    "NegativeFailureMemory",
    "NegativeSamplingPolicy",
    "NegativeSamplingStateError",
    "SELECTION_POLICIES",
]
