"""Offline tests for entry-point validation and construction identity."""

from dataclasses import dataclass
import hashlib
import json
import sys
from types import SimpleNamespace

import pytest

from libreevolve.core.loop import _plugin_runtime_record
from libreevolve.core.provenance import plugin_identity_record, plugin_provenance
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


@pytest.mark.parametrize("field", [{"type": ["int"]}, {"type": "int", 1: True, "extra": True}])
def test_malformed_constructor_fields_raise_registry_error(monkeypatch, field):
    class Plugin(PluginBase):
        libreevolve_constructor_option_schema = {"depth": field}

    entry = EntryPoint("example", Plugin, "1", "example:Plugin")
    monkeypatch.setattr(registry.metadata, "entry_points", lambda: EntryPoints([entry]))
    with pytest.raises(PluginRegistryError, match="constructor schema"):
        validate_plugin_spec(spec(depth=1))


@pytest.mark.parametrize("version", ["", 1, "1.0\n", "private/value", "not-a-version"])
def test_invalid_package_version_prevents_all_construction(monkeypatch, version):
    calls = []

    class Plugin(PluginBase):
        def __init__(self):
            calls.append(True)

    entries = EntryPoints([
        EntryPoint("first", Plugin, "1.0", "example:Plugin"),
        EntryPoint("second", Plugin, version, "example:Plugin"),
    ])
    monkeypatch.setattr(registry.metadata, "entry_points", lambda: entries)
    with pytest.raises(PluginRegistryError, match="distribution version") as error:
        load_plugins([spec("first"), spec("second")])
    assert "private/value" not in str(error.value)
    assert calls == []


def test_package_version_preserves_original_spelling_and_digest(monkeypatch):
    class Plugin(PluginBase):
        pass

    version = "1!2.0rc1.post2+Build.7"
    entry = EntryPoint("example", Plugin, version, "example:Plugin")
    monkeypatch.setattr(registry.metadata, "entry_points", lambda: EntryPoints([entry]))
    [plugin] = load_plugins([spec()])
    distribution = plugin_entry_point_spec(plugin)["distribution"]
    assert distribution["version"] == version
    assert distribution["version_sha256"] == hashlib.sha256(version.encode()).hexdigest()
    assert distribution["policy"] == "entry_point_distribution_name_version_hash_v1"

    [record] = plugin_provenance([plugin])
    assert record["version"] == {
        "status": "present", "source": "entry_point_distribution", "value": version,
    }
    assert plugin_identity_record(plugin, 0)["version"] == record["version"]
    package = record["entry_point"]["distribution"]
    assert package["version"] == version
    assert package["version_sha256"] == distribution["version_sha256"]
    distribution["version"] = "3.0"
    entry.dist.version = "4.0"
    assert _plugin_runtime_record([plugin])["provenance"] == [record]


def test_run_bounds_distribution_labels_without_changing_digest(monkeypatch):
    class Plugin(PluginBase):
        pass

    version = "1.0+" + "a" * 300
    entry = EntryPoint("example", Plugin, version, "example:Plugin")
    entry.dist.metadata["Name"] = "example\u202edist"
    monkeypatch.setattr(registry.metadata, "entry_points", lambda: EntryPoints([entry]))
    [record] = plugin_provenance(load_plugins([spec()]))
    package = record["entry_point"]["distribution"]
    assert package["name_unsafe_chars_redacted"] is True
    assert package["version_truncated"] is True
    assert package["version"] == record["version"]["value"]
    assert package["version_sha256"] == hashlib.sha256(version.encode()).hexdigest()
    assert version not in json.dumps(record)


def test_runtime_preserves_explicit_version_and_only_package_identity(monkeypatch):
    @dataclass(frozen=True)
    class Plugin(PluginBase):
        mode: str
        __version__ = "plugin-revision"
        libreevolve_constructor_option_schema = {
            "mode": {"type": "enum", "values": ["private-option", "unused-choice"]},
        }

    entry = EntryPoint("example", Plugin, "1.0", "example:Plugin")
    monkeypatch.setattr(registry.metadata, "entry_points", lambda: EntryPoints([entry]))
    [plugin] = load_plugins([spec(mode="private-option")])
    runtime = _plugin_runtime_record([plugin])
    [record] = runtime["provenance"]
    assert record["version"] == {
        "status": "present", "source": "class", "value": "plugin-revision",
    }
    assert record["entry_point"] == {
        "schema": "libreevolve.plugin_entry_point.v1",
        "group": "libreevolve.plugins",
        "name": "example",
        "constructor_option_policy": "declared_constructor_option_schema_v1",
        "distribution": {
            "status": "available",
            "policy": "entry_point_distribution_name_version_hash_v1",
            "name": "example-dist",
            "name_sha256": hashlib.sha256(b"example-dist").hexdigest(),
            "version": "1.0",
            "version_sha256": hashlib.sha256(b"1.0").hexdigest(),
        },
    }
    serialized = json.dumps(runtime, allow_nan=False)
    assert "private-option" not in serialized
    assert "unused-choice" not in serialized
    # Equal objects are not necessarily loaded from the same distribution.
    direct = Plugin("private-option")
    assert direct == plugin
    assert "entry_point" not in plugin_identity_record(direct, 1)


