"""Offline tests for the full ``run`` / ``show`` / ``resume`` / export CLI surface (#254).

A fictional problem, a scripted fake LLM and the real local validator
subprocess. Sockets are blocked and no provider client is built: every LLM
call is answered by ``tests.core.test_loop._FakeLLM``. Runs are interrupted by
an exception raised from the fake LLM at a chosen call, never by timing.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
import socket

from click.testing import CliRunner
import pytest
import yaml

import libreevolve.cli as cli_module
import libreevolve.core.loop as loop_module
import libreevolve.llm.ensemble as ensemble_module
from libreevolve.cli import (
    EXIT_RESUME_REFUSED,
    INSPIRATION_STRATEGY_CHOICES,
    MUTATION_MODE_CHOICES,
    PARENT_SELECTION_STRATEGY_CHOICES,
    cli,
)
from libreevolve.core.best_artifacts import (
    BestArtifactExportError,
    BestArtifactExportStatusError,
    require_completed_best_artifact_export,
)
from libreevolve.core.config import Config, ConfigError
from libreevolve.plugins.base import PluginBase
from tests.core.test_loop import TO_2, TO_3, TO_4, _FakeLLM

LOOPBACK = "http://127.0.0.1:11434"
RESPONSES = [TO_3, TO_4, TO_2, TO_3, TO_4, TO_2, TO_3, TO_4]


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("network access is forbidden in offline CLI tests")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


class _Scripted(_FakeLLM):
    """Answers call ``n`` with ``RESPONSES[n]``; raises ``interrupt`` at ``interrupt_at``."""

    def __init__(self, *, interrupt_at=None, interrupt=KeyboardInterrupt):
        super().__init__(RESPONSES)
        self.interrupt_at = interrupt_at
        self.interrupt = interrupt

    def generate(self, prompt, role="mutation"):
        if self.interrupt_at is not None and len(self.prompts) == self.interrupt_at:
            raise self.interrupt(f"interrupted at call {self.interrupt_at}")
        return super().generate(prompt, role)


@pytest.fixture
def fake_llm(monkeypatch):
    """Route every LLM build (CLI preflight and evolve) to one scripted fake."""

    holder: dict = {"llm": _Scripted()}

    def build(_config):
        return holder["llm"]

    monkeypatch.setattr(ensemble_module, "build_llm", build)
    monkeypatch.setattr(loop_module, "build_llm", build)
    return holder


def _problem(tmp_path: Path, **config) -> Path:
    task = tmp_path / "fictional"
    (task / "initial_programs").mkdir(parents=True)
    (task / "task_description.txt").write_text("Improve x (fictional).\n", encoding="utf-8")
    (task / "metrics.yaml").write_text(
        "metrics:\n  - name: score\n    direction: maximize\n    primary: true\n"
        "    bounds: [0.0, 1.0]\n",
        encoding="utf-8",
    )
    (task / "validate.py").write_text(
        "def evaluate(code):\n"
        "    score = (1.0 if 'x=2' in code else 0.6 if 'x=3' in code\n"
        "             else 0.5 if 'x=4' in code else 0.25)\n"
        "    return {'score': score, 'is_valid': True}\n",
        encoding="utf-8",
    )
    (task / "initial_programs" / "seed.py").write_text("x=1\n", encoding="utf-8")
    values = {
        "log_dir": str(tmp_path / "runs"),
        "backends": [{"type": "ollama", "model": "fictional-model", "host": LOOPBACK}],
        "max_generations": 2,
        "proposals_per_generation": 2,
        "mutation_mode": "diff",
        "n_islands": 1,
        "seed": 7,
        "max_evaluations": 100,
        "max_llm_calls": 100,
        "max_llm_provider_attempts": 100,
    }
    values.update(config)
    (task / "config.yaml").write_text(yaml.safe_dump(values, sort_keys=False), encoding="utf-8")
    return task


def _invoke(*args: str):
    # A BaseException that is not SystemExit (the evolve recorder's
    # ``_Captured``) propagates out of CliRunner.invoke.
    return CliRunner().invoke(cli, list(args))


def _tree(path: Path) -> dict[str, bytes]:
    if not path.exists():
        return {}
    return {
        item.relative_to(path).as_posix(): item.read_bytes()
        for item in sorted(path.rglob("*"))
        if item.is_file()
    }


class _Captured(BaseException):
    """Escapes the CLI's ``except Exception`` so the test sees the capture."""


