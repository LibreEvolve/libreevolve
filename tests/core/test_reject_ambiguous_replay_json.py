"""Replay audits must not discard ambiguous or non-finite JSON evidence."""

import json

import pytest

from libreevolve.core.replay_audit import (
    FINDING_ARTIFACT_UNREADABLE,
    audit_replay_pair,
    audit_run_identifiers,
)


def _write(root, artifact, content):
    root.mkdir(exist_ok=True)
    (root / artifact).write_text(content, encoding="utf-8")


def _assert_unreadable(findings, artifact):
    assert any(
        f.code == FINDING_ARTIFACT_UNREADABLE
        and f.artifact == artifact
        and f.detail == "invalid JSON"
        for f in findings
    )


@pytest.mark.parametrize("side", ["left", "right", "both"])
@pytest.mark.parametrize(
    ("artifact", "invalid", "valid"),
    [
        ("manifest.json", '{"data":[{"secret_name":1,"secret_name":2}]}', '{"data":[{"secret_name":2}]}'),
        ("manifest.json", '{"elapsed_seconds":{"secret_name":1,"secret_name":2}}', '{"elapsed_seconds":2}'),
        ("history.jsonl", '{"id":"first"}\n\n{"id":"hidden_id","id":"second"}\n', '{"id":"first"}\n{"id":"second"}\n'),
        ("history.jsonl", '{"id":"first"}\n{"recursion depth":1,"recursion depth":2}\n', '{"id":"first"}\n{}\n'),
        ("manifest.json", '{"data":[1e999]}', '{"data":[1]}'),
        ("manifest.json", '{"elapsed_seconds":-1e999}', '{"elapsed_seconds":1}'),
        ("manifest.json", '{"data":NaN}', '{"data":1}'),
    ],
)
def test_pair_rejects_ambiguous_json_without_disclosing_values(tmp_path, side, artifact, invalid, valid):
    left, right = tmp_path / "left", tmp_path / "right"
    _write(left, artifact, invalid if side in {"left", "both"} else valid)
    _write(right, artifact, invalid if side in {"right", "both"} else valid)
    report = audit_replay_pair(left, right)
    assert not report.ok
    _assert_unreadable(report.findings, artifact)
    rendered = json.dumps(report.to_record())
    assert "secret_name" not in rendered
    assert "hidden_id" not in rendered
    assert "recursion depth" not in rendered
    assert "1e999" not in rendered


@pytest.mark.parametrize("artifact", ["history.jsonl", "prompt_history.jsonl", "archive_events.jsonl"])
@pytest.mark.parametrize("invalid", [
    '{"data":{"secret_name":1,"secret_name":2}}',
    '{"recursion depth":1,"recursion depth":2}',
    '{"elapsed_seconds":[1e999]}',
])
def test_identifier_audit_rejects_invalid_streams(tmp_path, artifact, invalid):
    _write(tmp_path, artifact, '{}\n\n' + invalid + '\n')
    report = audit_run_identifiers(tmp_path)
    assert not report.ok
    _assert_unreadable(report.findings, artifact)
    rendered = json.dumps(report.to_record())
    assert "secret_name" not in rendered
    assert "recursion depth" not in rendered
    assert "1e999" not in rendered


def test_valid_reordered_objects_arrays_blank_lines_and_timings_match(tmp_path):
    left, right = tmp_path / "left", tmp_path / "right"
    _write(left, "manifest.json", '{"values":[{"a":1,"b":2},3],"elapsed_seconds":1}')
    _write(right, "manifest.json", '{"elapsed_seconds":2,"values":[{"b":2,"a":1},3]}')
    _write(left, "history.jsonl", '\n{"id":"candidate-seed-0-abababababababab","created_at":"first"}\n\n')
    _write(right, "history.jsonl", '{"created_at":"second","id":"candidate-seed-0-abababababababab"}\n')
    report = audit_replay_pair(left, right)
    assert report.ok
    assert report.digests_match
    assert report.left.ok and report.right.ok
