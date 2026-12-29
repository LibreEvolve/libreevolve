from __future__ import annotations

from collections.abc import Callable, Iterable
from copy import deepcopy
import hashlib
from functools import wraps
import json
import math
import re
from threading import RLock
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Concatenate, ParamSpec, TypeVar
from uuid import uuid4

from libreevolve.core.artifact_schema import (
    ARTIFACT_SCHEMA_VERSION,
    PROMPT_HISTORY_RECORD_SCHEMA,
    versioned_record,
)
from libreevolve.core.jsonl import (
    StrictJsonlError,
    append_quarantine_record,
    append_strict_jsonl,
    iter_strict_jsonl_objects,
    strict_json_dumps,
)
from libreevolve.core.prompt import (
    DEFAULT_TEMPLATE,
    PROMPT_TEMPLATE_FIELDS,
    REQUIRED_PROMPT_TEMPLATE_FIELDS,
    PromptTemplateError,
    neutralize_prompt_injection_markers,
    prompt_context_policy_sha256,
    prompt_template_fields,
    validate_configured_prompt_template_semantics,
    validate_prompt_context_policy,
    validate_prompt_template,
    validate_prompt_variant_semantic_policy,
)
from libreevolve.core.redaction import redact_sensitive_text

if TYPE_CHECKING:
    from libreevolve.core.prompt_guards import HoldoutLeakGuard

_PROMPT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
PROMPT_ID_SCHEME_SEED = "prompt_seed_sha256_v1"
PROMPT_ID_SCHEME_LEGACY_UUID4 = "legacy_uuid4_hex"
PROMPT_ID_SCHEME_MUTATION = "prompt_mutation_sha256_v1"
PROMPT_ID_SCHEME_OPAQUE = "opaque"
_SEED_PROMPT_ID_RE = re.compile(r"prompt-seed-(0|[1-9][0-9]*)-[0-9a-f]{16}")
_MUTATION_PROMPT_ID_RE = re.compile(
    r"prompt-mut-(0|[1-9][0-9]*)-(0|[1-9][0-9]*)-[0-9a-f]{16}"
)
PROMPT_MUTATION_RESPONSE_SCHEMA = "libreevolve.prompt_mutation_response.v1"
_PROMPT_MUTATION_RESPONSE_FIELDS = frozenset({"schema", "template", "context_policy"})
_LEGACY_UUID4_HEX_RE = re.compile(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}")
_PROMPT_REWARD_MODES = {"absolute", "improvement"}
_PROMPT_METADATA_KEY_CHARS = 160
_PROMPT_METADATA_STRING_CHARS = 1000


class PromptHistoryReplayError(ValueError):
    """Raised when prompt_history.jsonl cannot be replayed safely."""


class PromptMutationResponseError(PromptTemplateError):
    """Raised when a model's prompt-mutation response cannot be accepted.

    ``code`` is a stable machine-readable reason (for example
    ``"malformed_json"`` or ``"unsupported_fields"``). Template and context
    policy validation failures keep their own ``PromptTemplateError`` text and
    use the codes ``"invalid_template"`` and ``"invalid_context_policy"``.
    Subclassing ``PromptTemplateError`` keeps existing handlers working.
    """

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass
class PromptProgram:
    template: str
    context_policy: dict = field(default_factory=dict)
    id: str = field(default_factory=lambda: uuid4().hex)
    parent_id: str | None = None
    generation: int = 0
    uses: int = 0
    reward_sum: float = 0.0
    metadata: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.context_policy = validate_prompt_context_policy(self.context_policy)
        validate_prompt_program(self)

    @property
    def mean_reward(self) -> float:
        return self.reward_sum / self.uses if self.uses else 0.0

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "template": self.template,
            "template_sha256": _template_sha256(self.template),
            "context_policy": deepcopy(validate_prompt_context_policy(self.context_policy)),
            "context_policy_sha256": prompt_context_policy_sha256(self.context_policy),
            "parent_id": self.parent_id,
            "generation": self.generation,
            "uses": self.uses,
            "reward_sum": self.reward_sum,
            "mean_reward": self.mean_reward,
            "metadata": deepcopy(self.metadata),
        }


_P = ParamSpec("_P")
_R = TypeVar("_R")