@pytest.fixture
def capture_evolve(monkeypatch):
    """Replace evolve() in the CLI with a recorder; nothing is optimized."""

    seen: dict = {}

    def recorder(problem, config, **kwargs):
        seen["config"] = config
        seen["kwargs"] = kwargs
        raise _Captured()

    monkeypatch.setattr(cli_module, "evolve", recorder)
    return seen


# ------------------------------------------------------------------------ run


NEW_RUN_FLAGS = (
    "--max-evaluator-seconds", "--proposals-per-generation", "--plugins",
    "--backends", "--llm-max-retries", "--llm-max-call-attempts", "--llm-fallback",
    "--llm-max-response-chars", "--llm-call-history-max", "--llm-call-timeout-sec",
    "--max-llm-seconds",
    "--prompt-max-chars", "--prompt-max-estimated-tokens", "--explore-ratio",
    "--parent-selection-strategy", "--inspiration-strategy", "--mutation-mode",
    "--overwrite", "--controller-checkpoint",
)


def test_run_help_lists_full_alphaevolve_options():
    result = _invoke("run", "--help")
    assert result.exit_code == 0, result.output
    for flag in NEW_RUN_FLAGS:
        assert flag in result.output, flag
    assert "py -3.12" not in result.output
    # Preview configs refuse token/dollar caps; no flag may suggest one.
    assert "--max-llm-tokens" not in result.output
    assert "--max-llm-cost" not in result.output


def test_run_flags_reach_the_config_and_evolve(tmp_path, fake_llm, capture_evolve):
    task = _problem(tmp_path)
    with pytest.raises(_Captured):
        _invoke(
        "run", str(task), "--run-name", "flags",
        "--max-evaluator-seconds", "12.5", "--proposals-per-generation", "3",
        "--plugins", "modular", "--llm-max-retries", "2", "--llm-max-call-attempts", "4",
        "--llm-fallback", "--llm-max-response-chars", "5000", "--llm-call-history-max", "9",
        "--llm-call-timeout-sec", "30", "--max-llm-seconds", "60",
        "--prompt-max-chars", "8000", "--prompt-max-estimated-tokens", "2000",
        "--explore-ratio", "0.45", "--parent-selection-strategy", "exploit",
        "--inspiration-strategy", "random", "--mutation-mode", "full",
        "--overwrite", "--controller-checkpoint",
        )
    config = capture_evolve["config"]
    assert config.problem_name == "flags"
    assert config.max_evaluator_seconds == 12.5
    assert config.proposals_per_generation == 3
    assert config.llm_max_retries == 2
    assert config.llm_max_call_attempts == 4
    assert config.llm_fallback is True
    assert config.llm_max_response_chars == 5000
    assert config.llm_call_history_max == 9
    assert config.llm_call_timeout_sec == 30
    assert config.max_llm_seconds == 60
    assert config.prompt_max_chars == 8000
    assert config.prompt_max_estimated_tokens == 2000
    assert config.explore_ratio == 0.45
    assert config.parent_selection_strategy == "exploit"
    assert config.inspiration_strategy == "random"
    assert config.mutation_mode == "full"
    assert config.run_collision_policy == "overwrite"
    kwargs = capture_evolve["kwargs"]
    assert kwargs["controller_checkpoint"] is True
    assert "resume_from" not in kwargs
    assert len(kwargs["plugins"]) == 1
    assert isinstance(kwargs["plugins"][0], PluginBase)


def test_omitted_flags_leave_the_config_byte_identical(tmp_path, fake_llm, capture_evolve):
    task = _problem(tmp_path)
    with pytest.raises(_Captured):
        _invoke("run", str(task), "--run-name", "plain")
    from libreevolve.problems.loader import load_problem

    expected = cli_module._build_config(load_problem(task))
    expected.problem_name = "plain"
    actual = dataclasses.asdict(capture_evolve["config"])
    wanted = dataclasses.asdict(expected)
    # run_id is a fresh per-Config uuid, not a CLI-controlled value.
    actual.pop("run_id")
    wanted.pop("run_id")
    assert actual == wanted
    assert capture_evolve["kwargs"] == {}


