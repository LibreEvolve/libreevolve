"""Offline tests for entry-point validation and construction identity."""

import json
from types import SimpleNamespace

import pytest

from libreevolve.plugins import (
    PluginBase,
    PluginRegistryError,
    load_plugins,
    plugin_entry_point_spec,
    validate_plugin_spec,
)
from libreevolve.plugins import registry


class EntryPoints(list):
    def select(self, *, group, name):
        return [ep for ep in self if ep.group == group and ep.name == name]


class EntryPoint:
    group = "libreevolve.plugins"

    def __init__(self, name, target, version, value):
        self.name = name
        self.target = target
        self.value = value
        self.dist = SimpleNamespace(metadata={"Name": "example-dist"}, version=version)

    def load(self):
        return self.target


def spec(name="example", **options):
    return {
        "name": "entry_point",
        "options": {
            "group": "libreevolve.plugins",
            "name": name,
            "constructor_options": options,
        },
    }


@pytest.mark.parametrize("change", ["target", "version"])
def test_constructs_validated_target_with_its_metadata(monkeypatch, change):
    calls = []

    class Original(PluginBase):
        libreevolve_constructor_option_schema = {
            "depth": {"type": "positive_int", "required": True}
        }

        def __init__(self, depth):
            calls.append(("original", depth))

    class Replacement(PluginBase):
        def __init__(self, **kwargs):
            calls.append(("replacement", kwargs))

    first = EntryPoint("example", Original, "1.0", "example:Original")
    second = EntryPoint(
        "example",
        Replacement if change == "target" else Original,
        "2.0",
        "example:Replacement" if change == "target" else "example:Original",
    )
    discoveries = []

    def discover():
        discoveries.append(True)
        return EntryPoints([first if len(discoveries) == 1 else second])

    monkeypatch.setattr(registry.metadata, "entry_points", discover)
    [plugin] = load_plugins([spec(depth=2)])
    assert len(discoveries) == 1
    assert type(plugin) is Original
    assert calls == [("original", 2)]
    record = plugin_entry_point_spec(plugin)
    assert record["value"] == "example:Original"
    assert record["distribution"]["version"] == "1.0"
    assert record["constructor_option_schema"] == Original.libreevolve_constructor_option_schema
    assert record["constructor_options"] == {"depth": 2}
    assert record["schema"] == "libreevolve.plugin_entry_point.v1"
    json.dumps(record)


def test_public_validation_returns_json_serializable_spec(monkeypatch):
    class Plugin(PluginBase):
        pass

    entry = EntryPoint("example", Plugin, "1", "example:Plugin")
    monkeypatch.setattr(registry.metadata, "entry_points", lambda: EntryPoints([entry]))
    result = validate_plugin_spec(spec())
    assert result["schema"] == "libreevolve.plugin_config.v1"
    json.dumps(result)


def test_invalid_later_options_prevent_all_construction(monkeypatch):
    calls = []

    class Plugin(PluginBase):
        libreevolve_constructor_option_schema = {
            "depth": {"type": "positive_int", "required": True}
        }

        def __init__(self, depth):
            calls.append(depth)

    entries = EntryPoints([
        EntryPoint("first", Plugin, "1", "example:Plugin"),
        EntryPoint("second", Plugin, "1", "example:Plugin"),
    ])
    monkeypatch.setattr(registry.metadata, "entry_points", lambda: entries)
    with pytest.raises(PluginRegistryError, match="positive integer"):
        load_plugins([spec("first", depth=1), spec("second", depth=0)])
    assert calls == []


def test_duplicate_entry_points_prevent_all_construction(monkeypatch):
    calls = []

    class Plugin(PluginBase):
        def __init__(self, **kwargs):
            calls.append(kwargs)

    entries = EntryPoints([
        EntryPoint("first", Plugin, "1", "example:Plugin"),
        EntryPoint("second", Plugin, "1", "example:Plugin"),
        EntryPoint("second", Plugin, "2", "example:Plugin"),
    ])
    monkeypatch.setattr(registry.metadata, "entry_points", lambda: entries)
    with pytest.raises(PluginRegistryError, match="multiple targets"):
        load_plugins([spec("first"), spec("second")])
    assert calls == []
