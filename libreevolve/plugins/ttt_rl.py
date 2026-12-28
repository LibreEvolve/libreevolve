"""ThetaEvolve-inspired test-time RL trajectory collection plugin.

``TTTRLPlugin`` records bounded, redacted ``(prompt, response, reward)``
trajectories from evaluated candidates and formats them as group-relative
training examples. It is an **explicit opt-in data exporter**, not a trainer:

* nothing is collected unless the plugin is built with ``opt_in=True``;
* nothing is written unless ``export=True`` *and* a directory is known (an
  explicit ``log_dir`` or the run directory given to ``on_run_start``);
* the optional ``trainer`` is a caller-supplied callable that receives already
  redacted training examples; the plugin ships no trainer, starts no checkpoint
  server, opens no network connection and makes no model request.

Rewards come only from the public score handed to ``on_evaluated`` minus the
lazy duplicate-work penalty recorded on the candidate (#548), clipped to the
configured range. A trajectory whose prompt or response trips the held-out
leak guard, whose prompt guard was blocked, or which is labeled held-out
evidence is dropped and counted, never rewarded. The plugin always returns the
score unchanged.

Records use new versioned schemas (``libreevolve.ttt_rl_trajectory.v1``,
``libreevolve.ttt_rl_training_example.v1``, ``libreevolve.ttt_rl_export.v1``);
none of the frozen cross-tier formats are changed. Source inspiration:
ThetaEvolve, arXiv:2511.23473.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
import copy
import hashlib
import json
import math
from numbers import Real
from pathlib import Path
from typing import TYPE_CHECKING, Any

from libreevolve.core.jsonl import (
    StrictJsonlError,
    append_strict_jsonl,
    strict_json_loads_object,
)
from libreevolve.core.prompt_guards import HoldoutLeakGuard
from libreevolve.core.redaction import REDACTION_GRAMMAR_VERSION, redact_sensitive_text
from libreevolve.plugins.base import PluginBase

if TYPE_CHECKING:
    from libreevolve.population.program import Program

TRAJECTORY_SCHEMA = "libreevolve.ttt_rl_trajectory.v1"
TRAINING_EXAMPLE_SCHEMA = "libreevolve.ttt_rl_training_example.v1"
EXPORT_SCHEMA = "libreevolve.ttt_rl_export.v1"
REWARD_POLICY = "clip(raw_score - duplicate_penalty, clip_min, clip_max)"
ADVANTAGE_POLICY = "group_relative_by_prompt_sha256"
SIZED_ADVANTAGE_POLICY = "group_relative_by_prompt_sha256_parent_batch"
PAYLOAD_POLICY = "redact_sensitive_text_then_truncate_field_and_total_chars"
ARTIFACT_DIRNAME = "ttt_rl"
TRAJECTORY_FILENAME = "trajectories.jsonl"
QUARANTINE_FILENAME = "trajectories_invalid.jsonl"

DEFAULT_MAX_TRAJECTORIES = 500
DEFAULT_MAX_FIELD_CHARS = 20_000
DEFAULT_MAX_TOTAL_CHARS = 40_000
MAX_TRAINER_SUMMARY_KEYS = 16
_TRUNCATION_MARKER = "...[truncated]"

TrainerCallback = Callable[[list[dict]], Mapping[str, Any] | None]


class TTTRLPlugin(PluginBase):
    """Bounded, redacted trajectory collection behind explicit opt-in.

    Hooks: ``on_run_start`` (export directory), ``on_evaluated`` (collect),
    ``on_generation_end`` (periodic export) and ``on_run_end`` (final flush).
    ``group_size`` optionally batches each parent and prompt digest when
    formatting. Clipping telemetry counts accepted trajectories collected by
    this instance, including evicted records but excluding restored records.
    """

    def __init__(
        self,
        *,
        opt_in: bool = False,
        export: bool = False,
        log_dir: str | Path | None = None,
        train_every: int = 50,
        max_trajectories: int = DEFAULT_MAX_TRAJECTORIES,
        max_field_chars: int = DEFAULT_MAX_FIELD_CHARS,
        max_total_chars: int = DEFAULT_MAX_TOTAL_CHARS,
        clip_min: float = 0.0,
        clip_max: float | None = None,
        group_size: int | None = None,
        holdout_guard: HoldoutLeakGuard | None = None,
        trainer: TrainerCallback | None = None,
    ) -> None:
        for name, flag in (("opt_in", opt_in), ("export", export)):
            if not isinstance(flag, bool):
                raise ValueError(f"{name} must be a bool")
        for name, value in (
            ("train_every", train_every),
            ("max_trajectories", max_trajectories),
            ("max_field_chars", max_field_chars),
            ("max_total_chars", max_total_chars),
        ):
            _require_positive_int(name, value)
        if group_size is not None:
            _require_positive_int("group_size", group_size)
        clip_min_value = _finite_number("clip_min", clip_min)
        clip_max_value = None if clip_max is None else _finite_number("clip_max", clip_max)
        if clip_max_value is not None and clip_max_value < clip_min_value:
            raise ValueError("clip_max must be greater than or equal to clip_min")
        if holdout_guard is not None and not isinstance(holdout_guard, HoldoutLeakGuard):
            raise ValueError("holdout_guard must be a HoldoutLeakGuard")
        if trainer is not None and not callable(trainer):
            raise ValueError("trainer must be callable")
        if (export or trainer is not None) and not opt_in:
            raise ValueError("export and trainer require opt_in=True")
        self._opt_in = opt_in
        self._export = export
        self._log_dir = None if log_dir is None else Path(log_dir)
        self._train_every = train_every
        self._max_trajectories = max_trajectories
        self._max_field_chars = max_field_chars
        self._max_total_chars = max_total_chars
        self._clip_min = clip_min_value
        self._clip_max = clip_max_value
        self._group_size = group_size
        self._holdout_guard = holdout_guard
        self._trainer = trainer

        self._retained: deque[dict] = deque(maxlen=max_trajectories)
        self._pending: list[dict] = []
        self._sequence = 0
        self._collected = 0
        self._exported = 0
        self._restored = 0
        self._restore_invalid_lines = 0
        self._dropped_unexported = 0
        self._skipped: dict[str, int] = {}
        self._redacted_trajectories = 0
        self._truncated_trajectories = 0
        self._duplicate_penalized = 0
        self._clipped = 0
        self._trainer_calls = 0
        self._trainer_examples = 0
        self._last_trainer_summary: dict[str, Any] | None = None
        self._export_path: Path | None = None
        self._quarantine_path: Path | None = None
        self._run_dir: Path | None = None
        if self._log_dir is not None and export:
            self._bind_export_dir(self._log_dir)

    # ------------------------------------------------------------------
    # Lifecycle hooks
    # ------------------------------------------------------------------

    def on_run_start(self, run_dir: Path | None) -> None:
        if run_dir is not None:
            self._run_dir = Path(run_dir)
        if self._export and self._export_path is None and run_dir is not None:
            self._bind_export_dir(Path(run_dir) / ARTIFACT_DIRNAME)

    def on_evaluated(self, program: Program, score: float) -> float:
        if not self._opt_in:
            return score
        trajectory = self._build_trajectory(program, score)
        if trajectory is None:
            return score
        self._collected += 1
        self._retained.append(trajectory)
        self._pending.append(trajectory)
        if len(self._pending) > self._max_trajectories:
            if self._can_write():
                self._flush()
            else:
                overflow = len(self._pending) - self._max_trajectories
                del self._pending[:overflow]
                self._dropped_unexported += overflow
        return score

    def on_generation_end(self, gen: int, best: Program | None) -> None:
        if self._opt_in and gen > 0 and gen % self._train_every == 0:
            self._flush()

    def on_run_end(self, best: Program | None) -> None:
        if self._opt_in:
            self._flush()

    # ------------------------------------------------------------------
    # Public accessors
    # ------------------------------------------------------------------

    @property
    def opted_in(self) -> bool:
        return self._opt_in

    def get_trajectories(self) -> list[dict]:
        """A deep copy of the retained (bounded, redacted) trajectories."""
        return copy.deepcopy(list(self._retained))

    def training_examples(self) -> list[dict]:
        """Group-relative training examples for the retained trajectories."""
        return format_training_examples(self._retained, group_size=self._group_size)

    def run_artifacts_metadata(self) -> dict:
        if not self._opt_in:
            return {
                "plugin": self.__class__.__name__,
                "schema": EXPORT_SCHEMA,
                "opted_in": False,
                "artifacts_written": False,
            }
        self._flush()
        metadata: dict[str, Any] = {
            "plugin": self.__class__.__name__,
            "schema": EXPORT_SCHEMA,
            "trajectory_schema": TRAJECTORY_SCHEMA,
            "training_example_schema": TRAINING_EXAMPLE_SCHEMA,
            "opted_in": True,
            "export_enabled": self._export,
            "trainer_configured": self._trainer is not None,
            "training_performed_by_plugin": False,
            "reward_policy": REWARD_POLICY,
            "reward_source": "public_score_minus_duplicate_penalty",
            "clip_min": self._clip_min,
            "clip_max": self._clip_max,
            "group_size": self._group_size,
            "clipped_trajectories": self._clipped,
            "clipped_fraction": self._clipped / self._collected if self._collected else 0.0,
            "advantage_policy": (
                SIZED_ADVANTAGE_POLICY if self._group_size is not None else ADVANTAGE_POLICY
            ),
            "payload_policy": PAYLOAD_POLICY,
            "redaction_schema": REDACTION_GRAMMAR_VERSION,
            "holdout_guard_active": bool(
                self._holdout_guard is not None and self._holdout_guard.active
            ),
            "max_trajectories": self._max_trajectories,
            "max_field_chars": self._max_field_chars,
            "max_total_chars": self._max_total_chars,
            "train_every": self._train_every,
            "collected_trajectories": self._collected,
            "retained_trajectories": len(self._retained),
            "pending_trajectories": len(self._pending),
            "exported_trajectories": self._exported,
            "restored_trajectories": self._restored,
            "restore_invalid_lines": self._restore_invalid_lines,
            "dropped_unexported_trajectories": self._dropped_unexported,
            "skipped_trajectories": sum(self._skipped.values()),
            "skipped_reasons": dict(sorted(self._skipped.items())),
            "redacted_trajectories": self._redacted_trajectories,
            "truncated_trajectories": self._truncated_trajectories,
            "duplicate_penalized_trajectories": self._duplicate_penalized,
            "trainer_calls": self._trainer_calls,
            "trainer_examples": self._trainer_examples,
            "artifacts_written": bool(
                self._export_path is not None and self._export_path.exists()
            ),
        }
        if self._last_trainer_summary is not None:
            metadata["last_trainer_summary"] = copy.deepcopy(self._last_trainer_summary)
        if self._export_path is not None:
            metadata["path"] = self._display_path(self._export_path)
            if self._export_path.exists():
                metadata["sha256"] = _file_sha256(self._export_path)
                metadata["bytes"] = self._export_path.stat().st_size
        if self._quarantine_path is not None:
            metadata["quarantine_path"] = self._display_path(self._quarantine_path)
            metadata["quarantine_exists"] = self._quarantine_path.exists()
        return metadata

    # ------------------------------------------------------------------
    # Collection
    # ------------------------------------------------------------------

    def _build_trajectory(self, program: Program, score: object) -> dict | None:
        metadata = getattr(program, "metadata", None)
        if not isinstance(metadata, Mapping):
            return self._skip("missing_metadata")
        if _is_held_out_labeled(metadata, getattr(program, "evaluation", None)):
            return self._skip("held_out_evidence")
        if _prompt_guard_blocked(metadata.get("prompt_guard")):
            return self._skip("prompt_guard_blocked")
        prompt = metadata.get("prompt")
        response = metadata.get("diff")
        if not _is_non_empty_text(prompt) or not _is_non_empty_text(response):
            return self._skip("missing_prompt_or_response")
        try:
            raw_score = _finite_number("score", score)
        except ValueError:
            return self._skip("invalid_score")
        if self._holdout_guard is not None and self._holdout_guard.active:
            if self._holdout_guard.scan(prompt) or self._holdout_guard.scan(response):
                return self._skip("holdout_leak")

        payload = sanitize_payload_pair(
            prompt,
            response,
            max_field_chars=self._max_field_chars,
            max_total_chars=self._max_total_chars,
        )
        penalty = _duplicate_penalty(metadata.get("duplicate_work"))
        reward = raw_score - penalty
        if reward < self._clip_min or (self._clip_max is not None and reward > self._clip_max):
            self._clipped += 1
        reward = max(self._clip_min, reward)
        if self._clip_max is not None:
            reward = min(self._clip_max, reward)
        if payload["redacted"]:
            self._redacted_trajectories += 1
        if payload["truncated"]:
            self._truncated_trajectories += 1
        if penalty:
            self._duplicate_penalized += 1

        self._sequence += 1
        return {
            "schema": TRAJECTORY_SCHEMA,
            "sequence": self._sequence,
            "program_id": _optional_text(getattr(program, "id", None)),
            "parent_id": _optional_text(getattr(program, "parent_id", None)),
            "generation": _optional_int(getattr(program, "generation", None)),
            "backend_idx": _optional_int(metadata.get("backend_idx")),
            "evidence_partition": "public",
            "prompt": payload["prompt"],
            "response": payload["response"],
            "prompt_sha256": _text_sha256(payload["prompt"]),
            "response_sha256": _text_sha256(payload["response"]),
            "raw_score": raw_score,
            "duplicate_penalty": penalty,
            "reward": reward,
            "reward_policy": REWARD_POLICY,
            "payload": {
                "redacted": payload["redacted"],
                "truncated": payload["truncated"],
                "original_chars": payload["original_chars"],
                "stored_chars": payload["stored_chars"],
            },
        }

    def _skip(self, reason: str) -> None:
        self._skipped[reason] = self._skipped.get(reason, 0) + 1
        return None

    # ------------------------------------------------------------------
    # Export
    # ------------------------------------------------------------------

    def _can_write(self) -> bool:
        return self._export and self._export_path is not None

    def _bind_export_dir(self, directory: Path) -> None:
        self._export_path = directory / TRAJECTORY_FILENAME
        self._quarantine_path = directory / QUARANTINE_FILENAME
        self._restore_existing_export()

    def _flush(self) -> None:
        if not self._pending:
            return
        batch = self._pending
        if self._can_write():
            assert self._export_path is not None
            written: list[dict] = []
            try:
                for record in batch:
                    append_strict_jsonl(
                        self._export_path,
                        record,
                        quarantine_path=self._quarantine_path,
                    )
                    written.append(record)
            finally:
                self._exported += len(written)
                self._pending = batch[len(written):]
            batch = written
        else:
            self._pending = []
        if self._trainer is not None and batch:
            self._call_trainer(batch)

    def _call_trainer(self, batch: list[dict]) -> None:
        assert self._trainer is not None
        examples = format_training_examples(batch, group_size=self._group_size)
        result = self._trainer(copy.deepcopy(examples))
        self._trainer_calls += 1
        self._trainer_examples += len(examples)
        self._last_trainer_summary = _bounded_scalar_summary(result)

    def _restore_existing_export(self) -> None:
        assert self._export_path is not None
        if not self._export_path.exists():
            return
        valid = 0
        invalid = 0
        last_sequence = 0
        with self._export_path.open("rb") as handle:
            for line_number, raw in enumerate(handle, start=1):
                if not raw.endswith(b"\n"):
                    invalid += 1
                    continue
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    invalid += 1
                    continue
                if not text.strip():
                    continue
                try:
                    record = strict_json_loads_object(
                        text, source=f"{TRAJECTORY_FILENAME} line {line_number}"
                    )
                except StrictJsonlError:
                    invalid += 1
                    continue
                if is_trajectory_record(record):
                    valid += 1
                    last_sequence = max(last_sequence, record["sequence"])
                else:
                    invalid += 1
        self._restored = valid
        self._restore_invalid_lines = invalid
        self._exported = valid
        self._sequence = max(self._sequence, last_sequence)

    def _display_path(self, path: Path) -> str:
        for root in (self._run_dir, self._log_dir):
            if root is None:
                continue
            try:
                return path.relative_to(root).as_posix()
            except ValueError:
                continue
        return path.as_posix()


# ----------------------------------------------------------------------
# Training-example formatting
# ----------------------------------------------------------------------


def format_training_examples(
    trajectories: Iterable[Mapping[str, Any]], *, group_size: int | None = None
) -> list[dict]:
    """Return group-relative training examples for valid trajectories.

    Trajectories sharing a ``prompt_sha256`` form one group; each example's
    ``advantage`` is its reward minus the group mean, divided by the group's
    population standard deviation (zero when the group has one member or no
    spread). With ``group_size``, each prompt digest and parent ID is split
    into consecutive batches in input order; an incomplete tail is standardized
    using its actual size. Missing parent IDs share a group for that digest.
    Sized group keys are opaque hashes of the digest, parent and batch index.
    Grouping and keys are local to this call, including each trainer flush or
    retained snapshot; keys should not be used to combine separate calls.
    Invalid records are ignored. Inputs are not mutated.
    """
    if group_size is not None:
        _require_positive_int("group_size", group_size)
    valid = [item for item in trajectories if is_trajectory_record(item)]
    groups: dict[tuple, list[float]] = {}
    keys: list[tuple] = []
    counts: dict[tuple, int] = {}
    for item in valid:
        base = (item["prompt_sha256"],)
        if group_size is not None:
            base += (_optional_text(item.get("parent_id")),)
            count = counts.get(base, 0)
            counts[base] = count + 1
            key = (*base, count // group_size)
        else:
            key = base
        keys.append(key)
        groups.setdefault(key, []).append(float(item["reward"]))
    stats: dict[tuple, tuple[float, float, int]] = {}
    group_keys: dict[tuple, str] = {}
    for key, rewards in groups.items():
        mean = math.fsum(rewards) / len(rewards)
        variance = 0.0
        if any(reward != rewards[0] for reward in rewards):
            variance = math.fsum((reward - mean) ** 2 for reward in rewards) / len(rewards)
        stats[key] = (mean, math.sqrt(variance), len(rewards))
        group_keys[key] = (
            hashlib.sha256(json.dumps(key, ensure_ascii=True).encode("utf-8")).hexdigest()
            if group_size is not None else key[0]
        )
    examples = []
    for item, key in zip(valid, keys):
        mean, std, size = stats[key]
        reward = float(item["reward"])
        advantage = (reward - mean) / std if std > 0.0 else 0.0
        examples.append(
            {
                "schema": TRAINING_EXAMPLE_SCHEMA,
                "sequence": item["sequence"],
                "prompt": item["prompt"],
                "response": item["response"],
                "reward": reward,
                "advantage": advantage,
                "group_key": group_keys[key],
                "group_size": size,
                "advantage_policy": (
                    SIZED_ADVANTAGE_POLICY if group_size is not None else ADVANTAGE_POLICY
                ),
            }
        )
    return examples


def is_trajectory_record(record: object) -> bool:
    """Return True when ``record`` matches ``libreevolve.ttt_rl_trajectory.v1``."""
    if not isinstance(record, Mapping) or record.get("schema") != TRAJECTORY_SCHEMA:
        return False
    sequence = record.get("sequence")
    if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence <= 0:
        return False
    for key in ("prompt", "response", "prompt_sha256", "response_sha256"):
        if not isinstance(record.get(key), str):
            return False
    if record.get("reward_policy") != REWARD_POLICY:
        return False
    if record.get("evidence_partition") != "public":
        return False
    try:
        for key in ("raw_score", "duplicate_penalty", "reward"):
            _finite_number(key, record.get(key))
    except ValueError:
        return False
    return True


# ----------------------------------------------------------------------
# Payload sanitization
# ----------------------------------------------------------------------


def sanitize_payload_pair(
    prompt: str,
    response: str,
    *,
    max_field_chars: int,
    max_total_chars: int,
) -> dict:
    """Redact secrets, then bound sizes.

    Edit-format fences are kept verbatim: they are the training signal. Each field is truncated to ``max_field_chars``; if both together still
    exceed ``max_total_chars`` the response is shortened first, then the prompt.
    """
    original_chars = len(prompt) + len(response)
    clean_prompt, prompt_redacted = _redact(prompt)
    clean_response, response_redacted = _redact(response)
    clean_prompt, prompt_cut = _truncate(clean_prompt, max_field_chars)
    clean_response, response_cut = _truncate(clean_response, max_field_chars)
    if len(clean_prompt) + len(clean_response) > max_total_chars:
        budget = max(0, max_total_chars - len(clean_prompt))
        clean_response, cut = _truncate(clean_response, budget)
        response_cut = response_cut or cut
    if len(clean_prompt) + len(clean_response) > max_total_chars:
        clean_prompt, cut = _truncate(clean_prompt, max_total_chars)
        prompt_cut = prompt_cut or cut
        clean_response, cut = _truncate(
            clean_response, max(0, max_total_chars - len(clean_prompt))
        )
        response_cut = response_cut or cut
    return {
        "prompt": clean_prompt,
        "response": clean_response,
        "redacted": prompt_redacted or response_redacted,
        "truncated": prompt_cut or response_cut,
        "original_chars": original_chars,
        "stored_chars": len(clean_prompt) + len(clean_response),
    }


def _redact(text: str) -> tuple[str, bool]:
    redacted = redact_sensitive_text(text)
    return redacted, redacted != text


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    if limit <= len(_TRUNCATION_MARKER):
        return text[:limit], True
    return text[: limit - len(_TRUNCATION_MARKER)] + _TRUNCATION_MARKER, True


# ----------------------------------------------------------------------
# Small validators
# ----------------------------------------------------------------------


def _require_positive_int(name: str, value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")


def _finite_number(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{name} must be a finite non-boolean number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be a finite non-boolean number")
    return number


def _is_non_empty_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _optional_text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _optional_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _duplicate_penalty(duplicate_work: object) -> float:
    """The lazy duplicate-work penalty applied to this candidate, if any."""
    if not isinstance(duplicate_work, Mapping):
        return 0.0
    try:
        penalty = _finite_number("applied_penalty", duplicate_work.get("applied_penalty"))
    except ValueError:
        return 0.0
    return penalty if penalty > 0.0 else 0.0


def _is_held_out_labeled(metadata: Mapping[str, Any], evaluation: object) -> bool:
    """True when the candidate or its evaluation is labeled held-out evidence."""
    for source in (metadata, evaluation, metadata.get("evaluation")):
        if not isinstance(source, Mapping):
            continue
        for key in ("evidence_partition", "partition"):
            if source.get(key) == "held_out":
                return True
    return False


def _prompt_guard_blocked(record: object) -> bool:
    if not isinstance(record, Mapping):
        return False
    if record.get("action") == "blocked":
        return True
    reasons = record.get("reasons")
    if isinstance(reasons, Sequence) and not isinstance(reasons, str):
        return any(isinstance(reason, str) and reason.startswith("holdout_") for reason in reasons)
    return False


def _bounded_scalar_summary(result: object) -> dict[str, Any] | None:
    """Keep at most a few JSON-scalar trainer summary fields, redacted."""
    if not isinstance(result, Mapping):
        return None
    summary: dict[str, Any] = {}
    for key in sorted(k for k in result if isinstance(k, str))[:MAX_TRAINER_SUMMARY_KEYS]:
        value = result[key]
        if value is None or isinstance(value, bool):
            summary[key] = value
        elif isinstance(value, int):
            summary[key] = value
        elif isinstance(value, float) and math.isfinite(value):
            summary[key] = value
        elif isinstance(value, str):
            summary[key], _ = _truncate(redact_sensitive_text(value), 200)
    return summary


def _text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


__all__ = [
    "ADVANTAGE_POLICY",
    "EXPORT_SCHEMA",
    "REWARD_POLICY",
    "TRAINING_EXAMPLE_SCHEMA",
    "TRAJECTORY_SCHEMA",
    "TTTRLPlugin",
    "format_training_examples",
    "is_trajectory_record",
    "sanitize_payload_pair",
]
