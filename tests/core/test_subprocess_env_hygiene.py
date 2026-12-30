"""Offline checks for validator and reference process environments."""

import json

import pytest

from libreevolve import alpha_report
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.config import Config, ConfigError
from libreevolve.core import evaluator, evaluator_subprocess
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.core.reference_verifier import pin_reference_bundle, run_reference_verification
from libreevolve.problems.loader import Problem


HOOKS = (
    "LD_PRELOAD", "LD_AUDIT", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES",
    "DYLD_LIBRARY_PATH", "DYLD_FRAMEWORK_PATH",
    "DYLD_FALLBACK_LIBRARY_PATH", "DYLD_FALLBACK_FRAMEWORK_PATH",
    "DYLD_VERSIONED_LIBRARY_PATH", "DYLD_VERSIONED_FRAMEWORK_PATH",
    "DYLD_IMAGE_SUFFIX", "DYLD_ROOT_PATH",
    "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONBREAKPOINT",
    "PYTHONINSPECT", "PYTHONWARNINGS", "PYTHON_PRESITE",
    "PYTHONPLATLIBDIR", "PYTHONPYCACHEPREFIX", "PYTHONEXECUTABLE", "__PYVENV_LAUNCHER__",
)


@pytest.mark.parametrize("name", HOOKS)
@pytest.mark.parametrize("variant", [str.upper, str.lower, str.title])
def test_validator_allowlist_rejects_hooks(name, variant):
    with pytest.raises(ConfigError, match="validator_env_allowlist") as exc:
        Config(validator_env_allowlist=[variant(name)])
    assert "sensitive-value" not in str(exc.value)


def test_builder_scrubs_hooks_and_forces_flags(monkeypatch):
    for name in HOOKS:
        monkeypatch.setenv(name.title(), "sensitive-value")
    for name in ("PYTHONNOUSERSITE", "PYTHONDONTWRITEBYTECODE"):
        monkeypatch.setenv(name.lower(), "0")
    monkeypatch.setenv("BENCHMARK_DATA_DIR", "sensitive-value")
    env = evaluator._validator_env([*(name.title() for name in HOOKS),
                                    "pythonnousersite", "pythondontwritebytecode",
                                    "BENCHMARK_DATA_DIR"])
    assert not {key.upper() for key in env} & set(HOOKS)
    for name in ("PYTHONNOUSERSITE", "PYTHONDONTWRITEBYTECODE"):
        assert [(key, value) for key, value in env.items() if key.upper() == name] == [(name, "1")]
    assert env["BENCHMARK_DATA_DIR"] == "sensitive-value"
    assert env["PYTHONIOENCODING"] == "utf-8" and env["PYTHONUTF8"] == "1"
    assert "sensitive-value" not in json.dumps(evaluator._validator_env_metadata(env, ["BENCHMARK_DATA_DIR"]))


def test_real_validator_sees_hygiene_flags(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONNOUSERSITE", "0")
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "0")
    monkeypatch.setenv("BENCHMARK_DATA_DIR", "private-value")
    monkeypatch.setenv("PYTHONBREAKPOINT", "0")
    monkeypatch.setenv("PythonBreakpoint", "0")
    monkeypatch.setenv("VALIDATOR_EXTRA_DEFAULT", "default-value")
    validator = tmp_path / "validate.py"
    validator.write_text(
        "import os, sys\n"
        "def evaluate(c):\n"
        "    ok = (os.environ.get('PYTHONNOUSERSITE') == '1' and "
        "os.environ.get('PYTHONDONTWRITEBYTECODE') == '1' and "
        "all(key.upper() != 'PYTHONBREAKPOINT' for key in os.environ) and "
        "sys.flags.no_user_site == 1 and sys.dont_write_bytecode and "
        "os.environ.get('BENCHMARK_DATA_DIR') == 'private-value' and "
        "os.environ.get('VALIDATOR_EXTRA_DEFAULT') == 'default-value')\n"
        "    return {'score': float(ok), 'is_valid': ok}\n", encoding="utf-8")
    problem = Problem(name="t", task_description="t", metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
                      primary_metric="score", primary_bounds=(0.0, 1.0), validate_path=validator,
                      initial_programs=[], problem_dir=tmp_path)
    cascade = CascadeEvaluator(
        problem,
        validator_env_allowlist=["PYTHONNOUSERSITE", "PYTHONDONTWRITEBYTECODE", "BENCHMARK_DATA_DIR"],
    )
    # Defaults reach the builder without passing through allowlist validation.
    monkeypatch.setattr(
        evaluator_subprocess, "_DEFAULT_VALIDATOR_ENV_NAMES",
        (*evaluator_subprocess._DEFAULT_VALIDATOR_ENV_NAMES,
         "PYTHONBREAKPOINT", "PythonBreakpoint", "VALIDATOR_EXTRA_DEFAULT"),
    )
    result = cascade.evaluate("x=1", None)
    assert result == 1.0
    assert "private-value" not in json.dumps(result.metadata)


def test_alpha_worker_suppresses_bytecode():
    validator = (
        b"import sys\n"
        b"def evaluate(code):\n"
        b"    return {'quality': 1.0, 'is_valid': sys.dont_write_bytecode}\n"
    )
    result = alpha_report._verify(b"x = 1", validator, "evaluate")
    assert result["status"] == "completed"
    assert result["correctness"] is True


def test_reference_launch_uses_clean_environment(tmp_path, monkeypatch):
    root = tmp_path / "reference"
    root.mkdir()
    (root / "verify.py").write_text(
        "def reference_cases(root): return [2]\n"
        "def reference_score(root, cases, outputs): return {'score': float(outputs == [4]), 'is_valid': outputs == [4]}\n",
        encoding="utf-8")
    monkeypatch.setenv("lD_pReLoAd", "private-value")
    monkeypatch.setenv("PYTHONNOUSERSITE", "0")
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "0")
    monkeypatch.setenv("BENCHMARK_DATA_DIR", "private-value")
    launches = []
    original = evaluator._run_validator_process

    def capture(*args, **kwargs):
        launches.append((args[0], kwargs["env"].copy()))
        return original(*args, **kwargs)

    monkeypatch.setattr(evaluator, "_run_validator_process", capture)
    result = run_reference_verification(
        CandidateWorkspace(files={"main.py": "def solve(x): return x*x\n"}, primary_file="main.py"),
        pin_reference_bundle(root), env_allowlist=["lD_pReLoAd", "PYTHONNOUSERSITE", "PYTHONDONTWRITEBYTECODE", "BENCHMARK_DATA_DIR"])
    assert result.passed, result.detail
    assert launches
    for command, env in launches:
        assert command[1:3] == ["-I", "-B"]
        assert env["PYTHONNOUSERSITE"] == env["PYTHONDONTWRITEBYTECODE"] == "1"
        assert "LD_PRELOAD" not in {key.upper() for key in env}
        assert env["BENCHMARK_DATA_DIR"] == "private-value"
    assert "private-value" not in json.dumps(result.to_dict())
