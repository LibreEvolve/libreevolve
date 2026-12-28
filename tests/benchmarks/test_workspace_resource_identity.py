"""Resource identity must be checked before candidate package imports."""

import importlib.util
import json
import shutil
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

EXAMPLE = Path(__file__).resolve().parents[2] / "libreevolve/problems/examples/workspace_math"
SPEC = importlib.util.spec_from_file_location("workspace_resource_validator", EXAMPLE / "validate.py")
assert SPEC is not None and SPEC.loader is not None
validator = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(validator)


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "workspace"
    shutil.copytree(EXAMPLE / "initial_programs/baseline", root)
    return root


@pytest.mark.parametrize(
    "config",
    [
        '{"label":"workspace_math","base":41,"base":40,"asset_offset":1}',
        '{"label":"workspace_math","base":40,"base":41,"asset_offset":1}',
        r'{"label":"workspace_math","base":41,"\u0062ase":40,"asset_offset":1}',
        '{"label":"workspace_math","base":40,"base":40,"asset_offset":1}',
        '{"label":"workspace_math","base":40,"asset_offset":true}',
        '{"label":"workspace_math","base":40.0,"asset_offset":1}',
    ],
    ids=["changed-first", "changed-last", "escaped-name", "identical", "bool", "float"],
)
def test_rejects_invalid_config_before_import(workspace, config):
    (workspace / "data/config.json").write_text(config, encoding="utf-8")
    with patch.object(validator, "_real_import_solve") as import_solve:
        assert validator.check_workspace(workspace) == validator.RESOURCE_CHANGED
        assert validator.evaluate("", str(workspace)) == {"score": 0.0, "is_valid": False}
        import_solve.assert_not_called()


def test_accepts_reformatted_config(workspace):
    (workspace / "data/config.json").write_text(
        ' \n { "asset_offset" : 1, "base" : 40, "label" : "workspace_math" } \n',
        encoding="utf-8",
    )
    assert validator.check_workspace(workspace) is None
    assert validator.evaluate("", str(workspace)) == {"score": 1.0, "is_valid": True}


def test_excessive_nesting_is_invalid_before_import(workspace):
    depth = sys.getrecursionlimit() * 4 + 10000
    config = '{"base":' + '[' * depth + '0' + ']' * depth + '}'
    with pytest.raises(RecursionError):
        json.loads(config)
    (workspace / "data/config.json").write_text(config, encoding="utf-8")
    with patch.object(validator, "_real_import_solve") as import_solve:
        assert validator.check_workspace(workspace) == validator.RESOURCE_CHANGED
        assert validator.evaluate("", str(workspace)) == {"score": 0.0, "is_valid": False}
        import_solve.assert_not_called()
