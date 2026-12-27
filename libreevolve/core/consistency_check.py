"""Static pre-evaluation consistency check for multi-file candidate workspaces.

The check parses every Python file of a :class:`CandidateWorkspace` with
:func:`ast.parse` and resolves imports *between workspace files*. It never
imports, compiles to bytecode for execution, or runs candidate code, and it
never consults the host import system: modules that the workspace does not
provide are treated as external and are not judged.

Diagnostics have a ``severity``. Only ``"error"`` diagnostics can reject a
candidate, and only for defects that would certainly fail when the workspace
is loaded:

* ``syntax_error`` -- a ``.py`` file does not parse.
* ``missing_relative_import`` -- an unconditional module-level relative
  import names a module that the workspace does not contain.
* ``missing_workspace_module`` -- an unconditional absolute import names a
  module that the parent workspace provided but the child no longer does
  (a rename or move), or a submodule of a workspace package that is absent.
* ``undefined_exported_symbol`` -- ``from <workspace module> import name``
  where ``name`` is bound nowhere in that module and is not a submodule.

Imports inside functions, inside ``if`` branches, under ``TYPE_CHECKING`` or
guarded by ``try``/``except ImportError`` are reported as warnings at most, so
programs that run today are not rejected. Modules with a module-level
``__getattr__``, a star import, or dynamic ``globals()`` writes are never
judged for missing symbols.

The check is bounded: file count, per-file and total characters, AST node
count and wall-clock time. Exceeding a bound yields ``status="skipped"``,
which never rejects. Local static analysis is not a security boundary.
"""

from __future__ import annotations

import ast
import difflib
import logging
import sys
import time
import warnings
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import (
    CASCADE_EXIT_INVALID,
    EvaluationResult,
    EvaluationStageResult,
    _cascade_exit_record,
)

__all__ = [
    "CONSISTENCY_REJECTION_PENALTY",
    "MUTATION_CONSISTENCY_EXIT_CODE",
    "MUTATION_CONSISTENCY_SCHEMA",
    "ConsistencyCheckPolicy",
    "ConsistencyDiagnostic",
    "EntrypointSignatureSpec",
    "ConsistencyReport",
    "DiagnosticKind",
    "check_workspace_consistency",
    "consistency_rejection_result",
]

logger = logging.getLogger(__name__)

MUTATION_CONSISTENCY_SCHEMA = "libreevolve.mutation_consistency.v1"
MUTATION_CONSISTENCY_EXIT_CODE = "mutation_consistency_rejected"
# Same penalty the evaluator assigns to an in-process syntax failure, so the
# prefilter does not change scores, only when the rejection happens.
CONSISTENCY_REJECTION_PENALTY = -0.2

DiagnosticKind = Literal[
    "syntax_error",
    "entrypoint_signature_mismatch",
    "missing_relative_import",
    "missing_workspace_module",
    "undefined_exported_symbol",
    "relative_import_beyond_workspace",
    "unanalyzable_file",
]
Severity = Literal["error", "warning"]
Status = Literal["passed", "failed", "skipped"]

_MODULE_PROVIDER_SUFFIXES = (".so", ".pyd", ".pyc")
_IMPORT_ERROR_NAMES = frozenset(
    {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}
)
_DYNAMIC_GLOBAL_NAMES = frozenset({"globals", "vars", "setattr", "exec"})
_MAX_DIAGNOSTICS_RECORDED = 50
_MAX_MESSAGE_CHARS = 300


@dataclass(frozen=True)
class ConsistencyCheckPolicy:
    """Opt-in configuration for :func:`check_workspace_consistency`.

    ``fail_fast=True`` lets error diagnostics reject a candidate before the
    evaluator runs; ``fail_fast=False`` only records diagnostics.
    """

    fail_fast: bool = True
    max_files: int = 2_000
    max_file_chars: int = 1_000_000
    max_total_chars: int = 8_000_000
    max_ast_nodes: int = 2_000_000
    time_budget_sec: float = 2.0

    def __post_init__(self) -> None:
        if not isinstance(self.fail_fast, bool):
            raise TypeError("ConsistencyCheckPolicy.fail_fast must be a bool")
        for name in ("max_files", "max_file_chars", "max_total_chars", "max_ast_nodes"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"ConsistencyCheckPolicy.{name} must be a positive int")
        budget = self.time_budget_sec
        if (
            isinstance(budget, bool)
            or not isinstance(budget, (int, float))
            or not budget > 0
            or budget != budget
            or budget == float("inf")
        ):
            raise ValueError("ConsistencyCheckPolicy.time_budget_sec must be positive and finite")

    def to_record(self) -> dict[str, object]:
        return {
            "fail_fast": self.fail_fast,
            "max_files": self.max_files,
            "max_file_chars": self.max_file_chars,
            "max_total_chars": self.max_total_chars,
            "max_ast_nodes": self.max_ast_nodes,
            "time_budget_sec": float(self.time_budget_sec),
        }


