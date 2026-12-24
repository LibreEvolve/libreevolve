"""Validator for the multi-file ``workspace_math`` example.

The candidate is a workspace, not one file: ``main.py`` imports
``pkg.helpers.base_value()``, which reads the text resource
``data/config.json`` and the binary resource ``assets/offset.bin``.

``evaluate`` scores 1.0 only when:

* every declared file is present, the JSON resource still has its declared
  values and the binary asset is byte-identical to the shipped bytes;
* ``solve()`` returns the int 42; and
* ``solve()`` really depends on ``pkg.helpers.base_value()``: with the helper
  replaced by one that returns ``base + 1``, ``solve()`` must return 43.

``reference_cases`` / ``reference_score`` let the same checks on the output
run under the independent reference verifier, which calls ``solve(case)`` in a
separate process and scores the JSON outputs without importing the candidate.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

EXPECTED_CONFIG = {"label": "workspace_math", "base": 40, "asset_offset": 1}
EXPECTED_ASSET = b"\xffLESTATIC\n"
EXPECTED_ANSWER = 42
REFERENCE_CASES = ("default", "repeat")


def _invalid() -> dict:
    return {"score": 0.0, "is_valid": False}


def _load_helper_base_value(helper_path: Path):
    spec = importlib.util.spec_from_file_location(
        "candidate_pkg_helpers_contract",
        helper_path,
    )
    if spec is None or spec.loader is None:
        raise ValueError("pkg/helpers.py is not importable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    base_value = getattr(module, "base_value", None)
    if not callable(base_value):
        raise ValueError("pkg/helpers.py must expose base_value()")
    return base_value()


def _run_main_with_helper(main_path: Path, workspace: Path, helper_value):
    """Import ``main.py`` with ``pkg.helpers.base_value`` pinned to a value."""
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


def resources_intact(workspace: Path) -> bool:
    """True when the declared JSON and binary resources are unchanged."""
    config_path = workspace / "data" / "config.json"
    asset_path = workspace / "assets" / "offset.bin"
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
        asset = asset_path.read_bytes()
    except (OSError, ValueError):
        return False
    return config == EXPECTED_CONFIG and asset == EXPECTED_ASSET


def evaluate(code: str, workspace_path: str) -> dict:
    del code  # the workspace on disk is authoritative
    workspace = Path(workspace_path)
    main_path = workspace / "main.py"
    helper_path = workspace / "pkg" / "helpers.py"
    if not (main_path.is_file() and helper_path.is_file()):
        return _invalid()
    if not resources_intact(workspace):
        return _invalid()
    try:
        base = _load_helper_base_value(helper_path)
        if type(base) is not int:
            return _invalid()
        result = _run_main_with_helper(main_path, workspace, base)
        perturbed = _run_main_with_helper(main_path, workspace, base + 1)
    except Exception:
        return _invalid()

    ok = (
        type(result) is int
        and type(perturbed) is int
        and result == EXPECTED_ANSWER
        and perturbed == EXPECTED_ANSWER + 1
    )
    return {"score": 1.0 if ok else 0.0, "is_valid": ok}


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
