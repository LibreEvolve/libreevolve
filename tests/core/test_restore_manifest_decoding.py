"""Strict saved-manifest decoding before any restore work begins."""

import json
import traceback
from unittest.mock import Mock

import pytest

from libreevolve.core import runtime_restore as rr
from libreevolve.core.config import Config


PRIVATE = "private-document-marker"
MALFORMED = [
    '{"config": {}, "problem": {}, "extra": [{"x": 1e999}]}',
    '{"config": {}, "problem": {}, "extra": [{"x": -1e999}]}',
    '{"config": {}, "problem": {}, "extra": ' + '[' * 100000 + '0' + ']' * 100000 + '}',
    '{"config": {}, "problem": {}, "extra": {"x": 1, "x": 2}}',
    '{"config": {}, "problem": {}, "extra": NaN}',
    '{"config": {}, "problem": {}, "extra": ' + '9' * 5000 + '}',
]


@pytest.mark.parametrize("document", MALFORMED)
@pytest.mark.parametrize("planning", [False, True])
def test_malformed_manifest_fails_before_restore(tmp_path, monkeypatch, document, planning):
    path = tmp_path / "manifest.json"
    path.write_text(document.replace('"extra":', f'"{PRIVATE}":', 1), encoding="utf-8")
    archive = tmp_path / "archive_events.jsonl"
    archive.write_text("unchanged archive", encoding="utf-8")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    compatibility = Mock(side_effect=AssertionError("compatibility reached"))
    checkpoint = Mock(side_effect=AssertionError("checkpoint reached"))
    replay = Mock(side_effect=AssertionError("replay reached"))
    monkeypatch.setattr(rr, "validate_restore_compatibility", compatibility)
    monkeypatch.setattr(rr, "_load_checkpoint", checkpoint)
    monkeypatch.setattr(rr, "_replay_archive", replay)

    with pytest.raises(rr.RuntimeRestoreTamperError) as caught:
        if planning:
            rr.plan_runtime_restore(tmp_path, Config(), objective_schema={}, problem_dir=tmp_path)
        else:
            rr.read_run_manifest(tmp_path)
    assert caught.value.code == "manifest_malformed"
    assert PRIVATE not in str(caught.value)
    assert PRIVATE not in json.dumps(caught.value.diagnostic())
    assert PRIVATE not in "".join(traceback.format_exception(caught.value))
    compatibility.assert_not_called()
    checkpoint.assert_not_called()
    replay.assert_not_called()
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_finite_exponents_are_read_and_reach_planning(tmp_path, monkeypatch):
    (tmp_path / "manifest.json").write_text(
        '{"config": {}, "problem": {}, "extra": [1e2, {"x": -2.5e-3}]}', encoding="utf-8"
    )
    manifest = rr.read_run_manifest(tmp_path)
    assert manifest["extra"] == [100.0, {"x": -0.0025}]
    reached = Mock(side_effect=RuntimeError("compatibility reached"))
    monkeypatch.setattr(rr, "validate_restore_compatibility", reached)
    with pytest.raises(RuntimeError, match="compatibility reached"):
        rr.plan_runtime_restore(tmp_path, Config(), objective_schema={}, problem_dir=tmp_path)
    assert reached.call_args.args[0] == manifest


@pytest.mark.parametrize("document", ['[]', '{}', '{"config": [], "problem": {}}', '{"config": {}, "problem": null}'])
def test_object_and_section_checks(tmp_path, document):
    (tmp_path / "manifest.json").write_text(document, encoding="utf-8")
    with pytest.raises(rr.RuntimeRestoreTamperError) as caught:
        rr.read_run_manifest(tmp_path)
    assert caught.value.code == "manifest_malformed"


def test_missing_and_unreadable_remain_distinct(tmp_path):
    with pytest.raises(rr.RuntimeRestoreTamperError) as caught:
        rr.read_run_manifest(tmp_path)
    assert caught.value.code == "manifest_missing"
    (tmp_path / "manifest.json").write_bytes(b'\xff')
    with pytest.raises(rr.RuntimeRestoreTamperError) as caught:
        rr.read_run_manifest(tmp_path)
    assert caught.value.code == "manifest_unreadable"
