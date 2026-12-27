"""DeltaEvolve-style semantic deltas for compact prompt context.

A full-code inspiration repeats every file of another program, although the
model mostly needs to know *what changed* and *whether it helped*. A
:class:`SemanticDelta` records one admitted parent-to-child step as:

* a concise unified diff of only the changed lines (bounded line count),
* the fitness delta and the largest shared metric deltas, and
* a one-line hypothesis summary taken from the child's proposal metadata.

:class:`SemanticDeltaHistory` keeps a bounded window of recent deltas and
selects the high-momentum ones: among the last ``m_steps`` recorded steps it
ranks by fitness gain, newest first on ties. :func:`pack_semantic_deltas`
renders the selection within a token budget measured by a caller-supplied
counter, so the prompt sampler can use its own estimator or a provider
counter.

Only valid, admitted programs are delta sources. A child whose evaluation is
not valid, whose fitness is non-finite or below :data:`DELTA_SOURCE_MIN_FITNESS`,
or whose archive admission is missing or rejected is never recorded. Metrics
whose names mark held-out evidence are dropped from metric deltas; the prompt
sampler additionally scans each rendered delta with its held-out leak guard.
"""

from __future__ import annotations

import difflib
import math
import re
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from libreevolve.core.redaction import redact_sensitive_text
from libreevolve.population.program import Program

SEMANTIC_DELTA_SCHEMA = "libreevolve.semantic_delta.v1"
SEMANTIC_DELTA_CONTEXT_SCHEMA = "libreevolve.semantic_delta_context.v1"
CONTEXT_MODE_FULL_CODE = "full_code"
CONTEXT_MODE_SEMANTIC_DELTA = "semantic_delta"
PROMPT_CONTEXT_MODES = (CONTEXT_MODE_FULL_CODE, CONTEXT_MODE_SEMANTIC_DELTA)
# Mirrors ``libreevolve.core.loop.VALID_THRESHOLD`` (the pre-admission gate);
# a test pins the two together without importing the loop here.
DELTA_SOURCE_MIN_FITNESS = 0.0
DEFAULT_MAX_DIFF_LINES = 40
DEFAULT_MAX_HYPOTHESIS_CHARS = 240
DEFAULT_MAX_METRIC_DELTAS = 6
DEFAULT_HISTORY_CAPACITY = 64
DEFAULT_M_STEPS = 16
_MAX_LINE_CHARS = 160
_HYPOTHESIS_FIELDS = ("hypothesis", "rationale", "idea")
_HELD_OUT_METRIC_RE = re.compile(r"held[_.\-]?out|holdout", re.IGNORECASE)
NO_HYPOTHESIS_TEXT = "(no hypothesis recorded)"


