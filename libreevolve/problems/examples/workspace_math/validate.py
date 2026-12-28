"""Validator for the multi-file ``workspace_math`` example.

The candidate is a workspace, not one file: ``main.py`` imports
``pkg.helpers.base_value()``, which reads the text resource
``data/config.json`` and the binary resource ``assets/offset.bin``.

``evaluate`` scores 1.0 only when, in this order:

1. every declared file is present, including the package initializer
   ``pkg/__init__.py``;
2. the JSON resource holds its declared values with strict types (a JSON
   ``true`` is not the integer 1) and the binary asset is byte-identical to
   the shipped bytes;
3. the workspace imports as delivered: a fresh real ``import pkg`` (running
   the candidate's initializer), ``import pkg.helpers`` and ``import main``
   succeed, and the real ``solve()`` returns the int 42; and
4. ``solve()`` really depends on ``pkg.helpers.base_value()``: with the helper
   replaced by one that returns ``base + 1``, ``solve()`` must return 43.

:func:`check_workspace` returns the first failed check as one of
:data:`REJECTION_REASONS`, or ``None``; ``evaluate`` reports only numeric
metrics. ``reference_cases`` / ``reference_score`` let the output checks run
under the independent reference verifier, which calls ``solve(case)`` in a
separate process and scores the JSON outputs without importing the candidate.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import sys
import types
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

EXPECTED_CONFIG = {"label": "workspace_math", "base": 40, "asset_offset": 1}
EXPECTED_ASSET = b"\xffLESTATIC\n"
EXPECTED_ANSWER = 42
REFERENCE_CASES = ("default", "repeat")
REQUIRED_FILES = (
    "main.py",
    "pkg/__init__.py",
    "pkg/helpers.py",
    "data/config.json",
    "assets/offset.bin",
)

MISSING_FILE = "missing_file"
RESOURCE_CHANGED = "resource_changed"
REAL_IMPORT_FAILED = "real_import_failed"
WRONG_ANSWER = "wrong_answer"
HELPER_DEPENDENCY_MISSING = "helper_dependency_missing"
REJECTION_REASONS = frozenset(
    {
        MISSING_FILE,
        RESOURCE_CHANGED,
        REAL_IMPORT_FAILED,
        WRONG_ANSWER,
        HELPER_DEPENDENCY_MISSING,
    }
)


def _is_candidate_module(name: str) -> bool:
    return name in {"main", "pkg"} or name.startswith("pkg.")


@contextmanager
def _isolated_candidate_imports(workspace: Path) -> Iterator[None]:
    """Import candidate modules fresh from ``workspace`` and restore afterwards."""
    saved = {name: mod for name, mod in sys.modules.items() if _is_candidate_module(name)}
    for name in saved:
        del sys.modules[name]
    entry = str(workspace)
    sys.path.insert(0, entry)
    importlib.invalidate_caches()
    try:
        yield
    finally:
        for name in [name for name in sys.modules if _is_candidate_module(name)]:
            del sys.modules[name]
        sys.modules.update(saved)
        try:
            sys.path.remove(entry)
        except ValueError:
            pass
        importlib.invalidate_caches()


def _module_file_is(module: types.ModuleType, expected: Path) -> bool:
    location = getattr(module, "__file__", None)
    if not isinstance(location, str):
        return False
    return Path(location).resolve() == expected.resolve()


def _real_import_solve(workspace: Path) -> tuple[object, object]:
    """Run the workspace exactly as delivered: real package, helpers and main.

    Returns ``(base_value(), solve())``. Raises if any module fails to import
    or resolves outside the workspace.
    """
    with _isolated_candidate_imports(workspace):
        pkg = importlib.import_module("pkg")
        if not _module_file_is(pkg, workspace / "pkg" / "__init__.py"):
            raise ImportError("pkg did not resolve to the workspace package")
        helpers = importlib.import_module("pkg.helpers")
        if not _module_file_is(helpers, workspace / "pkg" / "helpers.py"):
            raise ImportError("pkg.helpers did not resolve to the workspace module")
        main = importlib.import_module("main")
        if not _module_file_is(main, workspace / "main.py"):
            raise ImportError("main did not resolve to the workspace module")
        solve = getattr(main, "solve", None)
        if not callable(solve):
            raise ImportError("main.py must expose solve()")
        return helpers.base_value(), solve()


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject repeated decoded member names in every JSON object."""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON member name")
        result[key] = value
    return result