@dataclass(frozen=True)
class EntrypointSignatureSpec:
    """A positional range and required keyword-only names for a named entrypoint.

    Dotted names identify methods called on an instance or class. Ordinary and
    class methods have their receiver removed; static methods do not. This is
    an AST-level contract, not a guarantee about decorators or keyword calls.
    ``max_positional_args=None`` represents an unbounded range.
    """

    file_path: str
    symbol_name: str
    min_positional_args: int
    max_positional_args: int | None
    required_kwonly_args: frozenset[str]
    async_required: bool

    @classmethod
    def from_seed(
        cls, workspace: CandidateWorkspace, symbol_name: str, *, file_path: str | None = None
    ) -> EntrypointSignatureSpec:
        """Derive a contract from a seed's source without importing or running it."""
        if not isinstance(workspace, CandidateWorkspace):
            raise TypeError("workspace must be a CandidateWorkspace")
        path = workspace.primary_file if file_path is None else file_path
        source = workspace.files.get(path)
        if not isinstance(source, str):
            raise ValueError(f"seed source not found: {path}")
        tree = _parse_source(source, path)
        if isinstance(tree, SyntaxError):
            raise tree
        if isinstance(tree, str):
            raise ValueError(tree)
        node, method = _find_entrypoint(tree, symbol_name)
        if node is None:
            raise ValueError(f"seed entrypoint not found: {symbol_name}")
        return _signature_spec(path, symbol_name, node, method)


def _find_entrypoint(
    tree: ast.Module, symbol_name: str
) -> tuple[ast.FunctionDef | ast.AsyncFunctionDef | None, bool]:
    parts = symbol_name.split(".")
    if not parts or any(not part.isidentifier() for part in parts):
        return None, False
    body = tree.body
    for part in parts[:-1]:
        classes = [node for node in body if isinstance(node, ast.ClassDef) and node.name == part]
        if not classes:
            return None, False
        body = classes[-1].body
    functions = [node for node in body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and node.name == parts[-1]]
    return (functions[-1], len(parts) > 1) if functions else (None, False)


def _signature_spec(
    path: str, symbol: str, node: ast.FunctionDef | ast.AsyncFunctionDef, method: bool
) -> EntrypointSignatureSpec:
    args = node.args
    positional = len(args.posonlyargs) + len(args.args)
    required = positional - len(args.defaults)
    static = any(isinstance(d, ast.Name) and d.id == "staticmethod" for d in node.decorator_list)
    if method and not static and positional:
        positional -= 1
        required = max(0, required - 1)
    return EntrypointSignatureSpec(
        path, symbol, required, None if args.vararg else positional,
        frozenset(arg.arg for arg, default in zip(args.kwonlyargs, args.kw_defaults)
                  if default is None),
        isinstance(node, ast.AsyncFunctionDef),
    )


@dataclass(frozen=True)
class ConsistencyDiagnostic:
    """One typed finding about a workspace file."""

    kind: DiagnosticKind
    severity: Severity
    path: str
    line: int | None
    message: str
    module: str | None = None
    symbol: str | None = None
    suggestion: str | None = None

    def summary(self) -> str:
        location = self.path if self.line is None else f"{self.path}:{self.line}"
        text = f"{location}: {self.kind}: {self.message}"
        if self.suggestion:
            text += f" (did you mean {self.suggestion!r}?)"
        return text

    def to_record(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "severity": self.severity,
            "path": self.path,
            "line": self.line,
            "message": self.message,
            "module": self.module,
            "symbol": self.symbol,
            "suggestion": self.suggestion,
        }


