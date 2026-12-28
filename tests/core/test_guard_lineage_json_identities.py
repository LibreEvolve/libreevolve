import json

import pytest

from libreevolve.core.proposal_lineage import (
    LineageReadError,
    RunLineage,
    build_proposal_lineage,
    read_run_lineage,
)


def write_stream(path, rows):
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")


@pytest.mark.parametrize(
    ("stream", "bad_row"),
    [
        ("history.jsonl", '{"id":"one","id":"two"}'),
        ("history.jsonl", '{"id":"child","parent_id":"one","parent_id":"two"}'),
        ("history.jsonl", '{"id":"child","metadata":{"proposal_lineage":{"program_id":"one","program_id":"two"}}}'),
        ("history.jsonl", '{"id":"child","metadata":{"proposal_lineage":{"calls":[{"call_id":"one","call_id":"two"}]}}}'),
        ("llm_calls.jsonl", '{"id":"one","id":"two"}'),
        ("llm_calls.jsonl", '{"id":"one","backend_metadata":{"model":"one","model":"two"}}'),
        ("llm_calls.jsonl", '{"id":"one","backend_idx":0,"backend_idx":1}'),
    ],
)
def test_duplicate_names_fail_at_physical_line(tmp_path, stream, bad_row):
    write_stream(tmp_path / "history.jsonl", ['{"id":"seed"}'])
    write_stream(tmp_path / stream, ["", "  ", bad_row])
    with pytest.raises(LineageReadError) as error:
        read_run_lineage(tmp_path)
    assert f"{stream}:3" in str(error.value)
    assert bad_row not in str(error.value)


@pytest.mark.parametrize("bad", [b'{"id": "private-value",', b'{"id":"private-value\xff"}'])
def test_decode_errors_report_physical_line_without_content(tmp_path, bad):
    (tmp_path / "history.jsonl").write_bytes(b'\n{"id":"seed"}\n\n' + bad + b'\n')
    with pytest.raises(LineageReadError) as error:
        read_run_lineage(tmp_path)
    assert "history.jsonl:4" in str(error.value)
    assert "private-value" not in str(error.value)


@pytest.mark.parametrize("stream", ["history.jsonl", "llm_calls.jsonl"])
@pytest.mark.parametrize(
    "bad_row",
    ['{"secret":' + '9' * 5000 + '}', '{"secret":' + '[' * 10000],
    ids=["oversized-integer", "excessive-nesting"],
)
def test_parser_limits_report_location_without_content(tmp_path, stream, bad_row):
    write_stream(tmp_path / "history.jsonl", ['{"id":"seed"}'])
    write_stream(tmp_path / stream, ["", "  ", bad_row])
    with pytest.raises(LineageReadError) as error:
        read_run_lineage(tmp_path)
    assert str(error.value) == f"cannot decode {stream}:3"


def test_repeated_call_ids_rejected_and_rewards_ignored(tmp_path):
    write_stream(tmp_path / "history.jsonl", ['{"id":"seed"}'])
    rows = ['{"id":"call","record_type":"call"}', '{"id":"call","record_type":"reward"}']
    write_stream(tmp_path / "llm_calls.jsonl", rows)
    assert read_run_lineage(tmp_path).call("call")["record_type"] == "call"
    write_stream(tmp_path / "llm_calls.jsonl", rows + ['{"id":"call","record_type":"call"}'])
    with pytest.raises(LineageReadError, match="duplicate.*call"):
        read_run_lineage(tmp_path)
    with pytest.raises(LineageReadError, match="duplicate.*call"):
        RunLineage([], [{"id": "call"}, {"id": "call"}])


def test_legacy_and_recorded_lineage_and_identity_diagnostics(tmp_path):
    call = {"id": "call", "backend_idx": 0, "backend_name": "backend", "model": "model", "role": "mutation"}
    seed = {"id": "seed", "generation": 0, "parent_id": None, "lineage": [], "metadata": {"candidate_type": "seed"}}
    metadata = {"candidate_type": "generated", "backend_idx": 0, "llm_calls": [call]}
    child = {"id": "child", "generation": 1, "parent_id": "seed", "lineage": ["seed"], "metadata": metadata}
    recorded = build_proposal_lineage(program_id="child", generation=1, parent_id="seed", lineage=["seed"], metadata=metadata)
    metadata["proposal_lineage"] = recorded
    write_stream(tmp_path / "history.jsonl", [json.dumps(seed), json.dumps(child)])
    write_stream(tmp_path / "llm_calls.jsonl", [json.dumps(call)])
    run = read_run_lineage(tmp_path)
    assert run.get("seed").source == "derived"
    assert run.get("child").source == "recorded"
    assert [row.program_id for row in run.ancestry("child")] == ["seed", "child"]
    assert run.call("call") == call
    assert run.check() == []
    recorded["program_id"] = "other"
    write_stream(tmp_path / "history.jsonl", [json.dumps(seed), json.dumps(child)])
    run = read_run_lineage(tmp_path)
    assert run.get("child").program_id == "child"
    assert "program_id_mismatch" in {issue.code for issue in run.check()}
