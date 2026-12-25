"""Offline tests for ``libreevolve alpha export --reference-verify`` (#776, AE-C16).

One module-scoped run of the bundled bin_packing task: the real engine and
local validator subprocess, with a scripted fake LLM that proposes a
first-fit-decreasing rewrite exposing a one-argument ``pack_case`` entrypoint.
Sockets are blocked and no provider client is built. The reference bundle is
a test-local verifier that rescores the training cases with the bundled
validator's quality formula, so a passing receipt reproduces the run's claim.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import socket

from click.testing import CliRunner
import pytest
import yaml

import libreevolve.core.loop as loop_module
import libreevolve.llm.ensemble as ensemble_module
from libreevolve.alpha import REFERENCE_RECEIPT_NAME
from libreevolve.alpha_report import BUNDLED_PROBLEM
from libreevolve.cli import cli
from libreevolve.core.reference_verifier import pin_reference_bundle
from tests.core.test_loop import _FakeLLM

CHILD = '''def pack(items: list[int], capacity: int) -> list[list[int]]:
    """First-fit decreasing."""
    bins, loads = [], []
    for item in sorted(items, reverse=True):
        for index, load in enumerate(loads):
            if load + item <= capacity:
                bins[index].append(item)
                loads[index] += item
                break
        else:
            bins.append([item])
            loads.append(item)
    return bins


def pack_case(case):
    return pack(case["items"], case["capacity"])
'''

VERIFY_PY = '''from bin_packing_cases import _valid_packing, training_cases


def reference_cases(root):
    return [{"items": list(items), "capacity": capacity} for items, capacity in training_cases()]


def reference_score(root, cases, outputs):
    total = lower = 0
    for case, result in zip(cases, outputs):
        if not _valid_packing(result, case["items"], case["capacity"]):
            return {"is_valid": False, "score": 0.0}
        total += len(result)
        lower += (sum(case["items"]) + case["capacity"] - 1) // case["capacity"]
    return {"is_valid": len(outputs) == len(cases), "score": lower / total if total else 1.0}
'''

#: ``verification.json`` keys of a default ``alpha export`` (the pre-#776 shape).
DEFAULT_VERIFICATION_KEYS = {
    "code", "code_sha256", "validator_sha256", "training", "holdout",
    "source_program_id", "source_kind", "matches_history", "source_runtime_status",
    "exported_filename",
}


def _forbid_network(*_args, **_kwargs):
    raise AssertionError("network access is forbidden in offline alpha export tests")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    monkeypatch.setattr(socket, "socket", _forbid_network)
    monkeypatch.setattr(socket, "create_connection", _forbid_network)


@pytest.fixture(scope="module")
def evolved_run(tmp_path_factory) -> Path:
    """A completed one-generation alpha run whose best program is ``CHILD``."""
    root = tmp_path_factory.mktemp("alpha_ref")
    fake = _FakeLLM(["```python\n" + CHILD + "```"] * 4)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket, "socket", _forbid_network)
        patch.setattr(socket, "create_connection", _forbid_network)
        patch.setattr(ensemble_module, "build_llm", lambda _config: fake)
        patch.setattr(loop_module, "build_llm", lambda _config: fake)
        runner = CliRunner()
        task = root / "packing"
        init = runner.invoke(cli, ["alpha", "init", str(task)])
        assert init.exit_code == 0, init.output
        config = yaml.safe_load((task / "config.yaml").read_text(encoding="utf-8"))
        config.update(log_dir=str(root / "runs"), max_generations=1)
        (task / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
        run = runner.invoke(cli, ["run", str(task)])
        assert run.exit_code == 0, run.output
    run_dir = root / "runs" / "packing"
    assert "def pack_case" in (run_dir / "best_workspace" / "seed.py").read_text(encoding="utf-8")
    return run_dir


@pytest.fixture
def run_dir(evolved_run, tmp_path) -> Path:
    """A private copy, so a test may tamper with it."""
    copy = tmp_path / "run"
    shutil.copytree(evolved_run, copy)
    return copy


@pytest.fixture
def bundle(tmp_path) -> Path:
    path = tmp_path / "reference"
    path.mkdir()
    (path / "verify.py").write_text(VERIFY_PY, encoding="utf-8")
    shutil.copyfile(BUNDLED_PROBLEM / "validate.py", path / "bin_packing_cases.py")
    return path


def _export(*args: str):
    return CliRunner().invoke(cli, ["alpha", "export", *args])


def _ref_args(bundle: Path, *extra: str) -> list[str]:
    return ["--reference-verify", "--reference-bundle", str(bundle),
            "--reference-entrypoint", "pack_case", *extra]


def _receipt(destination: Path) -> dict:
    return json.loads((destination / REFERENCE_RECEIPT_NAME).read_text(encoding="utf-8"))


def test_reference_verify_passes_and_writes_manifest_and_receipt(run_dir, bundle, tmp_path):
    destination = tmp_path / "export"
    digest = pin_reference_bundle(bundle).digest
    result = _export(str(run_dir), str(destination),
                     *_ref_args(bundle, "--expected-reference-sha256", digest.upper()))
    assert result.exit_code == 0, result.output
    manifest = json.loads((destination / "export_manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema"] == "libreevolve.verified_export_manifest.v1"
    receipt = _receipt(destination)
    assert receipt["schema"] == "libreevolve.export_verification_receipt.v1"
    assert receipt["status"] == "passed" and receipt["reason"] is None
    assert receipt["verifier_process"]["isolated_mode"] is True
    assert receipt["reference"]["pin_digest"] == digest
    assert receipt["reference"]["expected_pin_checked"] is True
    assert receipt["recomputed_score"] == receipt["claimed_score"] == manifest["claimed_score"]
    code = (destination / "solution.py").read_bytes()
    assert code == (run_dir / "best_workspace" / "seed.py").read_bytes()
    assert hashlib.sha256(code).hexdigest() == manifest["files"]["seed.py"]
    evidence = json.loads((destination / "verification.json").read_text(encoding="utf-8"))
    assert set(evidence) == DEFAULT_VERIFICATION_KEYS | {"reference_verification"}
    assert evidence["reference_verification"] == {
        "status": "passed", "receipt": REFERENCE_RECEIPT_NAME,
        "receipt_schema": "libreevolve.export_verification_receipt.v1",
        "export_manifest": "export_manifest.json",
        "export_manifest_schema": "libreevolve.verified_export_manifest.v1",
        "pin_digest": digest,
    }
    assert f"Reference receipt: {destination / REFERENCE_RECEIPT_NAME} (passed)" in result.output
    assert "not a security sandbox" in result.output


def test_tampered_bundle_fails_closed_without_solution(run_dir, bundle, tmp_path):
    digest = pin_reference_bundle(bundle).digest
    with (bundle / "verify.py").open("a", encoding="utf-8") as stream:
        stream.write("\n# tampered after pinning\n")
    destination = tmp_path / "export"
    result = _export(str(run_dir), str(destination),
                     *_ref_args(bundle, "--expected-reference-sha256", digest))
    assert result.exit_code == 1, result.output
    receipt = _receipt(destination)
    assert receipt["status"] == "failed"
    assert receipt["reason"] == "reference_pin_mismatch"
    assert not (destination / "solution.py").exists()
    assert not (destination / "verification.json").exists()


def test_wrong_expected_sha256_fails_closed(run_dir, bundle, tmp_path):
    destination = tmp_path / "export"
    result = _export(str(run_dir), str(destination),
                     *_ref_args(bundle, "--expected-reference-sha256", "0" * 64))
    assert result.exit_code == 1, result.output
    assert _receipt(destination)["reason"] == "reference_pin_mismatch"
    assert not (destination / "solution.py").exists()


def test_bundle_without_verifier_is_rejected_with_a_typed_receipt(run_dir, tmp_path):
    empty = tmp_path / "empty_bundle"
    empty.mkdir()
    (empty / "cases.json").write_text("[]\n", encoding="utf-8")
    destination = tmp_path / "export"
    result = _export(str(run_dir), str(destination), *_ref_args(empty))
    assert result.exit_code == 1, result.output
    receipt = _receipt(destination)
    assert receipt["reason"] == "reference_rejected"
    assert receipt["detail"].startswith("reference_missing")
    assert not (destination / "solution.py").exists()


def test_score_mismatch_fails_closed(run_dir, bundle, tmp_path):
    (bundle / "verify.py").write_text(
        VERIFY_PY + "\n_real = reference_score\n\n"
        "def reference_score(root, cases, outputs):\n"
        "    return {**_real(root, cases, outputs), 'score': 0.5}\n",
        encoding="utf-8",
    )
    destination = tmp_path / "export"
    result = _export(str(run_dir), str(destination), *_ref_args(bundle))
    assert result.exit_code == 1, result.output
    assert _receipt(destination)["reason"] == "score_mismatch"
    assert not (destination / "solution.py").exists()


def test_tampered_best_workspace_is_refused_before_export(run_dir, bundle, tmp_path):
    candidate = run_dir / "best_workspace" / "seed.py"
    candidate.write_bytes(candidate.read_bytes() + b"\n# edited after the run\n")
    destination = tmp_path / "export"
    result = _export(str(run_dir), str(destination), "--source", "workspace", *_ref_args(bundle))
    assert result.exit_code == 1, result.output
    assert "export failed [best_workspace_changed]" in result.output
    assert not destination.exists()


def test_history_source_that_differs_from_best_workspace_is_refused(run_dir, bundle, tmp_path):
    candidate = run_dir / "best_workspace" / "seed.py"
    candidate.write_bytes(candidate.read_bytes() + b"\n# edited after the run\n")
    destination = tmp_path / "export"
    result = _export(str(run_dir), str(destination), "--source", "history", *_ref_args(bundle))
    assert result.exit_code == 1, result.output
    assert "export failed [selected_candidate_not_best_workspace]" in result.output
    assert not destination.exists()


def test_missing_bundle_is_a_usage_error_and_writes_nothing(run_dir, tmp_path):
    destination = tmp_path / "export"
    result = _export(str(run_dir), str(destination), *_ref_args(tmp_path / "absent"))
    assert result.exit_code == 2
    assert "--reference-bundle" in result.output
    assert not destination.exists()


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--expected-reference-sha256", "a" * 64], "--expected-reference-sha256 requires --reference-verify"),
        (["--reference-entrypoint", "pack_case"], "--reference-entrypoint requires --reference-verify"),
        (["--reference-verify"], "--reference-verify requires --reference-bundle and --reference-entrypoint"),
        (["--reference-verify", "--reference-entrypoint", "pack_case"],
         "--reference-verify requires --reference-bundle"),
    ],
)
def test_inconsistent_reference_flags_are_usage_errors(run_dir, tmp_path, args, message):
    destination = tmp_path / "export"
    result = _export(str(run_dir), str(destination), *args)
    assert result.exit_code == 2
    assert message in result.output
    assert not destination.exists()


def test_bundle_without_reference_verify_is_a_usage_error(run_dir, bundle, tmp_path):
    destination = tmp_path / "export"
    result = _export(str(run_dir), str(destination), "--reference-bundle", str(bundle))
    assert result.exit_code == 2
    assert "--reference-bundle requires --reference-verify" in result.output
    assert not destination.exists()


@pytest.mark.parametrize("value", ["abc", "g" * 64, "a" * 63])
def test_malformed_expected_sha256_is_a_usage_error(run_dir, bundle, tmp_path, value):
    destination = tmp_path / "export"
    result = _export(str(run_dir), str(destination),
                     *_ref_args(bundle, "--expected-reference-sha256", value))
    assert result.exit_code == 2
    assert "64-digit hexadecimal" in result.output
    assert not destination.exists()


def test_aborted_run_is_refused_with_a_typed_reason(run_dir, bundle, tmp_path):
    manifest_path = run_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["runtime"]["status"] = "aborted"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    destination = tmp_path / "export"
    result = _export(str(run_dir), str(destination), *_ref_args(bundle))
    assert result.exit_code == 1, result.output
    assert "export failed [run_not_completed]" in result.output
    assert not destination.exists()


# ------------------------------------------------- default behaviour unchanged


def _golden_default_output(destination: Path, code: bytes) -> str:
    return (
        f"Verified export: {destination / 'solution.py'}\n"
        f"Code SHA-256: {hashlib.sha256(code).hexdigest()}\n"
        "Source run: completed (stop_reason: max_generations)\n"
    )


def test_default_export_output_files_and_exit_code_are_unchanged(run_dir, tmp_path):
    destination = tmp_path / "export"
    result = _export(str(run_dir), str(destination))
    assert result.exit_code == 0, result.output
    code = (run_dir / "best_workspace" / "seed.py").read_bytes()
    assert result.output == _golden_default_output(destination, code)
    assert sorted(p.name for p in destination.iterdir()) == ["solution.py", "verification.json"]
    assert (destination / "solution.py").read_bytes() == code
    evidence = json.loads((destination / "verification.json").read_text(encoding="utf-8"))
    assert set(evidence) == DEFAULT_VERIFICATION_KEYS
    assert evidence["code_sha256"] == hashlib.sha256(code).hexdigest()
    assert evidence["source_kind"] == "workspace" and evidence["matches_history"] is True
    again = _export(str(run_dir), str(destination))
    assert again.exit_code == 1
    assert again.output == "Error: Export destination exists. Choose a new directory.\n"


def test_default_export_of_an_aborted_run_still_works(run_dir, tmp_path):
    manifest_path = run_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["runtime"]["status"] = "aborted"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    destination = tmp_path / "export"
    result = _export(str(run_dir), str(destination))
    assert result.exit_code == 0, result.output
    assert "Source run: aborted" in result.output
    assert not (destination / "export_manifest.json").exists()
