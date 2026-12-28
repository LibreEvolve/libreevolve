"""Malformed saved evidence keeps its position and never leaks into reports."""

import hashlib
import json

import pytest

from libreevolve.core.replay_audit import audit_replay_pair, audit_run_identifiers


PROGRAM = "candidate-seed-0-abababababababab"
PROMPT = "prompt-seed-0-abababababababab"


def write_run(root, history, prompts=None, archive=None):
    root.mkdir()
    streams = {"history.jsonl": history}
    if prompts is not None:
        streams["prompt_history.jsonl"] = prompts
    if archive is not None:
        streams["archive_events.jsonl"] = archive
    for name, rows in streams.items():
        (root / name).write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    return {p.name: p.read_bytes() for p in root.iterdir()}


def findings(report):
    return {(f.code, f.artifact, f.path) for f in report.findings}


@pytest.mark.parametrize("value", [[], {"sensitive_payload": 1}, 4, True])
@pytest.mark.parametrize("field", ["parent_id", "prompt_program_id"])
def test_malformed_references_single_and_pair(tmp_path, value, field):
    row = {"id": PROGRAM, "parent_id": None, "metadata": {"prompt_program_id": PROMPT}}
    if field == "parent_id":
        row[field] = value
        path = "/1/parent_id"
    else:
        row["metadata"][field] = value
        path = "/1/metadata/prompt_program_id"
    prompt_rows = [{"event": "add", "program": {"id": PROMPT}}]
    left, right = tmp_path / "left", tmp_path / "right"
    snapshots = [write_run(left, ["sensitive_payload", row], prompt_rows),
                 write_run(right, ["sensitive_payload", row], prompt_rows)]
    for root in (left, right):
        report = audit_run_identifiers(root)
        assert not report.ok
        assert ("artifact_unreadable", "history.jsonl", "/0") in findings(report)
        assert ("artifact_unreadable", "history.jsonl", path) in findings(report)
        assert "sensitive_payload" not in json.dumps(report.to_record())
    pair = audit_replay_pair(left, right)
    assert ("artifact_unreadable", "history.jsonl", path) in findings(pair.left)
    assert ("artifact_unreadable", "history.jsonl", path) in findings(pair.right)
    assert "sensitive_payload" not in json.dumps(pair.to_record())
    for root, before in zip((left, right), snapshots):
        assert {p.name: p.read_bytes() for p in root.iterdir()} == before


@pytest.mark.parametrize("side", ["left", "right"])
@pytest.mark.parametrize("field", ["parent_id", "prompt_program_id"])
def test_pair_reports_malformed_reference_on_either_side(tmp_path, side, field):
    left, right = tmp_path / "left", tmp_path / "right"
    for name, root in (("left", left), ("right", right)):
        value = [] if name == side else None
        row = {"id": PROGRAM}
        if field == "parent_id":
            row[field] = value
            path = "/0/parent_id"
        else:
            row["metadata"] = {field: value}
            path = "/0/metadata/prompt_program_id"
        write_run(root, [row])
    pair = audit_replay_pair(left, right)
    assert ("artifact_unreadable", "history.jsonl", path) in findings(getattr(pair, side))
    assert getattr(pair, "right" if side == "left" else "left").ok
    json.dumps(pair.to_record())


@pytest.mark.parametrize("artifact", ["prompt_history.jsonl", "archive_events.jsonl"])
def test_non_object_stream_records_report_original_positions(tmp_path, artifact):
    root = tmp_path / "run"
    kwargs = {"prompts" if artifact.startswith("prompt") else "archive": [3, {}]}
    write_run(root, [], **kwargs)
    report = audit_run_identifiers(root)
    assert ("artifact_unreadable", artifact, "/0") in findings(report)


def test_bad_metadata_and_prompt_type_without_optional_stream(tmp_path):
    root = tmp_path / "run"
    write_run(root, [{"id": PROGRAM, "metadata": []},
                     {"id": "another", "metadata": {"prompt_program_id": []}}])
    report = audit_run_identifiers(root)
    assert ("artifact_unreadable", "history.jsonl", "/0/metadata") in findings(report)
    assert ("artifact_unreadable", "history.jsonl", "/1/metadata/prompt_program_id") in findings(report)


