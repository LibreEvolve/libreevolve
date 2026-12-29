from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import subprocess
import sys

from click.testing import CliRunner
import pytest

from libreevolve import alpha
from libreevolve.cli import cli
from libreevolve.core.candidate import validate_skeleton_preserved
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.loader import load_problem
from libreevolve.tools import problem_scaffold


def _run_generated_tests(root):
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--rootdir=.", "test_template.py"],
        cwd=root, env=env, check=True, capture_output=True, text=True,
    )


def test_generated_pytest_collection_is_isolated(tmp_path, monkeypatch):
    root = tmp_path / "problem"
    root.mkdir()
    monkeypatch.setenv("PYTHONPATH", "inherited-path")
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(subprocess, "run", run)
    _run_generated_tests(root)
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args == [sys.executable, "-m", "pytest", "-q", "--rootdir=.", "test_template.py"]
    assert kwargs["cwd"] == root
    assert kwargs["check"] is True
    assert "PYTHONPATH" not in kwargs["env"]
    assert kwargs["env"].get("PATH") == os.environ.get("PATH")


@pytest.mark.parametrize(
    ("multi", "dirname"),
    [(False, "single objective problem with spaces"), (True, "multi-objective problem")],
)
def test_generated_problem_offline(tmp_path, monkeypatch, multi, dirname):
    root = tmp_path / dirname
    assert problem_scaffold.create_problem(root, multi_objective=multi) == root
    problem = load_problem(root)
    assert [m["direction"] for m in problem.metrics] == (
        ["maximize", "minimize"] if multi else ["maximize"]
    )
    assert (problem.fitness_aggregation is not None) == multi
    seed = problem.initial_programs[0]
    evaluator = CascadeEvaluator(problem)
    result = evaluator.evaluate(seed, None)
    assert result.is_valid, result.error
    assert result.fitness == 1.0
    broken = seed.replace("return abs(value)", "return 0")
    assert validate_skeleton_preserved(seed, broken, path="seed.py") is None
    assert not evaluator.evaluate(broken, None).is_valid
    assert validate_skeleton_preserved(seed, seed.replace('"""Seed', '"""Changed'), path="seed.py").startswith("skeleton_violation:")
    assert "1 passed" in _run_generated_tests(root).stdout

    def fail_if_provider_setup(_backends):
        pytest.fail("offline doctor must not perform local provider setup")

    monkeypatch.setattr(alpha, "_local_provider_setup", fail_if_provider_setup)
    generated_files = (
        "task_description.txt", "metrics.yaml", "validate.py",
        "initial_programs/seed.py", "config.yaml", "test_template.py",
    )
    original_bytes = {
        name: (root / name).read_bytes() for name in generated_files
    }
    runner = CliRunner()

    def invoke_doctor(path):
        return runner.invoke(cli, ["doctor", str(path), "--offline"])

    success_lines = (
        "Task and evaluator contract: passed (local subprocess).",
        "Credential checks: skipped (offline)",
    )

    def assert_success(path):
        result = invoke_doctor(path)
        assert result.exit_code == 0, result.output
        for line in success_lines:
            assert line in result.output
        return result

    assert_success(root)

    unknown_config = tmp_path / "unknown config key"
    shutil.copytree(root, unknown_config)
    (unknown_config / "config.yaml").write_text("unknown_scaffold_option: true\n", encoding="utf-8")
    result = invoke_doctor(unknown_config)
    assert result.exit_code != 0
    assert success_lines[0] not in result.output

    missing_evaluator = tmp_path / "missing evaluator entry point"
    shutil.copytree(root, missing_evaluator)
    (missing_evaluator / "validate.py").write_text(
        '"""No evaluate entry point."""\n', encoding="utf-8"
    )
    result = invoke_doctor(missing_evaluator)
    assert result.exit_code != 0
    assert success_lines[0] not in result.output

    assert {name: (root / name).read_bytes() for name in generated_files} == original_bytes
    assert_success(root)


