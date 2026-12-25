"""CLI ``--config`` / ``--backend`` / ``--api-key-env`` wiring (#308).

Offline: provider SDKs are the fakes from ``tests.llm.provider_fakes``,
sockets are blocked, and the only "keys" are fake sentinel strings set with
``monkeypatch``.  No real key is used and no provider is called.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from libreevolve.cli import cli
from tests.llm.provider_fakes import offline_providers  # noqa: F401

FAKE_ENV_NAME = "LIBREEVOLVE_TEST_CLI_FAKE_KEY"
FAKE_ENV_VALUE = "fake-cli-env-value-3b91d0c4-never-persist"  # pragma: allowlist secret
FAKE_KEY_SHAPED = "sk-proj-FAKECLIFAKECLIFAKECLI0000"  # pragma: allowlist secret
OLLAMA_HOST = "http://127.0.0.1:11434"
EDIT = "<<<SEARCH\nx=1\n===\nx=2\n>>>REPLACE"


def _task(tmp_path: Path) -> Path:
    task = tmp_path / "packing"
    init = CliRunner().invoke(cli, ["alpha", "init", str(task), "--model", "gpt-5.6-luna"])
    assert init.exit_code == 0, init.output
    config_path = task / "config.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["log_dir"] = str(tmp_path / "runs")
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    return task


def _profile(tmp_path: Path, values: dict, name: str = "profile.yaml") -> Path:
    path = tmp_path / name
    path.write_bytes(yaml.safe_dump(values).encode("utf-8"))
    return path


def _run(task: Path, *args: str):
    return CliRunner().invoke(cli, ["run", str(task), "--max-generations", "1", *args])


def _run_dir(tmp_path: Path) -> Path:
    return tmp_path / "runs" / "packing"


def _calls(run_dir: Path) -> list[dict]:
    path = run_dir / "llm_calls.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return [row for row in rows if row.get("record_type", "call") == "call"]


def _all_run_text(run_dir: Path) -> str:
    return "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in sorted(run_dir.rglob("*"))
        if path.is_file()
    )


def _manifest(run_dir: Path) -> dict:
    return json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))


def _config_provenance(manifest: dict) -> dict:
    return manifest["provenance"]["config"]


def test_config_profile_selects_backend_and_records_provenance(tmp_path, offline_providers):
    offline_providers.replies["ollama"] = EDIT
    task = _task(tmp_path)
    profile = _profile(tmp_path, {"backends": [{"type": "ollama", "model": "llama3.1",
                                                "host": OLLAMA_HOST}]})

    result = _run(task, "--config", str(profile))

    assert result.exit_code == 0, result.output
    run_dir = _run_dir(tmp_path)
    assert {call["backend_name"] for call in _calls(run_dir)} == {"ollama/llama3.1"}
    assert offline_providers.requests["openai"] == []
    source = _config_provenance(_manifest(run_dir))
    assert source["profile"]["path"] == "profile.yaml"
    assert len(source["profile"]["sha256"]) == 64
    assert str(tmp_path) not in json.dumps(source["profile"])
    assert "backend_override" not in source


def test_backend_flag_with_api_key_env_never_persists_the_env_value(
    tmp_path, offline_providers, monkeypatch
):
    monkeypatch.setenv(FAKE_ENV_NAME, FAKE_ENV_VALUE)
    offline_providers.replies["openai"] = EDIT
    task = _task(tmp_path)

    result = _run(task, "--backend", "openai:gpt-4.1", "--api-key-env", FAKE_ENV_NAME)

    assert result.exit_code == 0, result.output
    run_dir = _run_dir(tmp_path)
    assert {call["backend_name"] for call in _calls(run_dir)} == {"openai/gpt-4.1"}
    # The key came from the named variable and reached only the (fake) client.
    assert {c["api_key"] for c in offline_providers.constructed["openai"]} == {FAKE_ENV_VALUE}
    assert FAKE_ENV_VALUE not in result.output
    assert FAKE_ENV_VALUE not in _all_run_text(run_dir)
    source = _config_provenance(_manifest(run_dir))
    assert source["backend_override"] == {
        "type": "openai", "model": "gpt-4.1", "api_key_env": FAKE_ENV_NAME,
    }


def test_precedence_config_yaml_then_profile_then_backend_then_flags(
    tmp_path, offline_providers, monkeypatch
):
    monkeypatch.setenv(FAKE_ENV_NAME, FAKE_ENV_VALUE)
    offline_providers.replies["anthropic"] = EDIT
    task = _task(tmp_path)
    profile = _profile(tmp_path, {
        "seed": 11,
        "max_llm_calls": 2,
        "backends": [{"type": "ollama", "model": "llama3.1", "host": OLLAMA_HOST}],
    })

    result = _run(task, "--config", str(profile), "--backend", "anthropic:claude-fake",
                  "--api-key-env", FAKE_ENV_NAME, "--seed", "5")

    assert result.exit_code == 0, result.output
    run_dir = _run_dir(tmp_path)
    assert {call["backend_name"] for call in _calls(run_dir)} == {"anthropic/claude-fake"}
    assert offline_providers.requests["ollama"] == []
    config = _manifest(run_dir)["config"]
    assert config["seed"] == 5            # flag beats profile
    assert config["max_llm_calls"] == 2   # profile beats config.yaml (3)
    assert config["backends"] == [
        {"type": "anthropic", "model": "claude-fake", "api_key_env": FAKE_ENV_NAME}
    ]
    assert FAKE_ENV_VALUE not in _all_run_text(run_dir)


def test_run_without_new_flags_keeps_config_source_unchanged(tmp_path, offline_providers):
    offline_providers.replies["ollama"] = EDIT
    task = _task(tmp_path)
    config_path = task / "config.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["backends"] = [{"type": "ollama", "model": "llama3.1", "host": OLLAMA_HOST}]
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")

    result = _run(task)

    assert result.exit_code == 0, result.output
    source = _config_provenance(_manifest(_run_dir(tmp_path)))
    assert set(source) == {"path", "status", "sha256", "bytes"}


@pytest.mark.parametrize(
    ("args_factory", "match"),
    [
        (lambda p: ["--config", str(p / "missing.yaml")], "does not exist"),
        (lambda p: ["--config", str(_profile(p, {"backends": [
            {"type": "openai", "model": "m", "api_key": FAKE_KEY_SHAPED}]}))],
         "must not contain literal credentials"),
        (lambda p: ["--config", str(_profile(p, {"not_a_field": 1}))], "Unknown config keys"),
        (lambda p: ["--config", str(_profile(p, {"problem_name": "x"}))], "--run-name"),
        (lambda p: ["--backend", "openai"], "needs a model"),
        (lambda p: ["--backend", f"openai:{FAKE_KEY_SHAPED}"], "secret-looking"),
        (lambda p: ["--backend", "openai:gpt-4.1", "--api-key-env", FAKE_KEY_SHAPED],
         "upper-case environment variable"),
        (lambda p: ["--api-key-env", FAKE_ENV_NAME], "requires --backend"),
        (lambda p: ["--backend", "azure:gpt-4.1"], "type must be one of"),
    ],
)
def test_bad_profile_or_backend_flags_fail_before_any_call(
    tmp_path, offline_providers, args_factory, match
):
    task = _task(tmp_path)

    result = _run(task, *args_factory(tmp_path))

    assert result.exit_code != 0
    assert match in result.output
    assert FAKE_KEY_SHAPED not in result.output
    assert all(not requests for requests in offline_providers.requests.values())
    assert not (_run_dir(tmp_path) / "llm_calls.jsonl").exists()


def test_literal_key_in_task_config_yaml_is_rejected_without_echo(tmp_path, offline_providers):
    task = _task(tmp_path)
    config_path = task / "config.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["plugins"] = [{"kwargs": {"token": FAKE_ENV_VALUE}}]
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")

    result = _run(task)

    assert result.exit_code != 0
    assert "config.yaml must not contain literal credentials" in result.output
    assert "plugins[0].kwargs.token" in result.output
    assert FAKE_ENV_VALUE not in result.output


@pytest.mark.parametrize("command", [["doctor"], ["alpha", "doctor"]])
def test_doctor_checks_the_profiled_backend_env_presence_only(
    tmp_path, offline_providers, monkeypatch, command
):
    monkeypatch.setenv(FAKE_ENV_NAME, FAKE_ENV_VALUE)
    task = _task(tmp_path)

    result = CliRunner().invoke(cli, [*command, str(task), "--backend", "openai:gpt-4.1",
                                      "--api-key-env", FAKE_ENV_NAME])

    assert result.exit_code == 0, result.output
    assert "Provider: openai; model: gpt-4.1" in result.output
    assert FAKE_ENV_NAME in result.output and "present" in result.output
    assert FAKE_ENV_VALUE not in result.output
    assert all(not requests for requests in offline_providers.requests.values())


def test_doctor_reports_missing_profiled_env_var(tmp_path, offline_providers, monkeypatch):
    monkeypatch.delenv(FAKE_ENV_NAME, raising=False)
    task = _task(tmp_path)
    profile = _profile(tmp_path, {"backends": [
        {"type": "anthropic", "model": "claude-fake", "api_key_env": FAKE_ENV_NAME}]})

    result = CliRunner().invoke(cli, ["doctor", str(task), "--config", str(profile)])

    assert result.exit_code != 0
    assert f"{FAKE_ENV_NAME} is not set" in result.output