@dataclass(frozen=True)
class ConsistencyReport:
    """Result of one consistency check."""

    status: Status
    diagnostics: tuple[ConsistencyDiagnostic, ...] = ()
    checked_files: tuple[str, ...] = ()
    elapsed_sec: float = 0.0
    skipped_reason: str | None = None
    policy: ConsistencyCheckPolicy = field(default_factory=ConsistencyCheckPolicy)

    @property
    def errors(self) -> tuple[ConsistencyDiagnostic, ...]:
        return tuple(item for item in self.diagnostics if item.severity == "error")

    @property
    def rejects(self) -> bool:
        """True when ``fail_fast`` is on and at least one error was found."""
        return self.policy.fail_fast and self.status == "failed"

    def error_summary(self) -> str:
        errors = self.errors
        if not errors:
            return "mutation_consistency: passed"
        text = f"mutation_consistency: {errors[0].summary()}"
        if len(errors) > 1:
            text += f" (+{len(errors) - 1} more)"
        return text

    def to_record(self) -> dict[str, object]:
        recorded = self.diagnostics[:_MAX_DIAGNOSTICS_RECORDED]
        return {
            "schema": MUTATION_CONSISTENCY_SCHEMA,
            "status": self.status,
            "rejected": self.rejects,
            "error_count": len(self.errors),
            "warning_count": len(self.diagnostics) - len(self.errors),
            "diagnostics": [item.to_record() for item in recorded],
            "diagnostics_truncated": len(self.diagnostics) > len(recorded),
            "checked_files": list(self.checked_files),
            "elapsed_sec": round(float(self.elapsed_sec), 6),
            "skipped_reason": self.skipped_reason,
            "policy": self.policy.to_record(),
        }


# -- workspace model ---------------------------------------------------------


ModuleKey = tuple[str, ...]


@dataclass
class _ModuleInfo:
    path: str
    is_package: bool
    tree: ast.Module | None = None
    bindings: frozenset[str] = frozenset()
    dynamic: bool = False


@dataclass
class _WorkspaceIndex:
    modules: dict[ModuleKey, _ModuleInfo]
    packages: set[ModuleKey]
    opaque_modules: set[ModuleKey]

    def has_module(self, key: ModuleKey) -> bool:
        return key in self.modules or key in self.packages or key in self.opaque_modules

    def top_level_names(self) -> set[str]:
        names = {key[0] for key in self.modules if key}
        names.update(key[0] for key in self.packages if key)
        names.update(key[0] for key in self.opaque_modules if key)
        return names

    def regular_top_level_names(self) -> set[str]:
        """Top-level names backed by ``name.py`` or ``name/__init__.py``.

        Namespace-only directories are excluded: Python merges namespace
        packages across ``sys.path`` entries, so absence there is uncertain.
        """
        return {key[0] for key in self.modules if len(key) == 1}


def _python_module_key(path: str) -> tuple[ModuleKey, bool] | None:
    if not path.endswith(".py"):
        return None
    parts = tuple(path[: -len(".py")].split("/"))
    if parts[-1] == "__init__":
        return parts[:-1], True
    return parts, False


def _opaque_module_key(path: str) -> ModuleKey | None:
    if not path.endswith(_MODULE_PROVIDER_SUFFIXES):
        return None
    parts = path.split("/")
    stem = parts[-1].split(".", 1)[0]
    if not stem:
        return None
    return (*parts[:-1], stem)


def _workspace_paths(workspace: CandidateWorkspace) -> list[str]:
    paths = list(workspace.files)
    paths.extend(str(item["path"]) for item in workspace.static_files if "path" in item)
    return sorted(set(paths))


def _index_paths(paths: list[str]) -> _WorkspaceIndex:
    modules: dict[ModuleKey, _ModuleInfo] = {}
    packages: set[ModuleKey] = set()
    opaque: set[ModuleKey] = set()
    for path in paths:
        parsed = _python_module_key(path)
        if parsed is not None:
            key, is_package = parsed
            if is_package:
                packages.add(key)
            # A regular package (``pkg/__init__.py``) wins over ``pkg.py``.
            if key and (key not in modules or is_package):
                modules[key] = _ModuleInfo(path=path, is_package=is_package)
            directory = tuple(path.split("/")[:-1])
        else:
            opaque_key = _opaque_module_key(path)
            if opaque_key is None:
                continue
            opaque.add(opaque_key)
            directory = opaque_key[:-1]
        # Any directory holding Python files can be imported as a namespace
        # package, so every ancestor directory is a package candidate.
        for depth in range(1, len(directory) + 1):
            packages.add(directory[:depth])
    return _WorkspaceIndex(modules=modules, packages=packages, opaque_modules=opaque)