@pytest.mark.parametrize("multi", [False, True])
def test_validator_accepts_numpy_scalar_results(tmp_path, multi):
    root = problem_scaffold.create_problem(tmp_path / "problem", multi_objective=multi)
    problem = load_problem(root)
    candidate = problem.initial_programs[0].replace(
        "return abs(value)", "import numpy\n    return numpy.abs(value)"
    )
    result = CascadeEvaluator(problem).evaluate(candidate, None)
    assert result.is_valid is True, result.error
    assert result.fitness == 1.0
    assert result.metrics["accuracy"] == 1.0
    if multi:
        assert result.metrics["error_rate"] == 0.0


@pytest.mark.parametrize("kind", ["file", "directory", "empty", "link"])
def test_refuses_existing_destination(tmp_path, kind):
    target = tmp_path / "problem"
    if kind == "file":
        target.write_text("keep")
    elif kind == "link":
        try:
            target.symlink_to(tmp_path / "missing")
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"symlink creation is unavailable: {exc}")
    else:
        target.mkdir()
        if kind == "directory":
            (target / "keep").write_text("keep")
    with pytest.raises(FileExistsError):
        problem_scaffold.create_problem(target)
    if kind == "file":
        assert target.read_text() == "keep"
    elif kind == "directory":
        assert (target / "keep").read_text() == "keep"
    elif kind == "link":
        assert target.is_symlink()
    else:
        assert list(target.iterdir()) == []


@pytest.mark.parametrize("error", [OSError, NotImplementedError])
def test_unavailable_symlink_skips_only_link_case(tmp_path, monkeypatch, error):
    def fail(*args, **kwargs):
        raise error("unavailable")

    monkeypatch.setattr(Path, "symlink_to", fail)
    with pytest.raises(pytest.skip.Exception, match="symlink creation is unavailable"):
        test_refuses_existing_destination(tmp_path, "link")
    test_refuses_existing_destination(tmp_path, "file")


@pytest.mark.parametrize("multi", [False, True])
@pytest.mark.parametrize("failing_value", [-7, 9])
def test_validator_scores_other_cases_after_exception(tmp_path, multi, failing_value):
    root = problem_scaffold.create_problem(tmp_path / "problem", multi_objective=multi)
    namespace = {}
    exec((root / "validate.py").read_text(encoding="utf-8"), namespace)
    candidate = f"def solve(value):\n    if value == {failing_value}:\n        raise ValueError()\n    return abs(value)\n"
    result = namespace["evaluate"](candidate)
    assert result["is_valid"] is False
    assert result["accuracy"] == 0.8
    if multi:
        assert result["error_rate"] == 0.2


def test_validator_scores_loading_failure(tmp_path):
    root = problem_scaffold.create_problem(tmp_path / "problem", multi_objective=True)
    namespace = {}
    exec((root / "validate.py").read_text(encoding="utf-8"), namespace)
    assert namespace["evaluate"]("raise ValueError()") == {
        "is_valid": False, "accuracy": 0.0, "error_rate": 1.0
    }


def test_validation_failure_does_not_publish(tmp_path, monkeypatch):
    target = tmp_path / "problem"
    sentinel = tmp_path / "keep"
    sentinel.write_text("unchanged")
    def fail(_):
        raise ValueError("invalid template")
    monkeypatch.setattr(problem_scaffold, "load_problem", fail)
    with pytest.raises(ValueError, match="invalid template"):
        problem_scaffold.create_problem(target)
    assert not target.exists()
    assert sentinel.read_text() == "unchanged"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["keep"]


def test_concurrent_generators_do_not_overwrite(tmp_path):
    target = tmp_path / "problem"
    def generate(_):
        try:
            problem_scaffold.create_problem(target)
            return "created"
        except FileExistsError:
            return "exists"
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(generate, range(2))) == ["created", "exists"]
    assert load_problem(target).initial_programs


def test_publication_failure_cleans_created_files(tmp_path, monkeypatch):
    from pathlib import Path

    target = tmp_path / "problem"
    original_open = Path.open

    def fail_on_metrics(path, *args, **kwargs):
        if path == target / "metrics.yaml":
            raise OSError("write failed")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_on_metrics)
    with pytest.raises(OSError, match="write failed"):
        problem_scaffold.create_problem(target)
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []
