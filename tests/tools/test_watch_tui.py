import json

import pytest

from libreevolve.tools.watch_tui import SnapshotError, WatchReader, render_snapshot


def append(path, record):
    with path.open("ab") as stream:
        stream.write((json.dumps(record, ensure_ascii=False) + "\n").encode())


def test_incremental_snapshot_and_read_only(tmp_path):
    (tmp_path / "manifest.json").write_text(json.dumps({"runtime": {"consumed": {"evaluations": 2, "llm_tokens": 0}}, "config": {"max_evaluations": 5}}))
    append(tmp_path / "history.jsonl", {"fitness": 1.5, "evaluation": {"is_valid": True}})
    append(tmp_path / "archive_events.jsonl", {"event_type": "admission", "admitted": True, "island_id": 1, "selection_score": 1.5})
    append(tmp_path / "llm_calls.jsonl", {"backend_name": "arm", "usage": {"total_tokens": 0}})
    append(tmp_path / "llm_calls.jsonl", {"record_type": "reward", "backend_name": "arm"})
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    reader = WatchReader(tmp_path)
    first = reader.snapshot()
    assert first.valid_count == 1 and first.history_count == 1
    assert first.island_best == {1: 1.5}
    assert first.backends == {"arm": 1}
    assert first.tokens_reported == 0 and first.calls_without_tokens == 0
    assert first.consumed["evaluations"] == 2 and first.limits["max_evaluations"] == 5
    assert reader.snapshot() == first
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    append(tmp_path / "history.jsonl", {"evaluation": {"is_valid": False}})
    append(tmp_path / "llm_calls.jsonl", {"backend_name": "arm"})
    second = reader.snapshot()
    assert (second.valid_count, second.history_count) == (1, 2)
    assert second.backends == {"arm": 2} and second.calls_without_tokens == 1


def test_split_tail_utf8_and_missing(tmp_path):
    reader = WatchReader(tmp_path)
    empty = reader.snapshot()
    assert empty.tokens_reported is None
    assert empty.stream_status["history.jsonl"] == "missing"
    path = tmp_path / "llm_calls.jsonl"
    raw = json.dumps({"backend_name": "café"}, ensure_ascii=False).encode() + b"\n"
    cut = raw.index(b"\xc3") + 1
    path.write_bytes(raw[:cut])
    assert reader.snapshot().backends == {}
    with path.open("ab") as stream:
        stream.write(raw[cut:])
    assert reader.snapshot().backends == {"café": 1}


@pytest.mark.parametrize("bad", [b'{"a":1,"a":2}\n', b'{"a":NaN}\n', b'[]\n', b'\xff\n', b'{bad}\n'])
def test_malformed_complete_records_fail_without_advancing(tmp_path, bad):
    path = tmp_path / "history.jsonl"
    path.write_bytes(b'{"evaluation":{"is_valid":true}}\n' + bad + b'{}\n')
    reader = WatchReader(tmp_path)
    for _ in range(2):
        with pytest.raises(SnapshotError, match="history.jsonl.*line 2"):
            reader.snapshot()
    path.write_bytes(b'{"evaluation":{"is_valid":false}}\n')
    result = reader.snapshot()
    assert result.history_count == 1 and result.valid_count == 0


def test_replacement_truncation_and_disappearance(tmp_path):
    path = tmp_path / "llm_calls.jsonl"
    append(path, {"backend_name": "old"})
    reader = WatchReader(tmp_path)
    assert reader.snapshot().backends == {"old": 1}
    replacement = tmp_path / "replacement"
    append(replacement, {"backend_name": "new"})
    replacement.replace(path)
    assert reader.snapshot().backends == {"new": 1}
    path.write_bytes(b'')
    assert reader.snapshot().backends == {}
    append(path, {"backend_name": "again"})
    assert reader.snapshot().backends == {"again": 1}
    path.unlink()
    assert reader.snapshot().stream_status["llm_calls.jsonl"] == "missing"
    assert reader.snapshot().backends == {}


