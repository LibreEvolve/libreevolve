"""Offline tests for the portable verified run evidence bundle (#335, AE-I10).

One module-scoped run of the bundled bin_packing task drives the real engine
and local validator subprocess with a scripted fake LLM that proposes a
first-fit-decreasing rewrite. Sockets are blocked and no provider client is
built. Bundle checks re-score the candidate in fresh ``python -I`` workers
with the installed bundled validator. Nothing here is a live-model result.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import socket

from click.testing import CliRunner
import pytest
import yaml

import libreevolve.core.loop as loop_module
import libreevolve.llm.ensemble as ensemble_module
from libreevolve.alpha_report import (
    EVIDENCE_BUNDLE_MANIFEST,
    EVIDENCE_BUNDLE_RECEIPT_SCHEMA,
    EVIDENCE_BUNDLE_SCHEMA,
    EvidenceBundleError,
    EvidenceBundleFailure,
    _sanitize_record,
    check_evidence_bundle,
    evidence_file_sha256,
    evidence_files_digest,
    export_evidence_bundle,
)
from libreevolve.cli import cli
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
'''


def _forbid_network(*_args, **_kwargs):
    raise AssertionError("network access is forbidden in offline bundle tests")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    monkeypatch.setattr(socket, "socket", _forbid_network)
    monkeypatch.setattr(socket, "create_connection", _forbid_network)


@pytest.fixture(scope="module")
def evolved_run(tmp_path_factory) -> Path:
    """A completed one-generation alpha run whose best program is ``CHILD``."""
    root = tmp_path_factory.mktemp("bundle_run")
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
    assert "First-fit decreasing" in (run_dir / "best_workspace" / "seed.py").read_text(encoding="utf-8")
    return run_dir


@pytest.fixture(scope="module")
def exported(evolved_run, tmp_path_factory) -> tuple[Path, dict]:
    """One pristine bundle; tests copy it before tampering."""
    destination = tmp_path_factory.mktemp("bundle_src") / "bundle"
    return destination, export_evidence_bundle(evolved_run, destination)


@pytest.fixture
def bundle(exported, tmp_path) -> Path:
    copy = tmp_path / "bundle"
    shutil.copytree(exported[0], copy)
    return copy


def _manifest(bundle: Path) -> dict:
    return json.loads((bundle / EVIDENCE_BUNDLE_MANIFEST).read_text(encoding="utf-8"))


def _write_manifest(bundle: Path, manifest: dict) -> None:
    (bundle / EVIDENCE_BUNDLE_MANIFEST).write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _all_files(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in sorted(root.rglob("*")) if path.is_file()}


# --------------------------------------------------------------------------
# Export, then a passing check


def test_export_then_check_passes(exported, evolved_run):
    bundle, manifest = exported
    assert manifest["schema"] == EVIDENCE_BUNDLE_SCHEMA
    assert manifest == _manifest(bundle)
    files = _all_files(bundle)
    assert set(files) == set(manifest["files"]) | {EVIDENCE_BUNDLE_MANIFEST}
    assert "best_workspace/seed.py" in files and "run/manifest.json" in files
    assert "run/history.jsonl" in files and "receipts/export_verification.json" in files
    # No validator, held-out cases or prompts travel with the bundle.
    assert not any(name.endswith("validate.py") or "prompt" in name for name in files)
    receipt_record = json.loads(files["receipts/export_verification.json"])
    assert set(receipt_record["holdout"]) == {"entrypoint", "status", "correctness", "score"}
    assert files["best_workspace/seed.py"] == (evolved_run / "best_workspace" / "seed.py").read_bytes().replace(b"\r\n", b"\n")
    for rel, data in files.items():
        assert b"\r\n" not in data, rel

    receipt = check_evidence_bundle(bundle)
    assert receipt.passed, receipt.to_dict()
    record = receipt.to_dict()
    assert record["schema"] == EVIDENCE_BUNDLE_RECEIPT_SCHEMA
    assert record["reason"] is None
    assert record["files_digest"] == manifest["files_digest"]
    assert record["recomputed_scores"]["holdout"] == pytest.approx(manifest["claimed_scores"]["holdout"], abs=1e-9)
    assert record["recomputed_scores"]["training"] == pytest.approx(manifest["source_run"]["recorded_score"], abs=1e-9)
    assert [check["check"] for check in record["checks"]] == [
        "manifest", "files_digest", "file_digests", "sanitized", "export_receipt",
        "validator", "fresh_verification", "scores"]
    json.dumps(record, allow_nan=False)
    assert str(bundle) not in json.dumps(record)


# --------------------------------------------------------------------------
# Tampering fails closed with a typed reason


def _edit_file(bundle: Path) -> None:
    path = bundle / "run" / "history.jsonl"
    path.write_bytes(path.read_bytes().replace(b'"generation":1', b'"generation":2', 1))


def _edit_candidate(bundle: Path) -> None:
    path = bundle / "best_workspace" / "seed.py"
    path.write_bytes(path.read_bytes().replace(b"reverse=True", b"reverse=False"))


def _add_file(bundle: Path) -> None:
    (bundle / "run" / "extra.jsonl").write_text("{}\n", encoding="utf-8")


def _remove_file(bundle: Path) -> None:
    (bundle / "run" / "llm_calls.jsonl").unlink()


def _edit_manifest_digest(bundle: Path) -> None:
    manifest = _manifest(bundle)
    manifest["files"]["run/history.jsonl"]["sha256"] = "0" * 64
    _write_manifest(bundle, manifest)


def _edit_claimed_score(bundle: Path) -> None:
    manifest = _manifest(bundle)
    manifest["claimed_scores"]["holdout"] = manifest["claimed_scores"]["holdout"] + 0.01
    _write_manifest(bundle, manifest)


@pytest.mark.parametrize(("tamper", "reason"), [
    (_edit_file, EvidenceBundleFailure.FILE_DIGEST_MISMATCH),
    (_edit_candidate, EvidenceBundleFailure.FILE_DIGEST_MISMATCH),
    (_add_file, EvidenceBundleFailure.FILE_ADDED),
    (_remove_file, EvidenceBundleFailure.FILE_MISSING),
    (_edit_manifest_digest, EvidenceBundleFailure.MANIFEST_DIGEST_MISMATCH),
    (_edit_claimed_score, EvidenceBundleFailure.SCORE_MISMATCH),
], ids=["edited_file", "edited_candidate", "added_file", "removed_file",
        "edited_manifest_digest", "edited_claimed_score"])
def test_tampering_fails_closed(bundle, tamper, reason):
    tamper(bundle)
    receipt = check_evidence_bundle(bundle)
    assert receipt.status == "failed"
    assert receipt.reason is reason, receipt.to_dict()
    record = receipt.to_dict()
    assert record["reason"] == reason.value
    assert record["checks"][-1] == {"check": reason.value, "passed": False, "detail": receipt.detail}


def test_consistently_rewritten_candidate_fails_on_fresh_score(bundle):
    """A forger who rewrites the candidate and every digest still fails re-scoring."""
    seed = bundle / "best_workspace" / "seed.py"
    data = seed.read_bytes().replace(b"sorted(items, reverse=True)", b"list(items)")
    seed.write_bytes(data)
    manifest = _manifest(bundle)
    code_sha = hashlib.sha256(data).hexdigest()
    receipt_path = bundle / "receipts" / "export_verification.json"
    receipt_record = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt_record["code_sha256"] = code_sha
    receipt_path.write_text(json.dumps(receipt_record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    manifest["code_sha256"] = code_sha
    for rel in ("best_workspace/seed.py", "receipts/export_verification.json"):
        raw = (bundle / rel).read_bytes()
        manifest["files"][rel] = {"sha256": evidence_file_sha256(raw), "bytes": len(raw)}
    manifest["files_digest"] = evidence_files_digest(manifest["files"])
    _write_manifest(bundle, manifest)
    receipt = check_evidence_bundle(bundle)
    assert receipt.reason is EvidenceBundleFailure.SCORE_MISMATCH, receipt.to_dict()
    assert receipt.recomputed_scores["holdout"] < receipt.claimed_scores["holdout"]


def test_rewritten_record_with_host_path_is_sensitive_content(bundle):
    path = bundle / "run" / "llm_calls.jsonl"
    path.write_bytes(path.read_bytes() + b'{"note":"/home/alice/private/run"}\n')
    manifest = _manifest(bundle)
    raw = path.read_bytes()
    manifest["files"]["run/llm_calls.jsonl"] = {"sha256": evidence_file_sha256(raw), "bytes": len(raw)}
    manifest["files_digest"] = evidence_files_digest(manifest["files"])
    _write_manifest(bundle, manifest)
    receipt = check_evidence_bundle(bundle)
    assert receipt.reason is EvidenceBundleFailure.SENSITIVE_CONTENT, receipt.to_dict()


def test_claim_within_tolerance_passes_and_tolerance_is_callers(bundle):
    """Scores are compared under an absolute tolerance, never exact float equality."""
    manifest = _manifest(bundle)
    manifest["claimed_scores"]["holdout"] = manifest["claimed_scores"]["holdout"] + 1e-12
    _write_manifest(bundle, manifest)
    assert check_evidence_bundle(bundle).passed
    with pytest.raises(ValueError):
        check_evidence_bundle(bundle, score_tolerance=float("nan"))


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="no symlink support")
def test_link_in_bundle_is_unsafe(bundle):
    try:
        os.symlink(bundle / "run" / "manifest.json", bundle / "run" / "link.json")
    except OSError:
        pytest.skip("symlinks unavailable")
    assert check_evidence_bundle(bundle).reason is EvidenceBundleFailure.UNSAFE_ENTRY


def test_missing_or_malformed_manifest(bundle):
    (bundle / EVIDENCE_BUNDLE_MANIFEST).write_text("{not json", encoding="utf-8")
    assert check_evidence_bundle(bundle).reason is EvidenceBundleFailure.MANIFEST_MALFORMED
    manifest_path = bundle / EVIDENCE_BUNDLE_MANIFEST
    manifest_path.unlink()
    assert check_evidence_bundle(bundle).reason is EvidenceBundleFailure.MANIFEST_MALFORMED


def test_manifest_with_wrong_field_types_is_malformed(bundle):
    manifest = _manifest(bundle)
    manifest["candidate"] = ["best_workspace/seed.py"]
    manifest["claimed_scores"]["holdout"] = "NaN"
    _write_manifest(bundle, manifest)
    receipt = check_evidence_bundle(bundle)
    assert receipt.reason is EvidenceBundleFailure.MANIFEST_MALFORMED
    assert "candidate" in receipt.detail and "claimed_scores" in receipt.detail


def test_manifest_with_escaping_path_is_malformed(bundle):
    manifest = _manifest(bundle)
    manifest["files"]["../outside.txt"] = {"sha256": "0" * 64, "bytes": 0}
    manifest["files_digest"] = evidence_files_digest(manifest["files"])
    _write_manifest(bundle, manifest)
    assert check_evidence_bundle(bundle).reason is EvidenceBundleFailure.MANIFEST_MALFORMED


# --------------------------------------------------------------------------
# Portability, checkout safety and determinism


def test_moved_bundle_still_verifies_and_holds_no_host_paths(exported, evolved_run, tmp_path):
    source, _manifest_record = exported
    moved = tmp_path / "elsewhere" / "nested" / "moved_bundle"
    moved.parent.mkdir(parents=True)
    shutil.copytree(source, tmp_path / "staged")
    shutil.move(str(tmp_path / "staged"), str(moved))
    assert check_evidence_bundle(moved).passed
    needles = {str(evolved_run), str(evolved_run.resolve()), str(source), str(Path.home())}
    for rel, data in _all_files(moved).items():
        text = data.decode("utf-8")
        for needle in needles:
            assert needle not in text and needle.replace("\\", "/") not in text, rel
            assert json.dumps(needle)[1:-1] not in text, rel


def test_windows_crlf_checkout_still_verifies(bundle):
    for path in bundle.rglob("*"):
        if path.is_file():
            path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    receipt = check_evidence_bundle(bundle)
    assert receipt.passed, receipt.to_dict()


def test_same_run_gives_byte_identical_bundles(evolved_run, exported, tmp_path):
    second = tmp_path / "second"
    manifest = export_evidence_bundle(evolved_run, second)
    first_dir, first_manifest = exported
    assert manifest == first_manifest
    assert _all_files(second) == _all_files(first_dir)


# --------------------------------------------------------------------------
# Sanitization and refusals at export time


def test_records_are_redacted_and_host_paths_scrubbed(evolved_run, tmp_path):
    run = tmp_path / "run"
    shutil.copytree(evolved_run, run)
    secret = "sk-" + "abcdefghijklmnopqrstu"  # pragma: allowlist secret
    with (run / "llm_calls.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"record_type": "note",
                                 "error": f"api_key={secret} at {run}/x and C:\\Users\\bob\\x"}) + "\n")
    bundle = tmp_path / "bundle"
    export_evidence_bundle(run, bundle)
    text = "".join(data.decode("utf-8") for data in _all_files(bundle).values())
    assert secret not in text
    assert str(run) not in text and "C:\\\\Users" not in text and "<run>/x" in text
    assert "[REDACTED]" in text and "<abs-path>" in text
    assert check_evidence_bundle(bundle).passed


def test_torn_record_lines_stay_text_but_are_sanitized(tmp_path):
    secret = "sk-" + "abcdefghijklmnopqrstu"  # pragma: allowlist secret
    raw = f'{{"ok":1}}\r\ntorn line token={secret} /home/carol/run\r\n'.encode("utf-8")
    clean = _sanitize_record("x_invalid.jsonl", raw, ()).decode("utf-8")
    assert clean == '{"ok":1}\ntorn line token=[REDACTED] <abs-path>\n'


def test_export_refuses_workspace_not_in_history(evolved_run, tmp_path):
    run = tmp_path / "run"
    shutil.copytree(evolved_run, run)
    seed = run / "best_workspace" / "seed.py"
    seed.write_text(seed.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    with pytest.raises(EvidenceBundleError) as error:
        export_evidence_bundle(run, tmp_path / "bundle")
    assert error.value.reason == "best_workspace_not_in_history"
    assert not (tmp_path / "bundle").exists()
    assert not (tmp_path / "bundle.partial").exists()


def test_export_refuses_existing_destination(evolved_run, tmp_path):
    (tmp_path / "bundle").mkdir()
    with pytest.raises(EvidenceBundleError) as error:
        export_evidence_bundle(evolved_run, tmp_path / "bundle")
    assert error.value.reason == "destination_exists"


# --------------------------------------------------------------------------
# alpha bundle CLI


def test_alpha_bundle_cli_export_and_check(evolved_run, tmp_path):
    runner = CliRunner()
    bundle = tmp_path / "bundle"
    result = runner.invoke(cli, ["alpha", "bundle", "export", str(evolved_run), str(bundle)])
    assert result.exit_code == 0, result.output
    assert "Files digest:" in result.output
    receipt_path = tmp_path / "receipt.json"
    result = runner.invoke(cli, ["alpha", "bundle", "check", str(bundle), "--receipt", str(receipt_path)])
    assert result.exit_code == 0, result.output
    assert "Bundle check: passed" in result.output
    assert json.loads(receipt_path.read_text(encoding="utf-8"))["status"] == "passed"
    result = runner.invoke(cli, ["alpha", "bundle", "check", str(bundle), "--receipt", str(receipt_path)])
    assert result.exit_code == 1 and "already exists" in result.output
    result = runner.invoke(cli, ["alpha", "bundle", "check", str(bundle),
                                 "--receipt", str(bundle / "receipt.json")])
    assert result.exit_code == 1 and "outside the bundle" in result.output

    _add_file(bundle)
    result = runner.invoke(cli, ["alpha", "bundle", "check", str(bundle)])
    assert result.exit_code == 1
    assert "[file_added]" in result.output
