"""Malformed completed runner records must never earn a score."""

import copy
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from libreevolve.core.evaluator import _RUNNER, _validator_env


EXAMPLES = Path(__file__).resolve().parents[2] / "libreevolve/problems/examples"
IMAGE = (
    "docker.io/library/python@sha256:"
    "6d43704baacd1bfbe7c295d7f13079d5d8104ed33568873133f8fc69980419df"  # pragma: allowlist secret
)


@pytest.fixture(params=["candidate_runner_c", "candidate_runner_python_oci"])
def example(request):
    name = request.param
    spec = importlib.util.spec_from_file_location(name, EXAMPLES / name / "validate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    oci = name.endswith("oci")
    record = {
        "status": "completed",
        "language_runner": "python_oci" if oci else "c",
        "build_system": "python_bytecode_oci" if oci else "c_compiler",
        "execution_environment": (
            {"type": "oci_container_v1", "image": IMAGE, "network": "none", "pull_policy": "never"}
            if oci else {"type": "host_subprocess_v1"}
        ),
        "toolchain": {"selected": {}},
        "dependency_locks": [{"path": "toolchain.lock", "status": "match",
                              "expected_sha256": "a" * 64, "actual_sha256": "a" * 64}],
        "runner": {"returncode": 0, "timed_out": False, "stdout_truncated": False,
                   "stdout": "42\n"},
    }
    return module, record


def test_completed_record_passes(example):
    validator, record = example
    assert validator.evaluate("", "", {"candidate_runner": record}) == {
        "score": 1.0, "is_valid": True,
    }


@pytest.mark.parametrize("copied", [False, True], ids=["checkout", "copy"])
def test_scorer_ignores_workspace_libreevolve_module(example, tmp_path, copied):
    validator, record = example
    entrypoint = Path(validator.__file__)
    if copied:
        problem = tmp_path / "renamed_problem"
        problem.mkdir()
        entrypoint = shutil.copyfile(entrypoint, problem / "validate.py")
    workspace = tmp_path / "candidate"
    workspace.mkdir()
    primary = workspace / ("solution.c" if record["language_runner"] == "c" else "solution.py")
    primary.write_text("", encoding="utf-8")
    (workspace / "libreevolve.py").write_text(
        "from pathlib import Path\nPath('imported').touch()\n", encoding="utf-8"
    )
    result = _run_scorer(tmp_path, entrypoint, primary, record)
    assert not (workspace / "imported").exists()
    assert result == {"ok": True, "result": {"score": 1.0, "is_valid": True}}


def test_custom_scorer_imports_workspace_libreevolve_module(example, tmp_path):
    validator, record = example
    # Even a custom problem with the same directory name owns its imports.
    problem = tmp_path / Path(validator.__file__).parent.name
    problem.mkdir()
    entrypoint = problem / "validate.py"
    entrypoint.write_text(
        "from libreevolve import score\n"
        "def evaluate(code, workspace, stage):\n"
        "    return {'score': score(), 'is_valid': True}\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "candidate"
    workspace.mkdir()
    primary = workspace / "solution.py"
    primary.write_text("", encoding="utf-8")
    (workspace / "libreevolve.py").write_text("def score(): return 0.75\n", encoding="utf-8")

    result = _run_scorer(tmp_path, entrypoint, primary, record)
    assert result == {"ok": True, "result": {"score": 0.75, "is_valid": True}}


def _run_scorer(tmp_path, entrypoint, primary, record):
    workspace = primary.parent
    runner = tmp_path / "runner.py"
    runner.write_text(_RUNNER, encoding="utf-8")
    stage = tmp_path / "stage.json"
    stage.write_text(json.dumps({"candidate_runner": record}), encoding="utf-8")
    result = tmp_path / "result.json"

    process = subprocess.run(
        [sys.executable, runner, entrypoint, primary, workspace, stage, result,
         entrypoint.parent, "[]"],
        cwd=workspace, env=_validator_env([]), capture_output=True, text=True, timeout=30,
    )
    assert process.returncode == 0, process.stderr
    return json.loads(result.read_text(encoding="utf-8"))


@pytest.mark.parametrize("paths", [
    ("deps/other.lock", "deps\\other.lock"),
    ("deps\\other.lock", "deps/other.lock"),
    ("deps/caf\u00e9.lock", "deps/cafe\u0301.lock"),
])
def test_duplicate_normalized_lock_paths_are_invalid(example, paths):
    validator, record = example
    lock = record["dependency_locks"][0]
    record["dependency_locks"].extend(dict(lock, path=path) for path in paths)
    assert validator.evaluate("", "", {"candidate_runner": record}) == {
        "score": 0.0, "is_valid": False,
    }


@pytest.mark.parametrize("path", [
    "./toolchain.lock", "deps//other.lock", "/other.lock", "deps/other.lock/",
    "deps/./other.lock", "deps/../other.lock", "../other.lock",
    "toolchain.lock.", "toolchain.lock ", "deps./other.lock", "deps /other.lock",
    " deps/other.lock", "C:/other.lock", "aux.lock", "deps/.hidden.lock",
    "__pycache__/other.lock", "deps/other?.lock", "deps/other\x00.lock",
    "deps/other\u200b.lock", "deps/\uff41.lock", "a" * 256, "deps/" * 205 + "other.lock",
])
def test_noncanonical_lock_components_are_invalid(example, path):
    validator, record = example
    lock = record["dependency_locks"][0]
    record["dependency_locks"].append(dict(lock, path=path))
    assert validator.evaluate("", "", {"candidate_runner": record}) == {
        "score": 0.0, "is_valid": False,
    }


@pytest.mark.parametrize(("path", "value"), [
    (("candidate_runner",), []),
    (("candidate_runner",), "bad"),
    (("runner",), []),
    (("runner",), "bad"),
    (("toolchain",), []),
    (("toolchain",), "bad"),
    (("toolchain", "selected"), []),
    (("execution_environment",), []),
    (("execution_environment",), "bad"),
    (("runner", "stdout"), 42),
    (("runner", "stdout"), None),
    (("runner", "returncode"), False),
    (("runner", "returncode"), 0.0),
    (("runner", "timed_out"), 0),
    (("runner", "stdout_truncated"), 0),
    (("dependency_locks",), {}),
    (("dependency_locks",), "bad"),
    (("dependency_locks",), [None]),
    (("dependency_locks", 0, "path"), ["toolchain.lock"]),
    (("dependency_locks", 0, "status"), "mismatch"),
    (("dependency_locks", 0, "expected_sha256"), "b" * 64),
    (("dependency_locks", 0, "actual_sha256"), "b" * 64),
    (("dependency_locks", 0, "actual_sha256"), None),
    (("dependency_locks", 0, "expected_sha256"), "bad"),
    (("dependency_locks",), [
        {"path": "toolchain.lock", "status": "match", "expected_sha256": "a" * 64,
         "actual_sha256": "a" * 64},
        {"path": "toolchain.lock", "status": "match", "expected_sha256": "a" * 64,
         "actual_sha256": "a" * 64},
    ]),
])
def test_malformed_record_is_invalid(example, path, value):
    validator, record = example
    stage = {"candidate_runner": copy.deepcopy(record)}
    target = stage if path[0] == "candidate_runner" else stage["candidate_runner"]
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    assert validator.evaluate("", "", stage) == {"score": 0.0, "is_valid": False}


@pytest.mark.parametrize("stage", [None, [], "bad"])
def test_malformed_stage_is_invalid(example, stage):
    validator, _ = example
    assert validator.evaluate("", "", stage) == {"score": 0.0, "is_valid": False}