class SemanticDeltaError(ValueError):
    """Raised when a parent/child pair cannot be a delta source."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def validate_prompt_context_mode(value: object) -> str:
    if value not in PROMPT_CONTEXT_MODES:
        allowed = ", ".join(PROMPT_CONTEXT_MODES)
        raise ValueError(f"context_mode must be one of: {allowed}")
    return str(value)


@dataclass(frozen=True)
class SemanticDelta:
    """One admitted parent-to-child step, summarised for prompt context."""

    parent_id: str
    child_id: str
    generation: int
    changed_files: tuple[str, ...]
    diff: str
    diff_truncated: bool
    added_lines: int
    removed_lines: int
    parent_fitness: float
    child_fitness: float
    metric_deltas: tuple[tuple[str, float], ...]
    hypothesis: str

    @property
    def fitness_delta(self) -> float:
        return self.child_fitness - self.parent_fitness

    @property
    def momentum(self) -> float:
        """Signed fitness gain of this step; the ranking key for selection."""
        return self.fitness_delta

    def render(self) -> str:
        metrics = ", ".join(f"{name} {value:+.4g}" for name, value in self.metric_deltas)
        files = ", ".join(self.changed_files) if self.changed_files else "(no file changes)"
        lines = [
            f"--- Delta {self.parent_id} -> {self.child_id} "
            f"(generation {self.generation}; fitness {self.parent_fitness:.4f} -> "
            f"{self.child_fitness:.4f}, {self.fitness_delta:+.4f}) ---",
            f"Hypothesis: {self.hypothesis}",
            f"Metric deltas: {metrics or '(none shared)'}",
            f"Changed files: {files} (+{self.added_lines}/-{self.removed_lines} lines)",
        ]
        if self.diff:
            lines.append(self.diff)
        if self.diff_truncated:
            lines.append("...[diff truncated]")
        return "\n".join(lines) + "\n"

    def to_record(self) -> dict[str, object]:
        return {
            "schema": SEMANTIC_DELTA_SCHEMA,
            "parent_id": self.parent_id,
            "child_id": self.child_id,
            "generation": self.generation,
            "changed_files": list(self.changed_files),
            "diff_truncated": self.diff_truncated,
            "added_lines": self.added_lines,
            "removed_lines": self.removed_lines,
            "parent_fitness": self.parent_fitness,
            "child_fitness": self.child_fitness,
            "fitness_delta": self.fitness_delta,
            "metric_deltas": {name: value for name, value in self.metric_deltas},
            "hypothesis": self.hypothesis,
        }


def delta_source_rejection(
    parent: Program,
    child: Program,
    admission: Mapping[str, object] | None = None,
) -> str | None:
    """Return why ``parent -> child`` may not be a delta source, else ``None``."""
    if not isinstance(parent, Program) or not isinstance(child, Program):
        return "not_a_program"
    if not _eligible_fitness(parent.fitness):
        return "parent_fitness_ineligible"
    if parent.evaluation.get("is_valid") is False:
        return "parent_invalid"
    if not _eligible_fitness(child.fitness):
        return "child_fitness_ineligible"
    if child.evaluation.get("is_valid") is not True:
        return "child_invalid"
    if admission is None:
        recorded = child.metadata.get("archive_admission")
        admission = recorded if isinstance(recorded, Mapping) else None
    if admission is None:
        return "admission_unknown"
    if admission.get("admitted") is not True:
        return "child_rejected"
    return None


def extract_semantic_delta(
    parent: Program,
    child: Program,
    *,
    admission: Mapping[str, object] | None = None,
    max_diff_lines: int = DEFAULT_MAX_DIFF_LINES,
    max_hypothesis_chars: int = DEFAULT_MAX_HYPOTHESIS_CHARS,
    max_metric_deltas: int = DEFAULT_MAX_METRIC_DELTAS,
    excluded_metric_names: Iterable[str] = (),
) -> SemanticDelta:
    """Summarise an admitted ``parent -> child`` step.

    ``admission`` is the archive admission record for ``child`` (falling back
    to ``child.metadata["archive_admission"]``); rejected or invalid steps
    raise :class:`SemanticDeltaError`.
    """
    for label, value in (
        ("max_diff_lines", max_diff_lines),
        ("max_hypothesis_chars", max_hypothesis_chars),
        ("max_metric_deltas", max_metric_deltas),
    ):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{label} must be a non-negative integer")
    reason = delta_source_rejection(parent, child, admission)
    if reason is not None:
        raise SemanticDeltaError(reason, f"not a semantic-delta source: {reason}")
    excluded = frozenset(excluded_metric_names)
    diff, truncated, changed, added, removed = _workspace_diff(
        _program_files(parent), _program_files(child), max_diff_lines
    )
    return SemanticDelta(
        parent_id=parent.id,
        child_id=child.id,
        generation=child.generation,
        changed_files=changed,
        diff=diff,
        diff_truncated=truncated,
        added_lines=added,
        removed_lines=removed,
        parent_fitness=float(parent.fitness),
        child_fitness=float(child.fitness),
        metric_deltas=_metric_deltas(parent, child, excluded, max_metric_deltas),
        hypothesis=_hypothesis(child, max_hypothesis_chars),
    )


@dataclass(frozen=True)
class ProgressiveSemanticDelta:
    """A complete selected view, or an empty view with an omission reason."""

    parent_id: str
    child_id: str
    level: str | None
    text: str
    used_tokens: int
    omission: str | None = None


def progressive_semantic_delta(
    parent: Program,
    child: Program,
    *,
    max_tokens: int,
    token_counter: Callable[[str], int],
    admission: Mapping[str, object] | None = None,
    max_diff_lines: int = DEFAULT_MAX_DIFF_LINES,
    excluded_metric_names: Iterable[str] = (),
    text_filter: Callable[[str], bool] | None = None,
) -> ProgressiveSemanticDelta:
    """Select the most detailed whole view fitting the caller's token budget.

    The optional filter must reject held-out material using the caller's
    partition-aware guard. It is applied to each complete candidate view;
    without it held-out text cannot be identified reliably. No workspace is
    retained in the result. Diff lines may be bounded and explicitly marked.
    """
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 0:
        raise ValueError("max_tokens must be a non-negative integer")
    delta = extract_semantic_delta(
        parent, child, admission=admission, max_diff_lines=max_diff_lines,
        excluded_metric_names=excluded_metric_names,
    )
    before, after = _program_files(parent), _program_files(child)
    summary = (
        f"--- Delta {_sanitize(delta.parent_id)} -> {_sanitize(delta.child_id)} "
        f"(generation {delta.generation}; fitness {delta.parent_fitness:.4f} -> "
        f"{delta.child_fitness:.4f}, {delta.fitness_delta:+.4f}) ---\n"
        f"Strategy hypothesis: {delta.hypothesis}\n"
        f"Changes: {len(delta.changed_files)} files "
        f"(+{delta.added_lines}/-{delta.removed_lines} lines)\n"
    )
    file_lines = []
    for path in delta.changed_files:
        old, new = before.get(path), after.get(path)
        status = "added" if old is None else "deleted" if new is None else "modified"
        _, _, _, added, removed = _workspace_diff(
            {path: old} if old is not None else {},
            {path: new} if new is not None else {}, 0,
        )
        file_lines.append(f"- {_sanitize(path)} ({status}; +{added}/-{removed})\n")
    files = summary + "Files:\n" + ("".join(file_lines) or "(no file changes)\n")
    hunks = files + "Hunks:\n" + (delta.diff + "\n" if delta.diff else "(none)\n")
    if delta.diff_truncated:
        hunks += "...[diff truncated]\n"
    safe_candidate = False
    for level, text in (("hunks", hunks), ("files", files), ("summary", summary)):
        if text_filter is not None and not text_filter(text):
            continue
        safe_candidate = True
        cost = token_counter(text)
        if isinstance(cost, bool) or not isinstance(cost, int) or cost < 0:
            raise ValueError("token_counter must return a non-negative integer")
        if cost <= max_tokens:
            return ProgressiveSemanticDelta(delta.parent_id, delta.child_id, level, text, cost)
    reason = "over_budget" if safe_candidate else "guard"
    return ProgressiveSemanticDelta(delta.parent_id, delta.child_id, None, "", 0, reason)


@dataclass
class SemanticDeltaHistory:
    """Bounded record of recent admitted deltas with M-step momentum selection."""

    capacity: int = DEFAULT_HISTORY_CAPACITY
    m_steps: int = DEFAULT_M_STEPS
    min_momentum: float = 0.0
    max_diff_lines: int = DEFAULT_MAX_DIFF_LINES
    excluded_metric_names: tuple[str, ...] = ()
    _deltas: deque[SemanticDelta] = field(init=False, repr=False)
    rejected_counts: dict[str, int] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        for label, value in (("capacity", self.capacity), ("m_steps", self.m_steps)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{label} must be an integer >= 1")
        if isinstance(self.min_momentum, bool) or not isinstance(
            self.min_momentum, (int, float)
        ) or not math.isfinite(self.min_momentum):
            raise ValueError("min_momentum must be a finite number")
        self.excluded_metric_names = tuple(self.excluded_metric_names)
        self._deltas = deque(maxlen=self.capacity)

    def __len__(self) -> int:
        return len(self._deltas)

    def deltas(self) -> tuple[SemanticDelta, ...]:
        return tuple(self._deltas)

    def record(
        self,
        parent: Program,
        child: Program,
        admission: Mapping[str, object] | None = None,
    ) -> SemanticDelta | None:
        """Record ``parent -> child`` if it is an eligible source, else count why not."""
        try:
            delta = extract_semantic_delta(
                parent,
                child,
                admission=admission,
                max_diff_lines=self.max_diff_lines,
                excluded_metric_names=self.excluded_metric_names,
            )
        except SemanticDeltaError as exc:
            self.rejected_counts[exc.reason] = self.rejected_counts.get(exc.reason, 0) + 1
            return None
        self._deltas.append(delta)
        return delta

    def select(self, limit: int) -> list[SemanticDelta]:
        """Return up to ``limit`` high-momentum deltas from the last ``m_steps``."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("limit must be a non-negative integer")
        window = list(self._deltas)[-self.m_steps :]
        indexed = [
            (index, delta)
            for index, delta in enumerate(window)
            if delta.momentum >= self.min_momentum
        ]
        indexed.sort(key=lambda item: (-item[1].momentum, -item[0]))
        return [delta for _index, delta in indexed[:limit]]