# -- bounded parsing -----------------------------------------------------------


class _BoundExceeded(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _parse_source(source: str, path: str) -> ast.Module | SyntaxError | str:
    """Return a tree, the SyntaxError, or a short reason the file is unanalyzable.

    CPython 3.11 raises ValueError for NUL bytes where 3.12 raises SyntaxError;
    both are syntax failures for the candidate. Deep nesting raises
    RecursionError or MemoryError on either version and is not judged.
    """
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return ast.parse(source, filename=path, mode="exec")
    except SyntaxError as exc:
        return exc
    except ValueError as exc:
        return SyntaxError(str(exc) or "source cannot be parsed")
    except (RecursionError, MemoryError):
        return "parser nesting limit exceeded"


def _syntax_message(exc: SyntaxError) -> str:
    message = exc.msg if isinstance(exc.msg, str) and exc.msg else str(exc)
    return _clip(f"{type(exc).__name__}: {message}")


def _clip(text: str) -> str:
    text = " ".join(text.split())
    if len(text) > _MAX_MESSAGE_CHARS:
        return text[: _MAX_MESSAGE_CHARS - 3] + "..."
    return text


# -- binding collection -------------------------------------------------------


def _target_names(node: ast.AST) -> Iterator[str]:
    if isinstance(node, ast.Name):
        yield node.id
    elif isinstance(node, (ast.Tuple, ast.List)):
        for element in node.elts:
            yield from _target_names(element)
    elif isinstance(node, ast.Starred):
        yield from _target_names(node.value)


def _module_bindings(tree: ast.Module) -> tuple[frozenset[str], bool]:
    """Names bound at module scope anywhere, and whether scope is dynamic.

    Conditional branches count: a name bound in any branch may exist. Names
    declared ``global`` inside functions count too.
    """
    names: set[str] = set()
    dynamic = False
    pending: list[ast.AST] = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            for inner in ast.walk(node):
                if isinstance(inner, ast.Global):
                    names.update(inner.names)
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    dynamic = True
                elif alias.asname:
                    names.add(alias.asname)
                elif isinstance(node, ast.Import):
                    names.add(alias.name.split(".", 1)[0])
                else:
                    names.add(alias.name)
            continue
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                names.update(_target_names(target))
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            names.update(_target_names(node.target))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    names.update(_target_names(item.optional_vars))
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, ast.NamedExpr):
            names.update(_target_names(node.target))
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in _DYNAMIC_GLOBAL_NAMES:
                dynamic = True
        elif isinstance(node, ast.Attribute) and node.attr in {"__dict__", "modules"}:
            dynamic = True
        elif _is_match_capture(node):
            name = getattr(node, "name", None)
            if isinstance(name, str):
                names.add(name)
        if not isinstance(node, ast.Lambda):
            pending.extend(ast.iter_child_nodes(node))
    if "__getattr__" in names:
        dynamic = True
    return frozenset(names), dynamic


def _is_match_capture(node: ast.AST) -> bool:
    match_as = getattr(ast, "MatchAs", None)
    match_star = getattr(ast, "MatchStar", None)
    match_mapping = getattr(ast, "MatchMapping", None)
    if match_mapping is not None and isinstance(node, match_mapping):
        return getattr(node, "rest", None) is not None
    return any(kind is not None and isinstance(node, kind) for kind in (match_as, match_star))


# -- import walking ------------------------------------------------------------


@dataclass(frozen=True)
class _ImportSite:
    node: ast.Import | ast.ImportFrom
    certain: bool  # executes unconditionally whenever the module is loaded


