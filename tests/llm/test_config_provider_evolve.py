"""Config-to-``evolve()`` runs through the backend registry with fake SDKs (#593).

Every provider SDK is replaced by the offline fakes in ``provider_fakes`` (the
providers' lazy loaders are patched, so the ``[providers]`` extra is neither
needed nor used) and sockets are blocked: these tests make no model request.
"""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

from libreevolve.core.config import Config
from libreevolve.core.loop import evolve
from libreevolve.llm.backend_registry import CustomBackendNotAllowedError
from libreevolve.llm.ensemble import build_llm
from libreevolve.problems.loader import Problem
from tests.llm.provider_fakes import FAKE_PROVIDER_KEY, offline_providers  # noqa: F401

EDIT = "<<<SEARCH\nx=1\n===\nx=2\n>>>REPLACE"
OLLAMA_HOST = "http://127.0.0.1:11434"


@pytest.fixture
def no_real_provider_sdks(monkeypatch):
    """Make the real provider SDKs unimportable, as without the ``[providers]`` extra.

    The fakes replace the adapters' lazy loaders, so a run must succeed even
    when importing ``ollama``, ``openai``, ``anthropic`` or ``google.genai``
    would fail.
    """
    for name in ("ollama", "openai", "anthropic", "google.genai"):
        monkeypatch.setitem(sys.modules, name, None)


def _problem(tmp_path: Path) -> Problem:
    problem_dir = tmp_path / "provider_problem"
    problem_dir.mkdir(parents=True, exist_ok=True)
    (problem_dir / "validate.py").write_text(
        "def evaluate(code):\n"
        "    return {'score': 1.0 if 'x=2' in code else 0.25, 'is_valid': True}\n",
        encoding="utf-8",
    )
    return Problem(
        name="provider_problem",
        task_description="Improve x.",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=problem_dir / "validate.py",
        initial_programs=["x=1\n"],
        problem_dir=problem_dir,
    )


def _config(tmp_path: Path, name: str, backends: list[dict], **overrides) -> Config:
    values = {
        "max_generations": 1,
        "mutation_mode": "diff",
        "log_dir": str(tmp_path / "runs"),
        "problem_name": name,
        "backends": backends,
    }
    values.update(overrides)
    return Config(**values)


def _rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _calls(run_dir: Path) -> list[dict]:
    return [
        row for row in _rows(run_dir / "llm_calls.jsonl")
        if row.get("record_type", "call") == "call"
    ]


def _all_run_text(run_dir: Path) -> str:
    return "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in sorted(run_dir.rglob("*"))
        if path.is_file()
    )


def test_ollama_only_config_runs_one_generation(
    tmp_path, offline_providers, no_real_provider_sdks
):
    offline_providers.replies["ollama"] = EDIT
    backends = [{"type": "ollama", "model": "llama3.1", "host": OLLAMA_HOST, "num_ctx": 4096}]
    config = _config(tmp_path, "ollama_only", backends)

    best = evolve(_problem(tmp_path), config)

    assert best is not None and "x=2" in best.code
    run_dir = tmp_path / "runs" / "ollama_only"
    calls = _calls(run_dir)
    assert calls and {call["backend_idx"] for call in calls} == {0}
    assert all(call["status"] == "ok" for call in calls)
    # The explicit loopback host reached the client; no other provider was built.
    assert [c["host"] for c in offline_providers.constructed["ollama"]] == [OLLAMA_HOST] * len(
        offline_providers.constructed["ollama"]
    )
    assert offline_providers.requests["ollama"]
    assert offline_providers.requests["ollama"][0]["model"] == "llama3.1"
    for other in ("openai", "anthropic", "gemini"):
        assert offline_providers.constructed[other] == []
    # The recorded config keeps the backend exactly as configured.
    assert config.backends == backends


def test_three_provider_ensemble_runs_one_generation(
    tmp_path, offline_providers, no_real_provider_sdks
):
    for provider in ("ollama", "openai", "anthropic"):
        offline_providers.replies[provider] = EDIT
    backends = [
        {"type": "ollama", "model": "llama3.1", "host": OLLAMA_HOST},
        {"type": "openai", "model": "gpt-4.1", "temperature": 0.2,
         "provider_max_retries": 0, "cost_usd_per_million_tokens": 1.5},
        {"type": "anthropic", "model": "claude-fake", "temperature": 0.5,
         "provider_max_retries": 0},
    ]
    config = _config(
        tmp_path,
        "ensemble",
        backends,
        max_generations=3,
        max_evaluations=4,
        max_llm_calls=3,
        max_llm_provider_attempts=3,
    )

    # Building from config goes through the registry: one backend per spec,
    # and UCB1 tries each untried backend once before exploiting.
    llm = build_llm(config)
    assert [type(b).__name__ for b in llm.backends] == [
        "OllamaBackend", "OpenAIBackend", "AnthropicBackend",
    ]

    best = evolve(_problem(tmp_path), config)

    assert best is not None and "x=2" in best.code
    run_dir = tmp_path / "runs" / "ensemble"
    calls = _calls(run_dir)
    assert len(calls) == 3
    assert sorted(call["backend_idx"] for call in calls) == [0, 1, 2]
    assert all(call["status"] == "ok" for call in calls)
    for provider in ("ollama", "openai", "anthropic"):
        assert len(offline_providers.requests[provider]) == 1
    assert offline_providers.constructed["gemini"] == []
    # Placeholder keys from the environment never reach run artifacts.
    assert FAKE_PROVIDER_KEY not in _all_run_text(run_dir)


