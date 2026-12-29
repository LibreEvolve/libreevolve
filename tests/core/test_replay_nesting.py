"""Deep saved JSON is reported safely by both replay audit entry points."""

import json

import pytest

from libreevolve.core.replay_audit import audit_replay_pair, audit_run_identifiers


def _nested(depth: int) -> str:
    return '{"x":' * depth + "0" + "}" * depth


def _write(root, name, content):
    root.mkdir(exist_ok=True)
    path = root / name
    path.write_bytes(content.encode("utf-8"))
    return path


def _matches(findings, artifact, path):
    return any(
        finding.code == "artifact_unreadable"
        and finding.artifact == artifact
        and finding.path == path
        for finding in findings
    )


@pytest.mark.parametrize("side", ["left", "right", "both"])
@pytest.mark.parametrize(
    ("artifact", "row_path"),
    [
        ("manifest.json", ""),
        ("history.jsonl", "/1"),
        ("archive_events.jsonl", "/0"),
    ],
)
def test_deep_json_reports_unreadable_and_preserves_other_findings(tmp_path, side, artifact, row_path):
    left, right = tmp_path / "left", tmp_path / "right"
    ordinary = '{"id":"candidate-seed-0-abababababababab","value":1}'
    deep_record = '{"payload":' + _nested(1100) + '}'
    snapshots = {}
    for label, root in (("left", left), ("right", right)):
        is_deep = side in {label, "both"}
        if artifact == "manifest.json":
            content = '{"payload":' + _nested(1100) + '}' if is_deep else '{"payload":0}'
            content += '\n'
        elif artifact == "history.jsonl":
            content = ordinary + "\n" + (deep_record if is_deep else '{"id":"second"}') + "\n"
        else:
            content = (deep_record if is_deep else '{"event":"ok"}') + "\n"
        path = _write(root, artifact, content)
        snapshots[root] = path.read_bytes()
    # An unrelated artifact difference must still be reported.
    _write(left, "notes.json", '{"value":"left"}')
    _write(right, "notes.json", '{"value":"right"}')

    pair = audit_replay_pair(left, right)
    assert not pair.ok
    assert _matches(pair.findings, artifact, row_path)
    assert any(f.code == "content_drift" and f.artifact == "notes.json" for f in pair.findings)
    for label, report in (("left", pair.left), ("right", pair.right)):
        expected = artifact != "manifest.json" and side in {label, "both"}
        assert _matches(report.findings, artifact, row_path) is expected
    if side == "both" and artifact != "manifest.json":
        assert _matches(pair.left.findings, artifact, row_path)
        assert _matches(pair.right.findings, artifact, row_path)
    assert pair.to_record() == audit_replay_pair(left, right).to_record()
    rendered = json.dumps(pair.to_record())
    assert '"x"' not in rendered
    for root, before in snapshots.items():
        assert (root / artifact).read_bytes() == before

    for label, root in (("left", left), ("right", right)):
        report = audit_run_identifiers(root)
        assert _matches(report.findings, artifact, row_path) is (
            artifact != "manifest.json" and side in {label, "both"}
        )
        assert '"x"' not in json.dumps(report.to_record())


def test_normal_nesting_and_crlf_jsonl_remain_readable(tmp_path):
    left, right = tmp_path / "left", tmp_path / "right"
    row = '{"id":"candidate-seed-0-abababababababab","metadata":{"normal":{"nested":[1,{"ok":true}]}}}'
    for root in (left, right):
        _write(root, "history.jsonl", row + "\r\n\r\n")
        _write(root, "archive_events.jsonl", '{"event":"kept","metadata":{"nested":true}}\r\n')
    pair = audit_replay_pair(left, right)
    assert pair.ok and pair.left.ok and pair.right.ok
    assert audit_run_identifiers(left).ok
