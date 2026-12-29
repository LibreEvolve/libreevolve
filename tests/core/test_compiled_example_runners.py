"""Offline coverage for the bundled C++ and Rust candidate_runner examples."""

from __future__ import annotations

import importlib.util
import copy
import hashlib
import subprocess
import os
from pathlib import Path
import shutil
import sys

import pytest
import yaml

from libreevolve.core.evaluator import _validator_env
from libreevolve.core.candidate_runner import (
    CandidateRunnerExecutor,
    ProcessOutcome,
    normalize_build_systems,
    normalize_language_runners,
)
from libreevolve.problems.loader import load_problem

EXAMPLES = Path(__file__).resolve().parents[2] / "libreevolve" / "problems" / "examples"


def _example(language: str, examples: Path = EXAMPLES):
    root = examples / f"candidate_runner_{language}"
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


def config_allowlist(problem):
    return yaml.safe_load((problem.problem_dir / "config.yaml").read_text(encoding="utf-8")).get("validator_env_allowlist", [])


def _run(executor, problem, stage, root, env=None):
    workspace = problem.initial_workspaces[0]
    return executor.execute(
        workspace,
        stage,
        root,
        timeout_sec=20,
        env=_validator_env(config_allowlist(problem) if env is None else env),
    )


@pytest.fixture(params=["cpp", "rust"])
def injected_run(request, tmp_path, monkeypatch):
    language = request.param
    _, problem, config, stage, validator = _example(language)
    calls = []
    monkeypatch.setenv("COMPILED_EXAMPLE_SENTINEL", "private-value")
    monkeypatch.setenv("RUSTUP_HOME", str(tmp_path / "rustup"))
    monkeypatch.setenv("RUSTUP_TOOLCHAIN", "stable")

    compiler = "g++" if language == "cpp" else "rustc"
    compiler_path = tmp_path / compiler
    compiler_path.write_bytes(b"fake compiler")

    def fake_process(argv, cwd, timeout_sec, env):
        calls.append((tuple(argv), env.copy()))
        if argv[-1] == "--version":
            return ProcessOutcome(0, "local fake compiler 1\n", "")
        if argv[0] == str(compiler_path):
            if "-o" in argv:
                (cwd / argv[argv.index("-o") + 1]).write_bytes(b"fake executable")
            return ProcessOutcome(0, "", "")
        return ProcessOutcome(0, "42\n", "")

    executor = _executor(
        config, fake_process,
        lambda name, **kwargs: str(compiler_path) if name == compiler else None,
    )
    success = _run(executor, problem, stage, tmp_path / f"{language}-success")
    return language, validator, success.to_dict(), calls


@pytest.mark.parametrize("language", ["cpp", "rust"])
def test_compiled_example_rejects_build_failure(tmp_path, language):
    _, problem, config, stage, validator = _example(language)
    compiler = "g++" if language == "cpp" else "rustc"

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


def test_compiled_example_scores_injected_success_and_rejects_malformed_records(injected_run):
    _, validator, record, _ = injected_run
    assert record["status"] == "completed"
    assert record["runner"]["stdout"] == "42\n"
    assert validator.evaluate("", "", {"candidate_runner": record}) == {
        "score": 1.0,
        "is_valid": True,
    }

    for section in ("execution", "build", "runner"):
        original = record if section == "execution" else record[section]
        wrong_version = original["schema"].removesuffix(".v1") + ".v2"
        wrong_kind = record["runner"]["schema"] if section == "execution" else record["schema"]
        for schema in (None, wrong_version, wrong_kind):
            malformed = copy.deepcopy(record)
            target = malformed if section == "execution" else malformed[section]
            if schema is None:
                del target["schema"]
            else:
                target["schema"] = schema
            assert validator.evaluate("", "", {"candidate_runner": malformed}) == {
                "score": 0.0,
                "is_valid": False,
            }, (section, schema)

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

    contradictions = [
        ("runner", {**record["runner"], "spawn_error": "failed"}),
        ("failure_reason", "candidate_runner_run_failed"),
        ("build", {**record["build"], "returncode": 2}),
        ("build", {**record["build"], "timed_out": True}),
        ("build", {**record["build"], "spawn_error": "failed"}),
        ("toolchain", {**record["toolchain"], "selected": {}}),
        ("toolchain", {**record["toolchain"], "selected": {**record["toolchain"]["selected"], "candidate": ""}}),
        ("dependency_locks", [{**record["dependency_locks"][0], "expected_sha256": "0" * 64, "actual_sha256": "0" * 64}]),
    ]
    for key, value in contradictions:
        malformed = copy.deepcopy(record)
        malformed[key] = value
        assert validator.evaluate("", "", {"candidate_runner": malformed})["is_valid"] is False


