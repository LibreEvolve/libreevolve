"""PluginBase lifecycle hooks and PluginRegistry validation/loading (offline)."""

from __future__ import annotations

from abc import ABC
from pathlib import Path

import pytest

import libreevolve.plugins.registry as registry_module
from libreevolve.plugins import (
    PluginBase,
    PluginDefinition,
    PluginRegistryError,
    available_plugin_names,
    builtin_plugin_registry,
    configured_plugin_labels,
    load_plugins,
    plugin_class_registry,
    plugin_entry_point_spec,
    validate_plugin_spec,
    validate_plugin_specs,
)
from libreevolve.population.program import Program


class _Noop(PluginBase):
    pass


class _Recorder(PluginBase):
    def __init__(self) -> None:
        self.events: list[str] = []

    def on_run_start(self, run_dir):
        self.events.append("run_start")

    def on_generation_start(self, gen, db):
        self.events.append(f"gen_start:{gen}")

    def build_extra_context(self, parent, inspirations):
        return f"context:{len(inspirations)}"

    def on_evaluated(self, program, score):
        return score * 2

    def on_generation_end(self, gen, best):
        self.events.append(f"gen_end:{gen}")

    def on_run_end(self, best):
        self.events.append("run_end")


class _Builtin(PluginBase):
    def __init__(self, history_limit: int = 3, log_dir: str | None = None) -> None:
        self.history_limit = history_limit
        self.log_dir = log_dir


class _EntryPointPlugin(PluginBase):
    def __init__(self, **options):
        self.options = options


class _SchemaPlugin(PluginBase):
    libreevolve_constructor_option_schema = {
        "depth": {"type": "positive_int", "required": True},
        "mode": {"type": "enum", "values": ["fast", "slow"]},
        "verbose": {"type": "bool"},
    }

    def __init__(self, depth: int, mode: str = "fast", verbose: bool = False):
        self.depth = depth
        self.mode = mode
        self.verbose = verbose


class _NotAPlugin:
    pass


class _Dist:
    metadata = {"Name": "example-plugin-dist"}
    version = "1.2.3"

    def read_text(self, name):
        if name == "RECORD":
            return "example_plugin/__init__.py,sha256=abc,10\n"
        if name == "WHEEL":
            return "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        return None


class _FakeEntryPoint:
    group = "libreevolve.plugins"

    def __init__(self, name: str, target: object, *, dist: object | None = None) -> None:
        self.name = name
        self.value = f"example_plugin:{name}"
        self.dist = dist
        self._target = target

    def load(self):
        if isinstance(self._target, Exception):
            raise self._target
        return self._target


class _FakeEntryPoints(list):
    def select(self, *, group, name):
        return [item for item in self if item.group == group and item.name == name]


def _install_entry_points(monkeypatch, *entry_points):
    monkeypatch.setattr(
        registry_module.metadata,
        "entry_points",
        lambda: _FakeEntryPoints(entry_points),
    )


def _entry_spec(name: str = "example", **options) -> dict:
    return {
        "name": "entry_point",
        "options": {"group": "libreevolve.plugins", "name": name, **options},
    }


def _builtin_definition(**overrides) -> PluginDefinition:
    values = {
        "label": "example_builtin",
        "plugin_class": _Builtin,
        "option_schema": {
            "history_limit": {"type": "positive_int"},
            "log_dir": {"type": "path"},
        },
        "paper_inspiration": "ExampleEvolve",
        "run_scoped_path_options": ("log_dir",),
    }
    values.update(overrides)
    return PluginDefinition(**values)


# --- PluginBase -----------------------------------------------------------


def test_is_abc():
    assert issubclass(PluginBase, ABC)


def test_start_noop():
    _Noop().on_generation_start(0, None)
    _Noop().on_run_start(None)


def test_evaluated_passthrough():
    assert _Noop().on_evaluated(Program(), 0.8) == 0.8
    assert _Noop().on_candidate_evaluated(Program(), 0.8) == 0.8