def test_custom_backend_from_config_alone_is_never_imported(
    tmp_path, offline_providers, monkeypatch
):
    imported: list[str] = []
    original = importlib.import_module

    def tracking_import(name, *args, **kwargs):
        if name.startswith("my_untrusted_pkg"):
            imported.append(name)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(importlib, "import_module", tracking_import)
    backends = [{"type": "custom", "import_path": "my_untrusted_pkg.backends:Echo"}]
    config = _config(tmp_path, "custom", backends)

    with pytest.raises(CustomBackendNotAllowedError, match="allowlist"):
        build_llm(config)
    with pytest.raises(ValueError, match="allowlist"):
        evolve(_problem(tmp_path), config)
    assert imported == []


# -- the installed CLI path: config.yaml -> `libreevolve run` -----------------


def _cli_task(tmp_path: Path, backends: list[dict]) -> Path:
    import yaml
    from click.testing import CliRunner

    from libreevolve.cli import cli

    task = tmp_path / "packing"
    init = CliRunner().invoke(cli, ["alpha", "init", str(task), "--model", "gpt-5.6-luna"])
    assert init.exit_code == 0, init.output
    config_path = task / "config.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["log_dir"] = str(tmp_path / "runs")
    config["backends"] = backends
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    return task


def _cli_run(task: Path, *args: str):
    from click.testing import CliRunner

    from libreevolve.cli import cli

    return CliRunner().invoke(cli, ["run", str(task), "--max-generations", "1", *args])


def test_cli_config_file_selects_the_configured_ollama_backend(
    tmp_path, offline_providers, no_real_provider_sdks
):
    backends = [{"type": "ollama", "model": "llama3.1", "host": OLLAMA_HOST}]
    task = _cli_task(tmp_path, backends)

    result = _cli_run(task)

    assert result.exit_code == 0, result.output
    run_dir = tmp_path / "runs" / "packing"
    calls = _calls(run_dir)
    assert calls
    # The ledger names the provider type and model the config file selected.
    assert {call["backend_name"] for call in calls} == {"ollama/llama3.1"}
    assert {call["client_context"]["host"] for call in calls} == {OLLAMA_HOST}
    assert [r["model"] for r in offline_providers.requests["ollama"]] == ["llama3.1"] * len(calls)
    for other in ("openai", "anthropic", "gemini"):
        assert offline_providers.requests[other] == []


def test_cli_config_file_ensemble_records_each_provider_and_model(
    tmp_path, offline_providers, no_real_provider_sdks
):
    backends = [
        {"type": "ollama", "model": "llama3.1", "host": OLLAMA_HOST},
        {"type": "openai", "model": "gpt-4.1", "provider_max_retries": 0},
        {"type": "anthropic", "model": "claude-fake", "provider_max_retries": 0},
    ]
    task = _cli_task(tmp_path, backends)

    result = _cli_run(task, "--max-generations", "3", "--max-evaluations", "4",
                      "--max-llm-calls", "3", "--max-llm-provider-attempts", "3")

    assert result.exit_code == 0, result.output
    run_dir = tmp_path / "runs" / "packing"
    names = sorted(call["backend_name"] for call in _calls(run_dir))
    assert names == ["anthropic/claude-fake", "ollama/llama3.1", "openai/gpt-4.1"]
    assert offline_providers.requests["gemini"] == []
    assert FAKE_PROVIDER_KEY not in _all_run_text(run_dir)


@pytest.mark.parametrize(("backends", "match"), [
    ([{"type": "azure", "model": "m"}], "type must be one of"),
    ([{"type": "gemini", "model": "gemini-2.5-flash", "api_key": "k"}],  # pragma: allowlist secret
     "must not contain literal credentials"),
    ([{"type": "ollama", "model": "llama3.1"}], "explicit loopback Ollama URL"),
    ([{"type": "ollama", "model": "llama3.1", "host": "http://ollama.example.test:11434"}],
     "explicit loopback Ollama URL"),
    ([{"type": "custom", "import_path": "my_untrusted_pkg.backends:Echo"}], "allowlist"),
])
def test_cli_config_file_rejects_unapproved_backends_before_any_call(
    tmp_path, offline_providers, monkeypatch, backends, match
):
    imported: list[str] = []
    original = importlib.import_module

    def tracking_import(name, *args, **kwargs):
        if name.startswith("my_untrusted_pkg"):
            imported.append(name)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(importlib, "import_module", tracking_import)
    task = _cli_task(tmp_path, backends)

    result = _cli_run(task)

    assert result.exit_code != 0
    assert match in result.output
    assert imported == []
    assert all(not requests for requests in offline_providers.requests.values())
    assert not (tmp_path / "runs" / "packing" / "llm_calls.jsonl").exists()