def test_no_llm_fallback_flag_disables_a_configured_fallback(tmp_path, fake_llm, capture_evolve):
    task = _problem(tmp_path, llm_fallback=True, llm_max_call_attempts=2)
    with pytest.raises(_Captured):
        _invoke("run", str(task), "--no-llm-fallback")
    assert capture_evolve["config"].llm_fallback is False


@pytest.mark.parametrize(
    ("field", "choices"),
    [
        ("parent_selection_strategy", PARENT_SELECTION_STRATEGY_CHOICES),
        ("inspiration_strategy", INSPIRATION_STRATEGY_CHOICES),
        ("mutation_mode", MUTATION_MODE_CHOICES),
    ],
)
def test_every_cli_choice_is_a_value_config_accepts(field, choices):
    assert choices
    for value in choices:
        Config(**{field: value}).validate()
    with pytest.raises(ConfigError):
        Config(**{field: "not-a-real-choice"}).validate()


@pytest.mark.parametrize(
    "args",
    [
        ("--explore-ratio", "1.5"),
        ("--plugins", "no_such_plugin"),
        ("--plugins", "entry_point"),
        ("--proposals-per-generation", "0"),
    ],
)
def test_invalid_full_options_are_refused_before_any_run_write(tmp_path, fake_llm, args):
    task = _problem(tmp_path)
    result = _invoke("run", str(task), "--run-name", "refused", *args)
    assert result.exit_code != 0
    assert result.exit_code != 130
    assert "Error" in result.output
    assert not (tmp_path / "runs" / "refused").exists()


def test_backends_flag_sets_an_ordered_backend_list(tmp_path, fake_llm, capture_evolve):
    task = _problem(tmp_path)
    with pytest.raises(_Captured):
        _invoke("run", str(task), "--backends", "openai:fictional-a", "--backends", "codex")
    backends = capture_evolve["config"].backends
    assert [item["type"] for item in backends] == ["openai", "codex"]
    assert backends[0]["model"] == "fictional-a"


@pytest.mark.parametrize(
    "extra",
    [("--backend", "ollama:other"), ("--api-key-env", "LIBREEVOLVE_FICTIONAL_ENV")],
)
def test_backends_refuses_single_backend_flags(tmp_path, fake_llm, extra):
    task = _problem(tmp_path)
    result = _invoke("run", str(task), "--run-name", "mixed", "--backends", "ollama:a", *extra)
    assert result.exit_code == 2
    assert "--backends" in result.output
    assert not (tmp_path / "runs" / "mixed").exists()


def test_backends_refuses_secret_looking_text(tmp_path, fake_llm):
    task = _problem(tmp_path)
    secret = "openai:sk-proj-FAKEFAKEFAKEFAKEFAKE0000"  # pragma: allowlist secret
    result = _invoke("run", str(task), "--run-name", "secret", "--backends", secret)
    assert result.exit_code != 0
    assert "FAKEFAKEFAKE" not in result.output
    assert not (tmp_path / "runs" / "secret").exists()


def test_run_end_to_end_with_full_options_writes_best_workspace(tmp_path, fake_llm):
    task = _problem(tmp_path)
    result = _invoke(
        "run", str(task), "--run-name", "e2e", "--explore-ratio", "0.5",
        "--parent-selection-strategy", "mixed", "--mutation-mode", "diff",
        "--max-evaluator-seconds", "120",
    )
    assert result.exit_code == 0, result.output
    run_dir = tmp_path / "runs" / "e2e"
    best = (run_dir / "best_workspace" / "seed.py").read_text(encoding="utf-8")
    assert best in {"x=2\n", "x=3\n"}
    assert "Best workspace saved to:" in result.output
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["runtime"]["best_artifact_export"]["status"] == "completed"


# --------------------------------------------------- BestArtifactExportError