@pytest.mark.parametrize("detail", ["build failed", ""])
def test_completed_run_rejects_failure_detail(injected_run, detail):
    _, validator, record, _ = injected_run
    record["failure_detail"] = detail
    assert validator.evaluate("", "", {"candidate_runner": record}) == {
        "score": 0.0, "is_valid": False,
    }


@pytest.mark.parametrize(("section", "field"), [
    ("execution", "failure_reason"),
    ("build", "spawn_error"),
    ("runner", "spawn_error"),
])
def test_completed_run_requires_null_failure_fields(injected_run, section, field):
    _, validator, record, _ = injected_run
    target = record if section == "execution" else record[section]
    assert target[field] is None
    del target[field]
    assert validator.evaluate("", "", {"candidate_runner": record}) == {
        "score": 0.0, "is_valid": False,
    }


@pytest.mark.parametrize("section", ["build", "runner"])
@pytest.mark.parametrize("template", [None, ["echo", "42"]], ids=["missing", "mismatch"])
def test_completed_run_requires_configured_command(injected_run, section, template):
    _, validator, record, _ = injected_run
    if template is None:
        del record[section]["command_template"]
    else:
        record[section]["command_template"] = template
    assert validator.evaluate("", "", {"candidate_runner": record}) == {
        "score": 0.0, "is_valid": False,
    }


def test_missing_rustup_toolchain_fails_offline(tmp_path, monkeypatch):
    _, problem, config, stage, validator = _example("rust")
    monkeypatch.setenv("RUSTUP_TOOLCHAIN", "missing")
    monkeypatch.setenv("RUSTUP_AUTO_INSTALL", "1")

    def rustup_proxy(argv, cwd, timeout_sec, env):
        assert argv[-1] == "--version"
        assert env["RUSTUP_TOOLCHAIN"] == "missing"
        assert env.get("RUSTUP_AUTO_INSTALL") == "0"
        return ProcessOutcome(1, "", "toolchain is not installed")

    executor = _executor(config, rustup_proxy,
                         lambda name, **kwargs: sys.executable if name == "rustc" else None)
    record = _run(executor, problem, stage, tmp_path / "missing").to_dict()
    assert record["failure_reason"] == "candidate_runner_toolchain_unavailable"
    assert record["toolchain"]["attempts"][0]["status"] == "probe_failed"
    assert record["build"] is None and record["runner"] is None
    assert validator.evaluate("", "", {"candidate_runner": record}) == {
        "score": 0.0, "is_valid": False,
    }


def test_rustup_uses_nonstandard_home_when_rustup_home_unset(tmp_path, monkeypatch):
    _, problem, config, stage, validator = _example("rust")
    custom_home = tmp_path / "custom-home"
    toolchain = custom_home / ".rustup" / "toolchains" / "stable"
    toolchain.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(custom_home))
    monkeypatch.delenv("RUSTUP_HOME", raising=False)
    monkeypatch.delenv("RUSTUP_TOOLCHAIN", raising=False)
    calls = []
    compiler_path = tmp_path / "rustc"
    compiler_path.write_bytes(b"fake compiler")

    def rustup_proxy(argv, cwd, timeout_sec, env):
        calls.append((argv, env.copy()))
        if argv[0] == str(compiler_path):
            home = env.get("HOME", "")
            if not home or not (Path(home) / ".rustup" / "toolchains" / "stable").is_dir():
                return ProcessOutcome(1, "", "rustup toolchain not found")
            if argv[-1] == "--version":
                return ProcessOutcome(0, "rustc fake 1\n", "")
            (cwd / argv[argv.index("-o") + 1]).write_bytes(b"fake executable")
            return ProcessOutcome(0, "", "")
        return ProcessOutcome(0, "42\n", "")

    executor = _executor(config, rustup_proxy,
                         lambda name, **kwargs: str(compiler_path) if name == "rustc" else None)
    record = _run(executor, problem, stage, tmp_path / "run").to_dict()
    assert validator.evaluate("", "", {"candidate_runner": record})["is_valid"]
    assert len(calls) == 3
    for _, env in calls[:2]:
        assert env["HOME"] == str(custom_home)
        assert "RUSTUP_HOME" not in env


