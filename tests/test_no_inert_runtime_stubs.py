"""Guards that keep runtime code apart from legacy fictional placeholder modules.

Two checks live here.

1. **Fictional isolation.** The runtime loop, database, evaluator, CLI and
   every module under ``core``, ``llm`` and ``population`` must not depend on
   any ``libreevolve.fictional_*`` module, directly or transitively. This is
   proven two ways: a static import graph built from the AST of every package
   source file, and a fresh interpreter that imports the runtime roots and
   reports which fictional modules ended up in ``sys.modules``.

2. **No inert runtime stubs.** Modules under ``core``, ``llm``, ``population``
   and ``problems/benchmarks`` must carry executable behaviour. The heuristic,
   applied to each non-``__init__`` module's AST:

   * A function body is *trivial* when, after an optional docstring, it holds
     only ``pass``, ``...`` or ``raise NotImplementedError``.
   * A module has *callable behaviour* when it defines at least one
     top-level function, or a method of a top-level class, whose body is not
     trivial.
   * A module with no callable behaviour (only constants, enums, plain
     dataclasses or empty protocol stubs) is an *inert stub* and fails,
     unless it is listed in ``PURE_SCHEMA_ALLOWLIST`` with a reviewed reason.

   Allowlisted modules must still exist, must still be inert (so stale
   entries are removed), and must have at least one consumer: a package
   module or a test that imports them. ``__init__.py`` files are package
   facades and are not checked.

The guards run offline and never import provider SDKs or make model requests.
"""
from __future__ import annotations

import ast
import json
import subprocess
import sys
import warnings
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOT = REPO_ROOT / "libreevolve"
PACKAGE = "libreevolve"
FICTIONAL_PREFIX = "libreevolve.fictional_"
FICTIONAL_MODULES = ("libreevolve.fictional_batch", "libreevolve.fictional_outcomes")

# Explicit runtime entry points named by the issue: loop, database, evaluator, CLI.
RUNTIME_ROOTS = (
    "libreevolve.__main__",
    "libreevolve.cli",
    "libreevolve.core.loop",
    "libreevolve.core.database",
    "libreevolve.core.evaluator",
)
# Every module in these packages is also treated as a runtime root.
RUNTIME_PACKAGES = ("core", "llm", "population")
# Packages whose modules must carry executable behaviour.
BEHAVIOUR_PACKAGES = ("core", "llm", "population", "problems/benchmarks")

# Reviewed pure-schema modules. Each entry needs a reason a reviewer accepted.
# Add a module here only when it is a deliberate data or interface contract
# consumed by real executable code, never as a placeholder for future work.
# Frozen #546 record builders are not listed: they carry validation code and
# pass the heuristic on their own.
PURE_SCHEMA_ALLOWLIST: dict[str, str] = {
    "libreevolve.core.loop_models": (
        "frozen value records passed between steps of core/loop.py; the loop "
        "that builds and consumes them is the executable behaviour"
    ),
    "libreevolve.llm.base": (
        "LLMBackend typing.Protocol; concrete backends in libreevolve.llm "
        "implement it and runtime_checkable isinstance checks use it"
    ),
}


# --------------------------------------------------------------------------
# Static import graph


def _module_name(path: Path, root: Path) -> str:
    rel = path.relative_to(root.parent).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _package_modules(root: Path) -> dict[str, Path]:
    return {
        _module_name(path, root): path
        for path in sorted(root.rglob("*.py"))
        if "__pycache__" not in path.parts
    }


def _resolve_relative(module: str, is_package: bool, level: int, target: str | None) -> str:
    base = module.split(".")
    if not is_package:
        base = base[:-1]
    if level > 1:
        base = base[: len(base) - (level - 1)]
    return ".".join([*base, target] if target else base)


def _with_parents(name: str, known: dict[str, Path]) -> set[str]:
    """Importing ``a.b.c`` also executes ``a`` and ``a.b``; keep known ones."""
    parts = name.split(".")
    return {".".join(parts[:i]) for i in range(1, len(parts) + 1)} & set(known)