def test_end_noop():
    _Noop().on_generation_end(0, None)
    _Noop().on_run_end(None)


def test_context_empty():
    assert _Noop().build_extra_context(None, []) == ""
    assert _Noop().on_prompt_build(None, []) == ""


def test_metadata_defaults_empty():
    assert _Noop().prompt_context_metadata() == {}
    assert _Noop().run_artifacts_metadata() == {}


def test_lifecycle_aliases_delegate_to_legacy_hooks():
    plugin = _Recorder()
    plugin.on_run_start(Path("run"))
    plugin.on_generation_start(1, None)
    assert plugin.on_prompt_build(None, [Program(), Program()]) == "context:2"
    assert plugin.on_candidate_evaluated(Program(), 0.25) == 0.5
    plugin.on_generation_end(1, None)
    plugin.on_run_end(None)
    assert plugin.events == ["run_start", "gen_start:1", "gen_end:1", "run_end"]


def test_lifecycle_new_hook_names_can_be_overridden_directly():
    class Direct(PluginBase):
        def on_prompt_build(self, parent, inspirations):
            return "direct"

        def on_candidate_evaluated(self, program, score):
            return -score

    assert Direct().on_prompt_build(None, []) == "direct"
    assert Direct().on_candidate_evaluated(Program(), 1.0) == -1.0


# --- Registry: defaults and spec parsing -------------------------------------


def test_framework_loads_nothing_by_default():
    assert sorted(builtin_plugin_registry()) == ["causal", "deep_research", "modular", "ttt_rl"]
    assert available_plugin_names() == [
        "causal",
        "modular",
        "deep_research",
        "ttt_rl",
        "entry_point",
    ]
    assert load_plugins([]) == []
    assert validate_plugin_specs([]) == []


def test_unknown_plugin_label_is_rejected():
    with pytest.raises(PluginRegistryError, match="Unknown plugin: 'nope'"):
        validate_plugin_spec("nope")


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        (3, r"plugins\[0\] must be a plugin label"),
        ({"options": {}}, r"plugins\[0\].name must be a string"),
        ({"name": "x", "options": []}, r"plugins\[0\].options must be a mapping"),
    ],
)
def test_malformed_specs_are_rejected(spec, message):
    with pytest.raises(PluginRegistryError, match=message):
        validate_plugin_specs([spec])


def test_configured_plugin_labels_does_not_resolve_plugins():
    assert configured_plugin_labels(["a", {"name": "b", "options": {"x": 1}}]) == ["a", "b"]


# --- Registry: builtin definitions ------------------------------------------


def test_builtin_definition_validates_and_loads_with_run_scoped_default(monkeypatch, tmp_path):
    monkeypatch.setattr(registry_module, "_BUILTIN_PLUGIN_DEFINITIONS", (_builtin_definition(),))

    assert available_plugin_names() == ["example_builtin", "entry_point"]
    assert plugin_class_registry() == {"example_builtin": _Builtin}
    resolved = validate_plugin_spec({"name": "example_builtin", "options": {"history_limit": 5}})
    assert resolved == {
        "label": "example_builtin",
        "options": {"history_limit": 5},
        "paper_inspiration": "ExampleEvolve",
        "schema": "libreevolve.plugin_config.v1",
    }

    [plugin] = load_plugins([{"name": "example_builtin", "options": {"history_limit": 5}}], run_dir=tmp_path)
    assert isinstance(plugin, _Builtin)
    assert plugin.history_limit == 5
    assert plugin.log_dir == str(tmp_path / "plugin_artifacts" / "example_builtin")

    [explicit] = load_plugins([{"name": "example_builtin", "options": {"log_dir": "custom"}}], run_dir=tmp_path)
    assert explicit.log_dir == "custom"

    [no_run_dir] = load_plugins(["example_builtin"])
    assert no_run_dir.log_dir is None


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"unknown": 1}, "unknown option"),
        ({"history_limit": 0}, "positive integer"),
        ({"history_limit": True}, "positive integer"),
        ({"log_dir": ""}, "non-empty path"),
    ],
)
def test_builtin_options_are_strictly_validated(monkeypatch, options, message):
    monkeypatch.setattr(registry_module, "_BUILTIN_PLUGIN_DEFINITIONS", (_builtin_definition(),))
    with pytest.raises(PluginRegistryError, match=message):
        validate_plugin_spec({"name": "example_builtin", "options": options})


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"label": "entry_point"}, "reserved"),
        ({"label": "bad label"}, "not manifest-safe"),
        ({"plugin_class": _NotAPlugin}, "PluginBase subclass"),
        ({"option_schema": {"x": {"type": "float"}}}, "unsupported schema"),
        ({"run_scoped_path_options": ("history_limit",)}, "declared path option"),
    ],
)
def test_invalid_builtin_definitions_are_rejected(monkeypatch, overrides, message):
    monkeypatch.setattr(
        registry_module, "_BUILTIN_PLUGIN_DEFINITIONS", (_builtin_definition(**overrides),)
    )
    with pytest.raises(PluginRegistryError, match=message):
        builtin_plugin_registry()


