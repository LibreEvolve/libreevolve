"""ModularPlugin static guidance and builtin registry loading (offline)."""

from __future__ import annotations

import pytest

from libreevolve.core.provenance import plugin_provenance
from libreevolve.plugins import (
    ModularPlugin,
    PluginRegistryError,
    builtin_plugin_registry,
    load_plugins,
    validate_plugin_spec,
)
from libreevolve.population.program import Program


def _p() -> Program:
    return Program(code="x=1", fitness=0.5)


def test_includes_method_names():
    ctx = ModularPlugin().build_extra_context(_p(), [])
    assert ctx.startswith("[MODULAR DECOMPOSITION]\n")
    for name in ("generate_config", "improve", "perturb"):
        assert name in ctx
    assert "interface not enforced" in ctx


def test_deterministic_and_independent_of_parent():
    plugin = ModularPlugin()
    first = plugin.build_extra_context(_p(), [])
    assert plugin.build_extra_context(None, [_p(), _p()]) == first
    assert ModularPlugin().build_extra_context(_p(), []) == first


def test_prompt_context_metadata_labels_static_guidance():
    assert ModularPlugin().prompt_context_metadata() == {
        "paper_inspiration": "ImprovEvolve",
        "strategy_policy": "static_prompt_only",
        "operation_selected": "static_modular_guidance",
        "operation_executed": False,
        "interface_enforced": False,
        "described_operations": ["generate_config", "improve", "perturb"],
    }


def test_registered_as_optional_builtin():
    definition = builtin_plugin_registry()["modular"]
    assert definition.plugin_class is ModularPlugin
    assert dict(definition.option_schema) == {}
    assert definition.paper_inspiration == "ImprovEvolve"
    assert validate_plugin_spec("modular") == {
        "label": "modular",
        "options": {},
        "paper_inspiration": "ImprovEvolve",
        "schema": "libreevolve.plugin_config.v1",
    }
    assert load_plugins([]) == []


def test_rejects_unknown_options():
    with pytest.raises(PluginRegistryError, match="unknown option"):
        validate_plugin_spec({"name": "modular", "options": {"history_limit": 3}})


def test_lifecycle_through_registry_is_deterministic(tmp_path):
    def run() -> tuple[list[str], list[float], dict]:
        [plugin] = load_plugins([{"name": "modular"}], run_dir=tmp_path)
        assert isinstance(plugin, ModularPlugin)
        contexts: list[str] = []
        scores: list[float] = []
        plugin.on_run_start(tmp_path)
        for gen in range(3):
            plugin.on_generation_start(gen, None)
            contexts.append(plugin.on_prompt_build(_p(), []))
            scores.append(plugin.on_candidate_evaluated(_p(), 0.25 * gen))
            plugin.on_generation_end(gen, None)
        plugin.on_run_end(None)
        return contexts, scores, plugin.run_artifacts_metadata()

    first = run()
    assert first == run()
    contexts, scores, metadata = first
    assert len(set(contexts)) == 1
    assert scores == [0.0, 0.25, 0.5]
    assert metadata == {"plugin": "ModularPlugin", "contexts_built": 3, "artifacts_written": False}
    assert list(tmp_path.iterdir()) == []


def test_provenance_records_builtin_module():
    [record] = plugin_provenance(load_plugins(["modular"]))
    assert record["plugin"] == "ModularPlugin"
    assert record["module"] == "libreevolve.plugins.modular"
    assert record["status"] == "ok"
