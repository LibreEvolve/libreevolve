"""Contracts for bounded onboarding without provider requests."""

from pathlib import Path

import pytest
from click.testing import CliRunner

from libreevolve.alpha import alpha_config
from libreevolve.cli import cli


@pytest.mark.parametrize("model", ["account-model", "", "gpt-6-astra"])
def test_unvalidated_model_does_not_create_task(tmp_path, model):
    with pytest.raises(ValueError, match="validated"):
        alpha_config(model)
    destination = tmp_path / "experiment"
    result = CliRunner().invoke(cli, [
        "alpha", "init", str(destination), "--model", model,
    ])
    assert result.exit_code != 0
    assert not destination.exists()


def test_codex_config_uses_bounded_subscription_semantics():
    settings = alpha_config("gpt-5.6-luna")
    backend = settings["backends"][0]
    assert settings["max_generations"] == 3
    assert settings["max_evaluations"] == 4
    assert settings["max_runtime_seconds"] == 900
    assert settings["max_llm_calls"] == 3
    assert settings["max_llm_provider_attempts"] == 3
    assert settings["llm_call_timeout_sec"] is None
    assert "max_llm_tokens" not in settings
    assert "max_llm_cost_microusd" not in settings
    assert backend == {
        "type": "codex",
        "model": "gpt-5.6-luna",
        "cwd": ".codex-alpha-workspace",
        "sandbox": "read-only",
        "timeout_sec": 180,
        "reasoning_effort": "high",
        "auth_name": "current",
        "ignore_user_config": True,
        "ignore_rules": True,
        "ephemeral": True,
        "output_json_field": "program",
        "disable_features": ["shell_tool"],
        "approval_policy": "never",
    }


def test_codex_init_creates_empty_isolated_cwd_without_cost_claims(tmp_path):
    import yaml

    destination = tmp_path / "codex-experiment"
    result = CliRunner().invoke(
        cli,
        [
            "alpha",
            "init",
            str(destination),
            "--model",
            "gpt-5.6-luna",
        ],
    )
    assert result.exit_code == 0, result.output
    config = yaml.safe_load((destination / "config.yaml").read_text())
    backend = config["backends"][0]
    assert config["llm_call_timeout_sec"] is None
    assert backend["timeout_sec"] == 180
    assert backend["type"] == "codex"
    assert backend["model"] == "gpt-5.6-luna"
    assert backend["reasoning_effort"] == "high"
    assert backend["sandbox"] == "read-only"
    assert backend["auth_name"] == "current"
    assert backend["ignore_user_config"] is True
    assert backend["ignore_rules"] is True
    assert backend["ephemeral"] is True
    assert Path(backend["cwd"]).resolve() == (destination / ".codex-alpha-workspace").resolve()
    isolated = destination / ".codex-alpha-workspace"
    assert isolated.is_dir()
    assert list(isolated.iterdir()) == []
    assert "max_llm_tokens" not in config
    assert "max_llm_cost_microusd" not in config
    assert "per-token price" in result.output
    assert "dollar cap" in result.output


@pytest.mark.parametrize("flag", ["--token-price", "--budget-usd"])
def test_codex_rejects_dollar_cap_options(tmp_path, flag):
    destination = tmp_path / flag.lstrip("-")
    result = CliRunner().invoke(
        cli,
        [
            "alpha",
            "init",
            str(destination),
            "--model",
            "gpt-5.6-luna",
            flag,
            "1",
        ],
    )
    assert result.exit_code == 2, result.output
    assert "No such option" in result.output
    assert not destination.exists()


