import copy
import json
import subprocess
import sys

import pytest


@pytest.fixture
def manifest():
    return {
        "format": "fictional-dossier-handoff-v1",
        "handoffs": [
            {"id": "h1", "dossier_id": "d1"},
            {"id": "h2", "dossier_id": "d2"},
        ],
        "dossiers": [{"id": "d1"}, {"id": "d2"}],
        "receipts": [
            {"id": "r1", "handoff_id": "h1", "dossier_id": "d1"},
            {"id": "r2", "handoff_id": "h2", "dossier_id": "d2"},
        ],
    }


def run_cli(tmp_path, value, *, raw=False):
    path = tmp_path / "manifest.json"
    path.write_text(value if raw else json.dumps(value), encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-m", "libreevolve.tools.dossier_handoff", str(path)],
        capture_output=True, text=True, check=False,
    )


def test_valid_and_reordered_rows(tmp_path, manifest):
    first = run_cli(tmp_path, manifest)
    assert first.returncode == 0
    assert json.loads(first.stdout) == {"handoffs": ["h1", "h2"], "valid": True}
    for key in ("handoffs", "dossiers", "receipts"):
        manifest[key].reverse()
    second = run_cli(tmp_path, manifest)
    assert (second.returncode, second.stdout, second.stderr) == (
        first.returncode, first.stdout, first.stderr
    )


@pytest.mark.parametrize("collection", ["handoffs", "dossiers", "receipts"])
def test_duplicate_ids_are_rejected(tmp_path, manifest, collection):
    manifest[collection].append(copy.deepcopy(manifest[collection][0]))
    assert run_cli(tmp_path, manifest).returncode != 0


@pytest.mark.parametrize("mutation", [
    "empty", "missing_receipt", "swapped", "unknown_handoff", "unknown_dossier",
    "missing_dossier", "duplicate_binding", "unreferenced_dossier", "malformed_receipt",
    "missing_field", "unknown_field", "wrong_format", "whitespace_id", "wrong_type",
])
def test_invalid_manifests(tmp_path, manifest, mutation):
    if mutation == "empty":
        manifest.update(handoffs=[], dossiers=[], receipts=[])
    elif mutation == "missing_receipt":
        manifest["receipts"].pop()
    elif mutation == "swapped":
        manifest["receipts"][0]["dossier_id"], manifest["receipts"][1]["dossier_id"] = "d2", "d1"
    elif mutation == "unknown_handoff":
        manifest["receipts"][0]["handoff_id"] = "unknown"
    elif mutation == "unknown_dossier":
        manifest["handoffs"][0]["dossier_id"] = "unknown"
    elif mutation == "missing_dossier":
        manifest["dossiers"].pop()
    elif mutation == "duplicate_binding":
        manifest["receipts"][1].update(handoff_id="h1", dossier_id="d1")
    elif mutation == "unreferenced_dossier":
        manifest["dossiers"].append({"id": "unused"})
    elif mutation == "malformed_receipt":
        del manifest["receipts"][0]["dossier_id"]
    elif mutation == "missing_field":
        del manifest["receipts"]
    elif mutation == "unknown_field":
        manifest["receipts"][0]["extra"] = True
    elif mutation == "wrong_format":
        manifest["format"] = "v2"
    elif mutation == "whitespace_id":
        manifest["handoffs"][0]["id"] = "  "
    else:
        manifest["dossiers"] = {}
    result = run_cli(tmp_path, manifest)
    assert result.returncode != 0
    assert not result.stdout
    assert result.stderr


@pytest.mark.parametrize("raw", [
    '{"format":"a", "format":"b"}',
    '{"a": {"x": 1, "x": 2}}',
    '{"a": NaN}', '{"a": Infinity}', '{',
])
def test_ambiguous_or_invalid_json(tmp_path, raw):
    assert run_cli(tmp_path, raw, raw=True).returncode != 0


def test_missing_file(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "libreevolve.tools.dossier_handoff", str(tmp_path / "missing")],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode != 0
    assert not result.stdout


def test_shared_dossier_with_independent_receipts(tmp_path, manifest):
    manifest["handoffs"][1]["dossier_id"] = "d1"
    manifest["receipts"][1]["dossier_id"] = "d1"
    manifest["dossiers"].pop()
    assert run_cli(tmp_path, manifest).returncode == 0


def test_invalid_result_is_independent_of_row_order(tmp_path, manifest):
    manifest["receipts"][0]["dossier_id"] = "d2"
    manifest["receipts"].append(copy.deepcopy(manifest["receipts"][1]))
    first = run_cli(tmp_path, manifest)
    manifest["receipts"].reverse()
    second = run_cli(tmp_path, manifest)
    assert first.returncode == second.returncode == 1
    assert first.stdout == second.stdout == ""
    assert first.stderr == second.stderr == "invalid manifest\n"