def _handler_catches_import_error(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return True
    types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    for item in types:
        name = item.id if isinstance(item, ast.Name) else getattr(item, "attr", None)
        if name in _IMPORT_ERROR_NAMES:
            return True
    return False


def _is_type_checking_test(test: ast.expr) -> bool:
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _import_sites(tree: ast.Module) -> Iterator[_ImportSite]:
    def visit(statements: list[ast.stmt], certain: bool) -> Iterator[_ImportSite]:
        for statement in statements:
            yield from visit_statement(statement, certain)

    def visit_statement(node: ast.stmt, certain: bool) -> Iterator[_ImportSite]:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield _ImportSite(node=node, certain=certain)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield from visit(node.body, False)
        elif isinstance(node, ast.ClassDef):
            yield from visit(node.body, certain)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            yield from visit(node.body, certain)
        elif isinstance(node, ast.If):
            if _is_type_checking_test(node.test):
                return
            yield from visit(node.body, False)
            yield from visit(node.orelse, False)
        elif isinstance(node, ast.Try) or type(node).__name__ == "TryStar":
            guarded = any(_handler_catches_import_error(h) for h in node.handlers)
            yield from visit(node.body, certain and not guarded)
            for handler in node.handlers:
                yield from visit(handler.body, False)
            yield from visit(node.orelse, False)
            yield from visit(node.finalbody, certain)
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            yield from visit(node.body, False)
            yield from visit(node.orelse, False)
        else:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.stmt):
                    yield from visit_statement(child, False)
                elif type(child).__name__ == "match_case":
                    yield from visit(child.body, False)  # type: ignore[attr-defined]

    yield from visit(tree.body, True)


# -- checker -------------------------------------------------------------------


