"""Plugin identity and provenance records (offline)."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from types import ModuleType

from libreevolve.core.provenance import plugin_identity_record, plugin_provenance
from libreevolve.plugins.base import PluginBase

# Secret-shaped strings are assembled at runtime so no literal key appears here.
_FAKE_TOKEN = "sk" + "-" + "proj_" + "fixture" + "0" * 16


def _register_module(name: str, file: Path | None = None, version: str | None = None) -> ModuleType:
    module = ModuleType(name)
    if file is not None:
        module.__file__ = str(file)
    if version is not None:
        module.__version__ = version
    sys.modules[name] = module
    return module


def test_plugin_provenance_records_plugin_module_hash():
    class LocalPlugin(PluginBase):
        pass

    [record] = plugin_provenance([LocalPlugin()])
    assert record["class"].endswith("LocalPlugin")
    assert record["index"] == 0
    assert record["instance_id"] == f"plugin:0:{record['class']}"
    assert record["path"] == "tests/core/test_provenance.py"
    assert record["path_scope"] == "project_relative"
    assert record["path_redacted"] is True
    assert len(record["path_hash"]) == 64
    assert record["status"] == "ok"
    assert record["max_file_bytes"] == 1_000_000
    assert record["bytes"] == Path(__file__).stat().st_size
    assert len(record["sha256"]) == 64
    assert record["version"] == {"status": "missing"}
    json.dumps(record)


def test_plugin_identity_record_matches_provenance_identity_fields():
    class LocalPlugin(PluginBase):
        pass

    plugin = LocalPlugin()
    identity = plugin_identity_record(plugin, 3)
    assert identity["index"] == 3
    assert identity["instance_id"].startswith("plugin:3:")
    assert "path" not in identity and "sha256" not in identity


def test_plugin_provenance_records_instance_class_and_module_versions():
    class InstanceVersionPlugin:
        __version__ = "1.0-class"

        def __init__(self):
            self.__version__ = "2.0-instance"

    class ClassVersionPlugin:
        __version__ = "3.0-class"

    module_name = "versioned_plugin_for_test"
    _register_module(module_name, version="4.0-module")
    try:
        ModuleVersionPlugin = type("ModuleVersionPlugin", (), {"__module__": module_name})
        records = plugin_provenance([InstanceVersionPlugin(), ClassVersionPlugin(), ModuleVersionPlugin()])
    finally:
        sys.modules.pop(module_name, None)

    assert records[0]["version"] == {"status": "present", "source": "instance", "value": "2.0-instance"}
    assert records[1]["version"] == {"status": "present", "source": "class", "value": "3.0-class"}
    assert records[2]["version"] == {"status": "present", "source": "module", "value": "4.0-module"}


def test_plugin_provenance_redacts_secret_like_plugin_versions():
    class VersionedPlugin:
        __version__ = f"api_key={_FAKE_TOKEN}"

    record = plugin_provenance([VersionedPlugin()])[0]

    assert _FAKE_TOKEN not in repr(record)
    assert record["version"]["value"] == "api_key=[REDACTED]"
    assert record["version"]["version_secret_redacted"] is True
    assert len(record["version"]["version_hash"]) == 64


def test_plugin_provenance_redacts_external_module_paths(tmp_path):
    plugin_file = tmp_path / f"api_key={_FAKE_TOKEN}.py"
    plugin_file.write_text("class ExternalPlugin: pass\n", encoding="utf-8")
    module_name = "external_secret_plugin_for_test"
    _register_module(module_name, plugin_file)
    try:
        ExternalPlugin = type("ExternalPlugin", (), {"__module__": module_name})
        [record] = plugin_provenance([ExternalPlugin()])
    finally:
        sys.modules.pop(module_name, None)

    assert record["path"] == "<external>/api_key=[REDACTED]"
    assert record["path_scope"] == "external_file_name"
    assert record["path_redacted"] is True
    assert record["path_secret_redacted"] is True
    assert len(record["path_display_hash"]) == 64
    assert record["status"] == "ok"
    rendered = repr(record)
    assert _FAKE_TOKEN not in rendered
    assert str(tmp_path) not in rendered


def test_plugin_provenance_escapes_format_controls_in_external_module_path(tmp_path):
    plugin_file = tmp_path / "plugin‮.py"
    plugin_file.write_text("class ExternalPlugin: pass\n", encoding="utf-8")
    module_name = "external_unsafe_plugin_path_for_test"
    _register_module(module_name, plugin_file)
    try:
        ExternalPlugin = type("ExternalPlugin", (), {"__module__": module_name})
        [record] = plugin_provenance([ExternalPlugin()])
    finally:
        sys.modules.pop(module_name, None)

    assert "‮" not in json.dumps(record, ensure_ascii=False, sort_keys=True)
    assert record["path"] == "<external>/plugin[U+202E].py"
    assert record["path_unsafe_chars_redacted"] is True


def test_plugin_provenance_skips_large_external_module_files(tmp_path):
    plugin_file = tmp_path / "large_plugin.py"
    plugin_file.write_bytes(b"x" * 1_000_001)
    module_name = "large_external_plugin_for_test"
    _register_module(module_name, plugin_file)
    try:
        LargePlugin = type("LargePlugin", (), {"__module__": module_name})
        [record] = plugin_provenance([LargePlugin()])
    finally:
        sys.modules.pop(module_name, None)

    assert record["status"] == "skipped_max_file_bytes"
    assert record["bytes"] == 1_000_001
    assert record["max_bytes"] == 1_000_000
    assert "sha256" not in record


def test_plugin_provenance_records_module_read_errors(tmp_path, monkeypatch):
    plugin_file = tmp_path / "unreadable_plugin.py"
    plugin_file.write_text("class UnreadablePlugin: pass\n", encoding="utf-8")
    module_name = "unreadable_external_plugin_for_test"
    _register_module(module_name, plugin_file)
    original = Path.read_bytes

    def fake_read_bytes(path):
        if path == plugin_file:
            raise PermissionError(f"cannot read token={_FAKE_TOKEN}")
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", fake_read_bytes)
    try:
        UnreadablePlugin = type("UnreadablePlugin", (), {"__module__": module_name})
        [record] = plugin_provenance([UnreadablePlugin()])
    finally:
        sys.modules.pop(module_name, None)

    assert record["status"] == "read_error"
    assert record["reason"] == "read_error"
    assert record["error_type"] == "PermissionError"
    assert _FAKE_TOKEN not in repr(record)
    assert "sha256" not in record


def test_plugin_provenance_handles_missing_module_file():
    MissingModulePlugin = type("MissingModulePlugin", (), {"__module__": "missing_plugin_module"})

    [record] = plugin_provenance([MissingModulePlugin()])

    assert record["class"] == "missing_plugin_module.MissingModulePlugin"
    assert record["path"] is None
    assert record["status"] == "missing_module_file"
    assert "sha256" not in record


def test_plugin_provenance_redacts_secret_like_identity_labels():
    label = f"api_key={_FAKE_TOKEN}"
    SecretPlugin = type(label, (), {"__module__": label})

    [record] = plugin_provenance([SecretPlugin()])

    assert _FAKE_TOKEN not in repr(record)
    assert record["plugin"] == "api_key=[REDACTED]"
    assert record["module"] == "api_key=[REDACTED]"
    assert record["class"].startswith("api_key=[REDACTED]")
    for field in ("plugin", "module", "class"):
        assert record[f"{field}_secret_redacted"] is True
        assert len(record[f"{field}_hash"]) == 64
    assert record["instance_id_redacted"] is True
    assert len(record["instance_id_hash"]) == 64
    assert record["status"] == "missing_module_file"


def test_plugin_provenance_escapes_unicode_format_controls_in_identity_labels():
    UnsafePlugin = type("Safe‮Name", (), {"__module__": "plugins.safe‮module"})

    record = plugin_provenance([UnsafePlugin()])[0]

    assert "‮" not in repr(record)
    assert "[U+202E]" in record["plugin"]
    assert "[U+202E]" in record["module"]
    for field in ("plugin", "module", "class"):
        assert record[f"{field}_unsafe_chars_redacted"] is True


def test_plugin_provenance_normalizes_identity_labels_to_nfc():
    DecomposedPlugin = type("CaféPlugin", (), {"__module__": "nfc_plugin_module"})

    record = plugin_provenance([DecomposedPlugin()])[0]

    assert record["plugin"] == "CaféPlugin"
    assert record["plugin_normalization"] == "NFC"
    assert record["plugin_redacted"] is True


def test_plugin_provenance_truncates_long_identity_labels():
    LongPlugin = type("Plugin" + ("A" * 320), (), {"__module__": "long_plugin_module"})

    record = plugin_provenance([LongPlugin()])[0]

    assert len(record["plugin"]) == 240
    assert record["plugin"].endswith("...<truncated>")
    assert record["plugin_truncated"] is True
    assert record["plugin_max_chars"] == 240
    assert record["class_truncated"] is True


def test_plugin_provenance_disambiguates_repeated_plugin_instances():
    class RepeatedPlugin:
        pass

    records = plugin_provenance([RepeatedPlugin(), RepeatedPlugin()])

    assert [record["index"] for record in records] == [0, 1]
    assert records[0]["class"] == records[1]["class"]
    assert records[0]["instance_id"] != records[1]["instance_id"]


def test_plugin_provenance_of_no_plugins_is_empty():
    assert plugin_provenance([]) == []
