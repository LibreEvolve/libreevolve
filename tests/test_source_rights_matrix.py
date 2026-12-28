import json
import subprocess
import sys

import pytest

from libreevolve.source_rights import ACTIONS, check_manifest


def record(source="alpha", edition="v1"):
    return {
        "id": source, "edition": edition, "authority": "Fictional issuer",
        "scope": "fictional material", "license": "fictional terms",
        "statement": "fictional locator",
        "rights": dict.fromkeys(ACTIONS, "stated"),
    }


def encoded(value):
    return json.dumps(value).encode()


def manifest(*rows):
    return encoded([{"id": row["id"], "edition": row["edition"]} for row in rows])


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("status", ["stated", "unknown", "denied"])
def test_each_action_and_status(action, status):
    row = record()
    row["rights"][action] = status
    result = check_manifest(encoded([row]), manifest(row))
    expected = [] if status == "stated" else [
        {"source": "alpha", "action": action, "reason": status}
    ]
    assert result["findings"] == expected


def test_batch_and_order_independent_findings():
    first, second = record(), record("beta", "v2")
    second["rights"]["artifact"] = "denied"
    expected = [{"source": "beta", "action": "artifact", "reason": "denied"}]
    assert check_manifest(encoded([first, second]), manifest(first, second))["findings"] == expected
    assert check_manifest(encoded([second, first]), manifest(second, first))["findings"] == expected


def test_coverage_and_edition_drift():
    first, extra = record(), record("extra")
    required = record("missing")
    expected = [
        {"source": "alpha", "action": "edition", "reason": "edition mismatch"},
        {"source": "extra", "action": "coverage", "reason": "unexpected source"},
        {"source": "missing", "action": "coverage", "reason": "missing source"},
    ]
    supplied = encoded([{"id": "alpha", "edition": "v2"}, {"id": "missing", "edition": "v1"}])
    assert check_manifest(encoded([extra, first]), supplied)["findings"] == expected


@pytest.mark.parametrize("records,source_manifest", [
    (encoded([record(), record()]), manifest(record())),
    (encoded([record()]), manifest(record(), record())),
    (b'[{"id":"alpha","id":"beta"}]', manifest(record())),
    (encoded([record()]), b'[{"id":"alpha","id":"beta","edition":"v1"}]'),
    (encoded([record()]), encoded([{"id": "alpha", "edition": " v1"}])),
    (encoded([record()]), encoded([])),
    (encoded([record()]), encoded([{"id": "alpha", "edition": "v1", "extra": 1}])),
])
def test_invalid_inputs_rejected(records, source_manifest):
    with pytest.raises(ValueError):
        check_manifest(records, source_manifest)


def test_cli_check_and_receipt_only(tmp_path):
    first, second = record(), record("beta")
    records_path, manifest_path = tmp_path / "records.json", tmp_path / "manifest.json"
    records_path.write_bytes(encoded([first, second]))
    manifest_path.write_bytes(manifest(first, second))
    command = [sys.executable, "-m", "libreevolve.source_rights", str(records_path)]
    checked = subprocess.run(command + ["--manifest", str(manifest_path)], capture_output=True, text=True)
    assert checked.returncode == 0
    assert json.loads(checked.stdout)["findings"] == []
    second["rights"]["quote"] = "unknown"
    records_path.write_bytes(encoded([first, second]))
    checked = subprocess.run(command + ["--manifest", str(manifest_path)], capture_output=True, text=True)
    assert checked.returncode != 0
    assert json.loads(checked.stdout)["findings"] == [{"source": "beta", "action": "quote", "reason": "unknown"}]
    receipt = subprocess.run(command, capture_output=True, text=True)
    assert receipt.returncode == 0
    assert json.loads(receipt.stdout)["records"][1]["unresolved_or_denied"]
    manifest_path.write_bytes(b'{}')
    invalid = subprocess.run(command + ["--manifest", str(manifest_path)], capture_output=True, text=True)
    assert invalid.returncode != 0


def test_cli_empty_manifest_is_invalid(tmp_path):
    row = record()
    row["rights"]["quote"] = "denied"
    records_path = tmp_path / "records.json"
    records_path.write_bytes(encoded([row]))
    result = subprocess.run(
        [sys.executable, "-m", "libreevolve.source_rights", str(records_path), "--manifest", ""],
        capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert result.stdout == ""
    assert "invalid rights records" in result.stderr
