import json
import sys

import pytest
from click.testing import CliRunner

from libreevolve.cli import cli
from libreevolve.core.run_inspection import RunInspectionError, inspect_run


ROW = '{"id":"one","generation":0,"fitness":1,"code":"SOURCE_SENTINEL"}'


def assert_rejected(run, location, reason):
    with pytest.raises(RunInspectionError) as caught:
        inspect_run(run)
    message = str(caught.value)
    assert location in message
    assert reason in message
    assert len(message) < 300
    assert "SOURCE_SENTINEL" not in message
    result = CliRunner().invoke(cli, ["show", str(run)])
    assert result.exit_code != 0
    assert location in result.output
    assert reason in result.output
    assert len(result.output) < 350
    assert "Traceback" not in result.output
    assert "SOURCE_SENTINEL" not in result.output


@pytest.mark.parametrize("artifact", ["history", "manifest"])
@pytest.mark.parametrize("kind", ["nesting", "integer"])
def test_decoder_limits_are_reported(tmp_path, artifact, kind):
    (tmp_path / "history.jsonl").write_text(ROW + "\n", encoding="utf-8")
    if kind == "nesting":
        depth = max(10000, sys.getrecursionlimit() + 1000)
        value = "[" * depth + "0" + "]" * depth
    else:
        limit = sys.get_int_max_str_digits()
        if not limit:
            pytest.skip("interpreter integer digit limit disabled")
        value = "9" * (limit + 1)
    payload = '{"value":' + value + ',"source":"SOURCE_SENTINEL"}'
    if artifact == "history":
        (tmp_path / "history.jsonl").write_text(ROW + "\n\n" + payload + "\n", encoding="utf-8")
        location = "history.jsonl at line 3"
    else:
        (tmp_path / "manifest.json").write_text(payload, encoding="utf-8")
        location = "manifest.json"
    assert_rejected(tmp_path, location, "JSON")


def test_large_parsed_fitness_on_later_line(tmp_path):
    row = '{"id":"two","generation":1,"fitness":' + "9" * 400 + ',"code":"SOURCE_SENTINEL"}'
    (tmp_path / "history.jsonl").write_text(ROW + "\n\n" + row + "\n", encoding="utf-8")
    assert_rejected(tmp_path, "history.jsonl at line 3", "fitness must be a finite number")


@pytest.mark.parametrize("artifact", ["history", "manifest"])
@pytest.mark.parametrize("kind", ["duplicate", "utf8"])
def test_existing_diagnostics_remain(tmp_path, artifact, kind):
    (tmp_path / "history.jsonl").write_text(ROW + "\n", encoding="utf-8")
    payload = b'{"key":1,"key":2}' if kind == "duplicate" else b'{"key":"\xff"}'
    if artifact == "history":
        (tmp_path / "history.jsonl").write_bytes(ROW.encode() + b"\n\n" + payload + b"\n")
        location = "history.jsonl at line 3"
    else:
        (tmp_path / "manifest.json").write_bytes(payload)
        location = "manifest.json"
    assert_rejected(tmp_path, location, "duplicate JSON object name" if kind == "duplicate" else "invalid UTF-8")


def test_normal_control(tmp_path):
    (tmp_path / "history.jsonl").write_text(ROW + "\n", encoding="utf-8")
    (tmp_path / "manifest.json").write_text(json.dumps({}), encoding="utf-8")
    assert inspect_run(tmp_path).best["fitness"] == 1
    result = CliRunner().invoke(cli, ["show", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "Best fitness:" in result.output
