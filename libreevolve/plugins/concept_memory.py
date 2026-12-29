"""In-memory, deterministic structural observations from training candidates.

This internal plugin retains only fixed-vocabulary syntax features and scores.
It neither persists observations nor performs model-assisted summarization.
Generations are zero based; a snapshot is produced after every N generations.
"""
from __future__ import annotations

import ast
from collections import Counter, deque
from collections.abc import Mapping, Sequence
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING

from libreevolve.core.prompt import neutralize_prompt_injection_markers
from libreevolve.core.prompt_guards import HoldoutLeakGuard
from libreevolve.plugins.base import PluginBase

if TYPE_CHECKING:
    from libreevolve.population.program import Program

_MAX_SOURCE_CHARS = 200_000
_MAX_AST_NODES = 20_000


def _features(source: str) -> tuple[str, ...]:
    """Extract a small, fixed vocabulary; never retain ASTs or source text."""
    if len(source) > _MAX_SOURCE_CHARS:
        return ("source too large to analyze",)
    try:
        tree = ast.parse(source)
        stack = [(tree, 0)]
        nodes = functions = loops = nesting = 0
        while stack:
            node, depth = stack.pop()
            nodes += 1
            if nodes > _MAX_AST_NODES:
                return ("source too large to analyze",)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                functions += 1
            if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
                loops += 1
                depth += 1
                nesting = max(nesting, depth)
            stack.extend((child, depth) for child in ast.iter_child_nodes(node))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return ("syntax could not be analyzed",)
    result = []
    if functions:
        result.append("multiple functions" if functions > 1 else "one function")
    if loops:
        result.append("nested loops" if nesting > 1 else "loops")
    return tuple(result) or ("no functions or loops",)


def _eligible(program: Program) -> bool:
    metadata = program.metadata
    evaluation = program.evaluation
    for source in (metadata, evaluation, metadata.get("evaluation")):
        if isinstance(source, Mapping) and any(
            source.get(key) == "held_out" for key in ("partition", "evidence_partition")
        ):
            return False
    record = metadata.get("prompt_guard")
    if isinstance(record, Mapping):
        if record.get("action") in ("blocked", "rejected"):
            return False
        reasons = record.get("reasons")
        if isinstance(reasons, Sequence) and not isinstance(reasons, (str, bytes)):
            if any(isinstance(reason, str) and reason.startswith("holdout_") for reason in reasons):
                return False
    return True


class ConceptMemoryPlugin(PluginBase):
    """Summarize the highest-scoring and most recent failed training programs.

    A failed candidate has a negative score or an explicit invalid metric. The
    strong pool retains the highest scores, preferring newer candidates on ties;
    failures use FIFO eviction. Each pool is capped by ``history_limit``.
    Observations count candidates containing each feature, not causal effects.
    """

    def __init__(self, summarize_every: int = 5, history_limit: int = 20,
                 holdout_guard: HoldoutLeakGuard | None = None) -> None:
        for name, value in (("summarize_every", summarize_every), ("history_limit", history_limit)):
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 1000:
                raise ValueError(f"{name} must be an integer between 1 and 1000")
        self._summarize_every = summarize_every
        self._history_limit = history_limit
        self._holdout_guard = holdout_guard if holdout_guard is not None else HoldoutLeakGuard()
        self._reset()

    def _reset(self) -> None:
        self._strong: list[tuple[float, int, tuple[str, ...]]] = []
        self._failed: deque[tuple[str, ...]] = deque(maxlen=self._history_limit)
        self._sequence = 0
        self._context = ""

    def on_run_start(self, run_dir: Path | None) -> None:
        self._reset()

    def on_evaluated(self, program: Program, score: float) -> float:
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            return score
        try:
            valid_score = isfinite(score)
        except OverflowError:
            valid_score = False
        if not valid_score or not _eligible(program) or not isinstance(program.code, str):
            return score
        if self._holdout_guard.scan(program.code):
            return score
        features = _features(program.code)
        if score < 0 or program.metrics.get("is_valid") is False:
            self._failed.append(features)
        else:
            self._sequence += 1
            self._strong.append((score, self._sequence, features))
            self._strong.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
            del self._strong[self._history_limit:]
        return score

    def on_generation_end(self, gen: int, best: Program | None) -> None:
        if gen < 0 or (gen + 1) % self._summarize_every:
            return
        lines = []
        for label, records in (("strong", (item[2] for item in self._strong)),
                               ("failed", iter(self._failed))):
            counts: Counter[str] = Counter()
            for features in records:
                counts.update(set(features))
            for feature, count in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
                lines.append(f"- {label}: {feature} (support={count})")
        self._context = "[CONCEPT OBSERVATIONS]\n" + "\n".join(lines) if lines else ""

    def build_extra_context(self, parent: Program | None, inspirations: list[Program]) -> str:
        if not self._context:
            return ""
        context, _ = neutralize_prompt_injection_markers(self._context)
        self._holdout_guard.require_clean(context, source="concept_memory")
        return context