def test_codex_doctor_checks_resolved_oauth_home_without_provider_request(tmp_path, monkeypatch):
    import subprocess
    import types
    import yaml

    import libreevolve.alpha as alpha_module
    import libreevolve.cli as cli_module
    import libreevolve.llm.codex_cli as codex_module

    destination = tmp_path / "codex-doctor"
    created = CliRunner().invoke(
        cli,
        [
            "alpha",
            "init",
            str(destination),
            "--model",
            "gpt-5.6-luna",
        ],
    )
    assert created.exit_code == 0, created.output
    config_path = destination / "config.yaml"
    config = yaml.safe_load(config_path.read_text())
    auth_home = tmp_path / "oauth-current"
    config["backends"][0]["auth_homes"] = {"current": str(auth_home)}
    config_path.write_text(yaml.safe_dump(config))

    seen = {}

    class _StatusResult:
        returncode = 0
        stdout = "Logged in using ChatGPT\n"
        stderr = ""

    def fake_run(command, **kwargs):
        seen["command"] = command
        seen.update(kwargs)
        return _StatusResult()

    fake_subprocess = types.SimpleNamespace(
        run=fake_run,
        TimeoutExpired=subprocess.TimeoutExpired,
    )
    monkeypatch.setattr(alpha_module, "subprocess", fake_subprocess)
    monkeypatch.setattr(codex_module, "_resolve_codex_command", lambda: "codex")
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-reach-codex-status")

    def unexpected_dotenv():
        raise AssertionError("Codex doctor must not load OpenAI .env credentials")

    result = CliRunner().invoke(cli, ["alpha", "doctor", str(destination)])
    assert result.exit_code == 0, result.output
    assert seen["command"] == ["codex", "login", "status"]
    assert seen["timeout"] == 5.0
    assert seen["env"]["CODEX_HOME"] == str(auth_home.resolve())
    assert "OPENAI_API_KEY" not in seen["env"]
    assert "exec" not in seen["command"]
    assert "Codex executable/login status: passed" in result.output
    assert "no provider request" in result.output
    assert "subscription-backed" in result.output


def test_codex_doctor_rejects_api_key_status_without_printing_status_output(tmp_path, monkeypatch):
    import subprocess
    import types

    import libreevolve.alpha as alpha_module
    import libreevolve.llm.codex_cli as codex_module

    destination = tmp_path / "codex-api-key"
    created = CliRunner().invoke(
        cli,
        [
            "alpha",
            "init",
            str(destination),
            "--model",
            "gpt-5.6-luna",
        ],
    )
    assert created.exit_code == 0, created.output

    class _StatusResult:
        returncode = 0
        stdout = "Logged in using an API key: sk-test-secret\n"
        stderr = ""

    fake_subprocess = types.SimpleNamespace(
        run=lambda *args, **kwargs: _StatusResult(),
        TimeoutExpired=subprocess.TimeoutExpired,
    )
    monkeypatch.setattr(alpha_module, "subprocess", fake_subprocess)
    monkeypatch.setattr(codex_module, "_resolve_codex_command", lambda: "codex")
    result = CliRunner().invoke(cli, ["alpha", "doctor", str(destination)])
    assert result.exit_code == 1
    assert "ChatGPT OAuth" in result.output
    assert "sk-test-secret" not in result.output


def test_initialized_task_has_bounded_config_and_no_credentials(tmp_path):
    import yaml
    destination = tmp_path / "experiment"
    runner = CliRunner()
    result = runner.invoke(cli, ["alpha", "init", str(destination), "--model", "gpt-5.6-luna"])
    assert result.exit_code == 0, result.output
    config = yaml.safe_load((destination / "config.yaml").read_text())
    assert "max_llm_cost_microusd" not in config
    assert config["max_llm_provider_attempts"] == 3
    assert "api_key" not in (destination / "config.yaml").read_text()
    assert (destination / "validate.py").is_file()
    assert not (destination / "initial_programs" / "validate.py").exists()
    again = runner.invoke(cli, ["alpha", "init", str(destination), "--model", "gpt-5.6-luna"])
    assert again.exit_code != 0
    assert "already exists" in again.output
    check = runner.invoke(cli, ["alpha", "doctor", str(destination), "--offline"])
    assert check.exit_code == 0, check.output
    assert "Credential checks: skipped" in check.output
    assert "unverified" in check.output


def test_doctor_rejects_unbounded_config(tmp_path):
    import yaml
    runner = CliRunner()
    destination = tmp_path / "experiment"
    result = runner.invoke(cli, ["alpha", "init", str(destination), "--model", "gpt-5.6-luna"])
    assert result.exit_code == 0, result.output
    path = destination / "config.yaml"
    config = yaml.safe_load(path.read_text())
    config["max_llm_calls"] = None
    path.write_text(yaml.safe_dump(config))
    result = runner.invoke(cli, ["alpha", "doctor", str(destination), "--offline"])
    assert result.exit_code != 0
    assert "explicit" in result.output


