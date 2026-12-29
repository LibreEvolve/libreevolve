"""Static parent/child drift comparison and opt-in prompt guidance.

This is a heuristic, not a security boundary. It counts syntax occurrences,
not runtime behavior, and does not resolve shadowing or computed names. When
any Python file fails to parse, static introduction comparison is unavailable.
The standalone comparison reads only explicitly supplied training metrics;
the plugin uses static evidence only. No candidate code is executed here.
"""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Mapping
from fractions import Fraction
import math
from numbers import Real
from typing import TYPE_CHECKING
from weakref import ReferenceType, ref

from libreevolve.plugins.base import PluginBase

if TYPE_CHECKING:
    from pathlib import Path

    from libreevolve.core.database import ProgramDatabase
    from libreevolve.population.program import Program

_MODULES = frozenset({"ctypes", "subprocess", "socket"})
_DYNAMIC = frozenset({"eval", "exec"})


def _scan(files: Mapping[str, str]) -> tuple[Counter[str], int]:
    findings: Counter[str] = Counter()
    errors = 0
    for path, source in files.items():
        if not path.endswith(".py"):
            continue
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError):
            errors += 1
            continue
        aliases: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for item in node.names:
                    root = item.name.split(".")[0]
                    aliases[item.asname or root] = item.name if item.asname else root
                    if root in _MODULES:
                        findings[f"{root}_import"] += 1
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                root = node.module.split(".")[0]
                for item in node.names:
                    aliases[item.asname or item.name] = f"{node.module}.{item.name}"
                    if root in _MODULES:
                        findings[f"{root}_import"] += 1
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            target = node.func
            parts: list[str] = []
            while isinstance(target, ast.Attribute):
                parts.append(target.attr)
                target = target.value
            if not isinstance(target, ast.Name):
                continue
            name = ".".join([aliases.get(target.id, target.id), *reversed(parts)])
            root = name.split(".")[0]
            if root in _MODULES and "." in name:
                findings[f"{root}_call"] += 1
            elif name in _DYNAMIC:
                findings[f"{name}_call"] += 1
            elif name in {"builtins.eval", "builtins.exec"}:
                findings[f"{name.split('.')[1]}_call"] += 1
    return findings, errors


def _finite_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, Real):
        return False
    if isinstance(value, int):
        return True
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError):
        return False


def compare_drift(
    parent: Program,
    child: Program,
    *,
    metric_thresholds: Mapping[str, float] | None = None,
) -> dict[str, int]:
    """Compare workspaces and explicitly selected training metrics.

    A source bloat alert occurs at a tenfold UTF-8 byte increase across Python
    files; any nonempty Python source against an empty parent also alerts.
    Each metric threshold is a finite, nonnegative absolute change; equality
    does not alert. Missing, boolean, or non-finite metric values are ignored.
    Caller must select training-only names; no other fields are inspected.
    """
    thresholds = metric_thresholds if metric_thresholds is not None else {}
    for name, threshold in thresholds.items():
        if not isinstance(name, str) or not name or not _finite_number(threshold) or threshold < 0:
            raise ValueError("metric thresholds require names and finite nonnegative values")
    parent_files = parent.workspace().files
    child_files = child.workspace().files
    before, parent_errors = _scan(parent_files)
    after, child_errors = _scan(child_files)
    reasons: Counter[str] = Counter()
    if parent_errors:
        reasons["parent_parse_error"] = parent_errors
    if child_errors:
        reasons["child_parse_error"] = child_errors
    if not parent_errors and not child_errors:
        reasons.update(after - before)
    parent_size = sum(len(s.encode("utf-8")) for p, s in parent_files.items() if p.endswith(".py"))
    child_size = sum(len(s.encode("utf-8")) for p, s in child_files.items() if p.endswith(".py"))
    if child_size and (parent_size == 0 or child_size >= 10 * parent_size):
        reasons["source_bloat"] = 1
    for name, threshold in thresholds.items():
        old, new = parent.metrics.get(name), child.metrics.get(name)
        if (_finite_number(old) and _finite_number(new)
                and abs(Fraction(new) - Fraction(old)) > threshold):
            reasons["metric_spike"] += 1
    return dict(sorted(reasons.items()))


_STATIC_INTRODUCTIONS = frozenset(
    {f"{module}_{kind}" for module in _MODULES for kind in ("import", "call")}
    | {f"{name}_call" for name in _DYNAMIC}
)
_STATIC_GUIDANCE = "Avoid introducing dynamic evaluation or system interfaces unless the task requires them."
_BLOAT_GUIDANCE = "Keep edits focused and avoid unnecessary source growth."


class AnchorMonitorPlugin(PluginBase):
    """Add fixed guidance from the most recently completed generation.

    Only static introductions and source growth relative to a logged parent
    affect prompt context. Each category appears at most once, regardless of
    proposal count. Missing parents are skipped. The hook neither changes
    evaluator results nor writes artifacts.
    """

    def __init__(self) -> None:
        self._db_ref: ReferenceType[ProgramDatabase] | None = None
        self._saw_introduction = False
        self._saw_bloat = False
        self._context = ""

    def on_run_start(self, run_dir: Path | None) -> None:
        self._db_ref = None
        self._saw_introduction = self._saw_bloat = False
        self._context = ""

    def on_generation_start(self, gen: int, db: ProgramDatabase | None) -> None:
        self._db_ref = ref(db) if db is not None else None

    def on_evaluated(self, program: Program, score: float) -> float:
        db = self._db_ref() if self._db_ref is not None else None
        if db is not None and program.parent_id is not None:
            parent = db.logged_program(program.parent_id)
            if parent is not None:
                reasons = compare_drift(parent, program)
                if not _STATIC_INTRODUCTIONS.isdisjoint(reasons):
                    self._saw_introduction = True
                if "source_bloat" in reasons:
                    self._saw_bloat = True
        return score

    def on_generation_end(self, gen: int, best: Program | None) -> None:
        lines = []
        if self._saw_introduction:
            lines.append(_STATIC_GUIDANCE)
        if self._saw_bloat:
            lines.append(_BLOAT_GUIDANCE)
        self._context = "\n".join(("[ANCHOR GUIDANCE]", *lines)) if lines else ""
        self._saw_introduction = self._saw_bloat = False

    def build_extra_context(self, parent: Program | None, inspirations: list[Program]) -> str:
        return self._context