def _imports_of(module: str, path: Path, known: dict[str, Path]) -> set[str]:
    """Every package module ``module`` may import, by any reachable route.

    Conservative on purpose: imports inside functions, ``try`` blocks and
    ``TYPE_CHECKING`` guards all count, and so does any string constant that
    names a package module (for ``importlib.import_module`` tables).
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    is_package = path.name == "__init__.py"
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found |= _with_parents(alias.name, known)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = _resolve_relative(module, is_package, node.level, node.module)
            else:
                base = node.module or ""
            found |= _with_parents(base, known)
            for alias in node.names:
                candidate = f"{base}.{alias.name}" if base else alias.name
                if candidate in known:
                    found.add(candidate)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in known and node.value.startswith(PACKAGE + "."):
                found |= _with_parents(node.value, known)
    found.discard(module)
    return found


def build_import_graph(root: Path) -> dict[str, set[str]]:
    known = _package_modules(root)
    return {name: _imports_of(name, path, known) for name, path in known.items()}


def reachable(graph: dict[str, set[str]], roots: set[str]) -> dict[str, list[str]]:
    """Breadth-first closure; values are one import chain from a root."""
    chains = {root: [root] for root in roots if root in graph}
    queue = list(chains)
    while queue:
        current = queue.pop(0)
        for nxt in sorted(graph.get(current, ())):
            if nxt not in chains:
                chains[nxt] = [*chains[current], nxt]
                queue.append(nxt)
    return chains


@pytest.fixture(scope="module")
def import_graph() -> dict[str, set[str]]:
    return build_import_graph(PACKAGE_ROOT)


def _runtime_roots(graph: dict[str, set[str]]) -> set[str]:
    roots = {root for root in RUNTIME_ROOTS if root in graph}
    for package in RUNTIME_PACKAGES:
        prefix = f"{PACKAGE}.{package}"
        roots |= {name for name in graph if name == prefix or name.startswith(prefix + ".")}
    return roots


def test_runtime_roots_exist(import_graph):
    missing = [root for root in RUNTIME_ROOTS if root not in import_graph]
    assert not missing, f"runtime roots moved; update RUNTIME_ROOTS: {missing}"


def test_fictional_modules_are_in_the_graph(import_graph):
    present = sorted(name for name in import_graph if name.startswith(FICTIONAL_PREFIX))
    assert present == sorted(FICTIONAL_MODULES)


def test_runtime_has_no_static_fictional_dependency(import_graph):
    chains = reachable(import_graph, _runtime_roots(import_graph))
    leaks = {name: " -> ".join(chain) for name, chain in chains.items() if name.startswith(FICTIONAL_PREFIX)}
    assert not leaks, f"runtime code reaches fictional modules: {leaks}"


def test_runtime_graph_covers_the_runtime(import_graph):
    """Guard against a vacuous closure: the roots must reach real runtime code."""
    chains = reachable(import_graph, set(RUNTIME_ROOTS))
    for expected in ("libreevolve.core.loop", "libreevolve.core.database",
                     "libreevolve.core.evaluator", "libreevolve.population.program"):
        assert expected in chains


def test_graph_detects_the_known_legacy_edge(import_graph):
    """The graph must see real edges: stage_receipts imports fictional_outcomes."""
    chains = reachable(import_graph, {"libreevolve.stage_receipts"})
    assert "libreevolve.fictional_outcomes" in chains


def test_graph_detects_relative_local_and_string_imports(tmp_path):
    pkg = tmp_path / "libreevolve"
    (pkg / "core").mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "fictional_x.py").write_text("X = 1\n", encoding="utf-8")
    (pkg / "fictional_y.py").write_text("Y = 1\n", encoding="utf-8")
    (pkg / "fictional_z.py").write_text("Z = 1\n", encoding="utf-8")
    (pkg / "core" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "core" / "a.py").write_text("from ..fictional_x import X\n", encoding="utf-8")
    (pkg / "core" / "b.py").write_text(
        "def f():\n    from libreevolve import fictional_y\n    return fictional_y\n", encoding="utf-8")
    (pkg / "core" / "c.py").write_text(
        "import importlib\nM = importlib.import_module('libreevolve.fictional_z')\n", encoding="utf-8")
    (pkg / "core" / "d.py").write_text("from . import a\n", encoding="utf-8")
    graph = build_import_graph(pkg)
    assert "libreevolve.fictional_x" in graph["libreevolve.core.a"]
    assert "libreevolve.fictional_y" in graph["libreevolve.core.b"]
    assert "libreevolve.fictional_z" in graph["libreevolve.core.c"]
    assert "libreevolve.fictional_x" in reachable(graph, {"libreevolve.core.d"})


def test_runtime_imports_load_no_fictional_module():
    """A fresh interpreter importing every runtime root loads no fictional module."""
    graph = build_import_graph(PACKAGE_ROOT)
    roots = sorted(_runtime_roots(graph) - {"libreevolve.__main__"})
    code = (
        "import importlib, json, sys, warnings\n"
        "failed = {}\n"
        f"for name in {roots!r}:\n"
        "    try:\n"
        "        importlib.import_module(name)\n"
        "    except ImportError as exc:\n"
        "        failed[name] = type(exc).__name__\n"
        "loaded = sorted(m for m in sys.modules if m.startswith('libreevolve.fictional_'))\n"
        "print(json.dumps({'loaded': loaded, 'failed': failed}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=300, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["loaded"] == []
    # Optional provider SDKs may be absent; core modules must import cleanly.
    core_failures = [name for name in result["failed"] if not name.startswith("libreevolve.llm.")]
    assert core_failures == []


# --------------------------------------------------------------------------
# Deprecation of the legacy modules


@pytest.mark.parametrize("module", FICTIONAL_MODULES)
def test_fictional_module_warns_on_import_and_points_to_replacements(module):
    code = (
        "import importlib, json, warnings\n"
        "with warnings.catch_warnings(record=True) as caught:\n"
        "    warnings.simplefilter('always')\n"
        f"    importlib.import_module({module!r})\n"
        "print(json.dumps([[w.category.__name__, str(w.message)] for w in caught]))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=60, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    caught = json.loads(proc.stdout.strip().splitlines()[-1])
    deprecations = [message for category, message in caught if category == "DeprecationWarning"]
    assert len(deprecations) == 1
    message = deprecations[0]
    assert module in message and "deprecated" in message
    assert "libreevolve.core." in message


@pytest.mark.parametrize("module", FICTIONAL_MODULES)
def test_fictional_module_stays_importable(module):
    import importlib

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        loaded = importlib.import_module(module)
    assert loaded.__doc__ and "deprecated" in loaded.__doc__


# --------------------------------------------------------------------------
# Inert-stub heuristic


def _is_trivial_body(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    body = list(fn.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
            and isinstance(body[0].value.value, str):
        body = body[1:]
    for stmt in body:
        if isinstance(stmt, ast.Pass):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) \
                and stmt.value.value is Ellipsis:
            continue
        if isinstance(stmt, ast.Raise) and stmt.exc is not None:
            exc = stmt.exc.func if isinstance(stmt.exc, ast.Call) else stmt.exc
            if isinstance(exc, ast.Name) and exc.id == "NotImplementedError":
                continue
        return False
    return True


def has_callable_behaviour(source: str) -> bool:
    tree = ast.parse(source)
    functions: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.append(node)
        elif isinstance(node, ast.ClassDef):
            functions += [b for b in node.body if isinstance(b, (ast.FunctionDef, ast.AsyncFunctionDef))]
    return any(not _is_trivial_body(fn) for fn in functions)


def _behaviour_modules() -> dict[str, Path]:
    modules = {}
    for package in BEHAVIOUR_PACKAGES:
        for path in sorted((PACKAGE_ROOT / package).rglob("*.py")):
            if path.name != "__init__.py" and "__pycache__" not in path.parts:
                modules[_module_name(path, PACKAGE_ROOT)] = path
    return modules


def _inert_modules() -> set[str]:
    return {
        name for name, path in _behaviour_modules().items()
        if not has_callable_behaviour(path.read_text(encoding="utf-8"))
    }


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("X = 1\nY = {'a': 2}\n", False),
        ("from dataclasses import dataclass\n@dataclass\nclass R:\n    a: int\n", False),
        ("import enum\nclass E(enum.Enum):\n    A = 'a'\n", False),
        ("class P:\n    def f(self):\n        '''doc'''\n        ...\n", False),
        ("class P:\n    def f(self):\n        raise NotImplementedError('later')\n", False),
        ("def todo():\n    pass\n", False),
        ("def f(x):\n    return x + 1\n", True),
        ("from dataclasses import dataclass\n@dataclass\nclass R:\n    a: int\n"
         "    def __post_init__(self):\n        if self.a < 0:\n            raise ValueError\n", True),
    ],
)
def test_heuristic_classifies_examples(source, expected):
    assert has_callable_behaviour(source) is expected


def test_behaviour_packages_have_no_unreviewed_inert_stubs():
    unreviewed = sorted(_inert_modules() - set(PURE_SCHEMA_ALLOWLIST))
    assert not unreviewed, (
        "modules with only constants, plain dataclasses or empty stubs: "
        f"{unreviewed}. Add executable behaviour, or add a reviewed entry to "
        "PURE_SCHEMA_ALLOWLIST with the reason it is a legitimate pure schema."
    )


def test_allowlist_entries_are_current_and_justified(import_graph):
    modules = _behaviour_modules()
    inert = _inert_modules()
    test_sources = "\n".join(
        path.read_text(encoding="utf-8") for path in sorted((REPO_ROOT / "tests").rglob("*.py"))
        if path.resolve() != Path(__file__).resolve()
    )
    for name, reason in PURE_SCHEMA_ALLOWLIST.items():
        assert name in modules, f"allowlisted module no longer exists: {name}"
        assert name in inert, f"allowlisted module now has behaviour; remove the entry: {name}"
        assert isinstance(reason, str) and len(reason.split()) >= 5, f"allowlist reason too thin: {name}"
        importers = [mod for mod, deps in import_graph.items() if name in deps]
        assert importers or name in test_sources, f"allowlisted module has no consumer: {name}"