def test_cli_cancellation_points_to_partial_results(tmp_path, monkeypatch):
    import libreevolve.cli as cli_module
    runner = CliRunner()
    destination = tmp_path / "experiment"
    result = runner.invoke(cli, ["alpha", "init", str(destination), "--model", "gpt-5.6-luna"])
    assert result.exit_code == 0, result.output
    monkeypatch.setattr(cli_module, "_preflight_llm_backends_if_needed", lambda *a: None)
    monkeypatch.setattr(cli_module, "_prepare_run_dir_for_cli", lambda *a: None)
    def cancel(*args, **kwargs):
        raise KeyboardInterrupt
    monkeypatch.setattr(cli_module, "evolve", cancel)
    result = runner.invoke(cli, ["run", str(destination)])
    assert result.exit_code == 130
    assert "Cancelled" in result.output
    assert "may be incomplete" in result.output


@pytest.mark.parametrize("limit", ["max_generations", "max_llm_calls",
                                   "max_llm_provider_attempts"])
def test_doctor_does_not_claim_skipped_provider_setup_passed(tmp_path, monkeypatch, limit):
    import yaml
    import libreevolve.cli as cli_module
    runner = CliRunner()
    destination = tmp_path / "experiment"
    result = runner.invoke(cli, ["alpha", "init", str(destination), "--model", "gpt-5.6-luna"])
    assert result.exit_code == 0, result.output
    path = destination / "config.yaml"
    config = yaml.safe_load(path.read_text())
    config[limit] = 0
    path.write_text(yaml.safe_dump(config))
    def unexpected():
        raise AssertionError("Disabled mutation must not inspect credential files")
    result = runner.invoke(cli, ["alpha", "doctor", str(destination)])
    assert result.exit_code == 0, result.output
    assert "skipped (mutation disabled" in result.output
    assert "Local provider setup: passed" not in result.output


# -- multi-provider and Ollama doctor (#615) ---------------------------------

_OLLAMA = {"type": "ollama", "model": "llama3.1", "host": "http://localhost:11434"}
_OPENAI = {"type": "openai", "model": "gpt-4.1-mini"}
_ANTHROPIC = {"type": "anthropic", "model": "claude-sonnet-5-5"}
_GEMINI = {"type": "gemini", "model": "gemini-2.5-pro"}
_KEY_VARS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
             "LE_TEST_ALT_KEY")
_GOLDEN_CODEX_TAIL = (
    "Codex usage: subscription-backed; reported tokens are observational only, "
    "with no hard token bound or per-token price.\n"
    "Codex cost/quota: unknown; this configuration makes no dollar-cap claim.\n"
    "Model access and billing remain unverified until a real request succeeds.\n"
    "Candidate execution inherits host access. Use a trusted local task.\n"
)
_GOLDEN_CODEX_HEAD = (
    "Task and evaluator contract: passed (local subprocess).\n"
    "Provider: codex; model: gpt-5.6-luna\n"
    "max_evaluations: 4\n"
    "max_runtime_seconds: 900\n"
    "max_llm_calls: 3\n"
    "max_llm_provider_attempts: 3\n"
)


@pytest.fixture
def blocked_network(monkeypatch):
    """Fail any socket connection or name lookup made in this process."""
    import socket

    attempts = []

    def refuse(*args, **kwargs):
        attempts.append(args)
        raise AssertionError("alpha doctor must not open a connection or resolve a name")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "gethostbyname", refuse)
    return attempts


@pytest.fixture
def no_codex_status(monkeypatch):
    import libreevolve.alpha as alpha_module

    calls = []

    def status(backend=None):
        calls.append(backend)
        raise AssertionError("non-Codex backends must not run the Codex login check")

    monkeypatch.setattr(alpha_module, "_codex_login_status", status)
    return calls


@pytest.fixture
def clean_key_env(monkeypatch):
    for name in _KEY_VARS:
        monkeypatch.delenv(name, raising=False)


