import hashlib
import json

import pytest

from libreevolve.core.prompt_table_export import (
    AtomicJsonlExportError,
    write_atomic_jsonl_records,
)


@pytest.mark.parametrize("bad_row", [None, [], [1, 2], "text", 42, 3.5, True])
@pytest.mark.parametrize("exists", [False, True])
def test_invalid_row_does_not_replace_table(tmp_path, bad_row, exists):
    target = tmp_path / "prompt_table.jsonl"
    previous = b'{"previous": [1, 2]}\n'
    if exists:
        target.write_bytes(previous)

    with pytest.raises(AtomicJsonlExportError) as error:
        write_atomic_jsonl_records(target, [{"valid": 1}, bad_row])

    assert error.value.operation == "serialize"
    assert isinstance(error.value.cause, ValueError)
    assert error.value.__cause__ is error.value.cause
    if exists:
        assert target.read_bytes() == previous
    else:
        assert not target.exists()
    assert list(tmp_path.glob(f".{target.name}.*.tmp")) == []


def test_serialized_count_mismatch_does_not_replace_table(tmp_path):
    class IncorrectLength(list):
        def __len__(self):
            return super().__len__() + 1

    target = tmp_path / "prompt_table.jsonl"
    target.write_bytes(b"previous\n")
    with pytest.raises(AtomicJsonlExportError) as error:
        write_atomic_jsonl_records(target, IncorrectLength([{"valid": 1}]))

    assert error.value.operation == "serialize"
    assert isinstance(error.value.cause, ValueError)
    assert target.read_bytes() == b"previous\n"
    assert list(tmp_path.glob(f".{target.name}.*.tmp")) == []


def test_nested_object_with_list_values_succeeds(tmp_path):
    target = tmp_path / "prompt_table.jsonl"
    row = {"nested": {"items": [1, None, {"values": [True, "text"]}]}}

    result = write_atomic_jsonl_records(target, [row])

    payload = target.read_bytes()
    assert json.loads(payload) == row
    assert result == {
        "record_count": 1,
        "bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
    }
    assert list(tmp_path.glob(f".{target.name}.*.tmp")) == []
