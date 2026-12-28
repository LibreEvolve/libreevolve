import json
import subprocess
import sys

import pytest

from libreevolve.core.memory_system import (
    MemoryConfig,
    MemoryCorruptRecordError,
    MemorySchemaError,
    MemorySystem,
    RetrievalWeights,
    Trajectory,
)


@pytest.fixture
def saved(tmp_path):
    system = MemorySystem()
    system.observe(Trajectory("example", "success", 1, parent_score=0, child_score=1,
                              hypothesis="packing improvement"))
    path = system.save(tmp_path / "memory.json")
    return system, path


@pytest.mark.parametrize("old,new", [
    ('"schema":', '"schema": "other", "schema":'),
    ('"text":', '"text": "conflicting text", "text":'),
    ('"keyword_bp":', '"keyword_bp": 9999, "keyword_bp":'),
    ('"keyword_bp":', '"keyword\\u005fbp": 9999, "keyword_bp":'),
])
def test_duplicate_names_are_rejected_before_validation(saved, old, new):
    _, path = saved
    original = path.read_text(encoding="utf-8")
    assert original.count(old) == 1
    forged = original.replace(old, new, 1)
    # The conventional last-value-wins decoder sees the original snapshot.
    assert json.loads(forged) == json.loads(original)
    path.write_text(forged, encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(MemoryCorruptRecordError) as caught:
        MemorySystem.load(path)
    assert caught.value.code == "invalid_json"
    assert path.read_bytes() == before


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e9999", "-1e9999"])
def test_nonfinite_numbers_rejected_even_in_unused_nested_fields(saved, number):
    _, path = saved
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace('"schema":', f'"extra": [{{"value": {number}}}], "schema":', 1),
                    encoding="utf-8")
    with pytest.raises(MemoryCorruptRecordError) as caught:
        MemorySystem.load(path)
    assert caught.value.code == "invalid_json"


def test_excessive_nesting_is_typed(saved):
    _, path = saved
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace('"schema":', '"extra": ' + '[' * 2000 + '0' + ']' * 2000 + ', "schema":', 1), encoding="utf-8")
    with pytest.raises(MemoryCorruptRecordError) as caught:
        MemorySystem.load(path)
    assert caught.value.code == "invalid_json"


def test_clean_snapshot_and_weight_override(saved, tmp_path):
    system, path = saved
    loaded = MemorySystem.load(path)
    assert loaded.store.records() == system.store.records()
    assert loaded.save(tmp_path / "again.json").read_bytes() == path.read_bytes()
    config = MemoryConfig(weights=RetrievalWeights(0, 0, 10000))
    resumed = MemorySystem.load(path, config=config)
    assert resumed.config == config
    assert resumed.store.records() == system.store.records()


@pytest.mark.parametrize("kind,code", [
    ("utf8", "not_utf8"), ("syntax", "invalid_json"), ("config", "bad_config"),
    ("digest", "digest_mismatch"), ("schema", "unsupported_schema"),
])
def test_existing_error_codes(saved, kind, code):
    _, path = saved
    if kind == "utf8":
        path.write_bytes(b"\xff")
    elif kind == "syntax":
        path.write_text("{", encoding="utf-8")
    else:
        data = json.loads(path.read_text(encoding="utf-8"))
        if kind == "config":
            data["config"]["top_k"] = 0
        elif kind == "digest":
            data["records"][0]["text"] = "altered"
        else:
            data["schema"] = "unknown"
        path.write_text(json.dumps(data), encoding="utf-8")
    error = MemorySchemaError if kind == "schema" else MemoryCorruptRecordError
    with pytest.raises(error) as caught:
        MemorySystem.load(path)
    assert caught.value.code == code


def test_depth_limit_ignores_delimiters_and_escapes_in_strings(saved):
    _, path = saved
    text = path.read_text(encoding="utf-8")
    value = json.dumps('"\\' + '[' * 500)
    path.write_text(text.replace('"schema":', f'"extra": {value}, "schema":', 1),
                    encoding="utf-8")
    MemorySystem.load(path)


@pytest.mark.parametrize("depth,accepted", [(127, True), (128, False)])
def test_nesting_limit_counts_root_object(saved, depth, accepted):
    _, path = saved
    text = path.read_text(encoding="utf-8")
    nested = '[' * depth + '0' + ']' * depth
    path.write_text(text.replace('"schema":', f'"extra": {nested}, "schema":', 1),
                    encoding="utf-8")
    if accepted:
        MemorySystem.load(path)
    else:
        with pytest.raises(MemoryCorruptRecordError) as caught:
            MemorySystem.load(path)
        assert caught.value.code == "invalid_json"


def test_oversized_integer_is_typed(saved):
    _, path = saved
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace('"schema":', '"extra": ' + '9' * 5000 + ', "schema":', 1),
                    encoding="utf-8")
    with pytest.raises(MemoryCorruptRecordError) as caught:
        MemorySystem.load(path)
    assert caught.value.code == "invalid_json"


def test_snapshot_integer_limit_with_python_limit_disabled(saved, tmp_path):
    _, path = saved
    text = path.read_text(encoding="utf-8")
    snapshots = {}
    expected = []
    for sign in ("", "-"):
        for digits in (4300, 4301, 5000):
            number = sign + "9" * digits
            forged = text.replace('"schema":', f'"extra": [{number}], "schema":', 1)
            case = tmp_path / f"case{sign}{digits}.json"
            snapshots[case] = forged.encode("utf-8")
            case.write_bytes(snapshots[case])
            expected.append("loaded" if digits == 4300 else "invalid_json")

    script = """
import sys
from libreevolve.core.memory_system import MemoryCorruptRecordError, MemorySystem

assert sys.get_int_max_str_digits() == 0
for path in sys.argv[1:]:
    try:
        MemorySystem.load(path)
    except MemoryCorruptRecordError as exc:
        print(exc.code)
    else:
        print("loaded")
"""
    result = subprocess.run(
        [sys.executable, "-X", "int_max_str_digits=0", "-c", script, *snapshots],
        check=True, capture_output=True, text=True,
    )
    assert result.stdout.splitlines() == expected
    for case, before in snapshots.items():
        assert case.read_bytes() == before