class _Checker:
    def __init__(
        self,
        workspace: CandidateWorkspace,
        parent: CandidateWorkspace | None,
        policy: ConsistencyCheckPolicy,
        clock: Callable[[], float],
    ) -> None:
        self.workspace = workspace
        self.policy = policy
        self.clock = clock
        self.started = clock()
        self.nodes = 0
        self.index = _index_paths(_workspace_paths(workspace))
        self.parent_top_level: set[str] = (
            _index_paths(_workspace_paths(parent)).regular_top_level_names()
            if parent is not None
            else set()
        )
        self.judged_top_level = {
            name
            for name in self.index.regular_top_level_names()
            if name not in sys.stdlib_module_names
        }
        self.diagnostics: list[ConsistencyDiagnostic] = []
        self.checked: list[str] = []
        self.parsed: dict[str, _ModuleInfo] = {}

    def _check_deadline(self) -> None:
        if self.clock() - self.started > self.policy.time_budget_sec:
            raise _BoundExceeded("time_budget_exceeded")

    def _count_nodes(self, tree: ast.Module) -> None:
        for _ in ast.walk(tree):
            self.nodes += 1
            if self.nodes > self.policy.max_ast_nodes:
                raise _BoundExceeded("ast_node_budget_exceeded")
            if self.nodes % 4096 == 0:
                self._check_deadline()

    def run(self) -> None:
        sources = {
            path: content
            for path, content in self.workspace.files.items()
            if path.endswith(".py") and isinstance(content, str)
        }
        if len(sources) > self.policy.max_files:
            raise _BoundExceeded("file_count_exceeded")
        if sum(len(text) for text in sources.values()) > self.policy.max_total_chars:
            raise _BoundExceeded("total_chars_exceeded")
        for path in sorted(sources):
            source = sources[path]
            if len(source) > self.policy.max_file_chars:
                raise _BoundExceeded("file_chars_exceeded")
            self._check_deadline()
            parsed = _parse_source(source, path)
            self.checked.append(path)
            if isinstance(parsed, SyntaxError):
                self._add(
                    "syntax_error", "error", path, parsed.lineno, _syntax_message(parsed)
                )
                continue
            if isinstance(parsed, str):
                self._add("unanalyzable_file", "warning", path, None, parsed)
                continue
            self._count_nodes(parsed)
            info = self._module_info_for(path)
            info.tree = parsed
            info.bindings, info.dynamic = _module_bindings(parsed)
            self.parsed[path] = info
        for path, info in self.parsed.items():
            assert info.tree is not None
            self._check_deadline()
            self._check_imports(path, info.tree)
            self._check_all(path, info)

    # -- helpers --

    def _module_info_for(self, path: str) -> _ModuleInfo:
        parsed = _python_module_key(path)
        assert parsed is not None
        key, is_package = parsed
        info = self.index.modules.get(key)
        if info is None or info.path != path:
            # A root ``__init__.py`` or a ``pkg.py`` shadowed by ``pkg/``: its
            # own imports are still checked, but nothing resolves to it.
            info = _ModuleInfo(path=path, is_package=is_package)
        return info

    def _add(
        self,
        kind: DiagnosticKind,
        severity: Severity,
        path: str,
        line: int | None,
        message: str,
        *,
        module: str | None = None,
        symbol: str | None = None,
        suggestion: str | None = None,
    ) -> None:
        self.diagnostics.append(
            ConsistencyDiagnostic(
                kind=kind,
                severity=severity,
                path=path,
                line=line if isinstance(line, int) else None,
                message=_clip(message),
                module=module,
                symbol=symbol,
                suggestion=suggestion,
            )
        )

    def _package_of(self, path: str) -> ModuleKey:
        parsed = _python_module_key(path)
        assert parsed is not None
        key, is_package = parsed
        return key if is_package else key[:-1]

    def _module_suggestion(self, wanted: ModuleKey) -> str | None:
        if not wanted:
            return None
        siblings = {
            key[-1]
            for key in (*self.index.modules, *self.index.packages, *self.index.opaque_modules)
            if key and key[:-1] == wanted[:-1]
        }
        matches = difflib.get_close_matches(wanted[-1], sorted(siblings), n=1, cutoff=0.5)
        return ".".join((*wanted[:-1], matches[0])) if matches else None

    def _symbol_suggestion(self, info: _ModuleInfo, symbol: str) -> str | None:
        public = sorted(name for name in info.bindings if not name.startswith("__"))
        matches = difflib.get_close_matches(symbol, public, n=1, cutoff=0.6)
        return matches[0] if matches else None

    def _is_judged_absolute(self, key: ModuleKey) -> bool:
        """Absolute imports are judged only inside top-level names the workspace owns."""
        return bool(key) and key[0] in self.judged_top_level

    # -- import checks --

    def _check_imports(self, path: str, tree: ast.Module) -> None:
        for site in _import_sites(tree):
            node = site.node
            severity: Severity = "error" if site.certain else "warning"
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self._check_absolute_module(path, node, alias.name, severity)
                continue
            if node.level:
                self._check_relative_from(path, node, severity)
            elif node.module:
                key = tuple(node.module.split("."))
                if self._check_absolute_module(path, node, node.module, severity):
                    self._check_symbols(path, node, key, severity)

    def _check_absolute_module(
        self, path: str, node: ast.stmt, dotted: str, severity: Severity
    ) -> bool:
        """Return True when ``dotted`` resolves to a workspace module."""
        key = tuple(dotted.split("."))
        if self._is_judged_absolute(key):
            for depth in range(1, len(key) + 1):
                prefix = key[:depth]
                if self.index.has_module(prefix):
                    continue
                parent = self.index.modules.get(prefix[:-1])
                if parent is not None and parent.dynamic:
                    return False
                self._add(
                    "missing_workspace_module",
                    severity,
                    path,
                    node.lineno,
                    f"module {'.'.join(prefix)!r} is not in the workspace",
                    module=".".join(prefix),
                    suggestion=self._module_suggestion(prefix),
                )
                return False
            return True
        if (
            key
            and key[0] in self.parent_top_level
            and key[0] not in self.index.top_level_names()
            and key[0] not in sys.stdlib_module_names
        ):
            # The parent workspace provided this top-level module; the child
            # removed or renamed it, so the import now escapes the workspace.
            self._add(
                "missing_workspace_module",
                severity,
                path,
                node.lineno,
                f"module {key[0]!r} was removed or renamed from the workspace",
                module=key[0],
                suggestion=self._module_suggestion(key[:1]),
            )
        return False

    def _check_relative_from(
        self, path: str, node: ast.ImportFrom, severity: Severity
    ) -> None:
        package = self._package_of(path)
        if node.level - 1 > len(package):
            self._add(
                "relative_import_beyond_workspace",
                "warning",
                path,
                node.lineno,
                f"relative import with level {node.level} leaves the workspace root",
            )
            return
        base = package[: len(package) - (node.level - 1)]
        target = base + tuple(node.module.split(".")) if node.module else base
        dotted = "." * node.level + (node.module or "")
        if node.module:
            for depth in range(len(base) + 1, len(target) + 1):
                prefix = target[:depth]
                if self.index.has_module(prefix):
                    continue
                self._add(
                    "missing_relative_import",
                    severity,
                    path,
                    node.lineno,
                    f"relative import {dotted!r} does not resolve to a workspace module",
                    module=dotted,
                    suggestion=self._relative_suggestion(node.level, base, prefix),
                )
                return
        self._check_symbols(path, node, target, severity, display=dotted)

    def _relative_suggestion(
        self, level: int, base: ModuleKey, wanted: ModuleKey
    ) -> str | None:
        absolute = self._module_suggestion(wanted)
        if absolute is None:
            return None
        parts = tuple(absolute.split("."))
        return "." * level + ".".join(parts[len(base):])

    def _check_symbols(
        self,
        path: str,
        node: ast.ImportFrom,
        target: ModuleKey,
        severity: Severity,
        *,
        display: str | None = None,
    ) -> None:
        info = self.index.modules.get(target) if target else None
        if target in self.index.opaque_modules:
            return
        for alias in node.names:
            name = alias.name
            if name == "*":
                continue
            if self.index.has_module((*target, name)):
                continue
            if info is None:
                if target and target in self.index.packages:
                    # Namespace package without __init__.py: only submodules exist.
                    self._add(
                        "undefined_exported_symbol",
                        severity,
                        path,
                        node.lineno,
                        f"namespace package {display or '.'.join(target)!r} has no submodule {name!r}",
                        module=display or ".".join(target),
                        symbol=name,
                        suggestion=self._module_suggestion((*target, name)),
                    )
                continue
            if info.tree is None or info.dynamic or name in info.bindings:
                continue
            self._add(
                "undefined_exported_symbol",
                severity,
                path,
                node.lineno,
                f"{name!r} is not defined in {display or '.'.join(target)!r} ({info.path})",
                module=display or ".".join(target),
                symbol=name,
                suggestion=self._symbol_suggestion(info, name),
            )

    def _check_all(self, path: str, info: _ModuleInfo) -> None:
        assert info.tree is not None
        if info.dynamic:
            return
        exported: list[tuple[str, int]] = []
        for statement in info.tree.body:
            if isinstance(statement, ast.AugAssign) and _names_dunder_all(statement.target):
                return  # computed __all__; not judged
            if isinstance(statement, ast.Assign) and any(
                _names_dunder_all(target) for target in statement.targets
            ):
                value = statement.value
                if not isinstance(value, (ast.List, ast.Tuple)) or not all(
                    isinstance(item, ast.Constant) and isinstance(item.value, str)
                    for item in value.elts
                ):
                    return
                exported = [(item.value, statement.lineno) for item in value.elts]  # type: ignore[attr-defined]
        parsed = _python_module_key(path)
        assert parsed is not None
        key = parsed[0]
        for name, line in exported:
            if name in info.bindings or self.index.has_module((*key, name)):
                continue
            self._add(
                "undefined_exported_symbol",
                "warning",
                path,
                line,
                f"__all__ lists {name!r}, which the module does not define",
                symbol=name,
                suggestion=self._symbol_suggestion(info, name),
            )