def _manifest(run_dir: Path, runtime: object) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "manifest.json").write_text(json.dumps({"runtime": runtime}), encoding="utf-8")


def test_completed_export_record_is_returned(tmp_path):
    record = {"status": "completed", "paths": {}}
    _manifest(tmp_path / "run", {"best_artifact_export": record})
    assert require_completed_best_artifact_export(tmp_path / "run") == record


@pytest.mark.parametrize(
    ("runtime", "reason"),
    [
        ({}, "export_not_finalized"),
        ({"best_artifact_export": {"status": "pending"}}, "export_not_finalized"),
        ("not-an-object", "export_not_finalized"),
        ({"best_artifact_export": {"status": "failed", "error_type": "PermissionError",
                                   "error": "denied"}}, "export_failed"),
    ],
)
def test_unfinished_or_failed_export_raises_a_typed_error(tmp_path, runtime, reason):
    _manifest(tmp_path / "run", runtime)
    with pytest.raises(BestArtifactExportStatusError) as caught:
        require_completed_best_artifact_export(tmp_path / "run")
    assert caught.value.reason == reason
    assert isinstance(caught.value, BestArtifactExportError)
    record = caught.value.to_manifest_record()
    assert record["reason"] == reason


def test_unreadable_manifest_is_a_typed_export_error(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "manifest.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(BestArtifactExportStatusError) as caught:
        require_completed_best_artifact_export(run_dir)
    assert caught.value.reason == "manifest_unreadable"
    with pytest.raises(BestArtifactExportStatusError) as missing:
        require_completed_best_artifact_export(tmp_path / "absent")
    assert missing.value.reason == "manifest_missing"


def test_export_error_messages_are_redacted(tmp_path):
    secret = "sk-proj-FAKEFAKEFAKEFAKEFAKE0000"  # pragma: allowlist secret
    _manifest(tmp_path / "run", {"best_artifact_export": {"status": "failed", "error": secret}})
    with pytest.raises(BestArtifactExportStatusError) as caught:
        require_completed_best_artifact_export(tmp_path / "run")
    assert "FAKEFAKEFAKE" not in str(caught.value)


@pytest.mark.parametrize(
    ("runtime", "expected"),
    [
        ({"best_artifact_export": {"status": "failed", "error": "disk full"}},
         "Best artifact export failed: disk full"),
        ({}, "Best artifact export was not finalized."),
    ],
)
def test_run_exits_non_zero_on_a_failed_export(tmp_path, fake_llm, monkeypatch, runtime, expected):
    task = _problem(tmp_path)

    class _Best:
        fitness = 1.0
        primary_file = "seed.py"

    def fake_evolve(problem, config, **kwargs):
        _manifest(Path(config.log_dir) / config.problem_name, runtime)
        return _Best()

    monkeypatch.setattr(cli_module, "evolve", fake_evolve)
    result = _invoke("run", str(task), "--run-name", "export-fails")
    assert result.exit_code == 1
    assert expected in result.output
    assert "Best workspace saved to" not in result.output


# ----------------------------------------------------------------------- show


def test_show_json_reports_a_machine_readable_summary(tmp_path, fake_llm):
    task = _problem(tmp_path)
    assert _invoke("run", str(task), "--run-name", "shown").exit_code == 0
    result = _invoke("show", str(tmp_path / "runs" / "shown"), "--json")
    assert result.exit_code == 0, result.output
    summary = json.loads(result.output)
    assert summary["schema"] == "libreevolve.cli_show.v1"
    assert summary["run_status"].startswith("completed")
    assert summary["best"]["fitness"] > 0.25
    assert summary["workspace"]["primary_file"] == "seed.py"
    assert summary["workspace"]["files"] == ["seed.py"]
    assert summary["best_artifact_export"]["status"] == "completed"
    assert "code" not in json.dumps(summary["best"])
    assert summary["source"] is None


def test_show_json_full_source_includes_redacted_source(tmp_path, fake_llm):
    task = _problem(tmp_path)
    assert _invoke("run", str(task), "--run-name", "shown").exit_code == 0
    result = _invoke("show", str(tmp_path / "runs" / "shown"), "--json", "--full-source")
    summary = json.loads(result.output)
    best = tmp_path / "runs" / "shown" / "best_workspace" / "seed.py"
    assert summary["source"] == {"seed.py": best.read_text(encoding="utf-8")}


def test_show_text_output_is_unchanged_by_the_new_options(tmp_path, fake_llm):
    task = _problem(tmp_path)
    assert _invoke("run", str(task), "--run-name", "shown").exit_code == 0
    result = _invoke("show", str(tmp_path / "runs" / "shown"))
    assert result.exit_code == 0, result.output
    assert result.output.startswith("Total programs:")
    assert "--- Best workspace ---" in result.output


# --------------------------------------------------------------------- resume


def _interrupted_run(tmp_path, fake_llm, name="source", *extra):
    task = _problem(tmp_path, max_generations=4)
    fake_llm["llm"] = _Scripted(interrupt_at=4)
    result = _invoke("run", str(task), "--run-name", name, "--controller-checkpoint", *extra)
    assert result.exit_code == 130, result.output
    fake_llm["llm"] = _Scripted()
    return task, tmp_path / "runs" / name


def test_resume_continues_an_interrupted_run_in_a_new_directory(tmp_path, fake_llm):
    task, source = _interrupted_run(tmp_path, fake_llm)
    before = _tree(source)
    result = _invoke("resume", str(source), "--problem", str(task), "--run-name", "resumed")
    assert result.exit_code == 0, result.output
    assert _tree(source) == before
    resumed = tmp_path / "runs" / "resumed"
    runtime = json.loads((resumed / "manifest.json").read_text(encoding="utf-8"))["runtime"]
    assert runtime["status"] == "completed"
    assert runtime["evolve_resume"]["source_run_dir_name"] == "source"
    assert (resumed / "best_workspace" / "seed.py").exists()
    assert "Resuming 'source'" in result.output


def test_resume_refuses_a_completed_run_with_a_typed_code(tmp_path, fake_llm):
    task, source = _interrupted_run(tmp_path, fake_llm)
    assert _invoke(
        "resume", str(source), "--problem", str(task), "--run-name", "resumed"
    ).exit_code == 0
    runs_before = _tree(tmp_path / "runs")
    result = _invoke(
        "resume", str(tmp_path / "runs" / "resumed"), "--problem", str(task),
        "--run-name", "again",
    )
    assert result.exit_code == EXIT_RESUME_REFUSED, result.output
    diagnostic = json.loads(result.stderr.splitlines()[0])
    assert diagnostic["code"] == "source_run_completed"
    assert diagnostic["kind"] == "resume_refused"
    assert _tree(tmp_path / "runs") == runs_before


def test_resume_refuses_a_run_without_a_checkpoint(tmp_path, fake_llm):
    task = _problem(tmp_path)
    assert _invoke("run", str(task), "--run-name", "plain").exit_code == 0
    source = tmp_path / "runs" / "plain"
    runs_before = _tree(tmp_path / "runs")
    result = _invoke("resume", str(source), "--problem", str(task), "--run-name", "next")
    assert result.exit_code == EXIT_RESUME_REFUSED
    assert json.loads(result.stderr.splitlines()[0])["code"] == "missing_checkpoint"
    assert _tree(tmp_path / "runs") == runs_before


def test_resume_refuses_its_own_source_directory(tmp_path, fake_llm):
    task, source = _interrupted_run(tmp_path, fake_llm)
    before = _tree(source)
    result = _invoke("resume", str(source), "--problem", str(task), "--run-name", "source")
    assert result.exit_code == EXIT_RESUME_REFUSED
    assert json.loads(result.stderr.splitlines()[0])["code"] == "resume_same_run_dir"
    assert _tree(source) == before


def test_resume_refuses_a_changed_config_and_leaves_no_new_directory(tmp_path, fake_llm):
    task, source = _interrupted_run(tmp_path, fake_llm)
    result = _invoke(
        "resume", str(source), "--problem", str(task), "--run-name", "changed",
        "--explore-ratio", "0.9",
    )
    assert result.exit_code == EXIT_RESUME_REFUSED, result.output
    assert json.loads(result.stderr.splitlines()[0])["code"] == "fingerprint_mismatch"
    assert not (tmp_path / "runs" / "changed").exists()


def test_resume_requires_problem_and_run_name(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    result = _invoke("resume", str(run_dir))
    assert result.exit_code == 2
    assert "--problem" in result.output


def test_resume_of_a_missing_directory_writes_nothing(tmp_path, fake_llm):
    task = _problem(tmp_path)
    result = _invoke(
        "resume", str(tmp_path / "absent"), "--problem", str(task), "--run-name", "next",
    )
    assert result.exit_code == EXIT_RESUME_REFUSED
    assert not (tmp_path / "absent").exists()
    assert not (tmp_path / "runs").exists()


# ------------------------------------------------------- export/verify-export


def test_export_and_verify_export_round_trip(tmp_path, fake_llm):
    task = _problem(tmp_path)
    assert _invoke("run", str(task), "--run-name", "exp").exit_code == 0
    export_dir = tmp_path / "export"
    exported = _invoke("export", str(tmp_path / "runs" / "exp"), str(export_dir))
    assert exported.exit_code == 0, exported.output
    assert (export_dir / "export_manifest.json").is_file()
    reference = tmp_path / "reference"
    reference.mkdir()
    (reference / "verify.py").write_text(
        "def evaluate(code):\n"
        "    score = 1.0 if 'x=2' in code else 0.0\n"
        "    return {'score': score, 'is_valid': True}\n",
        encoding="utf-8",
    )
    receipt = tmp_path / "receipt.json"
    result = _invoke(
        "verify-export", "--export", str(export_dir), "--problem", str(task),
        "--reference", str(reference), "--entrypoint", "evaluate", "--receipt", str(receipt),
    )
    data = json.loads(receipt.read_text(encoding="utf-8"))
    assert data["schema"] == "libreevolve.export_verification_receipt.v1"
    assert data["verifier_process"]["isolated_mode"] is True
    assert result.exit_code in (0, 1), result.output
    assert (result.exit_code == 0) == (data["status"] == "passed")
    assert data["status"] in result.output


def test_verify_export_fails_on_a_tampered_export(tmp_path, fake_llm):
    task = _problem(tmp_path)
    assert _invoke("run", str(task), "--run-name", "exp").exit_code == 0
    export_dir = tmp_path / "export"
    assert _invoke("export", str(tmp_path / "runs" / "exp"), str(export_dir)).exit_code == 0
    (export_dir / "workspace" / "seed.py").write_text("x=9\n", encoding="utf-8")
    reference = tmp_path / "reference"
    reference.mkdir()
    (reference / "verify.py").write_text(
        "def evaluate(code):\n    return {'score': 1.0, 'is_valid': True}\n", encoding="utf-8"
    )
    receipt = tmp_path / "receipt.json"
    result = _invoke(
        "verify-export", "--export", str(export_dir), "--problem", str(task),
        "--reference", str(reference), "--entrypoint", "evaluate", "--receipt", str(receipt),
    )
    assert result.exit_code == 1
    data = json.loads(receipt.read_text(encoding="utf-8"))
    assert data["status"] == "failed"
    assert data["reason"] == "artifact_digest_mismatch"


def test_verify_export_refuses_an_existing_receipt(tmp_path):
    receipt = tmp_path / "receipt.json"
    receipt.write_text("{}", encoding="utf-8")
    for name in ("export", "problem", "reference"):
        (tmp_path / name).mkdir()
    result = _invoke(
        "verify-export", "--export", str(tmp_path / "export"), "--problem",
        str(tmp_path / "problem"), "--reference", str(tmp_path / "reference"),
        "--entrypoint", "evaluate", "--receipt", str(receipt),
    )
    assert result.exit_code == 2
    assert receipt.read_text(encoding="utf-8") == "{}"


def test_export_refuses_an_unfinished_run_with_a_typed_reason(tmp_path, fake_llm):
    task, source = _interrupted_run(tmp_path, fake_llm)
    result = _invoke("export", str(source), str(tmp_path / "export"))
    assert result.exit_code == 1
    assert "export failed [run_not_completed]" in result.output
    assert not (tmp_path / "export").exists()
