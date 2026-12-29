"""Offline coverage for the bundled C++ and Rust candidate_runner examples."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import shutil
import sys

import pytest
import yaml

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.candidate_runner import (
    CandidateRunnerExecutor,
    ProcessOutcome,
    normalize_build_systems,
    normalize_language_runners,
)
from libreevolve.problems.loader import load_problem

EXAMPLES = Path(__file__).resolve().parents[2] / "libreevolve" / "problems" / "examples"


def _example(language: str):
    root = EXAMPLES / f"candidate_runner_{language}"
    config = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8"))
    problem = load_problem(root)
    stage = config["eval_stages"][0]
    validator_spec = importlib.util.spec_from_file_location(
        f"{root.name}_validator", root / "validate.py"
    )
    assert validator_spec is not None and validator_spec.loader is not None
    validator = importlib.util.module_from_spec(validator_spec)
    validator_spec.loader.exec_module(validator)
    return root, problem, config, stage, validator


def _executor(config, process_runner, which):
    kwargs = {} if process_runner is None else {"host_process_runner": process_runner}
    return CandidateRunnerExecutor(
        normalize_language_runners(config["candidate_language_runners"]),
        normalize_build_systems(config["candidate_build_systems"]),
        which=which,
        **kwargs,
    )


def _run(executor, problem, stage, root, env=None):
    workspace = problem.initial_workspaces[0]
    return executor.execute(
        workspace,
        stage,
        root,
        timeout_sec=20,
        env=dict(os.environ if env is None else env),
    )


@pytest.mark.parametrize("language", ["cpp", "rust"])
def test_compiled_example_config_pipeline_scores_injected_success_and_rejects_build_failure(
    tmp_path, language
):
    _, problem, config, stage, validator = _example(language)
    calls = []

    def fake_process(argv, cwd, timeout_sec, env):
        calls.append(tuple(argv))
        if argv[-1] == "--version":
            return ProcessOutcome(0, "local fake compiler 1\n", "")
        if argv[0] == sys.executable:
            if "-o" in argv:
                (cwd / argv[argv.index("-o") + 1]).write_bytes(b"fake executable")
            return ProcessOutcome(0, "", "")
        return ProcessOutcome(0, "42\n", "")

    compiler = "g++" if language == "cpp" else "rustc"
    executor = _executor(
        config, fake_process,
        lambda name, **kwargs: sys.executable if name == compiler else None,
    )
    success = _run(executor, problem, stage, tmp_path / f"{language}-success")
    record = success.to_dict()
    assert record["status"] == "completed"
    assert record["runner"]["stdout"] == "42\n"
    assert validator.evaluate("", "", {"candidate_runner": record}) == {
        "score": 1.0,
        "is_valid": True,
    }

    def failing_process(argv, cwd, timeout_sec, env):
        if argv[-1] == "--version":
            return ProcessOutcome(0, "local fake compiler 1\n", "")
        if argv[0] == sys.executable:
            return ProcessOutcome(2, "", "structured compiler diagnostic")
        raise AssertionError("runner must not start after a failed build")

    failed_executor = _executor(
        config, failing_process,
        lambda name, **kwargs: sys.executable if name == compiler else None,
    )
    failure = _run(failed_executor, problem, stage, tmp_path / f"{language}-failure")
    failed_record = failure.to_dict()
    assert failed_record["failure_reason"] == "candidate_runner_build_failed"
    assert failed_record["build"]["returncode"] == 2
    assert validator.evaluate("", "", {"candidate_runner": failed_record}) == {
        "score": 0.0,
        "is_valid": False,
    }

    malformed = dict(record)
    malformed["status"] = "failed"
    assert validator.evaluate("", "", {"candidate_runner": malformed})["is_valid"] is False
    bad_lock = dict(record)
    bad_lock["dependency_locks"] = [{
        **record["dependency_locks"][0],
        "actual_sha256": "0" * 64,
    }]
    assert validator.evaluate("", "", {"candidate_runner": bad_lock})["is_valid"] is False
    non_integer = dict(record)
    non_integer["runner"] = {**record["runner"], "stdout": "42.0\n"}
    assert validator.evaluate("", "", {"candidate_runner": non_integer})["is_valid"] is False
    assert calls


@pytest.mark.parametrize(
    ("language", "compiler"), [("cpp", "g++"), ("rust", "rustc")]
)
def test_compiled_example_host_toolchain_builds_seed_when_available(tmp_path, language, compiler):
    if shutil.which(compiler) is None:
        pytest.skip(f"{compiler} is not installed")
    _, problem, config, stage, validator = _example(language)
    executor = _executor(config, None, shutil.which)
    # CandidateRunnerExecutor's default is the real owned host process runner.
    result = _run(executor, problem, stage, tmp_path / f"real-{language}")
    record = result.to_dict()
    assert record["status"] == "completed", record["failure_detail"]
    assert validator.evaluate("", "", {"candidate_runner": record})["is_valid"] is True
    assert record["runner"]["stdout"].strip() == "36"