def pack_semantic_deltas(
    deltas: Sequence[SemanticDelta],
    *,
    max_tokens: int,
    token_counter: Callable[[str], int],
    text_filter: Callable[[str], bool] | None = None,
) -> tuple[list[str], dict[str, object]]:
    """Greedily keep rendered deltas, in order, while they fit ``max_tokens``.

    ``text_filter`` returns ``False`` for a rendered delta that must not reach
    the prompt (for example a held-out leak); such deltas are skipped.
    """
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 0:
        raise ValueError("max_tokens must be a non-negative integer")
    kept: list[str] = []
    kept_ids: list[str] = []
    used = 0
    over_budget = 0
    filtered = 0
    for delta in deltas:
        text = delta.render()
        if text_filter is not None and not text_filter(text):
            filtered += 1
            continue
        cost = token_counter(text)
        if used + cost > max_tokens:
            over_budget += 1
            continue
        kept.append(text)
        kept_ids.append(delta.child_id)
        used += cost
    return kept, {
        "schema": SEMANTIC_DELTA_CONTEXT_SCHEMA,
        "candidate_count": len(deltas),
        "rendered_count": len(kept),
        "rendered_child_ids": kept_ids,
        "omitted_over_budget": over_budget,
        "omitted_guard": filtered,
        "max_tokens": max_tokens,
        "used_tokens": used,
    }


def _eligible_fitness(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= DELTA_SOURCE_MIN_FITNESS
    )


def _program_files(program: Program) -> dict[str, str]:
    if program.files:
        return dict(program.files)
    return {program.primary_file: program.code}


def _workspace_diff(
    parent_files: Mapping[str, str],
    child_files: Mapping[str, str],
    max_lines: int,
) -> tuple[str, bool, tuple[str, ...], int, int]:
    out: list[str] = []
    changed: list[str] = []
    added = removed = 0
    truncated = False
    for path in sorted(set(parent_files) | set(child_files)):
        before = parent_files.get(path)
        after = child_files.get(path)
        if before == after:
            continue
        changed.append(path)
        status = "added" if before is None else "deleted" if after is None else "modified"
        body: list[str] = [f"@@ {path} ({status})"]
        for line in difflib.unified_diff(
            (before or "").splitlines(),
            (after or "").splitlines(),
            n=0,
            lineterm="",
        ):
            if line.startswith(("---", "+++", "@@")):
                continue
            if line.startswith("+"):
                added += 1
            elif line.startswith("-"):
                removed += 1
            body.append(_clip(line, _MAX_LINE_CHARS))
        for line in body:
            if len(out) >= max_lines:
                truncated = True
                break
            out.append(line)
    diff = _sanitize("\n".join(out))
    return diff, truncated, tuple(changed), added, removed


def _metric_deltas(
    parent: Program,
    child: Program,
    excluded: frozenset[str],
    limit: int,
) -> tuple[tuple[str, float], ...]:
    deltas: list[tuple[str, float]] = []
    for name in sorted(set(parent.metrics) & set(child.metrics)):
        if name in excluded or _HELD_OUT_METRIC_RE.search(name):
            continue
        before = parent.metrics[name]
        after = child.metrics[name]
        if not (_finite_number(before) and _finite_number(after)):
            continue
        delta = float(after) - float(before)
        if delta != 0.0:
            deltas.append((name, delta))
    deltas.sort(key=lambda item: (-abs(item[1]), item[0]))
    return tuple(deltas[:limit])


def _finite_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _hypothesis(child: Program, max_chars: int) -> str:
    proposal = child.metadata.get("proposal")
    if isinstance(proposal, Mapping):
        for name in _HYPOTHESIS_FIELDS:
            value = proposal.get(name)
            if isinstance(value, str) and value.strip():
                text = _sanitize(" ".join(value.split()))
                return _clip(text, max_chars) if max_chars else ""
    return NO_HYPOTHESIS_TEXT


def _sanitize(text: str) -> str:
    # Imported lazily: prompt.py imports this module.
    from libreevolve.core.prompt import neutralize_prompt_injection_markers

    neutralized, _count = neutralize_prompt_injection_markers(redact_sensitive_text(text))
    return neutralized


def _clip(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max(0, max_chars - 3)] + "..."