def test_manifest_strict_and_terminal_safe(tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text('{"runtime":{},"runtime":{}}')
    with pytest.raises(SnapshotError, match="manifest.json"):
        WatchReader(tmp_path).snapshot()
    manifest.write_text('{}')
    append(tmp_path / "llm_calls.jsonl", {"backend_name": "bad\u001b[2J\n" + "x" * 500})
    rendered = render_snapshot(WatchReader(tmp_path).snapshot())
    assert "\x1b" not in rendered
    assert "unknown" in rendered
    assert len(rendered) < 3000


def test_refresh_is_transactional_and_does_not_write_on_failure(tmp_path):
    history = tmp_path / "history.jsonl"
    calls = tmp_path / "llm_calls.jsonl"
    append(history, {"evaluation": {"is_valid": True}})
    calls.write_bytes(b'{"backend_name": NaN}\n')
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    reader = WatchReader(tmp_path)
    with pytest.raises(SnapshotError):
        reader.snapshot()
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    calls.write_bytes(b'{"backend_name":"good"}\n')
    result = reader.snapshot()
    assert result.history_count == 1 and result.valid_count == 1
    assert result.backends == {"good": 1}


def test_rewrite_growing_same_file_resets_and_runtime_limits(tmp_path):
    path = tmp_path / "llm_calls.jsonl"
    append(path, {"backend_name": "old"})
    reader = WatchReader(tmp_path)
    reader.snapshot()
    path.write_bytes(b'{"backend_name":"replacement-longer"}\n')
    (tmp_path / "manifest.json").write_text(json.dumps({"runtime": {
        "consumed": {"llm_calls": 1, "runtime_seconds": 0},
        "limits": {"max_llm_calls": 4, "max_runtime_seconds": 12}}}))
    result = reader.snapshot()
    assert result.backends == {"replacement-longer": 1}
    output = render_snapshot(result)
    assert "llm_calls: 1 / 4" in output
    assert "runtime_seconds: 0 / 12" in output


def test_only_admitted_scores_and_call_records_count(tmp_path):
    events = tmp_path / "archive_events.jsonl"
    for record in [
        {"event_type": "admission", "island_id": 0, "admitted": True, "selection_score": -3},
        {"event_type": "admission", "island_id": 0, "admitted": False, "selection_score": 50},
        {"event_type": "migration", "island_id": 0, "admitted": True, "selection_score": 80},
    ]:
        append(events, record)
    assert WatchReader(tmp_path).snapshot().island_best == {0: -3}


def test_strict_manifest_rejects_nonfinite_and_nonobject(tmp_path):
    path = tmp_path / "manifest.json"
    for raw in ('{"v":1e999}', '{"v":Infinity}', '[]'):
        path.write_text(raw)
        with pytest.raises(SnapshotError, match="manifest.json"):
            WatchReader(tmp_path).snapshot()


def test_completed_generations_uses_recorded_limit(tmp_path):
    (tmp_path / "manifest.json").write_text(json.dumps({"runtime": {
        "consumed": {"generations_started": 4, "generations_completed": 3},
        "limits": {"max_generations": 10}}}))
    output = render_snapshot(WatchReader(tmp_path).snapshot())
    assert "generations_completed: 3 / 10" in output
    assert "generations_started: 4 / unknown" in output


def test_rewrite_during_accumulation_is_detected_on_next_refresh(tmp_path, monkeypatch):
    path = tmp_path / "llm_calls.jsonl"
    old = b'{"backend_name":"old"}\n'
    new = b'{"backend_name":"new"}\n'
    path.write_bytes(old)
    reader = WatchReader(tmp_path)
    accumulate = reader._accumulate
    rewritten = False

    def rewrite_after_accumulate(name, state, row):
        nonlocal rewritten
        accumulate(name, state, row)
        if name == "llm_calls.jsonl" and not rewritten:
            path.write_bytes(new)
            rewritten = True

    monkeypatch.setattr(reader, "_accumulate", rewrite_after_accumulate)
    assert reader.snapshot().backends == {"old": 1}
    assert reader.snapshot().backends == {"new": 1}


def test_backend_counts_keep_slot_and_name_across_refreshes(tmp_path):
    path = tmp_path / "llm_calls.jsonl"
    reader = WatchReader(tmp_path)
    name = "ollama:" + "x" * 60
    append(path, {"backend_idx": 1, "backend_name": name})
    append(path, {"backend_idx": 0, "backend_name": name})
    reader.snapshot()
    append(path, {"backend_idx": 1, "backend_name": name})
    append(path, {"backend_idx": 1, "backend_name": "other"})
    append(path, {"backend_name": name})
    snapshot = reader.snapshot()
    assert snapshot.backends == {
        (0, name): 1, (1, name): 2, (1, "other"): 1, name: 1,
    }
    lines = render_snapshot(snapshot).splitlines()
    assert f"  [0] {name[:48]}: 1" in lines
    assert f"  [1] {name[:48]}: 2" in lines
    assert f"  {name[:48]}: 1" in lines


def test_invalid_backend_indices_fall_back_to_name(tmp_path):
    path = tmp_path / "llm_calls.jsonl"
    for index in (None, True, -1, 1.0, "1", [], 1):
        append(path, {"backend_idx": index, "backend_name": "arm"})
    assert WatchReader(tmp_path).snapshot().backends == {"arm": 6, (1, "arm"): 1}
