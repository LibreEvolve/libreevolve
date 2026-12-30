"""Deterministic edit-taxonomy classifier and trajectory analyzer for saved runs.

This module is analysis only. It reads ``history.jsonl`` from a saved run
directory and never changes evolution behaviour, the archive or any sampler.
It makes no model request: every label comes from documented rules over line
diffs and Python AST features.

It is inspired by the edit categories and cycling analysis of *What Do
Evolutionary Coding Agents Evolve?* (EvoTrace, arXiv:2605.20086; see
``docs/research/2605-20086/notes.md``). That paper labels edits with a
multi-label LLM judge; this module assigns exactly one rule-based label per
parent-to-child edit. The taxonomy below is LibreEvolve's own
(``libreevolve.edit_taxonomy.v1``). Its labels are not the paper's judge
labels, and no number produced here is comparable with the paper's figures.

Taxonomy
--------

Each generated program (an edge from its parent) gets one of nine classes,
or the typed :data:`UNCLASSIFIABLE` outcome with a reason. Rules apply in
this order; the first that matches wins:

1. ``unclassifiable`` when a source is missing (``missing_source``), the
   sources are byte-identical after line-ending normalization
   (``no_change``), only non-Python files changed (``non_python_change``),
   the child does not parse (``child_syntax_error``), or neither parses
   (``parent_and_child_syntax_error``).
2. ``bugfix`` when the parent does not parse and the child does.
3. ``reversion`` when the child's AST (docstrings ignored) equals that of a
   strict ancestor other than the parent, and differs from the parent's.
4. ``cosmetic`` when the ASTs are equal once docstrings are ignored:
   whitespace, comments, formatting and docstring edits only.
5. ``refactor`` when the ASTs are equal once identifiers bound in the module
   (assignment targets, parameters, function and class names) are renamed
   canonically in first-use order: a rename-only edit.
6. ``dead_code_churn`` when the ASTs are equal once dead code is removed from
   both sides: statements after ``return``/``raise``/``break``/``continue``,
   ``if``/``while`` bodies whose test is a false constant, bare constant
   expression statements, ``pass``, and top-level functions or classes that
   the module never references and that are either private (``_`` prefix) or
   missing from the other side. When the evaluator recorded that the parent
   was valid and the child invalid, the edit changed behaviour and this rule
   does not apply.
7. ``bugfix`` when the evaluator recorded the parent invalid and the child
   valid.
8. ``hyperparameter_tweak`` when the ASTs are equal once numeric literals are
   masked, and every changed literal is a named setting: a keyword argument,
   a parameter default, or the direct value of a module-level, class-level or
   UPPER_CASE assignment.
9. ``constant_retuning`` when the ASTs are equal once numeric literals are
   masked and at least one changed literal is inline in an expression.
10. ``structural_rewrite`` when at least half of the lines changed, at least
    half of the AST node-type histogram changed, or two or more top-level
    functions or classes were added or removed.
11. ``algorithmic_refinement`` otherwise: a logic change inside the existing
    structure.

All ratios are integer basis points (1/10000) computed with integer
arithmetic, so thresholds never depend on floating-point rounding. Fitness
values are rounded to :data:`SCORE_DIGITS` before they are compared or
written. Outputs are sorted JSON with ``\\n`` line endings, byte-identical
for identical inputs on every platform.

Cycling
-------

Following the paper's byte-level definition, an added line counts as a
*reintroduction* when the same line (line terminator removed, blank lines
ignored) was deleted by an earlier edit on the same parent chain. A line is
*oscillating* when it was reintroduced and later deleted again. This does
not establish semantic equivalence or wasted work.

Parent links come from :class:`~libreevolve.population.lineage.PhylogenyGraph`
(#358), which reads per-proposal lineage and derives it for older runs.

Run ``python -m libreevolve.tools.evotrace RUN_DIR [--out-dir DIR]``. A
``libreevolve show`` integration is a CLI follow-up.
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
import copy
from dataclasses import dataclass, field
import difflib
import io
import json
import math
from pathlib import Path
import sys

from libreevolve.core.proposal_lineage import (
    LINEAGE_SOURCE_DERIVED,
    LINEAGE_SOURCE_RECORDED,
    lineage_from_history_record,
)
from libreevolve.population.lineage import PhylogenyGraph, PhylogenyNode
from libreevolve.tools.constant_retuning_baseline import RetuningResult

EDIT_TAXONOMY_VERSION = "libreevolve.edit_taxonomy.v1"
EVOTRACE_REPORT_SCHEMA = "libreevolve.evotrace_report.v1"
EVOTRACE_EDGE_SCHEMA = "libreevolve.evotrace_edge.v1"

STRUCTURAL_REWRITE = "structural_rewrite"
ALGORITHMIC_REFINEMENT = "algorithmic_refinement"
CONSTANT_RETUNING = "constant_retuning"
HYPERPARAMETER_TWEAK = "hyperparameter_tweak"
DEAD_CODE_CHURN = "dead_code_churn"
REVERSION = "reversion"
BUGFIX = "bugfix"
REFACTOR = "refactor"
COSMETIC = "cosmetic"
EDIT_CLASSES: tuple[str, ...] = (
    STRUCTURAL_REWRITE,
    ALGORITHMIC_REFINEMENT,
    CONSTANT_RETUNING,
    HYPERPARAMETER_TWEAK,
    DEAD_CODE_CHURN,
    REVERSION,
    BUGFIX,
    REFACTOR,
    COSMETIC,
)
UNCLASSIFIABLE = "unclassifiable"

NO_CHANGE = "no_change"
MISSING_SOURCE = "missing_source"
MISSING_PARENT = "missing_parent"
NON_PYTHON_CHANGE = "non_python_change"
CHILD_SYNTAX_ERROR = "child_syntax_error"
PARENT_AND_CHILD_SYNTAX_ERROR = "parent_and_child_syntax_error"
UNCLASSIFIABLE_REASONS: tuple[str, ...] = (
    NO_CHANGE,
    MISSING_SOURCE,
    MISSING_PARENT,
    NON_PYTHON_CHANGE,
    CHILD_SYNTAX_ERROR,
    PARENT_AND_CHILD_SYNTAX_ERROR,
)

IMPROVED = "improved"
REGRESSED = "regressed"
UNCHANGED = "unchanged"
UNKNOWN = "unknown"
OUTCOMES: tuple[str, ...] = (IMPROVED, REGRESSED, UNCHANGED, UNKNOWN)

#: Fitness values are rounded to this many digits before comparison or output.
SCORE_DIGITS = 9
#: Basis points: every ratio is an integer out of this denominator.
BASIS_POINTS = 10_000
#: ``structural_rewrite`` thresholds, in basis points of changed lines or nodes.
STRUCTURAL_LINE_RATIO_BP = 5_000
STRUCTURAL_NODE_RATIO_BP = 5_000
#: ``structural_rewrite`` when at least this many top-level defs come or go.
STRUCTURAL_DEF_CHANGES = 2

_TERMINAL_STATEMENTS = (ast.Return, ast.Raise, ast.Break, ast.Continue)
_DEF_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_DEFAULT_PRIMARY = "main.py"


class EvoTraceError(ValueError):
    """The run directory cannot be read as a LibreEvolve run."""


# --------------------------------------------------------------------------
# Classifier
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class EditFeatures:
    """Integer-only features of one parent-to-child edit."""

    lines_added: int = 0
    lines_deleted: int = 0
    changed_line_ratio_bp: int = 0
    node_change_ratio_bp: int = 0
    defs_added: int = 0
    defs_removed: int = 0
    constants_changed: int = 0
    python_files_changed: int = 0
    other_files_changed: int = 0

    def to_record(self) -> dict:
        return {
            "lines_added": self.lines_added,
            "lines_deleted": self.lines_deleted,
            "changed_line_ratio_bp": self.changed_line_ratio_bp,
            "node_change_ratio_bp": self.node_change_ratio_bp,
            "defs_added": self.defs_added,
            "defs_removed": self.defs_removed,
            "constants_changed": self.constants_changed,
            "python_files_changed": self.python_files_changed,
            "other_files_changed": self.other_files_changed,
        }


@dataclass(frozen=True)
class EditClassification:
    """The class of one edit, or :data:`UNCLASSIFIABLE` with a reason."""

    edit_class: str
    reason: str | None = None
    rule: str = ""
    features: EditFeatures = field(default_factory=EditFeatures)
    reverted_to_index: int | None = None

    @property
    def classified(self) -> bool:
        return self.edit_class != UNCLASSIFIABLE

    def to_record(self) -> dict:
        return {
            "edit_class": self.edit_class,
            "unclassifiable_reason": self.reason,
            "rule": self.rule,
            "features": self.features.to_record(),
        }


def unclassifiable(reason: str, features: EditFeatures | None = None) -> EditClassification:
    if reason not in UNCLASSIFIABLE_REASONS:
        raise ValueError(f"unknown unclassifiable reason {reason!r}")
    return EditClassification(
        UNCLASSIFIABLE, reason=reason, rule=f"unclassifiable:{reason}",
        features=features or EditFeatures(),
    )


Sources = Mapping[str, str]


def as_sources(value: str | Mapping[str, str] | None) -> dict[str, str] | None:
    """Normalize a source string or a ``{path: text}`` workspace."""
    if value is None:
        return None
    if isinstance(value, str):
        return {_DEFAULT_PRIMARY: _normalize_newlines(value)}
    return {str(path): _normalize_newlines(text) for path, text in value.items()}


def classify_edit(
    parent: str | Mapping[str, str] | None,
    child: str | Mapping[str, str] | None,
    *,
    ancestors: Sequence[str | Mapping[str, str]] = (),
    parent_valid: bool | None = None,
    child_valid: bool | None = None,
) -> EditClassification:
    """Classify the edit from ``parent`` to ``child`` (see module docstring).

    ``ancestors`` are strict ancestors other than the parent, oldest first,
    used for ``reversion``. ``parent_valid`` and ``child_valid`` are the
    evaluator's verdicts when known.
    """
    parent_files = as_sources(parent)
    child_files = as_sources(child)
    if parent_files is None or child_files is None:
        return unclassifiable(MISSING_SOURCE)
    paths = sorted(set(parent_files) | set(child_files))
    changed = [p for p in paths if parent_files.get(p) != child_files.get(p)]
    py_changed = [p for p in changed if _is_python(p)]
    other_changed = [p for p in changed if not _is_python(p)]
    added, deleted, ratio_bp = _line_stats(parent_files, child_files, changed)
    base = EditFeatures(
        lines_added=added,
        lines_deleted=deleted,
        changed_line_ratio_bp=ratio_bp,
        python_files_changed=len(py_changed),
        other_files_changed=len(other_changed),
    )
    if not changed:
        return unclassifiable(NO_CHANGE, base)
    if not py_changed:
        return unclassifiable(NON_PYTHON_CHANGE, base)
    py_paths = [p for p in paths if _is_python(p)]
    parent_trees = _parse_all(parent_files, py_paths)
    child_trees = _parse_all(child_files, py_paths)
    parent_ok = parent_trees is not None
    child_ok = child_trees is not None
    if not child_ok:
        reason = CHILD_SYNTAX_ERROR if parent_ok else PARENT_AND_CHILD_SYNTAX_ERROR
        return unclassifiable(reason, base)
    if not parent_ok:
        return EditClassification(BUGFIX, rule="bugfix:parent_syntax_error", features=base)
    assert parent_trees is not None and child_trees is not None

    defs_added, defs_removed = _def_changes(parent_trees, child_trees)
    features = EditFeatures(
        lines_added=added,
        lines_deleted=deleted,
        changed_line_ratio_bp=ratio_bp,
        node_change_ratio_bp=_node_change_bp(parent_trees, child_trees),
        defs_added=defs_added,
        defs_removed=defs_removed,
        constants_changed=0,
        python_files_changed=len(py_changed),
        other_files_changed=len(other_changed),
    )

    child_canon = _canonical(child_trees, _strip_docstrings)
    parent_canon = _canonical(parent_trees, _strip_docstrings)
    if child_canon != parent_canon:
        for index in range(len(ancestors) - 1, -1, -1):
            ancestor_files = as_sources(ancestors[index]) or {}
            ancestor_trees = _parse_all(ancestor_files, py_paths)
            if ancestor_trees is None:
                continue
            if _canonical(ancestor_trees, _strip_docstrings) == child_canon:
                return EditClassification(
                    REVERSION, rule="reversion:ancestor_ast_match",
                    features=features, reverted_to_index=index,
                )
    if child_canon == parent_canon:
        return EditClassification(COSMETIC, rule="cosmetic:ast_equal", features=features)
    if _canonical(parent_trees, _rename_bound) == _canonical(child_trees, _rename_bound):
        return EditClassification(REFACTOR, rule="refactor:rename_only", features=features)
    behaviour_broke = parent_valid is True and child_valid is False
    if not behaviour_broke and _dead_stripped(parent_trees, child_trees) == _dead_stripped(
        child_trees, parent_trees
    ):
        return EditClassification(
            DEAD_CODE_CHURN, rule="dead_code_churn:live_ast_equal", features=features
        )
    if parent_valid is False and child_valid is True:
        return EditClassification(BUGFIX, rule="bugfix:invalid_to_valid", features=features)
    if _canonical(parent_trees, _mask_numbers) == _canonical(child_trees, _mask_numbers):
        contexts = _changed_constant_contexts(parent_trees, child_trees)
        features = _with_constants(features, len(contexts))
        if contexts and all(ctx != "inline" for ctx in contexts):
            return EditClassification(
                HYPERPARAMETER_TWEAK, rule="hyperparameter_tweak:named_settings",
                features=features,
            )
        return EditClassification(
            CONSTANT_RETUNING, rule="constant_retuning:inline_literals", features=features
        )
    if (
        ratio_bp >= STRUCTURAL_LINE_RATIO_BP
        or features.node_change_ratio_bp >= STRUCTURAL_NODE_RATIO_BP
        or defs_added + defs_removed >= STRUCTURAL_DEF_CHANGES
    ):
        return EditClassification(
            STRUCTURAL_REWRITE, rule="structural_rewrite:large_change", features=features
        )
    return EditClassification(
        ALGORITHMIC_REFINEMENT, rule="algorithmic_refinement:logic_change", features=features
    )


def _with_constants(features: EditFeatures, count: int) -> EditFeatures:
    record = features.to_record()
    record["constants_changed"] = count
    return EditFeatures(**record)


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _is_python(path: str) -> bool:
    return path.endswith(".py")


def _lines(text: str | None) -> list[str]:
    return [] if text is None else text.split("\n") if text else []


def _line_stats(
    parent: Sources, child: Sources, changed: Sequence[str]
) -> tuple[int, int, int]:
    added = deleted = 0
    for path in changed:
        a, b = _diff_lines(parent.get(path), child.get(path))
        added += len(a)
        deleted += len(b)
    total = sum(len(_lines(t)) for t in parent.values()) + sum(
        len(_lines(t)) for t in child.values()
    )
    ratio = 0 if total == 0 else min(BASIS_POINTS, (added + deleted) * BASIS_POINTS // total)
    return added, deleted, ratio


def _diff_lines(parent: str | None, child: str | None) -> tuple[list[str], list[str]]:
    """Return ``(added, deleted)`` lines of a line diff, in diff order."""
    old, new = _lines(parent), _lines(child)
    matcher = difflib.SequenceMatcher(a=old, b=new, autojunk=False)
    added: list[str] = []
    deleted: list[str] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "delete"):
            deleted.extend(old[i1:i2])
        if tag in ("replace", "insert"):
            added.extend(new[j1:j2])
    return added, deleted


def _parse_all(files: Sources, paths: Sequence[str]) -> dict[str, ast.Module | None] | None:
    trees: dict[str, ast.Module | None] = {}
    for path in paths:
        text = files.get(path)
        if text is None:
            trees[path] = None
            continue
        try:
            trees[path] = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            return None
    return trees


def _canonical(trees: Mapping[str, ast.Module | None], transform) -> tuple:
    out = []
    for path in sorted(trees):
        tree = trees[path]
        if tree is None:
            out.append((path, None))
            continue
        out.append((path, ast.dump(transform(_copy(tree)), include_attributes=False)))
    return tuple(out)


def _copy(tree: ast.Module) -> ast.Module:
    return copy.deepcopy(tree)


def _strip_docstrings(tree: ast.AST) -> ast.AST:
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, *_DEF_NODES)):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                node.body = body[1:] or [ast.Pass()]
    return tree


def _rename_bound(tree: ast.AST) -> ast.AST:
    tree = _strip_docstrings(tree)
    bound: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bound.add(node.id)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, _DEF_NODES):
            bound.add(node.name)
    mapping: dict[str, str] = {}

    def canon(name: str) -> str:
        if name not in bound:
            return name
        if name not in mapping:
            mapping[name] = f"_v{len(mapping)}"
        return mapping[name]

    for node in _dfs(tree):
        if isinstance(node, ast.Name):
            node.id = canon(node.id)
        elif isinstance(node, ast.arg):
            node.arg = canon(node.arg)
        elif isinstance(node, _DEF_NODES):
            node.name = canon(node.name)
        elif isinstance(node, ast.keyword) and node.arg is not None:
            node.arg = canon(node.arg)
    return tree


def _dfs(node: ast.AST) -> Iterator[ast.AST]:
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(list(ast.iter_child_nodes(current))))


def _mask_numbers(tree: ast.AST) -> ast.AST:
    tree = _strip_docstrings(tree)

    class Masker(ast.NodeTransformer):
        def visit_UnaryOp(self, node: ast.UnaryOp) -> ast.AST:
            if isinstance(node.op, (ast.USub, ast.UAdd)) and _is_number(node.operand):
                return ast.Constant(value="<num>")
            return self.generic_visit(node)

        def visit_Constant(self, node: ast.Constant) -> ast.AST:
            if _is_number(node):
                return ast.Constant(value="<num>")
            return node

    return Masker().visit(tree)


def _is_number(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, (int, float, complex))
        and not isinstance(node.value, bool)
    )


def _numeric_literals(tree: ast.AST) -> list[tuple[str, str]]:
    """``(literal identity, context)`` of each numeric literal, in DFS order."""
    found: list[tuple[str, str]] = []

    def literal(node: ast.AST) -> str | None:
        if _is_number(node):
            value = node.value  # type: ignore[attr-defined]
            return f"{type(value).__name__}:{value!r}"
        if (
            isinstance(node, ast.UnaryOp)
            and isinstance(node.op, (ast.USub, ast.UAdd))
            and _is_number(node.operand)
        ):
            sign = "-" if isinstance(node.op, ast.USub) else "+"
            value = node.operand.value  # type: ignore[attr-defined]
            return f"{type(value).__name__}:{sign}{value!r}"
        return None

    def visit(node: ast.AST, scope: str, context: str) -> None:
        ident = literal(node)
        if ident is not None:
            found.append((ident, context))
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            args = node.args
            defaults = {id(d) for d in args.defaults} | {
                id(d) for d in args.kw_defaults if d is not None
            }
            for child in ast.iter_child_nodes(node):
                if child is args:
                    for sub in ast.iter_child_nodes(args):
                        visit(sub, "function", "default" if id(sub) in defaults else "inline")
                else:
                    visit(child, "function", "inline")
            return
        if isinstance(node, ast.ClassDef):
            for child in ast.iter_child_nodes(node):
                visit(child, "class", "inline")
            return
        if isinstance(node, ast.keyword):
            for item in _value_children(node.value):
                visit(item, scope, "keyword")
            return
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = [t for t in targets if isinstance(t, ast.Name)]
            named = len(names) == len(targets) and (
                scope in ("module", "class") or all(t.id.isupper() for t in names)
            )
            value = node.value
            direct = (
                {id(v) for v in _value_children(value)} if named and value is not None else set()
            )
            for child in ast.iter_child_nodes(node):
                if child is value and value is not None:
                    for item in _value_children(value):
                        visit(item, scope, "setting" if id(item) in direct else "inline")
                else:
                    visit(child, scope, "inline")
            return
        for child in ast.iter_child_nodes(node):
            visit(child, scope, "inline")

    visit(tree, "module", "inline")
    return found


def _value_children(value: ast.AST) -> list[ast.AST]:
    """``value`` itself, or the elements of a literal tuple/list value."""
    if isinstance(value, (ast.Tuple, ast.List)):
        return [item for elt in value.elts for item in _value_children(elt)]
    return [value]


def _changed_constant_contexts(
    parent: Mapping[str, ast.Module | None], child: Mapping[str, ast.Module | None]
) -> list[str]:
    contexts: list[str] = []
    for path in sorted(parent):
        p_tree, c_tree = parent[path], child.get(path)
        if p_tree is None or c_tree is None:
            continue
        p_lits = _numeric_literals(_strip_docstrings(_copy(p_tree)))
        c_lits = _numeric_literals(_strip_docstrings(_copy(c_tree)))
        for (p_ident, p_ctx), (c_ident, c_ctx) in zip(p_lits, c_lits):
            if p_ident != c_ident:
                contexts.append(c_ctx if c_ctx == p_ctx else "inline")
    return contexts


def _top_level_defs(tree: ast.Module | None) -> set[str]:
    if tree is None:
        return set()
    return {node.name for node in tree.body if isinstance(node, _DEF_NODES)}


def _def_changes(
    parent: Mapping[str, ast.Module | None], child: Mapping[str, ast.Module | None]
) -> tuple[int, int]:
    added = removed = 0
    for path in sorted(set(parent) | set(child)):
        p_defs = _top_level_defs(parent.get(path))
        c_defs = _top_level_defs(child.get(path))
        added += len(c_defs - p_defs)
        removed += len(p_defs - c_defs)
    return added, removed


def _node_histogram(trees: Mapping[str, ast.Module | None]) -> Counter:
    counts: Counter = Counter()
    for tree in trees.values():
        if tree is not None:
            counts.update(type(node).__name__ for node in ast.walk(tree))
    return counts


def _node_change_bp(
    parent: Mapping[str, ast.Module | None], child: Mapping[str, ast.Module | None]
) -> int:
    p, c = _node_histogram(parent), _node_histogram(child)
    keys = set(p) | set(c)
    distance = sum(abs(p[k] - c[k]) for k in keys)
    total = sum(p.values()) + sum(c.values())
    return 0 if total == 0 else min(BASIS_POINTS, distance * BASIS_POINTS // total)


def _dead_stripped(
    own: Mapping[str, ast.Module | None], other: Mapping[str, ast.Module | None]
) -> tuple:
    out = []
    for path in sorted(own):
        tree = own[path]
        if tree is None:
            out.append((path, None))
            continue
        stripped = _strip_dead(_copy(tree), _top_level_defs(other.get(path)))
        out.append((path, ast.dump(stripped, include_attributes=False)))
    return tuple(out)


def _strip_dead(tree: ast.Module, other_defs: set[str]) -> ast.Module:
    _strip_docstrings(tree)
    referenced = {
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
    }
    referenced |= {
        node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
    }
    referenced |= _dunder_all(tree)

    def removable_def(stmt: ast.stmt) -> bool:
        return (
            isinstance(stmt, _DEF_NODES)
            and stmt.name not in referenced
            and (stmt.name.startswith("_") or stmt.name not in other_defs)
        )

    tree.body = [stmt for stmt in tree.body if not removable_def(stmt)]

    class Stripper(ast.NodeTransformer):
        def generic_visit(self, node: ast.AST) -> ast.AST:
            super().generic_visit(node)
            for name in ("body", "orelse", "finalbody"):
                block = getattr(node, name, None)
                if isinstance(block, list) and block and isinstance(block[0], ast.stmt):
                    setattr(node, name, _live_block(block, keep_empty=name != "body"))
            return node

        def visit_If(self, node: ast.If) -> ast.AST | list[ast.stmt]:
            self.generic_visit(node)
            if isinstance(node.test, ast.Constant) and not node.test.value:
                return [s for s in node.orelse if not isinstance(s, ast.Pass)]
            return node

        def visit_While(self, node: ast.While) -> ast.AST | list[ast.stmt]:
            self.generic_visit(node)
            if isinstance(node.test, ast.Constant) and not node.test.value:
                return [s for s in node.orelse if not isinstance(s, ast.Pass)]
            return node

    stripped = Stripper().visit(tree)
    stripped.body = _live_block(stripped.body, keep_empty=True)
    return stripped


def _dunder_all(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "__all__" for t in stmt.targets
        ) and isinstance(stmt.value, (ast.List, ast.Tuple)):
            names |= {
                e.value for e in stmt.value.elts
                if isinstance(e, ast.Constant) and isinstance(e.value, str)
            }
    return names


def _live_block(block: list[ast.stmt], *, keep_empty: bool) -> list[ast.stmt]:
    live: list[ast.stmt] = []
    for stmt in block:
        if isinstance(stmt, ast.Pass):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            continue
        live.append(stmt)
        if isinstance(stmt, _TERMINAL_STATEMENTS):
            break
    if not live and not keep_empty:
        return [ast.Pass()]
    return live


# --------------------------------------------------------------------------
# Trajectory analyzer
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Program:
    index: int
    program_id: str
    parent_id: str | None
    generation: int
    sources: dict[str, str] | None
    valid: bool | None
    fitness: float | None
    island: str
    models: tuple[str, ...]
    role: str
    lineage_source: str


@dataclass(frozen=True)
class EvoTraceAnalysis:
    """The report, per-edge records, and separate oscillation diagnostic.

    ``oscillation`` is an in-memory v1 diagnostic, independent of the existing
    serialized report and edge contracts. Its events count three alternating
    edits spanning at least two generations; repeated windows may overlap.
    Edge statuses distinguish missing parents and sources from unchanged edits.
    Whitespace normalization strips line ends; it is not semantic analysis.
    """

    report: dict
    edges: tuple[dict, ...]
    oscillation: dict = field(default_factory=dict)

    def report_json(self) -> str:
        return _dumps(self.report, indent=2)

    def edges_jsonl(self) -> str:
        return "".join(_dumps(edge) for edge in self.edges)

    def markdown(self) -> str:
        return render_markdown(self.report)

    def csv(self) -> str:
        return render_csv(self.report)

    def with_retuning_comparison(
        self,
        result: RetuningResult,
        *,
        evolved_score: int | float | None,
        maximize: bool,
    ) -> EvoTraceAnalysis:
        """Return a copy with an explicitly requested retuning comparison.

        The caller is responsible for using the same objective, data and
        evaluation protocol for the baseline and evolved scores. Attaching a
        comparison records the supplied values; it does not verify them.
        Reporting only reads the completed result and never runs a candidate.
        After exact comparison, integer scores and evaluation counts exceeding
        Python's decimal digit limit are stored as hexadecimal strings with
        a 0x or -0x prefix in the report, JSON and Markdown.
        """
        if not isinstance(result, RetuningResult):
            raise TypeError("result must be a RetuningResult")
        if type(maximize) is not bool:
            raise TypeError("maximize must be a bool")
        if type(result.evaluations) is not int or result.evaluations < 0:
            raise ValueError("result.evaluations must be a non-negative integer")
        baseline_score = _comparison_score(result.best_score, "result.best_score")
        evolved_score = _comparison_score(evolved_score, "evolved_score")
        better = None
        if baseline_score is not None and evolved_score is not None:
            better = evolved_score > baseline_score if maximize else evolved_score < baseline_score
        report = copy.deepcopy(self.report)
        report["retuning_comparison"] = {
            "baseline_score": _comparison_value(baseline_score),
            "evolved_score": _comparison_value(evolved_score),
            "evaluations": _comparison_value(result.evaluations),
            "direction": "maximize" if maximize else "minimize",
            "evolved_better_than_baseline": better,
            "comparability_note": (
                "Caller must use the same objective, data, and evaluation protocol; "
                "this was not verified."
            ),
        }
        return EvoTraceAnalysis(report=report, edges=self.edges, oscillation=self.oscillation)


def analyze_run(run_dir: str | Path) -> EvoTraceAnalysis:
    """Classify every parent-to-child edit of a saved run and summarize them."""
    run_path = Path(run_dir)
    history = run_path / "history.jsonl"
    if not history.is_file():
        raise EvoTraceError(f"No history.jsonl found in {run_dir}")
    rows = list(_read_jsonl(history))
    return analyze_history_rows(rows)


def analyze_history_rows(rows: Sequence[Mapping[str, object]]) -> EvoTraceAnalysis:
    """Analyze ``history.jsonl`` rows (see :func:`analyze_run`).

    Parent links, roots, children and broken-link issues come from
    :class:`~libreevolve.population.lineage.PhylogenyGraph` (#358), built
    non-strictly so a broken link is reported instead of stopping the
    analysis. Rows the graph cannot hold (no id, a repeated id, unreadable
    lineage) are listed under ``issues`` and left out.
    """
    issues: list[dict] = []
    kept_rows: list[Mapping[str, object]] = []
    roles: dict[str, tuple[str, ...]] = {}
    indices: dict[str, int] = {}
    for index, row in enumerate(rows):
        program_id = row.get("id")
        if not isinstance(program_id, str) or not program_id:
            issues.append(_issue(f"<line {index + 1}>", "missing_program_id", index))
            continue
        if program_id in indices:
            issues.append(_issue(program_id, "duplicate_program_id", index))
            continue
        try:
            lineage = lineage_from_history_record(row)
        except ValueError:
            issues.append(_issue(program_id, "unreadable_lineage", index))
            continue
        indices[program_id] = index
        roles[program_id] = tuple(dict.fromkeys(c.role for c in lineage.calls if c.role))
        kept_rows.append(row)

    graph = PhylogenyGraph.from_history_rows(kept_rows, strict=False)
    programs: dict[str, _Program] = {}
    for row in kept_rows:
        node = graph.node(str(row["id"]))
        programs[node.program_id] = _program(node, row, indices[node.program_id], roles)
    for problem in graph.issues:
        if problem.code in _PARENT_ISSUES:
            issues.append(_issue(problem.program_id, problem.code, indices[problem.program_id]))

    order = lambda pid: (programs[pid].generation, programs[pid].index)  # noqa: E731
    children = {pid: sorted(graph.children(pid), key=order) for pid in programs}
    roots = sorted(graph.roots(), key=order)

    edges: dict[str, dict] = {}
    for pid in roots:
        program = programs[pid]
        if program.parent_id is not None:
            edges[pid] = _edge_record(program, None, unclassifiable(MISSING_PARENT), None)

    cycling = _walk_lineages(programs, children, roots, edges)
    edge_list = tuple(edges[pid] for pid in sorted(edges, key=order))
    report = _build_report(programs, edge_list, children, roots, cycling, issues)
    diagnostic = _oscillation_diagnostic(programs, children, roots)
    return EvoTraceAnalysis(report=report, edges=edge_list, oscillation=diagnostic)


#: PhylogenyGraph issue codes about parent links. Inspiration-link issues do
#: not affect parent-to-child edits and are left to the graph's own checks.
_PARENT_ISSUES = frozenset({"unknown_parent", "self_parent", "cycle"})


def _walk_lineages(
    programs: Mapping[str, _Program],
    children: Mapping[str, list[str]],
    roots: Sequence[str],
    edges: dict[str, dict],
) -> dict:
    """Classify each edge depth-first, tracking deleted and reintroduced lines."""
    totals = {"added_lines": 0, "reintroduced_lines": 0, "oscillating_lines": 0}
    deleted: Counter = Counter()
    reintroduced: Counter = Counter()
    for root in roots:
        stack: list[tuple[str, list[str], Counter | None, Counter | None, bool]] = [
            (root, [], None, None, False)
        ]
        while stack:
            pid, chain, del_delta, re_delta, leaving = stack.pop()
            if leaving:
                if del_delta is not None:
                    deleted.subtract(del_delta)
                if re_delta is not None:
                    reintroduced.subtract(re_delta)
                continue
            program = programs[pid]
            del_delta = Counter()
            re_delta = Counter()
            if program.parent_id is not None and program.parent_id in programs:
                parent = programs[program.parent_id]
                ancestors = [programs[a] for a in chain[:-1]]
                result = classify_edit(
                    parent.sources,
                    program.sources,
                    ancestors=[
                        a.sources for a in ancestors if a.sources is not None
                    ],
                    parent_valid=parent.valid,
                    child_valid=program.valid,
                )
                reverted_to = None
                if result.reverted_to_index is not None:
                    with_source = [a for a in ancestors if a.sources is not None]
                    reverted_to = with_source[result.reverted_to_index].program_id
                added, removed = _edge_lines(parent.sources, program.sources)
                reintro = [line for line in added if deleted[line] > 0]
                oscillating = [line for line in removed if reintroduced[line] > 0]
                del_delta.update(removed)
                re_delta.update(reintro)
                totals["added_lines"] += len(added)
                totals["reintroduced_lines"] += len(reintro)
                totals["oscillating_lines"] += len(oscillating)
                record = _edge_record(program, parent, result, reverted_to)
                record["cycling"] = {
                    "added_lines": len(added),
                    "deleted_lines": len(removed),
                    "reintroduced_lines": len(reintro),
                    "oscillating_lines": len(oscillating),
                }
                edges[pid] = record
            deleted.update(del_delta)
            reintroduced.update(re_delta)
            stack.append((pid, chain, del_delta, re_delta, True))
            for kid in reversed(children.get(pid, [])):
                stack.append((kid, chain + [pid], None, None, False))
    totals["reintroduced_share_bp"] = _bp(totals["reintroduced_lines"], totals["added_lines"])
    return totals


def _oscillation_diagnostic(
    programs: Mapping[str, _Program],
    children: Mapping[str, list[str]],
    roots: Sequence[str],
) -> dict:
    """Track three alternating line edits on each known parent chain.

    Lines are stripped at their ends, blank lines ignored, and compared only
    within the same workspace path. Counts are limited by the smallest edit
    count in the three-edge window. Missing source breaks the chain of evidence.
    The returned diagnostic contains no source text or paths.
    """
    events: Counter = Counter()
    edge_rows = []
    # State values contain the last two alternating edits: direction, count,
    # generation, program id. Undo only keys changed on the current edge.
    for root in roots:
        state = {}
        stack = [(root, None, None)]
        while stack:
            pid, undo, saved_state = stack.pop()
            if undo is not None:
                if saved_state is not None:
                    state = saved_state
                else:
                    for key, previous in undo.items():
                        if previous is None:
                            del state[key]
                        else:
                            state[key] = previous
                continue
            undo = {}
            saved_state = None
            program = programs[pid]
            if program.parent_id is not None:
                parent = programs.get(program.parent_id)
                if parent is None:
                    status = MISSING_PARENT
                    saved_state, state = state, {}
                elif parent.sources is None or program.sources is None:
                    status = MISSING_SOURCE
                    saved_state, state = state, {}
                else:
                    changes: Counter = Counter()
                    for path in sorted(set(parent.sources) | set(program.sources)):
                        old = parent.sources.get(path)
                        new = program.sources.get(path)
                        if old == new:
                            continue
                        counts = Counter(line.strip() for line in _lines(new) if line.strip())
                        counts.subtract(line.strip() for line in _lines(old) if line.strip())
                        changes.update({(path, line): delta for line, delta in counts.items()})
                    status = "changed" if parent.sources != program.sources else "unchanged"
                    for key, delta in changes.items():
                        if not delta:
                            continue
                        direction = 1 if delta > 0 else -1
                        current = (direction, abs(delta), program.generation, pid)
                        previous = state.get(key, ())
                        undo[key] = state.get(key)
                        if previous and previous[-1][0] == direction:
                            state[key] = (current,)
                            continue
                        if len(previous) == 2 and program.generation - previous[0][2] >= 2:
                            ids = (previous[0][3], previous[1][3], pid)
                            events[ids] += min(previous[0][1], previous[1][1], abs(delta))
                        state[key] = (*previous, current)[-2:]
                edge_rows.append({"program_id": pid, "status": status})
            stack.append((pid, undo, saved_state))
            for child in reversed(children.get(pid, [])):
                stack.append((child, None, None))
    return {
        "schema": "libreevolve.oscillation_diagnostic.v1",
        "reversal_count": sum(events.values()),
        "events": [{"program_ids": list(ids), "count": count}
                   for ids, count in sorted(events.items())],
        "edges": edge_rows,
    }


def _edge_lines(
    parent: Mapping[str, str] | None, child: Mapping[str, str] | None
) -> tuple[list[str], list[str]]:
    if parent is None or child is None:
        return [], []
    added: list[str] = []
    removed: list[str] = []
    for path in sorted(set(parent) | set(child)):
        if parent.get(path) == child.get(path):
            continue
        a, d = _diff_lines(parent.get(path), child.get(path))
        added.extend(line for line in a if line.strip())
        removed.extend(line for line in d if line.strip())
    return added, removed


def _edge_record(
    program: _Program,
    parent: _Program | None,
    result: EditClassification,
    reverted_to: str | None,
) -> dict:
    outcome, delta = _outcome(parent, program)
    record = {
        "schema": EVOTRACE_EDGE_SCHEMA,
        "program_id": program.program_id,
        "parent_id": program.parent_id,
        "generation": program.generation,
        "island": program.island,
        "models": list(program.models),
        "role": program.role,
        "lineage_source": program.lineage_source,
        "outcome": outcome,
        "fitness_delta": delta,
        "reverted_to": reverted_to,
        "cycling": {
            "added_lines": 0, "deleted_lines": 0,
            "reintroduced_lines": 0, "oscillating_lines": 0,
        },
    }
    record.update(result.to_record())
    return record


def _outcome(parent: _Program | None, child: _Program) -> tuple[str, str | None]:
    if parent is None:
        return UNKNOWN, None
    if parent.valid is True and child.valid is False:
        return REGRESSED, None
    if parent.valid is False and child.valid is True:
        return IMPROVED, None
    if parent.valid and child.valid and parent.fitness is not None and child.fitness is not None:
        delta = round(round(child.fitness, SCORE_DIGITS) - round(parent.fitness, SCORE_DIGITS),
                      SCORE_DIGITS)
        text = _fmt_score(delta)
        if text == _fmt_score(0.0):
            return UNCHANGED, text
        return (IMPROVED if delta > 0 else REGRESSED), text
    return UNKNOWN, None


def _fmt_score(value: float) -> str:
    text = f"{value:.{SCORE_DIGITS}f}"
    return text[1:] if text.startswith("-") and float(text) == 0.0 else text


def _comparison_value(value: int | float | None) -> int | float | str:
    if value is None:
        return "unavailable"
    if isinstance(value, int):
        try:
            str(value)
        except ValueError:
            return hex(value)
    return value


def _comparison_score(value: object, name: str) -> int | float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number or None")
    if isinstance(value, int):
        return int(value)
    score = float(value)
    if not math.isfinite(score):
        raise ValueError(f"{name} must be a finite number or None")
    return score


def _build_report(
    programs: Mapping[str, _Program],
    edges: Sequence[dict],
    children: Mapping[str, list[str]],
    roots: Sequence[str],
    cycling: dict,
    issues: list[dict],
) -> dict:
    labels = EDIT_CLASSES + (UNCLASSIFIABLE,)
    by_generation: dict[int, Counter] = {}
    by_island: dict[str, Counter] = {}
    by_model: dict[str, Counter] = {}
    by_role: dict[str, Counter] = {}
    association = {label: Counter() for label in labels}
    reasons: Counter = Counter()
    for edge in edges:
        label = edge["edit_class"]
        by_generation.setdefault(edge["generation"], Counter())[label] += 1
        by_island.setdefault(edge["island"], Counter())[label] += 1
        for model in edge["models"] or ["unknown"]:
            by_model.setdefault(model, Counter())[label] += 1
        by_role.setdefault(edge["role"], Counter())[label] += 1
        association[label][edge["outcome"]] += 1
        if edge["unclassifiable_reason"]:
            reasons[edge["unclassifiable_reason"]] += 1
    totals = Counter(edge["edit_class"] for edge in edges)

    edge_by_id = {edge["program_id"]: edge for edge in edges}
    sequences = []
    for pid in sorted(programs, key=lambda p: (programs[p].generation, programs[p].index)):
        if children.get(pid) or programs[pid].parent_id is None:
            continue
        chain = []
        cursor: str | None = pid
        seen: set[str] = set()
        while cursor is not None and cursor in edge_by_id and cursor not in seen:
            seen.add(cursor)
            chain.append(edge_by_id[cursor]["edit_class"])
            cursor = programs[cursor].parent_id if cursor in programs else None
        chain.reverse()
        sequences.append({"leaf_id": pid, "depth": len(chain), "classes": chain})

    sources = Counter(p.lineage_source for p in programs.values())
    return {
        "schema": EVOTRACE_REPORT_SCHEMA,
        "taxonomy": {
            "version": EDIT_TAXONOMY_VERSION,
            "classes": list(EDIT_CLASSES),
            "unclassifiable": UNCLASSIFIABLE,
            "unclassifiable_reasons": list(UNCLASSIFIABLE_REASONS),
            "outcomes": list(OUTCOMES),
            "note": (
                "rule-based single-label classes; not the EvoTrace paper's LLM-judge "
                "labels and not comparable with its reported numbers"
            ),
        },
        "run": {
            "programs": len(programs),
            "roots": len(roots),
            "edges": len(edges),
            "classified_edges": sum(1 for e in edges if e["edit_class"] != UNCLASSIFIABLE),
            "lineage_sources": {
                LINEAGE_SOURCE_RECORDED: sources.get(LINEAGE_SOURCE_RECORDED, 0),
                LINEAGE_SOURCE_DERIVED: sources.get(LINEAGE_SOURCE_DERIVED, 0),
            },
        },
        "class_counts": _counts(totals, labels),
        "unclassifiable_reasons": {r: reasons.get(r, 0) for r in UNCLASSIFIABLE_REASONS},
        "class_counts_by_generation": [
            {"generation": gen, "counts": _counts(by_generation[gen], labels)}
            for gen in sorted(by_generation)
        ],
        "class_counts_by_island": {k: _counts(v, labels) for k, v in sorted(by_island.items())},
        "class_counts_by_model": {k: _counts(v, labels) for k, v in sorted(by_model.items())},
        "class_counts_by_role": {k: _counts(v, labels) for k, v in sorted(by_role.items())},
        "lineage_sequences": sequences,
        "improvement_association": {
            label: {
                **{o: association[label].get(o, 0) for o in OUTCOMES},
                "edges": totals.get(label, 0),
                "improved_share_bp": _bp(
                    association[label].get(IMPROVED, 0),
                    totals.get(label, 0) - association[label].get(UNKNOWN, 0),
                ),
            }
            for label in labels
        },
        "cycling": {
            **cycling,
            "reversion_edges": totals.get(REVERSION, 0),
        },
        "issues": sorted(issues, key=lambda i: (i["index"], i["program_id"], i["code"])),
    }


def _counts(counter: Mapping[str, int], labels: Sequence[str]) -> dict[str, int]:
    return {label: int(counter.get(label, 0)) for label in labels}


def _bp(numerator: int, denominator: int) -> int:
    return 0 if denominator <= 0 else numerator * BASIS_POINTS // denominator


def _issue(program_id: str, code: str, index: int) -> dict:
    return {"program_id": program_id, "code": code, "index": index}


def _program(
    node: PhylogenyNode,
    row: Mapping[str, object],
    index: int,
    roles: Mapping[str, tuple[str, ...]],
) -> _Program:
    metadata = row.get("metadata")
    call_roles = roles.get(node.program_id, ())
    return _Program(
        index=index,
        program_id=node.program_id,
        parent_id=node.parent_id,
        generation=node.generation,
        sources=_row_sources(row),
        valid=_row_valid(row),
        fitness=node.fitness,
        island=_row_island(metadata if isinstance(metadata, Mapping) else {}),
        models=node.models,
        role="+".join(call_roles) if call_roles else "unknown",
        lineage_source=node.lineage_source,
    )


def _row_sources(row: Mapping[str, object]) -> dict[str, str] | None:
    files = row.get("files")
    if isinstance(files, Mapping) and files and all(
        isinstance(k, str) and isinstance(v, str) for k, v in files.items()
    ):
        return as_sources(files)  # type: ignore[arg-type]
    code = row.get("code")
    if isinstance(code, str):
        primary = row.get("primary_file")
        name = primary if isinstance(primary, str) and primary else _DEFAULT_PRIMARY
        return {name: _normalize_newlines(code)}
    return None


def _row_valid(row: Mapping[str, object]) -> bool | None:
    evaluation = row.get("evaluation")
    if isinstance(evaluation, Mapping) and isinstance(evaluation.get("is_valid"), bool):
        return bool(evaluation["is_valid"]) and _row_fitness(row) is not None
    return None


def _row_fitness(row: Mapping[str, object]) -> float | None:
    value = row.get("fitness")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _row_island(metadata: Mapping[str, object]) -> str:
    admission = metadata.get("archive_admission")
    for source in (admission if isinstance(admission, Mapping) else {}, metadata):
        island = source.get("island_id")
        if isinstance(island, int) and not isinstance(island, bool):
            return str(island)
    return "unassigned"


def _read_jsonl(path: Path) -> Iterator[dict]:
    try:
        with path.open("r", encoding="utf-8") as stream:
            for line_number, line in enumerate(stream, start=1):
                if not line.strip():
                    continue
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise EvoTraceError(f"{path.name}:{line_number} is not a JSON object")
                yield row
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise EvoTraceError(f"cannot read {path.name}: {exc}") from exc


def _dumps(value: object, indent: int | None = None) -> str:
    if indent is None:
        return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")) + "\n"
    return json.dumps(value, sort_keys=True, ensure_ascii=True, indent=indent) + "\n"


# --------------------------------------------------------------------------
# Summaries
# --------------------------------------------------------------------------


def render_markdown(report: Mapping[str, object]) -> str:
    """A short Markdown summary of an ``evotrace_report.v1`` record."""
    run = report["run"]
    counts = report["class_counts"]
    assoc = report["improvement_association"]
    cycling = report["cycling"]
    assert isinstance(run, Mapping) and isinstance(counts, Mapping)
    assert isinstance(assoc, Mapping) and isinstance(cycling, Mapping)
    out = io.StringIO()
    out.write("# Edit-taxonomy summary\n\n")
    out.write(
        f"Taxonomy `{EDIT_TAXONOMY_VERSION}` (rule-based; not the EvoTrace paper's "
        "LLM-judge labels, and not comparable with its numbers).\n\n"
    )
    sources = run["lineage_sources"]
    assert isinstance(sources, Mapping)
    out.write(
        f"Programs: {run['programs']}. Edges: {run['edges']} "
        f"({run['classified_edges']} classified). Lineage: "
        f"{sources[LINEAGE_SOURCE_RECORDED]} recorded, "
        f"{sources[LINEAGE_SOURCE_DERIVED]} derived.\n\n"
    )
    out.write("| class | edges | improved | regressed | unchanged | unknown |\n")
    out.write("|---|---:|---:|---:|---:|---:|\n")
    for label in counts:
        row = assoc[label]
        assert isinstance(row, Mapping)
        out.write(
            f"| {label} | {counts[label]} | {row[IMPROVED]} | {row[REGRESSED]} "
            f"| {row[UNCHANGED]} | {row[UNKNOWN]} |\n"
        )
    share = int(cycling["reintroduced_share_bp"])
    out.write(
        f"\nCycling: {cycling['reintroduced_lines']} of {cycling['added_lines']} added "
        f"lines reintroduce a line deleted earlier in the same lineage "
        f"({share // 100}.{share % 100:02d}%); {cycling['oscillating_lines']} "
        f"re-deleted after reintroduction; {cycling['reversion_edges']} reversion edges.\n"
    )
    comparison = report.get("retuning_comparison")
    if isinstance(comparison, Mapping):
        verdict = comparison["evolved_better_than_baseline"]
        verdict_text = "unavailable" if verdict is None else ("yes" if verdict else "no")
        out.write("\n## Constant retuning comparison\n\n")
        out.write(f"Baseline score: {comparison['baseline_score']}. ")
        out.write(f"Evolved score: {comparison['evolved_score']}. ")
        out.write(f"Evaluations: {comparison['evaluations']}. ")
        out.write(f"Direction: {comparison['direction']}. ")
        out.write(f"Comparison: strictly better than baseline: {verdict_text}.\n\n")
        out.write(f"{comparison['comparability_note']}\n")
    issues = report.get("issues")
    if isinstance(issues, list) and issues:
        out.write(f"\nIssues: {len(issues)} (see the JSON report).\n")
    return out.getvalue()


def render_csv(report: Mapping[str, object]) -> str:
    """Class counts per generation as CSV (``generation,<class>...``)."""
    labels = list(EDIT_CLASSES) + [UNCLASSIFIABLE]
    out = io.StringIO()
    out.write("generation," + ",".join(labels) + "\n")
    rows = report["class_counts_by_generation"]
    assert isinstance(rows, list)
    for row in rows:
        counts = row["counts"]
        out.write(f"{row['generation']}," + ",".join(str(counts[l]) for l in labels) + "\n")
    return out.getvalue()


def write_outputs(analysis: EvoTraceAnalysis, out_dir: str | Path) -> list[Path]:
    """Write the report, edge JSONL, Markdown and CSV summaries to ``out_dir``."""
    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)
    outputs = {
        "evotrace_report.json": analysis.report_json(),
        "evotrace_edges.jsonl": analysis.edges_jsonl(),
        "evotrace_summary.md": analysis.markdown(),
        "evotrace_class_counts.csv": analysis.csv(),
    }
    written = []
    for name, text in outputs.items():
        path = target / name
        tmp = path.with_name(path.name + ".tmp")
        with tmp.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        tmp.replace(path)
        written.append(path)
    return written


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m libreevolve.tools.evotrace",
        description="Classify a saved run's parent-to-child edits (analysis only).",
    )
    parser.add_argument("run_dir", help="run directory containing history.jsonl")
    parser.add_argument(
        "--out-dir",
        help="write evotrace_report.json, evotrace_edges.jsonl, evotrace_summary.md "
        "and evotrace_class_counts.csv here (default: print the Markdown summary)",
    )
    parser.add_argument(
        "--format", choices=("md", "csv", "json"), default="md",
        help="what to print when --out-dir is not given",
    )
    args = parser.parse_args(argv)
    try:
        analysis = analyze_run(args.run_dir)
    except EvoTraceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.out_dir:
        for path in write_outputs(analysis, args.out_dir):
            print(path)
        return 0
    text = {"md": analysis.markdown, "csv": analysis.csv, "json": analysis.report_json}[
        args.format
    ]()
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