@pytest.mark.parametrize("change", [
    None, {"path": "other"}, {"sha256": "z" * 64}, {"sha256": None},
    {"bytes": 0}, {"bytes": True}, {"bytes": -1}, {"bytes": "10"},
])
def test_completed_run_requires_executable_artifact(injected_run, change):
    _, validator, record, _ = injected_run
    if change is None:
        record["artifacts"] = []
    else:
        record["artifacts"][0].update(change)
    assert validator.evaluate("", "", {"candidate_runner": record}) == {
        "score": 0.0, "is_valid": False,
    }


def test_completed_run_requires_configured_compiler(injected_run):
    language, validator, record, _ = injected_run
    selected = record["toolchain"]["selected"]
    selected["candidate"] = "rustc" if language == "cpp" else "g++"
    selected["executable_basename"] = selected["candidate"]
    assert validator.evaluate("", "", {"candidate_runner": record}) == {
        "score": 0.0, "is_valid": False,
    }


def test_first_compiler_requires_empty_attempts(injected_run):
    _, validator, record, _ = injected_run
    toolchain = record["toolchain"]
    assert toolchain.pop("attempts") == []
    invalid = {"score": 0.0, "is_valid": False}
    assert validator.evaluate("", "", {"candidate_runner": record}) == invalid
    failed = {"candidate": toolchain["selected"]["candidate"], "status": "not_found"}
    for attempts in (None, {}, [failed]):
        toolchain["attempts"] = attempts
        assert validator.evaluate("", "", {"candidate_runner": record}) == invalid, attempts


@pytest.mark.parametrize("injected_run", ["cpp"], indirect=True)
def test_cpp_fallback_requires_one_failed_gpp_attempt(injected_run):
    _, validator, record, _ = injected_run
    toolchain = record["toolchain"]
    toolchain["selected"].update(candidate="c++", executable_basename="c++")
    missing = {"candidate": "g++", "status": "not_found"}
    probe = {"candidate": "g++", "status": "probe_failed", "returncode": 1, "timed_out": False}
    invalid = {"score": 0.0, "is_valid": False}
    del toolchain["attempts"]
    assert validator.evaluate("", "", {"candidate_runner": record}) == invalid
    for attempts in (
        [], None, missing, [None], [missing, missing],
        [{**missing, "candidate": "c++"}], [{**missing, "status": "unknown"}],
        [{**missing, "returncode": 0}], [{**missing, "status": "probe_failed"}],
        [{**probe, "candidate": "rustc"}], [{**probe, "returncode": 0}],
        [{**probe, "returncode": True}], [{**probe, "returncode": "1"}],
        [{**probe, "timed_out": 0}], [{**probe, "spawn_error": "error"}],
        [{k: v for k, v in probe.items() if k != "returncode"}],
        [{k: v for k, v in probe.items() if k != "timed_out"}],
    ):
        toolchain["attempts"] = attempts
        assert validator.evaluate("", "", {"candidate_runner": record}) == invalid, attempts


def test_compiled_example_filters_environment(injected_run, tmp_path):
    language, _, _, calls = injected_run
    assert len(calls) == 3
    assert calls[0][0][-1] == "--version"
    assert "-o" in calls[1][0]
    for _, env in calls:
        assert "COMPILED_EXAMPLE_SENTINEL" not in env
    if language == "rust":
        for _, env in calls[:2]:
            assert env["RUSTUP_HOME"] == str(tmp_path / "rustup")
            assert env["RUSTUP_TOOLCHAIN"] == "stable"
            assert env.get("RUSTUP_AUTO_INSTALL") == "0"


