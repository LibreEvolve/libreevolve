"""Order independence of the shipped workspace_math validator, offline."""

from __future__ import annotations

import importlib.util
import itertools
import json
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

EXAMPLE = (Path(__file__).resolve().parents[2] / "libreevolve" / "problems"
           / "examples" / "workspace_math")
SEED = EXAMPLE / "initial_programs" / "baseline"
ASSET = Path("assets/offset.bin")
CONFIG = Path("data/config.json")


def _load_validator():
    spec = importlib.util.spec_from_file_location("workspace_math_order_validator", EXAMPLE / "validate.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def workspaces(tmp_path):
    roots = {}
    for name in ("seed", "rewrite", "broken_import", "changed_asset"):
        root = tmp_path / name
        shutil.copytree(SEED, root)
        roots[name] = root

    helper = roots["rewrite"] / "pkg/helpers.py"
    text = helper.read_text(encoding="utf-8")
    old = 'return int(config["base"]) + int(config["asset_offset"])'
    assert old in text
    helper.write_text(text.replace(old, 'return sum((int(config["base"]), int(config["asset_offset"])))'), encoding="utf-8")
    (roots["broken_import"] / "pkg/__init__.py").write_text(
        'raise ImportError("deliberately broken package")\n', encoding="utf-8"
    )
    (roots["changed_asset"] / ASSET).write_bytes(b"changed binary resource\x00\n")
    return roots


@pytest.fixture
def sentinel_imports(monkeypatch):
    # Restore the complete candidate module namespace even if an assertion fails.
    saved = {name: module for name, module in sys.modules.items()
             if name in {"main", "pkg"} or name.startswith("pkg.")}
    monkeypatch.setattr(sys, "path", sys.path.copy())
    sentinels = {name: types.ModuleType(name) for name in ("main", "pkg", "pkg.helpers")}
    sentinels["pkg"].__path__ = []
    sentinels["pkg"].helpers = sentinels["pkg.helpers"]
    for name, module in sentinels.items():
        sys.modules[name] = module
    try:
        yield sentinels
    finally:
        for name in list(sys.modules):
            if name in {"main", "pkg"} or name.startswith("pkg."):
                del sys.modules[name]
        sys.modules.update(saved)


def _isolated_baseline(root):
    # Each baseline has a fresh interpreter and the same shipped validator.
    script = """
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location('validator', sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
print(json.dumps([module.check_workspace(sys.argv[2]), module.evaluate('', sys.argv[2])]))
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", script, str(EXAMPLE / "validate.py"), str(root)],
        check=True, capture_output=True, text=True,
    )
    return json.loads(result.stdout)


def test_verdicts_and_import_state_are_independent_of_previous_workspace(workspaces, sentinel_imports):
    validator = _load_validator()
    baselines = {name: _isolated_baseline(root) for name, root in workspaces.items()}
    valid = [None, {"score": 1.0, "is_valid": True}]
    invalid = {"score": 0.0, "is_valid": False}
    assert baselines == {
        "seed": valid,
        "rewrite": valid,
        "broken_import": ["real_import_failed", invalid],
        "changed_asset": ["resource_changed", invalid],
    }
    original_path = sys.path[:]
    resources = {
        (name, rel): (root / rel).read_bytes()
        for name, root in workspaces.items() for rel in (ASSET, CONFIG)
    }
    shipped = {rel: (SEED / rel).read_bytes() for rel in (ASSET, CONFIG)}

    def assert_restored():
        assert sys.path == original_path
        for name, sentinel in sentinel_imports.items():
            assert sys.modules.get(name) is sentinel

    # Every ordered pair occurs, including repeated candidates. Alternate the
    # two APIs so both are checked after success and both types of failure.
    for first, second in itertools.product(workspaces, repeat=2):
        for name in (first, second):
            root = workspaces[name]
            assert validator.check_workspace(root) == baselines[name][0], (first, second, name)
            assert_restored()
            assert validator.evaluate("", str(root)) == baselines[name][1], (first, second, name)
            assert_restored()
            for (owner, rel), content in resources.items():
                assert (workspaces[owner] / rel).read_bytes() == content
            for rel, content in shipped.items():
                assert (SEED / rel).read_bytes() == content