def test_valid_links_null_parent_and_absent_streams(tmp_path):
    left, right = tmp_path / "left", tmp_path / "right"
    history = [{"id": PROGRAM, "parent_id": None},
               {"id": "candidate-seed-1-abababababababab", "parent_id": PROGRAM,
                "metadata": {"prompt_program_id": PROMPT}}]
    prompts = [{"event": "add", "program": {"id": PROMPT}}]
    snapshots = [write_run(root, history, prompts) for root in (left, right)]
    pair = audit_replay_pair(left, right)
    assert pair.ok and pair.left.ok and pair.right.ok and pair.digests_match
    assert not pair.left.findings and not pair.right.findings
    json.dumps(pair.to_record())
    for root, before in zip((left, right), snapshots):
        assert {p.name: p.read_bytes() for p in root.iterdir()} == before
    empty = tmp_path / "empty"
    write_run(empty, [{"id": PROGRAM, "parent_id": None}])
    assert audit_run_identifiers(empty).ok


@pytest.mark.parametrize(
    ("field", "path"),
    [
        ("parent_id", "/0/parent_id"),
        ("prompt_program_id", "/0/metadata/prompt_program_id"),
    ],
)
@pytest.mark.parametrize("nested", [False, True])
def test_pair_keeps_private_reference_keys_out_of_paths(tmp_path, field, path, nested):
    left, right = tmp_path / "left", tmp_path / "right"
    for root, obj in ((left, {"private_label": 1}), (right, {})):
        reference = {field: [obj] if nested else obj}
        fields = reference if field == "parent_id" else {"metadata": reference}
        write_run(root, [{"id": PROGRAM, **fields}])

    pair = audit_replay_pair(left, right)
    assert "private_label" not in json.dumps(pair.to_record())
    assert ("identity_drift", "history.jsonl", path) in findings(pair)


@pytest.mark.parametrize(
    ("left_row", "right_row", "path"),
    [
        ([{"private_label": 1}], [{}], "/0"),
        ({"metadata": [{"private_label": 1}]}, {"metadata": [{}]}, "/0/metadata"),
    ],
)
def test_pair_stops_at_malformed_record_or_metadata(tmp_path, left_row, right_row, path):
    left, right = tmp_path / "left", tmp_path / "right"
    write_run(left, [left_row])
    write_run(right, [right_row])
    pair = audit_replay_pair(left, right)
    assert "private_label" not in json.dumps(pair.to_record())
    assert ("content_drift", "history.jsonl", path) in findings(pair)


def test_null_metadata_is_unreadable_but_omission_is_valid(tmp_path):
    left, right = tmp_path / "left", tmp_path / "right"
    write_run(left, [{"id": PROGRAM, "metadata": None}])
    write_run(right, [{"id": PROGRAM}])
    pair = audit_replay_pair(left, right)
    assert findings(pair.left) == {("artifact_unreadable", "history.jsonl", "/0/metadata")}
    assert pair.right.ok and not pair.right.findings


def test_escaped_surrogate_in_malformed_parent_preserves_findings(tmp_path):
    left, right = tmp_path / "left", tmp_path / "right"
    for root in (left, right):
        write_run(root, [{"id": PROGRAM, "parent_id": ["\ud800"]}])
    expected = {("artifact_unreadable", "history.jsonl", "/0/parent_id")}
    single = audit_run_identifiers(left)
    assert findings(single) == expected
    pair = audit_replay_pair(left, right)
    assert findings(pair.left) == findings(pair.right) == expected
    assert pair.left.digests.lineage == pair.right.digests.lineage == single.digests.lineage
    json.dumps(pair.to_record(), ensure_ascii=False).encode("utf-8")


def test_pair_keeps_malformed_program_and_prompt_ids_private(tmp_path):
    left, right = tmp_path / "left", tmp_path / "right"
    for root, value in ((left, {"private_label": 1}), (right, {})):
        write_run(root, [{"id": value}], [{"event": "add", "program": {"id": value}}])
    pair = audit_replay_pair(left, right)
    assert "private_label" not in json.dumps(pair.to_record())
    assert ("identity_drift", "history.jsonl", "/0/id") in findings(pair)
    assert ("identity_drift", "prompt_history.jsonl", "/0/program/id") in findings(pair)


def test_lineage_digest_preserves_utf8_for_opaque_ids(tmp_path):
    root = tmp_path / "run"
    write_run(root, [{"id": "café"}, {"id": PROGRAM, "parent_id": "café"}])
    lineage = json.dumps([["café", None], [PROGRAM, "café"]], ensure_ascii=False, separators=(",", ":"))
    assert audit_run_identifiers(root).digests.lineage == hashlib.sha256(lineage.encode()).hexdigest()
