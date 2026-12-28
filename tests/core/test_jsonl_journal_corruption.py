"""Complete journal corruption must fail closed during inspection and replay."""

import json

import pytest

from libreevolve.core.jsonl_writer import JsonlWriter, JsonlWriterError


BAD_VALUES = [[], {}, None, 42, True, "unsupported"]


def _bytes(path):
    return path.read_bytes() if path.exists() else None


def _snapshot(writer):
    return tuple(
        _bytes(path)
        for path in (writer.path, writer.quarantine_path, writer.transaction_path)
    )


def _writer_with_transactions(tmp_path, kind):
    writer = JsonlWriter(tmp_path / "events.jsonl", tmp_path / "invalid.jsonl")
    writer.append({"id": 1}, operation_id="first")
    writer.append({"id": "middle"}, operation_id="middle")
    if kind == "repair":
        with writer.path.open("ab") as stream:
            stream.write(b'{"incomplete":')
        assert writer.repair_torn_final_records()["status"] == "repaired"
    writer.append({"id": 2}, operation_id="last")
    return writer


@pytest.mark.parametrize("kind", ["append", "repair"])
@pytest.mark.parametrize("field,terminal", [("event", False), ("event", True), ("operation", False)])
@pytest.mark.parametrize("bad_value", BAD_VALUES)
@pytest.mark.parametrize("torn_tail", [False, True])
def test_complete_corrupt_row_refused_without_mutation(
    tmp_path, kind, field, terminal, bad_value, torn_tail
):
    writer = _writer_with_transactions(tmp_path, kind)
    lines = writer.transaction_path.read_bytes().splitlines(keepends=True)
    rows = [json.loads(line) for line in lines]
    # Select a genuine start in the middle, leaving a valid committed suffix.
    index = next(
        i
        for i, row in enumerate(rows)
        if row["event"] == "transaction_started"
        and row["operation"] == kind
        and i > 0
    )
    if terminal:
        index += 1
    rows[index][field] = bad_value
    lines[index] = (json.dumps(rows[index]) + "\n").encode()
    assert index + 1 < len(lines)
    payload = b"".join(lines) + (b'{"torn":' if torn_tail else b"")
    writer.transaction_path.write_bytes(payload)
    writer.index_path.unlink(missing_ok=True)
    before = _snapshot(writer)

    with pytest.raises(JsonlWriterError):
        writer.journal_records()
    assert _snapshot(writer) == before

    with pytest.raises(JsonlWriterError):
        JsonlWriter(writer.path, writer.quarantine_path).recover()
    assert _snapshot(writer) == before


def test_interrupted_append_recovers_once_with_cold_index(tmp_path, monkeypatch):
    writer = JsonlWriter(tmp_path / "events.jsonl", tmp_path / "invalid.jsonl")
    writer.append({"id": 1}, operation_id="first")

    def interrupted(*args, **kwargs):
        raise OSError("interrupted after journal start")

    with monkeypatch.context() as patch:
        patch.setattr(JsonlWriter, "_apply_transaction", interrupted)
        with pytest.raises(OSError, match="interrupted"):
            writer.append({"id": 2}, operation_id="pending")

    writer.index_path.unlink(missing_ok=True)
    restarted = JsonlWriter(writer.path, writer.quarantine_path)
    assert restarted.recover().recovered_transactions == 1
    after = _snapshot(restarted)
    assert restarted.recover().recovered_transactions == 0
    assert _snapshot(restarted) == after
    assert [json.loads(line) for line in writer.path.read_text().splitlines()] == [
        {"id": 1}, {"id": 2}
    ]