def test_inherited_plugin_version_precedes_module_and_distribution(monkeypatch):
    class BasePlugin(PluginBase):
        __version__ = "base-version"

    class Plugin(BasePlugin):
        pass

    monkeypatch.setattr(sys.modules[__name__], "__version__", "module-version", raising=False)
    entry = EntryPoint("example", Plugin, "1.0", "example:Plugin")
    monkeypatch.setattr(registry.metadata, "entry_points", lambda: EntryPoints([entry]))
    [plugin] = load_plugins([spec()])

    assert plugin_identity_record(plugin, 0)["version"] == {
        "status": "present", "source": "class", "value": "base-version",
    }
    monkeypatch.delattr(sys.modules[__name__], "__version__")
    assert plugin_identity_record(plugin, 0)["version"] == {
        "status": "present", "source": "class", "value": "base-version",
    }
    plugin.__version__ = "instance-version"
    assert plugin_identity_record(plugin, 0)["version"] == {
        "status": "present", "source": "instance", "value": "instance-version",
    }


@pytest.mark.parametrize("descriptor", ["slot", "property"])
def test_inherited_version_descriptor_uses_instance_or_fallback(monkeypatch, descriptor):
    if descriptor == "slot":
        class BasePlugin(PluginBase):
            __slots__ = ("__version__",)
    else:
        class BasePlugin(PluginBase):
            @property
            def __version__(self):
                return self._version

    class Plugin(BasePlugin):
        pass

    entry = EntryPoint("example", Plugin, "1.0", "example:Plugin")
    monkeypatch.setattr(registry.metadata, "entry_points", lambda: EntryPoints([entry]))
    monkeypatch.setattr(sys.modules[__name__], "__version__", "module-version", raising=False)
    [plugin] = load_plugins([spec()])
    assert plugin_identity_record(plugin, 0)["version"] == {
        "status": "present", "source": "module", "value": "module-version",
    }
    monkeypatch.delattr(sys.modules[__name__], "__version__")
    assert plugin_identity_record(plugin, 0)["version"] == {
        "status": "present", "source": "entry_point_distribution", "value": "1.0",
    }
    assert plugin_identity_record(Plugin(), 0)["version"] == {"status": "missing"}
    if descriptor == "slot":
        plugin.__version__ = "2.0"
    else:
        plugin._version = "2.0"
    assert plugin_identity_record(plugin, 0)["version"] == {
        "status": "present", "source": "instance", "value": "2.0",
    }


@pytest.mark.parametrize("error", [RuntimeError, KeyError])
def test_failing_version_property_uses_fallbacks(monkeypatch, error):
    class Plugin(PluginBase):
        @property
        def __version__(self):
            raise error("temporarily unavailable")

    entry = EntryPoint("example", Plugin, "1.0", "example:Plugin")
    monkeypatch.setattr(registry.metadata, "entry_points", lambda: EntryPoints([entry]))
    monkeypatch.setattr(sys.modules[__name__], "__version__", "module-version", raising=False)
    [plugin] = load_plugins([spec()])
    assert plugin_identity_record(plugin, 0)["version"] == {
        "status": "present", "source": "module", "value": "module-version",
    }
    monkeypatch.delattr(sys.modules[__name__], "__version__")
    assert plugin_identity_record(plugin, 0)["version"] == {
        "status": "present", "source": "entry_point_distribution", "value": "1.0",
    }
    assert plugin_identity_record(Plugin(), 0)["version"] == {"status": "missing"}


@pytest.mark.parametrize("raises", [True, False])
def test_instance_version_precedes_data_descriptor(monkeypatch, raises):
    class Plugin(PluginBase):
        @property
        def __version__(self):
            if raises:
                raise RuntimeError("unavailable")
            return "descriptor-version"

    entry = EntryPoint("example", Plugin, "1.0", "example:Plugin")
    monkeypatch.setattr(registry.metadata, "entry_points", lambda: EntryPoints([entry]))
    monkeypatch.setattr(sys.modules[__name__], "__version__", "module-version", raising=False)
    [plugin] = load_plugins([spec()])
    plugin.__dict__["__version__"] = "instance-version"
    assert plugin_identity_record(plugin, 0)["version"] == {
        "status": "present", "source": "instance", "value": "instance-version",
    }


def test_missing_package_version_does_not_claim_an_empty_version(monkeypatch):
    class Plugin(PluginBase):
        pass

    entry = EntryPoint("example", Plugin, None, "example:Plugin")
    monkeypatch.setattr(registry.metadata, "entry_points", lambda: EntryPoints([entry]))
    [plugin] = load_plugins([spec()])
    assert plugin_entry_point_spec(plugin)["distribution"] == {"status": "unavailable"}
    [record, direct] = plugin_provenance([plugin, Plugin()])
    assert record["entry_point"]["distribution"] == {"status": "unavailable"}
    assert record["version"] == direct["version"] == {"status": "missing"}
    assert "entry_point" not in direct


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