def test_duplicate_builtin_labels_are_rejected(monkeypatch):
    monkeypatch.setattr(
        registry_module,
        "_BUILTIN_PLUGIN_DEFINITIONS",
        (_builtin_definition(), _builtin_definition()),
    )
    with pytest.raises(PluginRegistryError, match="Duplicate"):
        builtin_plugin_registry()


# --- Registry: entry points ---------------------------------------------------


def test_entry_point_plugin_is_validated_loaded_and_tagged(monkeypatch):
    _install_entry_points(monkeypatch, _FakeEntryPoint("example", _EntryPointPlugin, dist=_Dist()))
    spec = _entry_spec(constructor_options={"alpha": 1, "nested": {"beta": [True, None, 0.5]}})

    resolved = validate_plugin_spec(spec)
    entry = resolved["entry_point"]
    assert resolved["paper_inspiration"] == "external_plugin_entry_point"
    assert entry["schema"] == "libreevolve.plugin_entry_point.v1"
    assert entry["value"] == "example_plugin:example"
    assert entry["constructor_option_policy"] == "manifest_safe_json_values"
    assert entry["distribution"]["name"] == "example-plugin-dist"
    assert entry["distribution"]["version"] == "1.2.3"
    assert entry["distribution"]["record_metadata"]["line_count"] == 1
    assert entry["distribution"]["wheel_metadata"]["tag_count"] == 1

    [plugin] = load_plugins([spec])
    assert isinstance(plugin, _EntryPointPlugin)
    assert plugin.options == {"alpha": 1, "nested": {"beta": [True, None, 0.5]}}
    recorded = plugin_entry_point_spec(plugin)
    assert recorded is not None and recorded["loaded"] is True
    assert recorded["name"] == "example"


def test_entry_point_without_distribution_reports_unavailable(monkeypatch):
    _install_entry_points(monkeypatch, _FakeEntryPoint("example", _EntryPointPlugin))
    resolved = validate_plugin_spec(_entry_spec(paper_inspiration="SomePaper"))
    assert resolved["paper_inspiration"] == "SomePaper"
    assert resolved["entry_point"]["distribution"] == {"status": "unavailable"}


