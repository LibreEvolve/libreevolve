from pathlib import Path

import pytest

from libreevolve.core.jsonl import (
    StrictJsonlError,
    iter_strict_jsonl_objects,
    load_strict_json_object,
)


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e9999", "-1e9999"])
def test_nonfinite_numbers_are_rejected_by_both_readers(tmp_path: Path, number: str):
    path = tmp_path / "artifact"
    record = f'{{"private_marker": "do not print", "nested": [0, {{"values": [{number}]}}]}}'
    path.write_text(record, encoding="utf-8")
    with pytest.raises(StrictJsonlError, match="Malformed manifest label:.*non-finite") as exc:
        load_strict_json_object(path, source="manifest label")
    assert "private_marker" not in str(exc.value)
    assert "do not print" not in str(exc.value)
    assert path.read_text(encoding="utf-8") == record

    contents = '{"ok": true}\n' + record + '\n'
    path.write_text(contents, encoding="utf-8")
    rows = iter_strict_jsonl_objects(path, stream_name="history label")
    assert next(rows) == {"ok": True}
    with pytest.raises(StrictJsonlError, match="Malformed history label at line 2:.*non-finite") as exc:
        next(rows)
    assert "private_marker" not in str(exc.value)
    assert "do not print" not in str(exc.value)
    assert path.read_text(encoding="utf-8") == contents


def test_finite_numbers_and_number_spellings_in_strings_are_accepted(tmp_path: Path):
    path = tmp_path / "artifact"
    record = '{"values": [1e2, -2.5e-3, 1e-9999, "NaN", "Infinity", "-Infinity", "1e9999"]}'
    expected = {"values": [100.0, -0.0025, 0.0, "NaN", "Infinity", "-Infinity", "1e9999"]}
    path.write_text(record, encoding="utf-8")
    assert load_strict_json_object(path) == expected
    path.write_text(record + '\n', encoding="utf-8")
    assert list(iter_strict_jsonl_objects(path)) == [expected]


@pytest.mark.parametrize("tail", [b"", b'{"torn":'])
def test_repair_preserves_complete_malformed_line(tmp_path: Path, tail: bytes):
    path = tmp_path / "history.jsonl"
    quarantine = tmp_path / "invalid.jsonl"
    complete = b'{"ok": true}\n{"values": [1e9999]}\n'
    path.write_bytes(complete + tail)
    rows = iter_strict_jsonl_objects(
        path, stream_name="history", repair_torn_final_record=True, quarantine_path=quarantine
    )
    assert next(rows) == {"ok": True}
    with pytest.raises(StrictJsonlError, match="Malformed history at line 2:.*non-finite"):
        next(rows)
    assert path.read_bytes() == complete
    assert quarantine.exists() == bool(tail)


@pytest.mark.parametrize("record", ['{"nested": {"key": 1, "key": 2}}', '[1, 2]'])
def test_existing_duplicate_and_object_requirements_remain(tmp_path: Path, record: str):
    path = tmp_path / "artifact"
    path.write_text(record, encoding="utf-8")
    with pytest.raises(StrictJsonlError):
        load_strict_json_object(path)
    path.write_text(record + '\n', encoding="utf-8")
    with pytest.raises(StrictJsonlError):
        list(iter_strict_jsonl_objects(path))
