from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from libreevolve.core.provenance import runtime_environment_provenance


def _runtime(tmp_path: Path, compiler):
    compiler_result = (
        {"side_effect": compiler}
        if isinstance(compiler, BaseException)
        else {"return_value": compiler}
    )
    with (
        patch("libreevolve.core.provenance.platform.python_compiler", **compiler_result),
        patch("libreevolve.core.provenance.platform.python_version", return_value="3.12.3"),
        patch("libreevolve.core.provenance.platform.python_implementation", return_value="CPython"),
        patch("libreevolve.core.provenance.platform.system", return_value="TestOS"),
        patch("libreevolve.core.provenance.platform.release", return_value="1"),
        patch("libreevolve.core.provenance.platform.machine", return_value="test-machine"),
        patch("libreevolve.core.provenance.platform.platform", return_value="TestOS-1-test-machine"),
        patch("libreevolve.core.provenance._installed_package_snapshot", return_value={}),
        patch("libreevolve.core.provenance._pip_freeze_snapshot", return_value={}),
        patch("libreevolve.core.provenance._pip_config_snapshot", return_value={}),
        patch("libreevolve.core.provenance._lockfile_provenance", return_value={}),
        patch("libreevolve.core.provenance._numerical_runtime_provenance", return_value={}),
        patch("libreevolve.core.provenance._llm_provider_sdk_provenance", return_value={}),
        patch("libreevolve.core.provenance._accelerator_runtime_provenance", return_value={}),
    ):
        return runtime_environment_provenance(tmp_path)


def test_python_compiler_is_recorded_and_json_serializable(tmp_path):
    record = _runtime(tmp_path, "GCC 13.2.0")
    assert record["python"]["compiler"] == "GCC 13.2.0"
    json.dumps(record)


def test_python_compiler_unavailable_when_empty_or_fails(tmp_path):
    assert _runtime(tmp_path, "")["python"]["compiler"] == "unavailable"
    record = _runtime(tmp_path, OSError())
    assert record["python"]["compiler"] == "unavailable"
    json.dumps(record)


def test_python_compiler_is_bounded_and_redacted(tmp_path):
    record = _runtime(tmp_path, "GCC token=secret-value\u202e " + "x" * 2000)
    compiler = record["python"]["compiler"]
    assert len(compiler) <= 240
    assert compiler.endswith("...<truncated>")
    assert "secret-value" not in compiler
    assert "\u202e" not in compiler
    json.dumps(record)