def _names_dunder_all(target: ast.expr) -> bool:
    return isinstance(target, ast.Name) and target.id == "__all__"


def _check_entrypoint(checker: _Checker, expected: EntrypointSignatureSpec) -> None:
    info = checker.parsed.get(expected.file_path)
    if info is None and expected.file_path in checker.checked:
        # Syntax errors and unanalyzable files already have their own diagnostic.
        return
    node, method = _find_entrypoint(info.tree, expected.symbol_name) if info and info.tree else (None, False)
    reason = "definition is missing"
    if node is not None:
        actual = _signature_spec(expected.file_path, expected.symbol_name, node, method)
        compatible = (
            actual.min_positional_args <= expected.min_positional_args
            and (actual.max_positional_args is None or
                 (expected.max_positional_args is not None and
                  actual.max_positional_args >= expected.max_positional_args))
            and actual.required_kwonly_args <= expected.required_kwonly_args
            and actual.async_required == expected.async_required
        )
        if compatible:
            return
        reason = "definition has an incompatible positional range, keyword-only requirements, or async status"
    checker._add("entrypoint_signature_mismatch", "error", expected.file_path,
                 node.lineno if node else None, reason, symbol=expected.symbol_name)


def check_workspace_consistency(
    workspace: CandidateWorkspace,
    *,
    parent: CandidateWorkspace | None = None,
    policy: ConsistencyCheckPolicy | None = None,
    entrypoint: EntrypointSignatureSpec | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> ConsistencyReport:
    """Statically check ``workspace`` for syntax and cross-file import errors.

    ``parent`` (optional) is the workspace the candidate was mutated from; it
    lets the check recognise a top-level module that was renamed or removed.
    ``entrypoint`` optionally checks a statically derived signature contract.
    Nothing in the workspace is imported or executed.
    """
    if not isinstance(workspace, CandidateWorkspace):
        raise TypeError("workspace must be a CandidateWorkspace")
    if parent is not None and not isinstance(parent, CandidateWorkspace):
        raise TypeError("parent must be a CandidateWorkspace or None")
    policy = policy if policy is not None else ConsistencyCheckPolicy()
    if not isinstance(policy, ConsistencyCheckPolicy):
        raise TypeError("policy must be a ConsistencyCheckPolicy or None")
    if entrypoint is not None and not isinstance(entrypoint, EntrypointSignatureSpec):
        raise TypeError("entrypoint must be an EntrypointSignatureSpec or None")
    checker = _Checker(workspace, parent, policy, clock)
    try:
        checker.run()
        if entrypoint is not None:
            checker._check_deadline()
            _check_entrypoint(checker, entrypoint)
    except _BoundExceeded as exc:
        report = ConsistencyReport(
            status="skipped",
            checked_files=tuple(checker.checked),
            elapsed_sec=max(0.0, clock() - checker.started),
            skipped_reason=exc.reason,
            policy=policy,
        )
        logger.info("mutation_consistency skipped: %s", exc.reason)
        return report
    diagnostics = tuple(checker.diagnostics)
    failed = any(item.severity == "error" for item in diagnostics)
    report = ConsistencyReport(
        status="failed" if failed else "passed",
        diagnostics=diagnostics,
        checked_files=tuple(checker.checked),
        elapsed_sec=max(0.0, clock() - checker.started),
        policy=policy,
    )
    if failed:
        logger.info("%s", report.error_summary())
    return report



def consistency_rejection_result(
    report: ConsistencyReport,
    workspace: CandidateWorkspace,
    metric_specs: Sequence[Mapping[str, object]],
) -> EvaluationResult:
    """Build the synthetic failed evaluation for a rejected workspace.

    It mirrors the evaluator's in-process syntax rejection (same penalty, the
    declared metrics set to the penalty and ``is_valid=False``) but names the
    ``mutation_consistency`` stage and carries the structured report.
    """
    if not report.rejects:
        raise ValueError("consistency_rejection_result requires a rejecting report")
    penalty = CONSISTENCY_REJECTION_PENALTY
    metrics: dict[str, object] = {
        str(spec["name"]): float(penalty)
        for spec in metric_specs
        if str(spec.get("name")) != "is_valid"
    }
    metrics["is_valid"] = False
    record = report.to_record()
    summary = report.error_summary()
    result = EvaluationResult(
        fitness=penalty,
        metrics=metrics,
        is_valid=False,
        stages=[
            EvaluationStageResult(
                name="mutation_consistency",
                passed=False,
                score=penalty,
                metrics=dict(metrics),
                error=summary,
                metadata={"mutation_consistency": record},
            )
        ],
        error=summary,
        metadata={
            "primary_file": workspace.primary_file,
            "files": sorted(workspace.files),
            "mutation_consistency": record,
            # Same shape as the evaluator's synthetic failures: it marks the
            # row as a non-validator attempt for validator-boundary audits.
            "synthetic_metrics": {
                "schema": "synthetic_failure_metrics_v1",
                "policy": "declared_metric_penalty",
                "penalty": float(penalty),
                "metric_names": [name for name in metrics if name != "is_valid"],
            },
        },
    )
    # The evaluator records a cascade exit for every evaluation. Build this one
    # with the evaluator's own helper so its fields stay in step, then name the
    # static rejection: it exits before any configured stage runs.
    exit_record = _cascade_exit_record(result, None)
    exit_record.update(
        category=CASCADE_EXIT_INVALID,
        code=MUTATION_CONSISTENCY_EXIT_CODE,
        stage="mutation_consistency",
    )
    result.metadata["cascade_exit"] = exit_record
    return result