def resources_intact(workspace: Path) -> bool:
    """True when the declared JSON and binary resources are unchanged.

    Values are compared with their exact types, so ``true`` never stands in
    for ``1`` and ``40.0`` never stands in for ``40``.
    """
    config_path = workspace / "data" / "config.json"
    asset_path = workspace / "assets" / "offset.bin"
    try:
        config = json.loads(
            config_path.read_text(encoding="utf-8"), object_pairs_hook=_unique_json_object
        )
        asset = asset_path.read_bytes()
    except (OSError, ValueError, RecursionError):
        return False
    if not isinstance(config, dict) or set(config) != set(EXPECTED_CONFIG):
        return False
    for key, expected in EXPECTED_CONFIG.items():
        value = config[key]
        if type(value) is not type(expected) or value != expected:
            return False
    return asset == EXPECTED_ASSET


def check_workspace(workspace_path: str | Path) -> str | None:
    """Return the first failed check as a :data:`REJECTION_REASONS` code."""
    workspace = Path(workspace_path)
    if not all((workspace / rel).is_file() for rel in REQUIRED_FILES):
        return MISSING_FILE
    if not resources_intact(workspace):
        return RESOURCE_CHANGED
    # The delivered package must work before any substitution happens.
    try:
        base, result = _real_import_solve(workspace)
    except BaseException as exc:  # includes candidate SystemExit
        if isinstance(exc, KeyboardInterrupt):
            raise
        return REAL_IMPORT_FAILED
    if type(base) is not int or type(result) is not int or result != EXPECTED_ANSWER:
        return WRONG_ANSWER
    try:
        perturbed = _run_main_with_helper(workspace / "main.py", workspace, base + 1)
    except BaseException as exc:
        if isinstance(exc, KeyboardInterrupt):
            raise
        return HELPER_DEPENDENCY_MISSING
    if type(perturbed) is not int or perturbed != EXPECTED_ANSWER + 1:
        return HELPER_DEPENDENCY_MISSING
    return None


def evaluate(code: str, workspace_path: str) -> dict:
    del code  # the workspace on disk is authoritative
    if check_workspace(workspace_path) is not None:
        return _invalid()
    return {"score": 1.0, "is_valid": True}


def _invalid() -> dict:
    return {"score": 0.0, "is_valid": False}


def _run_main_with_helper(main_path: Path, workspace: Path, helper_value):
    """Import ``main.py`` with ``pkg.helpers.base_value`` pinned to a value.

    Used only for the dependency guard, after the real import has passed.
    """
    fake_pkg = types.ModuleType("pkg")
    fake_pkg.__path__ = [str(workspace / "pkg")]
    fake_helpers = types.ModuleType("pkg.helpers")
    fake_helpers.base_value = lambda: helper_value
    fake_pkg.helpers = fake_helpers
    sentinel = object()
    previous_pkg = sys.modules.get("pkg", sentinel)
    previous_helpers = sys.modules.get("pkg.helpers", sentinel)
    sys.modules["pkg"] = fake_pkg
    sys.modules["pkg.helpers"] = fake_helpers

    inserted = False
    if str(workspace) not in sys.path:
        sys.path.insert(0, str(workspace))
        inserted = True
    try:
        spec = importlib.util.spec_from_file_location("candidate_main", main_path)
        if spec is None or spec.loader is None:
            raise ValueError("main.py is not importable")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        solve = getattr(module, "solve", None)
        if not callable(solve):
            raise ValueError("main.py must expose solve()")
        return solve()
    finally:
        if previous_helpers is sentinel:
            sys.modules.pop("pkg.helpers", None)
        else:
            sys.modules["pkg.helpers"] = previous_helpers
        if previous_pkg is sentinel:
            sys.modules.pop("pkg", None)
        else:
            sys.modules["pkg"] = previous_pkg
        if inserted:
            try:
                sys.path.remove(str(workspace))
            except ValueError:
                pass


def reference_cases(root: str) -> list:
    """Reference-bundle phase 1: one ``solve(case)`` call per case label."""
    del root
    return list(REFERENCE_CASES)


def reference_score(root: str, cases: list, outputs: list) -> dict:
    """Reference-bundle phase 2: every output must be the int answer."""
    del root
    if (
        cases != list(REFERENCE_CASES)
        or type(outputs) is not list
        or len(outputs) != len(cases)
    ):
        return {"is_valid": False, "score": 0.0, "passed": 0}
    passed = sum(1 for value in outputs if type(value) is int and value == EXPECTED_ANSWER)
    ok = passed == len(cases)
    return {"is_valid": ok, "score": 1.0 if ok else 0.0, "passed": passed}