def _task_with_backends(tmp_path, backends, **overrides):
    import yaml

    destination = tmp_path / "task"
    created = CliRunner().invoke(cli, ["alpha", "init", str(destination)])
    assert created.exit_code == 0, created.output
    path = destination / "config.yaml"
    config = yaml.safe_load(path.read_text())
    config["backends"] = backends
    config.update(overrides)
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    return destination


def _fake_codex_ok(monkeypatch, calls=None):
    import libreevolve.alpha as alpha_module

    def status(backend=None):
        if calls is not None:
            calls.append(backend)
        return True, "Codex login status reported a local login"

    monkeypatch.setattr(alpha_module, "_codex_login_status", status)


def test_doctor_default_codex_output_is_unchanged_golden(tmp_path, monkeypatch, blocked_network):
    destination = tmp_path / "golden"
    assert CliRunner().invoke(cli, ["alpha", "init", str(destination)]).exit_code == 0
    offline = CliRunner().invoke(cli, ["alpha", "doctor", str(destination), "--offline"])
    assert offline.exit_code == 0, offline.output
    assert offline.output == (
        _GOLDEN_CODEX_HEAD + "Credential checks: skipped (offline)\n" + _GOLDEN_CODEX_TAIL
    )
    _fake_codex_ok(monkeypatch)
    local = CliRunner().invoke(cli, ["alpha", "doctor", str(destination)])
    assert local.exit_code == 0, local.output
    assert local.output == (
        _GOLDEN_CODEX_HEAD
        + "Codex executable/login status: passed (local bounded check; no provider request)\n"
        + _GOLDEN_CODEX_TAIL
    )
    assert blocked_network == []


@pytest.mark.parametrize("backend", [_OLLAMA, _OPENAI, _ANTHROPIC, _GEMINI],
                         ids=lambda b: b["type"])
def test_doctor_offline_accepts_each_registered_provider(
    tmp_path, backend, blocked_network, no_codex_status, clean_key_env
):
    destination = _task_with_backends(tmp_path, [backend])
    result = CliRunner().invoke(cli, ["alpha", "doctor", str(destination), "--offline"])
    assert result.exit_code == 0, result.output
    assert f"Provider: {backend['type']}; model: {backend['model']}\n" in result.output
    assert "Credential checks: skipped (offline)" in result.output
    assert "Codex usage" not in result.output
    assert "Codex cost/quota" not in result.output
    assert "remain unverified until a real request succeeds" in result.output
    assert no_codex_status == []
    assert blocked_network == []


def test_doctor_ollama_only_local_check_opens_no_connection(
    tmp_path, blocked_network, no_codex_status, clean_key_env, monkeypatch
):
    import sys

    monkeypatch.setitem(sys.modules, "ollama", None)  # importing the SDK would fail
    destination = _task_with_backends(
        tmp_path, [dict(_OLLAMA, host="http://127.0.0.1:11434")]
    )
    result = CliRunner().invoke(cli, ["alpha", "doctor", str(destination)])
    assert result.exit_code == 0, result.output
    assert "Provider: ollama; model: llama3.1" in result.output
    assert (
        "ollama host http://127.0.0.1:11434: loopback (syntactic check; "
        "no connection or name lookup)"
    ) in result.output
    assert "Ollama server reachability and local model availability: not checked" in result.output
    assert "Codex" not in result.output
    assert no_codex_status == []
    assert blocked_network == []


def test_doctor_three_provider_ensemble_checks_keys_without_printing_values(
    tmp_path, monkeypatch, blocked_network, no_codex_status, clean_key_env
):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-sentinel-value")
    monkeypatch.setenv("LE_TEST_ALT_KEY", "sk-anthropic-sentinel-value")
    monkeypatch.setenv("GOOGLE_API_KEY", "gemini-sentinel-value")
    destination = _task_with_backends(
        tmp_path,
        [_OPENAI, dict(_ANTHROPIC, api_key_env="LE_TEST_ALT_KEY"), _GEMINI, _OLLAMA],  # pragma: allowlist secret
    )
    result = CliRunner().invoke(cli, ["alpha", "doctor", str(destination)])
    assert result.exit_code == 0, result.output
    for backend in (_OPENAI, _ANTHROPIC, _GEMINI, _OLLAMA):
        assert f"Provider: {backend['type']}; model: {backend['model']}\n" in result.output
    assert "openai API key environment variable OPENAI_API_KEY: present" in result.output
    assert "anthropic API key environment variable LE_TEST_ALT_KEY: present" in result.output
    assert (
        "gemini API key environment variable GEMINI_API_KEY or GOOGLE_API_KEY: present"
    ) in result.output
    assert "value not printed" in result.output
    assert "API provider cost/quota: unverified" in result.output
    assert "sentinel" not in result.output
    assert no_codex_status == []
    assert blocked_network == []