def _serialized(
    method: Callable[Concatenate["PromptDatabase", _P], _R],
) -> Callable[Concatenate["PromptDatabase", _P], _R]:
    """Serialize a complete database operation, including its history append."""

    @wraps(method)
    def wrapped(self: PromptDatabase, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapped


class PromptDatabase:
    """Small evolutionary database for prompt templates.

    This is intentionally local and deterministic. It gives prompt instructions
    identity, lineage, selection, scoring, and append-only logs so future
    mutation strategies can evolve prompts without changing the rest of the
    loop. Concurrent workers must share this instance; independent instances
    pointing at the same history are not coordinated. Readers use detached
    snapshots published after each successful update.
    """

    def __init__(
        self,
        log_dir: str | Path,
        templates: list[str] | None = None,
        reward_bounds: tuple[float, float] = (0.0, 1.0),
        explore_coeff: float = 1.0,
        reward_mode: str = "absolute",
        seed_semantic_policy: str = "compatibility",
        quarantine_snapshot_retention_mode: str = "redacted",
    ):
        self._lock = RLock()
        self._programs: dict[str, PromptProgram] = {}
        self._snapshot: tuple[PromptProgram, ...] = ()
        self._log_path = Path(log_dir) / "prompt_history.jsonl"
        self._quarantine_path = Path(log_dir) / "prompt_history_invalid.jsonl"
        self._reward_bounds = _validate_reward_bounds(reward_bounds)
        self._explore_coeff = _validate_explore_coeff(explore_coeff)
        self._reward_mode = _validate_reward_mode(reward_mode)
        self._quarantine_snapshot_retention_mode = quarantine_snapshot_retention_mode
        self._seed_semantic_policy = validate_prompt_variant_semantic_policy(
            seed_semantic_policy
        )
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        if self._log_path.exists() and self._log_path.stat().st_size > 0:
            self._restore_from_history()
        else:
            seed_templates = templates or [DEFAULT_TEMPLATE]
            for index, template in enumerate(seed_templates):
                validate_configured_prompt_template_semantics(
                    template,
                    semantic_policy=self._seed_semantic_policy,
                )
                self.add(
                    PromptProgram(
                        template=template,
                        id=_deterministic_seed_prompt_id(index, template),
                        metadata={"source": "seed", "seed_index": index},
                    )
                )

    @property
    def reward_bounds(self) -> tuple[float, float]:
        """The raw ``(lo, hi)`` bounds rewards are normalized against."""
        return self._reward_bounds

    @property
    def seed_semantic_policy(self) -> str:
        return self._seed_semantic_policy

    @_serialized
    def add(self, program: PromptProgram) -> PromptProgram:
        validate_prompt_program(program)
        validate_prompt_template(program.template)
        if program.id in self._programs:
            message = f"duplicate prompt program id: {program.id!r}"
            self._write_reference_error(
                "add",
                program.id,
                message,
                generation=program.generation,
                reward=None,
                template=program.template,
                metadata=program.metadata,
            )
            raise StrictJsonlError(
                f"Duplicate prompt program id for prompt add: {program.id!r}"
            )
        if program.parent_id is not None and program.parent_id not in self._programs:
            message = f"unknown parent prompt program id: {program.parent_id!r}"
            self._write_reference_error(
                "add",
                program.id,
                message,
                generation=program.generation,
                parent_id=program.parent_id,
                reward=None,
                template=program.template,
                metadata=program.metadata,
            )
            raise StrictJsonlError(
                f"Unknown parent prompt program id for prompt add: {program.parent_id!r}"
            )
        snapshot = _copy_prompt_program(program)
        snapshot.context_policy = validate_prompt_context_policy(snapshot.context_policy)
        snapshot.metadata = _validate_prompt_metadata(program.metadata, "prompt program metadata")
        self._write("add", snapshot)
        self._programs[snapshot.id] = snapshot
        self._publish_snapshot()
        return _copy_prompt_program(snapshot)

    def select(self) -> PromptProgram:
        snapshot = self._snapshot
        untried = [p for p in snapshot if p.uses == 0]
        if untried:
            return _copy_prompt_program(untried[0])
        total = sum(p.uses for p in snapshot)
        return _copy_prompt_program(max(
            snapshot,
            key=lambda p: p.mean_reward
            + self._explore_coeff * math.sqrt(math.log(total + 1) / p.uses),
        ))

    @_serialized
    def record_result(self, prompt_id: str, reward: float, metadata: dict | None = None) -> None:
        program = self._get_program(
            prompt_id,
            "score",
            reward=reward,
            metadata=metadata,
        )
        validate_prompt_program(program)
        previous_uses = program.uses
        previous_reward_sum = program.reward_sum
        previous_metadata = dict(program.metadata)
        try:
            normalized = self._normalize_reward(reward)
        except ValueError as exc:
            record = {"event": "score", "prompt_id": prompt_id, "reward": reward}
            if metadata is not None:
                record["metadata"] = metadata
            append_quarantine_record(
                self._quarantine_path,
                record,
                exc,
                retention_mode=self._quarantine_snapshot_retention_mode,
            )
            raise StrictJsonlError(
                f"Could not record prompt reward for {prompt_id}: {exc}"
            ) from exc
        try:
            validated_metadata = (
                _validate_prompt_metadata(metadata, "prompt reward metadata")
                if metadata is not None
                else None
            )
        except ValueError as exc:
            append_quarantine_record(
                self._quarantine_path,
                {
                    "event": "score",
                    "prompt_id": prompt_id,
                    "reward": reward,
                    "metadata": metadata,
                },
                exc,
                retention_mode=self._quarantine_snapshot_retention_mode,
            )
            raise StrictJsonlError(
                f"Could not record prompt reward metadata for {prompt_id}: {exc}"
            ) from exc
        program.uses += 1
        program.reward_sum += normalized
        if validated_metadata:
            program.metadata.update(validated_metadata)
        program.metadata["last_prompt_reward"] = {
            "mode": self._reward_mode,
            "raw": reward,
            "normalized": normalized,
            "bounds": [self._reward_bounds[0], self._reward_bounds[1]],
        }
        try:
            self._write("score", program)
        except Exception:
            program.uses = previous_uses
            program.reward_sum = previous_reward_sum
            program.metadata = previous_metadata
            raise
        self._publish_snapshot()


    @_serialized
    def mutate(
        self,
        parent_id: str,
        template: str,
        generation: int,
        metadata: dict | None = None,
        context_policy: dict | None = None,
    ) -> PromptProgram | None:
        """Add a child prompt derived from ``parent_id``, or reject it.

        An invalid template, an invalid context policy, or a template that
        drops a placeholder the parent used is quarantined with a redacted,
        bounded copy of the template, and the parent receives one penalty use
        at the lower reward bound. Rejection returns ``None``. Child ids are
        deterministic: the same parent, generation, child index, template and
        policy replay to the same id.
        """
        parent = self._get_program(
            parent_id,
            "mutate",
            generation=generation,
            template=template,
            metadata=metadata,
        )
        validate_prompt_program(parent)
        _validate_generation(generation, "prompt mutation generation")
        try:
            validate_prompt_template(template)
            child_context_policy = (
                validate_prompt_context_policy(context_policy)
                if context_policy is not None
                else validate_prompt_context_policy(parent.context_policy)
            )
        except PromptTemplateError as exc:
            self._reject_mutation(parent, template, generation, str(exc), metadata)
            return None
        missing_parent_fields = sorted(
            prompt_template_fields(parent.template) - prompt_template_fields(template)
        )
        if missing_parent_fields:
            self._reject_mutation(
                parent,
                template,
                generation,
                f"prompt mutation dropped parent placeholders {missing_parent_fields}",
                metadata,
            )
            return None
        child_index = sum(
            1 for program in self._programs.values() if program.parent_id == parent.id
        )
        child = PromptProgram(
            template=template,
            context_policy=child_context_policy,
            id=_deterministic_mutated_prompt_id(
                parent_id=parent.id,
                generation=generation,
                child_index=child_index,
                template=template,
                context_policy=child_context_policy,
            ),
            parent_id=parent.id,
            generation=generation,
            metadata=metadata or {"source": "mutation"},
        )
        return self.add(child)

    @_serialized
    def reject_mutation(
        self,
        parent_id: str,
        template: str,
        generation: int,
        error: str,
        metadata: dict | None = None,
    ) -> None:
        """Quarantine a proposed child of ``parent_id`` that failed a check
        ``mutate`` does not run itself (for example a duplicate or a held-out
        leak). The parent receives the same penalty use as an invalid
        mutation. Callers must pass a withheld marker, not the proposed text,
        when the text itself must not be retained.
        """
        parent = self._get_program(
            parent_id,
            "mutate",
            generation=generation,
            template=template,
            metadata=metadata,
        )
        validate_prompt_program(parent)
        _validate_generation(generation, "prompt mutation generation")
        self._reject_mutation(parent, template, generation, error, metadata)

    def all(self) -> list[PromptProgram]:
        return [_copy_prompt_program(program) for program in self._snapshot]

    def _publish_snapshot(self) -> None:
        # Published programs are never mutated; readers copy from this tuple.
        self._snapshot = tuple(_copy_prompt_program(p) for p in self._programs.values())

    def _restore_from_history(self) -> None:
        restored: dict[str, PromptProgram] = {}
        records = load_prompt_history_records(self._log_path)
        if not records:
            return
        for line_number, record in enumerate(records, start=1):
            event = record.get("event")
            if event not in {"add", "score", "penalty"}:
                raise PromptHistoryReplayError(
                    "Malformed prompt_history.jsonl at line "
                    f"{line_number}: unsupported replay event {event!r}"
                )
            program = _program_from_history_record(record, line_number)
            _validate_prompt_reward_policy_compatibility(
                program,
                line_number,
                reward_mode=self._reward_mode,
                reward_bounds=self._reward_bounds,
            )
            if event == "add":
                if program.id in restored:
                    raise PromptHistoryReplayError(
                        "Malformed prompt_history.jsonl at line "
                        f"{line_number}: duplicate prompt program id {program.id!r}"
                    )
                if program.parent_id is not None and program.parent_id not in restored:
                    raise PromptHistoryReplayError(
                        "Malformed prompt_history.jsonl at line "
                        f"{line_number}: unknown parent prompt program id {program.parent_id!r}"
                    )
                restored[program.id] = program
                continue
            previous = restored.get(program.id)
            if previous is None:
                raise PromptHistoryReplayError(
                    "Malformed prompt_history.jsonl at line "
                    f"{line_number}: {event} references unknown prompt program id {program.id!r}"
                )
            _validate_prompt_history_update(previous, program, line_number, event)
            restored[program.id] = program
        self._programs = restored
        self._publish_snapshot()

    def _get_program(
        self,
        prompt_id: str,
        operation: str,
        *,
        generation: int | None = None,
        reward: float | None = None,
        template: str | None = None,
        metadata: dict | None = None,
    ) -> PromptProgram:
        try:
            safe_prompt_id = _validate_prompt_id(prompt_id, "prompt program id")
        except ValueError as exc:
            self._write_reference_error(
                operation,
                prompt_id,
                str(exc),
                generation=generation,
                reward=reward,
                template=template,
                metadata=metadata,
            )
            raise StrictJsonlError(
                f"Invalid prompt program id for prompt {operation}: {exc}"
            ) from exc
        try:
            return self._programs[safe_prompt_id]
        except KeyError as exc:
            message = f"unknown prompt program id: {safe_prompt_id!r}"
            self._write_reference_error(
                operation,
                safe_prompt_id,
                message,
                generation=generation,
                reward=reward,
                template=template,
                metadata=metadata,
            )
            raise StrictJsonlError(
                f"Unknown prompt program id for prompt {operation}: {safe_prompt_id!r}"
            ) from exc

    def _normalize_reward(self, reward: float) -> float:
        if isinstance(reward, bool) or not isinstance(reward, (int, float)):
            raise ValueError("prompt reward must be numeric")
        value = float(reward)
        if not math.isfinite(value):
            raise ValueError(f"prompt reward must be finite: {reward!r}")
        lo, hi = self._reward_bounds
        normalized = (value - lo) / (hi - lo)
        return max(0.0, min(1.0, normalized))

    def _write(self, event: str, program: PromptProgram) -> None:
        append_strict_jsonl(
            self._log_path,
            versioned_record(
                PROMPT_HISTORY_RECORD_SCHEMA,
                {"event": event, "program": program.to_dict()},
            ),
            quarantine_path=self._quarantine_path,
            quarantine_snapshot_retention_mode=self._quarantine_snapshot_retention_mode,
        )

    def _reject_mutation(
        self,
        parent: PromptProgram,
        template: str,
        generation: int,
        error: str,
        metadata: dict | None,
    ) -> None:
        # The quarantine record is written first: if the caller's metadata
        # cannot be serialized, nothing about the parent changes.
        rejection_record = {
            "event": "reject",
            "parent_id": parent.id,
            "generation": generation,
            **_rejected_template_record(template),
            "error": error,
            "metadata": metadata or {"source": "mutation"},
        }
        append_strict_jsonl(
            self._quarantine_path,
            rejection_record,
            quarantine_path=self._quarantine_path,
            quarantine_snapshot_retention_mode=self._quarantine_snapshot_retention_mode,
        )
        validate_prompt_program(parent)
        staged_parent = _copy_prompt_program(parent)
        penalty_raw = self._reward_bounds[0]
        penalty_normalized = self._normalize_reward(penalty_raw)
        staged_parent.uses += 1
        staged_parent.reward_sum += penalty_normalized
        rejected = list(staged_parent.metadata.get("rejected_prompt_mutations", []))
        rejected.append({"generation": generation, "error": error})
        staged_parent.metadata["rejected_prompt_mutations"] = rejected
        staged_parent.metadata["last_prompt_penalty"] = {
            "reason": "invalid_mutation",
            "generation": generation,
            "mode": self._reward_mode,
            "raw": penalty_raw,
            "normalized": penalty_normalized,
            "bounds": [self._reward_bounds[0], self._reward_bounds[1]],
            "error": error,
        }
        snapshot = tuple(
            _copy_prompt_program(staged_parent if p.id == parent.id else p)
            for p in self._programs.values()
        )
        self._write("penalty", staged_parent)
        self._programs[parent.id] = staged_parent
        self._snapshot = snapshot

    def _write_reference_error(
        self,
        operation: str,
        prompt_id: object,
        error: str,
        *,
        generation: int | None,
        reward: float | None,
        template: str | None,
        metadata: dict | None,
        parent_id: object | None = None,
    ) -> None:
        record = {
            "event": "prompt_reference_error",
            "operation": operation,
            "prompt_id": _bounded_redacted_repr(prompt_id),
            "error": error,
        }
        if generation is not None:
            record["generation"] = _bounded_redacted_repr(generation)
        if parent_id is not None:
            record["parent_id"] = _bounded_redacted_repr(parent_id)
        if reward is not None:
            record["reward"] = _bounded_redacted_repr(reward)
        if template is not None:
            record["template"] = _bounded_redacted_text(template)
        if metadata is not None:
            record["metadata"] = _bounded_redacted_repr(metadata)
        append_strict_jsonl(
            self._quarantine_path,
            record,
            quarantine_path=self._quarantine_path,
            quarantine_snapshot_retention_mode=self._quarantine_snapshot_retention_mode,
        )


def parse_prompt_mutation_response(
    response: str,
    *,
    parent_context_policy: dict | None = None,
) -> tuple[str, dict, dict]:
    """Parse a model's prompt-mutation response deterministically.

    Two shapes are accepted, decided only by the first non-blank character
    (so a JSON array is treated, and rejected, as template text):

    * Plain template text (does not start with ``{``). The text is returned
      byte for byte, whitespace included, and inherits the parent's context
      policy.
    * A JSON object (starts with ``{``) with only the fields ``schema``
      (optional, must equal ``PROMPT_MUTATION_RESPONSE_SCHEMA``),
      ``template`` (required text) and ``context_policy`` (optional; when
      absent the parent's policy is inherited).

    Returns ``(template, context_policy, metadata)``. Every rejection raises
    ``PromptMutationResponseError`` (a ``PromptTemplateError``) with a stable
    ``code``.
    """
    if not isinstance(response, str) or not response.strip():
        raise PromptMutationResponseError(
            "empty_response", "prompt mutation response must be non-empty text"
        )
    text = response.strip()
    inherited_policy = _parse_mutation_policy(parent_context_policy)
    if not text.startswith("{"):
        _parse_mutation_template(response)
        return (
            response,
            inherited_policy,
            _prompt_mutation_response_metadata(
                "template_text", "inherited_parent_policy", inherited_policy
            ),
        )
    try:
        payload = json.loads(text, object_pairs_hook=_reject_duplicate_mutation_keys)
    except json.JSONDecodeError as exc:
        raise PromptMutationResponseError(
            "malformed_json", f"malformed prompt mutation JSON: {exc}"
        ) from exc
    # A response that starts with "{" decodes to an object or fails above.
    unsupported = sorted(
        str(key) for key in payload if key not in _PROMPT_MUTATION_RESPONSE_FIELDS
    )
    if unsupported:
        raise PromptMutationResponseError(
            "unsupported_fields",
            f"prompt mutation JSON has unsupported fields {unsupported}",
        )
    schema = payload.get("schema", PROMPT_MUTATION_RESPONSE_SCHEMA)
    if schema != PROMPT_MUTATION_RESPONSE_SCHEMA:
        raise PromptMutationResponseError(
            "unsupported_schema",
            f"prompt mutation JSON.schema must be {PROMPT_MUTATION_RESPONSE_SCHEMA!r}",
        )
    template = payload.get("template")
    if not isinstance(template, str):
        raise PromptMutationResponseError(
            "missing_template", "prompt mutation JSON.template must be text"
        )
    _parse_mutation_template(template)
    if "context_policy" in payload:
        policy = _parse_mutation_policy(payload["context_policy"])
        policy_source = "mutation_response"
    else:
        policy = inherited_policy
        policy_source = "inherited_parent_policy"
    return (
        template,
        policy,
        _prompt_mutation_response_metadata("json_object", policy_source, policy),
    )


def _reject_duplicate_mutation_keys(pairs: list[tuple[str, object]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise PromptMutationResponseError(
                "duplicate_field",
                f"prompt mutation JSON repeats field {_bounded_redacted_repr(key, 80)}",
            )
        result[key] = value
    return result


def _parse_mutation_template(template: str) -> None:
    try:
        validate_prompt_template(template)
    except PromptMutationResponseError:
        raise
    except PromptTemplateError as exc:
        raise PromptMutationResponseError("invalid_template", str(exc)) from exc


def _parse_mutation_policy(policy: object) -> dict:
    try:
        return validate_prompt_context_policy(policy)
    except PromptMutationResponseError:
        raise
    except PromptTemplateError as exc:
        raise PromptMutationResponseError("invalid_context_policy", str(exc)) from exc


def _prompt_mutation_response_metadata(
    response_format: str,
    policy_source: str,
    policy: dict,
) -> dict:
    return {
        "schema": PROMPT_MUTATION_RESPONSE_SCHEMA,
        "format": response_format,
        "context_policy_source": policy_source,
        "context_policy_sha256": prompt_context_policy_sha256(policy),
    }


def validate_prompt_program(program: PromptProgram) -> None:
    validate_prompt_template(program.template)
    validate_prompt_context_policy(program.context_policy)
    _validate_prompt_id(program.id, "prompt program id")
    if program.parent_id is not None:
        _validate_prompt_id(program.parent_id, "parent prompt program id")
    _validate_generation(program.generation, "prompt program generation")
    _validate_uses(program.uses, "prompt program uses")
    _validate_reward_sum(program.reward_sum, "prompt program reward_sum")
    _validate_prompt_metadata(program.metadata, "prompt program metadata")


def load_prompt_history_records(path: str | Path) -> list[dict]:
    records: list[dict] = []
    try:
        for line_number, record in enumerate(
            iter_strict_jsonl_objects(Path(path), stream_name="prompt_history.jsonl"),
            start=1,
        ):
            _validate_prompt_history_schema(record, line_number)
            records.append(deepcopy(record))
    except StrictJsonlError as exc:
        raise PromptHistoryReplayError(str(exc)) from exc
    return records


def _validate_prompt_history_schema(record: dict, line_number: int) -> None:
    schema_version = record.get("schema_version")
    record_schema = record.get("record_schema")
    if schema_version is None and record_schema is None:
        return
    if schema_version != ARTIFACT_SCHEMA_VERSION:
        raise PromptHistoryReplayError(
            "Malformed prompt_history.jsonl at line "
            f"{line_number}: unsupported schema_version {schema_version!r}"
        )
    if record_schema != PROMPT_HISTORY_RECORD_SCHEMA:
        raise PromptHistoryReplayError(
            "Malformed prompt_history.jsonl at line "
            f"{line_number}: unsupported record_schema {record_schema!r}"
        )


def _program_from_history_record(record: dict, line_number: int) -> PromptProgram:
    raw_program = record.get("program")
    if not isinstance(raw_program, dict):
        raise PromptHistoryReplayError(
            f"Malformed prompt_history.jsonl at line {line_number}: program must be a mapping"
        )
    try:
        program = PromptProgram(
            template=raw_program["template"],
            context_policy=raw_program.get("context_policy", {}),
            id=raw_program["id"],
            parent_id=raw_program.get("parent_id"),
            generation=raw_program.get("generation", 0),
            uses=raw_program.get("uses", 0),
            reward_sum=raw_program.get("reward_sum", 0.0),
            metadata=raw_program.get("metadata", {}),
        )
    except KeyError as exc:
        raise PromptHistoryReplayError(
            f"Malformed prompt_history.jsonl at line {line_number}: program missing {exc.args[0]!r}"
        ) from exc
    except (PromptTemplateError, ValueError) as exc:
        raise PromptHistoryReplayError(
            f"Malformed prompt_history.jsonl at line {line_number}: {exc}"
        ) from exc
    template_hash = raw_program.get("template_sha256")
    if template_hash is not None and template_hash != _template_sha256(program.template):
        raise PromptHistoryReplayError(
            "Malformed prompt_history.jsonl at line "
            f"{line_number}: template_sha256 does not match template"
        )
    context_policy_hash = raw_program.get("context_policy_sha256")
    if (
        context_policy_hash is not None
        and context_policy_hash != prompt_context_policy_sha256(program.context_policy)
    ):
        raise PromptHistoryReplayError(
            "Malformed prompt_history.jsonl at line "
            f"{line_number}: context_policy_sha256 does not match context_policy"
        )
    mean_reward = raw_program.get("mean_reward")
    if mean_reward is not None:
        expected = program.mean_reward
        if (
            isinstance(mean_reward, bool)
            or not isinstance(mean_reward, (int, float))
            or not math.isfinite(float(mean_reward))
            or not math.isclose(float(mean_reward), expected, rel_tol=0.0, abs_tol=1e-12)
        ):
            raise PromptHistoryReplayError(
                "Malformed prompt_history.jsonl at line "
                f"{line_number}: mean_reward is inconsistent"
            )
    return program


def _validate_prompt_history_update(
    previous: PromptProgram,
    current: PromptProgram,
    line_number: int,
    event: str,
) -> None:
    if current.template != previous.template:
        raise PromptHistoryReplayError(
            f"Malformed prompt_history.jsonl at line {line_number}: {event} changed template"
        )
    if current.context_policy != previous.context_policy:
        raise PromptHistoryReplayError(
            "Malformed prompt_history.jsonl at line "
            f"{line_number}: {event} changed context_policy"
        )
    if current.parent_id != previous.parent_id:
        raise PromptHistoryReplayError(
            f"Malformed prompt_history.jsonl at line {line_number}: {event} changed parent_id"
        )
    if current.generation != previous.generation:
        raise PromptHistoryReplayError(
            f"Malformed prompt_history.jsonl at line {line_number}: {event} changed generation"
        )
    if current.uses < previous.uses:
        raise PromptHistoryReplayError(
            f"Malformed prompt_history.jsonl at line {line_number}: {event} decreased uses"
        )
    if current.reward_sum < previous.reward_sum:
        raise PromptHistoryReplayError(
            f"Malformed prompt_history.jsonl at line {line_number}: {event} decreased reward_sum"
        )


def _validate_prompt_reward_policy_compatibility(
    program: PromptProgram,
    line_number: int,
    *,
    reward_mode: str,
    reward_bounds: tuple[float, float],
) -> None:
    metadata = program.metadata
    for field in ("last_prompt_reward", "last_prompt_penalty"):
        policy = metadata.get(field)
        if policy is None:
            continue
        if not isinstance(policy, dict):
            raise PromptHistoryReplayError(
                f"Malformed prompt_history.jsonl at line {line_number}: {field} must be a mapping"
            )
        if policy.get("mode") != reward_mode:
            raise PromptHistoryReplayError(
                "Malformed prompt_history.jsonl at line "
                f"{line_number}: prompt reward mode is incompatible with restored history"
            )
        if policy.get("bounds") != [reward_bounds[0], reward_bounds[1]]:
            raise PromptHistoryReplayError(
                "Malformed prompt_history.jsonl at line "
                f"{line_number}: prompt reward bounds are incompatible with restored history"
            )


def _copy_prompt_program(program: PromptProgram) -> PromptProgram:
    return PromptProgram(
        template=program.template,
        context_policy=deepcopy(program.context_policy),
        id=program.id,
        parent_id=program.parent_id,
        generation=program.generation,
        uses=program.uses,
        reward_sum=program.reward_sum,
        metadata=deepcopy(program.metadata),
    )


def _validate_prompt_id(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a manifest-safe prompt id")
    if redact_sensitive_text(value) != value:
        raise ValueError(f"{label} must be a manifest-safe prompt id")
    if _PROMPT_ID_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a manifest-safe prompt id")
    return value


def _validate_generation(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{label} must be a non-negative integer")
    return value


def _validate_uses(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{label} must be a non-negative integer")
    return value


def _validate_reward_sum(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{label} must be a finite number")
    return numeric


def _validate_prompt_metadata(value: object, label: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON-safe mapping")
    try:
        normalized = json.loads(strict_json_dumps(value))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be JSON-safe: {exc}") from exc
    return _sanitize_prompt_metadata_mapping(normalized, label)


def _sanitize_prompt_metadata_mapping(value: dict, label: str) -> dict:
    sanitized: dict = {}
    for key, item in value.items():
        safe_key = _safe_prompt_metadata_key(key)
        if safe_key in sanitized:
            safe_key = _metadata_key_with_hash(key, key, _PROMPT_METADATA_KEY_CHARS)
        sanitized[safe_key] = _sanitize_prompt_metadata_value(item, f"{label}.{safe_key}")
    return sanitized


def _sanitize_prompt_metadata_value(value: object, label: str) -> object:
    if isinstance(value, dict):
        return _sanitize_prompt_metadata_mapping(value, label)
    if isinstance(value, list):
        return [
            _sanitize_prompt_metadata_value(item, f"{label}[{index}]")
            for index, item in enumerate(value)
        ]
    if isinstance(value, str):
        if _has_unicode_format_control(value):
            raise ValueError(f"{label} must be a display-safe metadata value")
        return _bounded_redacted_text(value, _PROMPT_METADATA_STRING_CHARS)
    return value


def _safe_prompt_metadata_key(key: str) -> str:
    if _has_unicode_format_control(key):
        raise ValueError(f"{key!r} must be a display-safe metadata label")
    redacted = redact_sensitive_text(key)
    bounded = _bounded_metadata_key(redacted)
    if bounded != key:
        return _metadata_key_with_hash(redacted, key, _PROMPT_METADATA_KEY_CHARS)
    return bounded


def _has_unicode_format_control(value: str) -> bool:
    return any(unicodedata.category(ch) == "Cf" for ch in value)


def _bounded_metadata_key(key: str) -> str:
    if len(key) <= _PROMPT_METADATA_KEY_CHARS:
        return key
    return key[: _PROMPT_METADATA_KEY_CHARS - 15] + "...<truncated>"


def _metadata_key_with_hash(label: str, hash_source: str, max_length: int) -> str:
    digest = hashlib.sha256(hash_source.encode("utf-8")).hexdigest()[:12]
    suffix = f"#sha256:{digest}"
    base_limit = max(1, max_length - len(suffix))
    base = label if len(label) <= base_limit else label[: base_limit]
    return base + suffix


def _validate_reward_bounds(bounds: object) -> tuple[float, float]:
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 2:
        raise ValueError("prompt reward_bounds must be [lo, hi]")
    lo = _validate_reward_bound(bounds[0], "prompt reward_bounds[0]")
    hi = _validate_reward_bound(bounds[1], "prompt reward_bounds[1]")
    if lo >= hi:
        raise ValueError("prompt reward_bounds must be strictly increasing [lo, hi]")
    return (lo, hi)


def _validate_reward_bound(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{label} must be a finite number")
    return numeric


def _validate_explore_coeff(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("prompt explore_coeff must be a finite non-negative number")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0:
        raise ValueError("prompt explore_coeff must be a finite non-negative number")
    return numeric


def _validate_reward_mode(value: object) -> str:
    if not isinstance(value, str) or value not in _PROMPT_REWARD_MODES:
        raise ValueError(f"prompt reward_mode must be one of {sorted(_PROMPT_REWARD_MODES)}")
    return value


def _bounded_redacted_repr(value: object, max_length: int = 500) -> str:
    try:
        text = repr(value)
    except Exception as exc:  # pragma: no cover - caller-controlled repr failure
        text = f"<repr failed: {exc.__class__.__name__}>"
    return _bounded_redacted_text(text, max_length=max_length)


def _bounded_redacted_text(value: str, max_length: int = 500) -> str:
    text = redact_sensitive_text(value)
    if len(text) > max_length:
        suffix = "...<truncated>"
        return text[: max_length - len(suffix)] + suffix
    return text


def _template_sha256(template: str) -> str:
    return hashlib.sha256(template.encode("utf-8")).hexdigest()


def _deterministic_seed_prompt_id(index: int, template: str) -> str:
    digest = _template_sha256(template)[:16]
    return f"prompt-seed-{index}-{digest}"


def _rejected_template_record(template: object, max_length: int = 500) -> dict:
    text = template if isinstance(template, str) else _bounded_redacted_repr(template)
    redacted = redact_sensitive_text(text)
    truncated = len(redacted) > max_length
    safe_text = redacted[: max_length - 15] + "...<truncated>" if truncated else redacted
    return {
        "template": safe_text,
        "template_raw_chars": len(text),
        "template_sha256": _template_sha256(text),
        "template_redacted": redacted != text,
        "template_truncated": truncated,
    }


def _deterministic_mutated_prompt_id(
    *,
    parent_id: str,
    generation: int,
    child_index: int,
    template: str,
    context_policy: dict,
) -> str:
    payload = {
        "parent_id": parent_id,
        "generation": generation,
        "child_index": child_index,
        "template_sha256": _template_sha256(template),
        "context_policy_sha256": prompt_context_policy_sha256(context_policy),
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    return f"prompt-mut-{generation}-{child_index}-{digest}"


def prompt_id_scheme(prompt_id: object) -> str:
    """Classify a prompt id: content-addressed seed, legacy UUID4 hex, or opaque.

    Seed prompts get ids derived from their index and template digest, and
    mutated prompts from their parent, generation, child index, template and
    context policy, so the same inputs replay to the same ids. Prompt histories saved with random
    UUID4 hex ids still restore; they classify as ``legacy_uuid4_hex``.
    """
    if not isinstance(prompt_id, str):
        return PROMPT_ID_SCHEME_OPAQUE
    if _SEED_PROMPT_ID_RE.fullmatch(prompt_id):
        return PROMPT_ID_SCHEME_SEED
    if _MUTATION_PROMPT_ID_RE.fullmatch(prompt_id):
        return PROMPT_ID_SCHEME_MUTATION
    if _LEGACY_UUID4_HEX_RE.fullmatch(prompt_id):
        return PROMPT_ID_SCHEME_LEGACY_UUID4
    return PROMPT_ID_SCHEME_OPAQUE


# ---------------------------------------------------------------------------
# Meta-prompt evolution (AlphaEvolve section 2.3)
# ---------------------------------------------------------------------------
#
# Off by default (``meta_prompt_interval: 0``). When enabled, a controller asks
# the model, through the run's own LLM ensemble and budget accounting, to
# rewrite the best prompt template every ``interval`` generations. Proposed
# templates must pass placeholder, semantic-policy, prompt-injection-marker and
# held-out-leak checks and must not duplicate an existing template; accepted
# ones join the PromptDatabase as children of their parent. Each candidate
# produced with a prompt gives that prompt a composite reward built from the
# child's improvement over its parent, whether the child was valid, and how
# different the prompt was from the population when it was created. Only the search
# score the loop selects on reaches this reward; held-out scores never do.

META_PROMPT_EVOLUTION_POLICY = "libreevolve.meta_prompt_evolution.v1"
META_PROMPT_LLM_ROLE = "meta_prompt"
META_PROMPT_STATS_KEY = "meta_prompt_stats"
META_PROMPT_REWARD_KEY = "meta_prompt_reward"
META_PROMPT_HOLDOUT_WITHHELD = (
    "[withheld: proposed prompt template matched held-out evidence]"
)
META_PROMPT_OUTCOME_STATUSES = frozenset(
    {"accepted", "rejected", "duplicate", "guard_blocked", "llm_failed"}
)
DEFAULT_META_PROMPT_MAX_TEMPLATE_CHARS = 20000
_DIVERSITY_SHINGLE_TOKENS = 3
_DIVERSITY_TOKEN_RE = re.compile(r"\w+|[^\w\s]")
_PROMOTION_EPSILON = 1e-12


@dataclass(frozen=True)
class MetaPromptRewardWeights:
    """Non-negative weights of the composite prompt reward; normalized to sum 1."""

    child_improvement: float = 0.6
    validity: float = 0.3
    diversity: float = 0.1

    def __post_init__(self) -> None:
        total = 0.0
        for name in ("child_improvement", "validity", "diversity"):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or value < 0
            ):
                raise ValueError(
                    f"meta-prompt reward weight {name} must be a finite number >= 0"
                )
            total += float(value)
        if total <= 0.0:
            raise ValueError("meta-prompt reward weights must not all be zero")

    def normalized(self) -> tuple[float, float, float]:
        total = float(self.child_improvement + self.validity + self.diversity)
        return (
            float(self.child_improvement) / total,
            float(self.validity) / total,
            float(self.diversity) / total,
        )

    def to_record(self) -> dict:
        improvement, validity, diversity = self.normalized()
        return {
            "child_improvement": improvement,
            "validity": validity,
            "diversity": diversity,
        }


@dataclass(frozen=True)
class MetaPromptEvolutionSettings:
    """Controller settings. ``interval == 0`` disables meta-prompt evolution."""

    interval: int = 0
    weights: MetaPromptRewardWeights = field(default_factory=MetaPromptRewardWeights)
    min_observations_for_promotion: int = 2
    max_template_chars: int = DEFAULT_META_PROMPT_MAX_TEMPLATE_CHARS

    def __post_init__(self) -> None:
        _require_settings_int("meta_prompt_interval", self.interval, minimum=0)
        _require_settings_int(
            "min_observations_for_promotion",
            self.min_observations_for_promotion,
            minimum=1,
        )
        _require_settings_int("max_template_chars", self.max_template_chars, minimum=1)
        if not isinstance(self.weights, MetaPromptRewardWeights):
            raise ValueError("meta-prompt weights must be MetaPromptRewardWeights")

    @property
    def enabled(self) -> bool:
        return self.interval > 0

    @classmethod
    def from_config(cls, config: object) -> "MetaPromptEvolutionSettings":
        return cls(interval=getattr(config, "meta_prompt_interval", 0))


@dataclass
class MetaPromptStats:
    """Search-score outcomes of candidates produced with one prompt."""

    attempts: int = 0
    valid: int = 0
    improvement_sum: float = 0.0

    @property
    def validity_rate(self) -> float:
        return self.valid / self.attempts if self.attempts else 0.0

    @property
    def mean_improvement(self) -> float:
        return self.improvement_sum / self.attempts if self.attempts else 0.0

    def to_record(self) -> dict:
        return {
            "policy": META_PROMPT_EVOLUTION_POLICY,
            "attempts": self.attempts,
            "valid": self.valid,
            "improvement_sum": self.improvement_sum,
        }

    @classmethod
    def from_record(cls, record: object) -> "MetaPromptStats":
        if not isinstance(record, dict):
            raise ValueError("meta-prompt stats must be an object")
        attempts = record.get("attempts")
        valid = record.get("valid")
        improvement_sum = record.get("improvement_sum")
        if (
            isinstance(attempts, bool)
            or not isinstance(attempts, int)
            or attempts < 0
            or isinstance(valid, bool)
            or not isinstance(valid, int)
            or not 0 <= valid <= attempts
            or isinstance(improvement_sum, bool)
            or not isinstance(improvement_sum, (int, float))
            or not math.isfinite(float(improvement_sum))
            or not 0.0 <= float(improvement_sum) <= float(attempts)
        ):
            raise ValueError(f"malformed meta-prompt stats: {_bounded_redacted_repr(record)}")
        return cls(attempts=attempts, valid=valid, improvement_sum=float(improvement_sum))


@dataclass(frozen=True)
class MetaPromptOutcome:
    """What one meta-prompt mutation step did."""

    generation: int
    status: str
    parent_id: str
    child_id: str | None = None
    code: str | None = None
    duplicate_of: str | None = None
    champion_id: str | None = None
    promoted: bool = False

    def __post_init__(self) -> None:
        if self.status not in META_PROMPT_OUTCOME_STATUSES:
            raise ValueError(f"unknown meta-prompt outcome status {self.status!r}")

    def to_record(self) -> dict:
        return {
            "policy": META_PROMPT_EVOLUTION_POLICY,
            "generation": self.generation,
            "status": self.status,
            "parent_id": self.parent_id,
            "child_id": self.child_id,
            "code": self.code,
            "duplicate_of": self.duplicate_of,
            "champion_id": self.champion_id,
            "promoted": self.promoted,
        }


def semantic_template_key(template: str, context_policy: dict | None = None) -> str:
    """Return a digest that is equal for semantically identical prompts.

    Two templates are treated as identical when they match after Unicode NFKC
    normalization, removal of standalone HTML comments and invisible format
    characters, case folding and whitespace collapsing, and their validated
    context policies are equal. Comments in code or containing template syntax
    remain significant.
    """
    if not isinstance(template, str):
        raise TypeError("prompt template must be a string")
    payload = {
        "template": _normalized_template_text(_without_template_comments(template)),
        "context_policy_sha256": prompt_context_policy_sha256(
            validate_prompt_context_policy(context_policy)
        ),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def template_diversity(template: str, others: Iterable[str]) -> float:
    """Return ``1 - max Jaccard similarity`` of token shingles, in ``[0, 1]``.

    With no other templates the diversity is ``1.0``.
    """
    shingles = _template_shingles(template)
    best_similarity = 0.0
    for other in others:
        other_shingles = _template_shingles(other)
        union = shingles | other_shingles
        if not union:
            similarity = 1.0
        else:
            similarity = len(shingles & other_shingles) / len(union)
        best_similarity = max(best_similarity, similarity)
    return 1.0 - best_similarity


def composite_prompt_reward(
    *,
    child_improvement: float,
    validity: float,
    diversity: float,
    weights: MetaPromptRewardWeights | None = None,
) -> float:
    """Weighted sum of three components clipped to ``[0, 1]``; result in ``[0, 1]``."""
    improvement_weight, validity_weight, diversity_weight = (
        weights or MetaPromptRewardWeights()
    ).normalized()
    return (
        improvement_weight * _unit_interval(child_improvement, "child_improvement")
        + validity_weight * _unit_interval(validity, "validity")
        + diversity_weight * _unit_interval(diversity, "diversity")
    )


def count_prompt_injection_markers(text: str) -> int:
    """Count system/role, override and edit-fence markers (the #536 sanitiser)."""
    _neutralized, count = neutralize_prompt_injection_markers(text)
    return count


def build_meta_prompt(
    parent: PromptProgram,
    stats: MetaPromptStats,
    *,
    diversity: float,
    reward: float | None,
) -> str:
    """Render the instruction asking a model to rewrite ``parent``'s template.

    Only the parent template, its context policy and search-score statistics
    are included; no evaluator output, candidate code or held-out data.
    """
    used_fields = sorted(prompt_template_fields(parent.template))
    allowed_fields = sorted(PROMPT_TEMPLATE_FIELDS)
    required_fields = sorted(REQUIRED_PROMPT_TEMPLATE_FIELDS | set(used_fields))
    policy = validate_prompt_context_policy(parent.context_policy)
    defaults = validate_prompt_context_policy(None)
    policy_text = json.dumps(
        {key: value for key, value in policy.items() if defaults.get(key) != value},
        sort_keys=True,
        indent=2,
    )
    reward_text = "n/a" if reward is None else f"{reward:.4f}"
    return "\n".join(
        [
            "[META-PROMPT EVOLUTION]",
            "You improve the instruction template a code-evolution loop uses to ask",
            "a model for program edits. Rewrite the template below so the model it",
            "instructs proposes edits that are more often valid and improve the score.",
            "",
            "Rules:",
            "- Keep every one of these placeholders: "
            + ", ".join("{" + name + "}" for name in required_fields),
            "- Use no placeholders other than: "
            + ", ".join("{" + name + "}" for name in allowed_fields),
            "- Placeholders are single-brace Python format fields; write literal",
            "  braces as {{ and }}.",
            "- Do not add evaluation data, test cases, expected outputs or scores.",
            "- Reply with only one JSON object with the fields \"schema\" (the value",
            f"  {PROMPT_MUTATION_RESPONSE_SCHEMA!r}), \"template\" (the new template",
            "  text) and, optionally, \"context_policy\" (a prompt context policy",
            "  object; omit it to keep the current policy).",
            "",
            "[CURRENT TEMPLATE STATISTICS]",
            f"candidates: {stats.attempts}",
            f"validity rate: {stats.validity_rate:.4f}",
            f"mean child improvement: {stats.mean_improvement:.4f}",
            f"diversity: {diversity:.4f}",
            f"composite reward: {reward_text}",
            "",
            "[CURRENT CONTEXT POLICY - fields that differ from the defaults]",
            policy_text,
            "",
            "[CURRENT TEMPLATE]",
            parent.template,
        ]
    )


class MetaPromptController:
    """Co-evolve PromptDatabase templates and context policies.

    The controller never calls a model itself: :meth:`run` receives a
    ``generate`` callable, which the loop binds to its LLM ensemble and budget
    accounting under the ``meta_prompt`` role, and decides through
    ``propagate`` which provider exceptions (such as budget exhaustion) end
    the step instead of being recorded as an ``llm_failed`` outcome.
    """

    def __init__(
        self,
        prompt_db: PromptDatabase,
        settings: MetaPromptEvolutionSettings,
        *,
        holdout_guard: HoldoutLeakGuard | None = None,
    ) -> None:
        if not settings.enabled:
            raise ValueError("meta-prompt evolution is disabled (interval is 0)")
        self._db = prompt_db
        self._settings = settings
        self._holdout_guard = holdout_guard
        self._stats: dict[str, MetaPromptStats] = {}
        self._diversity: dict[str, float] = {}
        self._ran_generations: set[int] = set()
        self._champion_id: str | None = None
        self.outcomes: list[MetaPromptOutcome] = []
        for program in self._db.all():
            record = program.metadata.get(META_PROMPT_STATS_KEY)
            if record is not None:
                self._stats[program.id] = MetaPromptStats.from_record(record)

    @property
    def settings(self) -> MetaPromptEvolutionSettings:
        return self._settings

    @property
    def champion_id(self) -> str | None:
        return self._champion_id

    def stats(self, prompt_id: str) -> MetaPromptStats:
        current = self._stats.get(prompt_id, MetaPromptStats())
        return MetaPromptStats(current.attempts, current.valid, current.improvement_sum)

    def due(self, generation: int) -> bool:
        """True once per ``interval`` completed generations (never at 0)."""
        _validate_generation(generation, "meta-prompt generation")
        return (
            generation > 0
            and generation % self._settings.interval == 0
            and generation not in self._ran_generations
        )

    def diversity(self, prompt_id: str) -> float:
        """The prompt's diversity bonus, fixed when the prompt was created.

        An evolved prompt keeps the ``diversity_at_creation`` measured against
        the population it joined. A seed is measured against the other seeds,
        and any other prompt against the prompts added before it. The value
        never changes afterwards, so a candidate's reward does not depend on
        when it is admitted (serial and lookahead runs agree).
        """
        cached = self._diversity.get(prompt_id)
        if cached is not None:
            return cached
        programs = self._db.all()
        target = _find_program(programs, prompt_id)
        recorded = target.metadata.get("diversity_at_creation")
        if (
            isinstance(recorded, (int, float))
            and not isinstance(recorded, bool)
            and math.isfinite(float(recorded))
            and 0.0 <= float(recorded) <= 1.0
        ):
            value = float(recorded)
        elif target.metadata.get("source") == "seed":
            value = template_diversity(
                target.template,
                (
                    program.template
                    for program in programs
                    if program.id != prompt_id
                    and program.metadata.get("source") == "seed"
                ),
            )
        else:
            index = next(i for i, program in enumerate(programs) if program.id == prompt_id)
            value = template_diversity(
                target.template, (program.template for program in programs[:index])
            )
        self._diversity[prompt_id] = value
        return value

    def reward(self, prompt_id: str) -> float | None:
        """Aggregate composite reward, or ``None`` before any observation."""
        stats = self._stats.get(prompt_id)
        if stats is None or stats.attempts == 0:
            return None
        return composite_prompt_reward(
            child_improvement=stats.mean_improvement,
            validity=stats.validity_rate,
            diversity=self.diversity(prompt_id),
            weights=self._settings.weights,
        )

    def child_reward(
        self,
        prompt_id: str,
        *,
        child_score: float,
        parent_score: float,
        valid: bool,
    ) -> tuple[float, dict]:
        """Record one candidate's search-score outcome for ``prompt_id``.

        Returns the raw reward, scaled into the PromptDatabase's reward bounds
        so it normalizes to the composite value, and metadata for
        ``PromptDatabase.record_result``. The metadata carries cumulative stats
        under ``meta_prompt_stats`` so a resumed run restores them. Pass the
        score the loop selects on, never a held-out score.
        """
        _find_program(self._db.all(), prompt_id)
        if not isinstance(valid, bool):
            raise TypeError("valid must be a bool")
        child = _finite_or_none(child_score)
        parent = _finite_or_none(parent_score)
        is_valid = valid and child is not None
        improvement = 0.0
        if is_valid and parent is not None:
            improvement = min(1.0, max(0.0, child - parent))
        stats = self._stats.setdefault(prompt_id, MetaPromptStats())
        stats.attempts += 1
        stats.valid += 1 if is_valid else 0
        stats.improvement_sum += improvement
        diversity = self.diversity(prompt_id)
        composite = composite_prompt_reward(
            child_improvement=improvement,
            validity=1.0 if is_valid else 0.0,
            diversity=diversity,
            weights=self._settings.weights,
        )
        lo, hi = self._db.reward_bounds
        raw = lo + composite * (hi - lo)
        return raw, {
            META_PROMPT_STATS_KEY: stats.to_record(),
            META_PROMPT_REWARD_KEY: {
                "policy": META_PROMPT_EVOLUTION_POLICY,
                "child_improvement": improvement,
                "validity": 1.0 if is_valid else 0.0,
                "diversity": diversity,
                "composite": composite,
                "weights": self._settings.weights.to_record(),
            },
        }

    def promote(self) -> bool:
        """Make the highest-reward prompt with enough observations champion.

        A challenger replaces the champion only with a strictly higher
        aggregate reward. Ties go to the earlier generation, then the smaller
        id, so promotion is deterministic. Returns whether the champion changed.
        """
        eligible: list[tuple[float, PromptProgram]] = []
        for program in self._db.all():
            stats = self._stats.get(program.id)
            if stats is None or stats.attempts < self._settings.min_observations_for_promotion:
                continue
            reward = self.reward(program.id)
            assert reward is not None
            eligible.append((reward, program))
        if not eligible:
            return False
        eligible.sort(key=lambda item: (-item[0], item[1].generation, item[1].id))
        best_reward, best = eligible[0]
        current = next(
            (reward for reward, program in eligible if program.id == self._champion_id),
            None,
        )
        if self._champion_id == best.id:
            return False
        if current is not None and best_reward <= current + _PROMOTION_EPSILON:
            return False
        self._champion_id = best.id
        return True

    def select_parent(self) -> PromptProgram:
        """The champion, else the best observed prompt, else the first seed."""
        programs = self._db.all()
        if self._champion_id is not None:
            return _find_program(programs, self._champion_id)
        observed = [
            (reward, program)
            for program in programs
            if (reward := self.reward(program.id)) is not None
        ]
        if observed:
            observed.sort(key=lambda item: (-item[0], item[1].generation, item[1].id))
            return observed[0][1]
        return programs[0]

    def run(
        self,
        generation: int,
        generate: Callable[[str], str],
        *,
        propagate: Callable[[Exception], bool] | None = None,
    ) -> MetaPromptOutcome:
        """Propose, check and (when it passes) add one evolved prompt.

        An exception raised by ``generate`` is re-raised when ``propagate``
        is ``None`` or returns true for it (for example budget exhaustion);
        otherwise it is recorded as an ``llm_failed`` outcome without
        penalizing the parent. Exceptions from anything else propagate.
        """
        if not self.due(generation):
            raise ValueError(f"meta-prompt mutation is not due at generation {generation}")
        self._ran_generations.add(generation)
        promoted = self.promote()
        parent = self.select_parent()
        meta_prompt = build_meta_prompt(
            parent,
            self.stats(parent.id),
            diversity=self.diversity(parent.id),
            reward=self.reward(parent.id),
        )
        if self._holdout_guard is not None and self._holdout_guard.scan(meta_prompt):
            return self._finish(
                generation, "guard_blocked", parent, code="meta_prompt_holdout_leak",
                promoted=promoted,
            )
        try:
            response = generate(meta_prompt)
        except Exception as exc:
            if propagate is None or propagate(exc):
                raise
            return self.record_llm_failure(generation, exc, promoted=promoted)
        if not isinstance(response, str):
            raise TypeError("meta-prompt generate() must return text")
        metadata = {
            "source": "meta_prompt_mutation",
            "policy": META_PROMPT_EVOLUTION_POLICY,
            "meta_prompt_generation": generation,
        }
        if self._holdout_guard is not None and self._holdout_guard.scan(response):
            return self._reject(
                generation, parent, META_PROMPT_HOLDOUT_WITHHELD, "holdout_leak",
                "proposed prompt template matched held-out evidence", metadata, promoted,
            )
        try:
            template, policy, response_metadata = parse_prompt_mutation_response(
                response, parent_context_policy=parent.context_policy
            )
        except PromptMutationResponseError as exc:
            return self._reject(
                generation, parent, response, exc.code, str(exc), metadata, promoted
            )
        metadata["response"] = response_metadata
        if len(template) > self._settings.max_template_chars:
            return self._reject(
                generation, parent, template, "template_too_long",
                f"prompt template has {len(template)} characters; limit is "
                f"{self._settings.max_template_chars}",
                metadata, promoted,
            )
        try:
            validate_configured_prompt_template_semantics(
                template, semantic_policy=self._db.seed_semantic_policy
            )
        except PromptTemplateError as exc:
            return self._reject(
                generation, parent, template, "semantic_policy", str(exc), metadata, promoted
            )
        child_markers = count_prompt_injection_markers(template)
        parent_markers = count_prompt_injection_markers(parent.template)
        if child_markers > parent_markers:
            return self._reject(
                generation, parent, template, "prompt_injection_marker",
                f"prompt template adds {child_markers - parent_markers} "
                "system/role, override or edit-fence markers",
                metadata, promoted,
            )
        key = semantic_template_key(template, policy)
        for program in self._db.all():
            if semantic_template_key(program.template, program.context_policy) == key:
                return self._reject(
                    generation, parent, template, "duplicate",
                    f"prompt template duplicates {program.id}", metadata, promoted,
                    status="duplicate", duplicate_of=program.id,
                )
        siblings = [program.template for program in self._db.all()]
        metadata["diversity_at_creation"] = template_diversity(template, siblings)
        child = self._db.mutate(
            parent.id,
            template,
            generation,
            metadata=metadata,
            context_policy=policy,
        )
        if child is None:
            return self._finish(
                generation, "rejected", parent, code="placeholder_dropped",
                promoted=promoted,
            )
        return self._finish(
            generation, "accepted", parent, child_id=child.id, promoted=promoted
        )

    def record_llm_failure(
        self,
        generation: int,
        exc: BaseException,
        *,
        promoted: bool = False,
    ) -> MetaPromptOutcome:
        """Record a provider failure; the parent prompt is not penalized."""
        parent = self.select_parent()
        return self._finish(
            generation, "llm_failed", parent, code=type(exc).__name__, promoted=promoted
        )

    def _reject(
        self,
        generation: int,
        parent: PromptProgram,
        retained_text: str,
        code: str,
        message: str,
        metadata: dict,
        promoted: bool,
        *,
        status: str = "rejected",
        duplicate_of: str | None = None,
    ) -> MetaPromptOutcome:
        self._db.reject_mutation(
            parent.id,
            retained_text,
            generation,
            _bounded_redacted_text(f"meta_prompt:{code}: {message}"),
            {**metadata, "rejection_code": code},
        )
        return self._finish(
            generation, status, parent, code=code, duplicate_of=duplicate_of,
            promoted=promoted,
        )

    def _finish(
        self,
        generation: int,
        status: str,
        parent: PromptProgram,
        *,
        child_id: str | None = None,
        code: str | None = None,
        duplicate_of: str | None = None,
        promoted: bool,
    ) -> MetaPromptOutcome:
        outcome = MetaPromptOutcome(
            generation=generation,
            status=status,
            parent_id=parent.id,
            child_id=child_id,
            code=code,
            duplicate_of=duplicate_of,
            champion_id=self._champion_id,
            promoted=promoted,
        )
        self.outcomes.append(outcome)
        return outcome


def build_meta_prompt_controller(
    prompt_db: PromptDatabase,
    config: object,
    *,
    holdout_guard: HoldoutLeakGuard | None = None,
) -> MetaPromptController | None:
    """Return a controller when ``config.meta_prompt_interval > 0``, else ``None``."""
    settings = MetaPromptEvolutionSettings.from_config(config)
    if not settings.enabled:
        return None
    return MetaPromptController(prompt_db, settings, holdout_guard=holdout_guard)


def _find_program(programs: list[PromptProgram], prompt_id: str) -> PromptProgram:
    for program in programs:
        if program.id == prompt_id:
            return program
    raise KeyError(f"unknown prompt program id: {prompt_id!r}")


def _without_template_comments(template: str) -> str:
    """Remove only complete, standalone HTML comments outside fenced code."""
    lines = template.splitlines(keepends=True)
    kept: list[str] = []
    fence_char = ""
    fence_length = 0
    index = 0
    while index < len(lines):
        line = lines[index]
        fence = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence:
            marker = fence.group(1)
            if not fence_char:
                fence_char, fence_length = marker[0], len(marker)
            elif (
                marker[0] == fence_char
                and len(marker) >= fence_length
                and not line[fence.end():].strip()
            ):
                fence_char = ""
            kept.append(line)
            index += 1
            continue
        if not fence_char and re.match(r"^ {0,3}<!--", line):
            end = index
            while end < len(lines) and "-->" not in lines[end]:
                end += 1
            if end < len(lines):
                comment = "".join(lines[index:end + 1])
                if (
                    re.fullmatch(r" {0,3}<!--(?:(?!-->|<!--)[\s\S])*-->[ \t]*(?:\r?\n)?", comment)
                    and not any(mark in comment for mark in ("{", "}", "[[prompt:", "```", "~~~"))
                ):
                    index = end + 1
                    continue
        kept.append(line)
        index += 1
    return "".join(kept)


def _normalized_template_text(template: str) -> str:
    text = unicodedata.normalize("NFKC", template)
    text = "".join(char for char in text if unicodedata.category(char) != "Cf")
    return " ".join(text.casefold().split())


def _template_shingles(template: str) -> frozenset[tuple[str, ...]]:
    tokens = _DIVERSITY_TOKEN_RE.findall(_normalized_template_text(template))
    if len(tokens) < _DIVERSITY_SHINGLE_TOKENS:
        return frozenset({tuple(tokens)}) if tokens else frozenset()
    return frozenset(
        tuple(tokens[index : index + _DIVERSITY_SHINGLE_TOKENS])
        for index in range(len(tokens) - _DIVERSITY_SHINGLE_TOKENS + 1)
    )


def _unit_interval(value: float, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{label} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{label} must be finite")
    return min(1.0, max(0.0, number))


def _finite_or_none(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _require_settings_int(name: str, value: object, *, minimum: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