def _check_host_result(record, validator):
    if record["failure_reason"] == "candidate_runner_toolchain_unavailable":
        pytest.skip("no usable configured host compiler")
    assert record["status"] == "completed", record["failure_detail"]
    assert validator.evaluate("", "", {"candidate_runner": record})["is_valid"] is True
    assert record["runner"]["stdout"].strip() == "36"


@pytest.mark.parametrize("language", ["cpp", "rust"])
def test_compiled_example_host_toolchain_builds_seed_when_available(tmp_path, language):
    _, problem, config, stage, validator = _example(language)
    executor = _executor(config, None, shutil.which)
    # The executor tries every configured candidate and probes each offline.
    record = _run(executor, problem, stage, tmp_path / f"real-{language}").to_dict()
    _check_host_result(record, validator)


@pytest.mark.parametrize("reason", ["candidate_runner_build_failed", "candidate_runner_run_failed", "candidate_runner_toolchain_mismatch"])
def test_host_check_does_not_skip_other_failures(reason):
    record = {"status": "failed", "failure_reason": reason, "failure_detail": reason}
    with pytest.raises(AssertionError, match=reason):
        _check_host_result(record, None)


def test_host_check_skips_unavailable_toolchain():
    record = {"status": "failed", "failure_reason": "candidate_runner_toolchain_unavailable"}
    with pytest.raises(pytest.skip.Exception):
        _check_host_result(record, None)


@pytest.mark.parametrize("probe_failure", [
    None,
    ProcessOutcome(1, "", "probe failed"),
    ProcessOutcome(None, "", "", spawn_error="cannot start"),
    ProcessOutcome(None, "", "", timed_out=True),
    ProcessOutcome(-9, "", "", timed_out=True),
], ids=["not-found", "nonzero", "spawn-error", "timeout", "killed"])
def test_cpp_uses_second_compiler_candidate(tmp_path, monkeypatch, probe_failure):
    _, problem, config, stage, validator = _example("cpp")
    compiler = tmp_path / "c++"
    compiler.write_bytes(b"fake compiler")

    def which(name, **kwargs):
        if name == "g++" and probe_failure is not None:
            return str(tmp_path / "g++")
        return str(compiler) if name == "c++" else None

    def process(argv, cwd, timeout_sec, env):
        if argv[0] == str(tmp_path / "g++"):
            assert argv[-1] == "--version"
            return probe_failure
        if argv[-1] == "--version":
            return ProcessOutcome(0, "fake c++\n", "")
        if argv[0] == str(compiler):
            (cwd / "program.exe").write_bytes(b"fake executable")
            return ProcessOutcome(0, "", "")
        return ProcessOutcome(0, "36\n", "")

    executor = _executor(config, process, which)
    record = _run(executor, problem, stage, tmp_path / "fallback").to_dict()
    assert record["toolchain"]["selected"]["candidate"] == "c++"
    attempt = {"candidate": "g++", "status": "not_found"}
    if probe_failure is not None:
        attempt.update(status="probe_failed", returncode=probe_failure.returncode,
                       timed_out=probe_failure.timed_out)
    assert record["toolchain"]["attempts"] == [attempt]
    _check_host_result(record, validator)
    original_executor = _executor
    monkeypatch.setattr(shutil, "which", which)
    monkeypatch.setattr(sys.modules[__name__], "_executor", lambda config, runner, which: original_executor(config, process, which))
    test_compiled_example_host_toolchain_builds_seed_when_available(tmp_path / "host", "cpp")


