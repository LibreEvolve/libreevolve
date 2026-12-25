"""Exercise Ollama shorthand through both offline doctors and a fake SDK run."""

import json

from click.testing import CliRunner

from libreevolve.cli import cli
from tests.llm.provider_fakes import offline_providers  # noqa: F401


def test_ollama_shorthand_replaces_profile_and_ignores_ambient_host(
    tmp_path, monkeypatch, offline_providers
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OLLAMA_HOST", "https://remote.example.test")
    runner = CliRunner()
    init = runner.invoke(cli, ["alpha", "init", "packing"])
    assert init.exit_code == 0, init.output
    (tmp_path / "profile.yaml").write_text(
        "backends:\n"
        "  - type: ollama\n"
        "    model: previous\n"
        "    host: http://127.0.0.1:11500\n"
        "    num_ctx: 4096\n",
        encoding="utf-8",
    )
    args = ["packing", "--config", "profile.yaml", "--backend", "ollama:llama3.1"]
    for doctor in (["doctor"], ["alpha", "doctor"]):
        result = runner.invoke(cli, [*doctor, *args, "--offline"])
        assert result.exit_code == 0, result.output
        assert "Provider: ollama; model: llama3.1" in result.output
    assert not offline_providers.constructed["ollama"]

    offline_providers.replies["ollama"] = (
        "def pack(items, capacity):\n    return [[item] for item in items]\n"
    )
    result = runner.invoke(cli, ["run", *args, "--max-generations", "1"])
    assert result.exit_code == 0, result.output
    manifest = json.loads((tmp_path / "runs/packing/manifest.json").read_text(encoding="utf-8"))
    assert manifest["config"]["backends"] == [
        {"type": "ollama", "model": "llama3.1", "host": "http://localhost:11434"}
    ]
    assert {c["host"] for c in offline_providers.constructed["ollama"]} == {"http://localhost:11434"}
    assert [r["model"] for r in offline_providers.requests["ollama"]] == ["llama3.1"]