def test_entry_point_declared_constructor_schema_is_enforced(monkeypatch):
    _install_entry_points(monkeypatch, _FakeEntryPoint("schema", _SchemaPlugin))

    resolved = validate_plugin_spec(_entry_spec("schema", constructor_options={"depth": 2, "mode": "slow"}))
    assert resolved["entry_point"]["constructor_option_policy"] == "declared_constructor_option_schema_v1"
    assert resolved["entry_point"]["constructor_option_schema"]["mode"]["values"] == ["fast", "slow"]
    [plugin] = load_plugins([_entry_spec("schema", constructor_options={"depth": 2})])
    assert plugin.depth == 2

    with pytest.raises(PluginRegistryError, match="missing required"):
        validate_plugin_spec(_entry_spec("schema", constructor_options={}))
    with pytest.raises(PluginRegistryError, match="unknown option"):
        validate_plugin_spec(_entry_spec("schema", constructor_options={"depth": 1, "extra": 1}))
    with pytest.raises(PluginRegistryError, match="must be one of"):
        validate_plugin_spec(_entry_spec("schema", constructor_options={"depth": 1, "mode": "x"}))
    with pytest.raises(PluginRegistryError, match="must be boolean"):
        validate_plugin_spec(_entry_spec("schema", constructor_options={"depth": 1, "verbose": 1}))


@pytest.mark.parametrize(
    ("entry_points", "spec", "message"),
    [
        ((), _entry_spec(), "was not found"),
        (
            (_FakeEntryPoint("example", _EntryPointPlugin), _FakeEntryPoint("example", _EntryPointPlugin)),
            _entry_spec(),
            "multiple targets",
        ),
        ((_FakeEntryPoint("example", _NotAPlugin),), _entry_spec(), "PluginBase subclass"),
        ((_FakeEntryPoint("example", ImportError("boom")),), _entry_spec(), "failed to load"),
        ((_FakeEntryPoint("example", _EntryPointPlugin),), _entry_spec(group="other.group"), "must be one of"),
        ((_FakeEntryPoint("example", _EntryPointPlugin),), _entry_spec(name="bad name"), "manifest-safe"),
        ((_FakeEntryPoint("example", _EntryPointPlugin),), _entry_spec(extra=1), "unknown option"),
        (
            (_FakeEntryPoint("example", _EntryPointPlugin),),
            _entry_spec(constructor_options={"x": float("nan")}),
            "finite JSON",
        ),
        (
            (_FakeEntryPoint("example", _EntryPointPlugin),),
            _entry_spec(constructor_options={"x": "line\nbreak"}),
            "manifest-safe JSON",
        ),
        (
            (_FakeEntryPoint("example", _EntryPointPlugin),),
            _entry_spec(constructor_options={"x": object()}),
            "JSON-safe",
        ),
    ],
)
def test_entry_point_specs_are_strictly_validated(monkeypatch, entry_points, spec, message):
    _install_entry_points(monkeypatch, *entry_points)
    with pytest.raises(PluginRegistryError, match=message):
        validate_plugin_spec(spec)


def test_entry_point_instantiation_failure_is_wrapped(monkeypatch):
    class Failing(PluginBase):
        def __init__(self, **options):
            raise RuntimeError("cannot start")

    _install_entry_points(monkeypatch, _FakeEntryPoint("example", Failing))
    with pytest.raises(PluginRegistryError, match="failed to instantiate: cannot start"):
        load_plugins([_entry_spec()])


def test_invalid_declared_constructor_schema_is_rejected(monkeypatch):
    class BadSchema(PluginBase):
        libreevolve_constructor_option_schema = {"depth": {"type": "complex"}}

    _install_entry_points(monkeypatch, _FakeEntryPoint("example", BadSchema))
    with pytest.raises(PluginRegistryError, match="type must be one of"):
        validate_plugin_spec(_entry_spec())


def test_entry_point_spec_falls_back_to_weak_mapping_for_frozen_plugins(monkeypatch):
    class Frozen(PluginBase):
        def __setattr__(self, name, value):
            raise AttributeError("frozen")

    _install_entry_points(monkeypatch, _FakeEntryPoint("example", Frozen))
    [plugin] = load_plugins([_entry_spec()])
    recorded = plugin_entry_point_spec(plugin)
    assert recorded is not None and recorded["loaded"] is True


def test_plugin_entry_point_spec_is_none_for_plain_plugins():
    assert plugin_entry_point_spec(_Noop()) is None