def test_host_test_skips_present_but_unusable_rustup(tmp_path, monkeypatch):
    compiler = tmp_path / "rustc"
    compiler.write_bytes(b"rustup proxy")

    def probe(argv, cwd, timeout_sec, env):
        return ProcessOutcome(1, "", "toolchain is not installed")

    original_executor = _executor
    monkeypatch.setattr(shutil, "which", lambda name, **kwargs: str(compiler) if name == "rustc" else None)
    monkeypatch.setattr(sys.modules[__name__], "_executor", lambda config, runner, which: original_executor(config, probe, which))
    with pytest.raises(pytest.skip.Exception):
        test_compiled_example_host_toolchain_builds_seed_when_available(tmp_path / "host", "rust")


def test_compiler_basename_must_match_candidate(injected_run):
    language, validator, record, _ = injected_run
    selected = record["toolchain"]["selected"]
    compiler = selected["candidate"]
    for basename in (compiler, compiler + ".exe", compiler + ".EXE"):
        selected["executable_basename"] = basename
        assert validator.evaluate("", "", {"candidate_runner": record})["is_valid"]
    for basename in ("rustc" if language == "cpp" else "g++", compiler + "-other", "../" + compiler):
        selected["executable_basename"] = basename
        assert not validator.evaluate("", "", {"candidate_runner": record})["is_valid"]


@pytest.mark.parametrize("language", ["cpp", "rust"])
@pytest.mark.parametrize("crlf", [False, True], ids=["checkout", "crlf"])
def test_public_lock_pin_matches_seed_and_secret_scan_pragma(language, crlf, tmp_path):
    examples = EXAMPLES
    if crlf:
        examples = tmp_path
        name = f"candidate_runner_{language}"
        shutil.copytree(EXAMPLES / name, examples / name)
        lock = examples / name / "initial_programs/seed_1/toolchain.lock"
        lock.write_text(lock.read_text(encoding="utf-8"), encoding="utf-8", newline="\r\n")

    root, problem, config, _, validator = _example(language, examples)
    lock_text = problem.initial_workspaces[0].files["toolchain.lock"]
    assert isinstance(lock_text, str)
    digest = hashlib.sha256(lock_text.encode("utf-8")).hexdigest()
    assert config["candidate_build_systems"][0]["dependency_lock_sha256"]["toolchain.lock"] == digest
    assert validator._LOCK_SHA256 == digest
    assert any(digest in line and "# pragma: allowlist secret" in line
               for line in (root / "config.yaml").read_text().splitlines())


def _wheel_install_command(wheel: Path, target: Path) -> list[str]:
    return [
        sys.executable, "-m", "pip", "install", "--no-deps",
        "--no-index", "--disable-pip-version-check",
        "--target", str(target), str(wheel),
    ]


def test_wheel_install_disables_index_and_version_check(tmp_path):
    command = _wheel_install_command(tmp_path / "example.whl", tmp_path / "installed")
    assert {"--no-deps", "--no-index", "--disable-pip-version-check"} <= set(command)


def test_wheel_installs_complete_compiled_examples_and_discovers_them(tmp_path):
    root = EXAMPLES.parents[2]
    dist = tmp_path / "dist"
    subprocess.run([sys.executable, "-m", "build", "--wheel", "--no-isolation", "--outdir", str(dist), str(root)], check=True, capture_output=True)
    target = tmp_path / "installed"
    subprocess.run(_wheel_install_command(next(dist.glob("*.whl")), target), check=True, capture_output=True)
    installed = target / "libreevolve/problems/examples"
    for language in ("cpp", "rust"):
        source = EXAMPLES / f"candidate_runner_{language}"
        for path in source.rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts:
                assert (installed / source.name / path.relative_to(source)).read_bytes() == path.read_bytes()
    env = dict(os.environ, PYTHONPATH=str(target))
    subprocess.run([sys.executable, "-c", "from libreevolve.cli_benchmarks import registered_problems; from libreevolve.problems.loader import load_problem; from pathlib import Path; import libreevolve; names = registered_problems(); root = Path(libreevolve.__file__).parent / 'problems' / 'examples'; assert {'candidate_runner_cpp', 'candidate_runner_rust'} <= set(names); [load_problem(root / name) for name in ('candidate_runner_cpp', 'candidate_runner_rust')]"], cwd=tmp_path, env=env, check=True, capture_output=True)