def test_doctor_reports_every_missing_api_key_by_name(
    tmp_path, monkeypatch, blocked_network, no_codex_status, clean_key_env
):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "   ")  # blank counts as missing
    destination = _task_with_backends(tmp_path, [_OPENAI, _ANTHROPIC, _GEMINI])
    result = CliRunner().invoke(cli, ["alpha", "doctor", str(destination)])
    assert result.exit_code == 1
    assert "openai local setup check failed: environment variable OPENAI_API_KEY is not set" in result.output
    assert "anthropic local setup check failed: environment variable ANTHROPIC_API_KEY" in result.output
    assert "GEMINI_API_KEY or GOOGLE_API_KEY is not set" in result.output
    offline = CliRunner().invoke(cli, ["alpha", "doctor", str(destination), "--offline"])
    assert offline.exit_code == 0, offline.output
    assert blocked_network == []


@pytest.mark.parametrize("host", ["http://ollama.example.com:11434", "http://10.0.0.5:11434",
                                  "http://0.0.0.0:11434"])
@pytest.mark.parametrize("offline", [True, False])
def test_doctor_refuses_remote_ollama_host_without_lookup(
    tmp_path, host, offline, blocked_network, no_codex_status
):
    destination = _task_with_backends(tmp_path, [dict(_OLLAMA, host=host)])
    args = ["alpha", "doctor", str(destination)] + (["--offline"] if offline else [])
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 1
    assert "loopback" in result.output
    assert no_codex_status == []
    assert blocked_network == []


def test_doctor_codex_ensemble_keeps_oauth_check_and_disclaimers(
    tmp_path, monkeypatch, blocked_network, clean_key_env
):
    import copy
    import yaml

    destination = tmp_path / "mixed"
    assert CliRunner().invoke(cli, ["alpha", "init", str(destination)]).exit_code == 0
    path = destination / "config.yaml"
    config = yaml.safe_load(path.read_text())
    codex = config["backends"][0]
    config["backends"] = [codex, _OLLAMA, copy.deepcopy(codex)]
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    calls = []
    _fake_codex_ok(monkeypatch, calls)
    result = CliRunner().invoke(cli, ["alpha", "doctor", str(destination)])
    assert result.exit_code == 0, result.output
    assert len(calls) == 1  # identical Codex specs share one bounded status check
    assert calls[0]["type"] == "codex"
    assert result.output.count("Codex executable/login status: passed") == 1
    assert "ollama host http://localhost:11434: loopback" in result.output
    assert "Codex usage: subscription-backed" in result.output
    assert "Codex cost/quota: unknown" in result.output
    assert blocked_network == []

    config["max_llm_tokens"] = 1000
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    capped = CliRunner().invoke(cli, ["alpha", "doctor", str(destination), "--offline"])
    assert capped.exit_code == 1
    assert "do not support token or dollar caps" in capped.output


def test_doctor_codex_failure_in_ensemble_is_reported(tmp_path, monkeypatch, clean_key_env):
    import yaml
    import libreevolve.alpha as alpha_module

    destination = tmp_path / "mixed-fail"
    assert CliRunner().invoke(cli, ["alpha", "init", str(destination)]).exit_code == 0
    path = destination / "config.yaml"
    config = yaml.safe_load(path.read_text())
    config["backends"] = [_OPENAI, config["backends"][0]]
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    monkeypatch.setattr(
        alpha_module, "_codex_login_status",
        lambda backend=None: (False, "Codex executable was not found on PATH"),
    )
    result = CliRunner().invoke(cli, ["alpha", "doctor", str(destination)])
    assert result.exit_code == 1
    assert "Codex local setup check failed: Codex executable was not found on PATH" in result.output
    assert "OPENAI_API_KEY is not set" in result.output

