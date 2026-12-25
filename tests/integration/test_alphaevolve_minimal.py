"""Offline end-to-end run, export and independent verification (#279).

The first test drives ``tools/e2e_offline_demo.py``: a fresh venv with this
working tree's package installed, the real ``libreevolve run`` command on two
bundled problem families with a scripted local provider, export, and a
fresh-process verifier that rescores the export with a hash-pinned reference
verifier. It then tampers with the artifact, the run manifest and the seed and
checks that the fresh-process verifier fails each with a typed reason.

The other tests exercise :mod:`libreevolve.export_verification` in process on
one cheap circle-packing run.

No test makes a model request: the provider replays one fixed hand-written
program. Sockets are blocked in this process and in the demo's driver
processes. Nothing here is a live-model result.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from libreevolve.export_verification import (
    EXPORT_MANIFEST_SCHEMA,
    EXPORT_RECEIPT_SCHEMA,
    ExportError,
    ExportVerificationFailure,
    export_best_artifact,
    main as verification_main,
    sha256_file,
    verify_export,
)

ROOT = Path(__file__).resolve().parents[2]
DEMO_SCRIPT = ROOT / "tools" / "e2e_offline_demo.py"
EXAMPLES = ROOT / "libreevolve" / "problems" / "examples"
FAMILIES = ("circle_packing", "sorting_network_8")


def _load_demo():
    spec = importlib.util.spec_from_file_location("e2e_offline_demo", DEMO_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


demo = _load_demo()


@pytest.fixture
def no_network(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("network access attempted in an offline test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


def _env() -> dict:
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
    env["PYTHONUTF8"] = "1"
    return env


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _fresh_verify(python: str, prepared: dict, export_dir: Path, receipt: Path) -> tuple[int, dict]:
    proc = subprocess.run(
        demo.verify_command(python, prepared, export_dir, receipt),
        cwd=receipt.parent, env=_env(), capture_output=True, text=True, encoding="utf-8",
        timeout=300,
    )
    assert receipt.is_file(), proc.stderr[-2000:]
    return proc.returncode, json.loads(receipt.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------
# Installed, two-family demonstration


def test_installed_demo_runs_two_families_and_rejects_tampering(tmp_path, no_network):
    workdir = tmp_path / "demo"
    proc = subprocess.run(
        [sys.executable, "-B", str(DEMO_SCRIPT), "--workdir", str(workdir),
         "--install", "venv", "--source", str(ROOT)],
        env=_env(), capture_output=True, text=True, encoding="utf-8", timeout=900,
    )
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-4000:]
    receipt = json.loads((workdir / "e2e_receipt.json").read_text(encoding="utf-8"))

    assert receipt["schema"] == demo.DEMO_RECEIPT_SCHEMA
    assert receipt["status"] == "passed"
    assert receipt["live_model_result"] is False
    assert receipt["scope"]["not_demonstrated"]
    venv_dir = Path(receipt["install"]["venv"])
    package = Path(receipt["install"]["package_location"])
    assert package.is_relative_to(venv_dir.resolve()) or package.is_relative_to(venv_dir)
    assert [item["family"] for item in receipt["families"]] == list(FAMILIES)

    verifier_pids = set()
    for item in receipt["families"]:
        assert item["provider"] == demo.SCRIPTED_PROVIDER
        assert item["scripted_calls"] >= 1
        assert item["improved_over_seed"] is True
        assert item["best_fitness"] > item["seed_fitness"]
        assert item["verification_status"] == "passed"
        assert item["verification_exit_code"] == 0
        assert item["recomputed_score"] == pytest.approx(item["claimed_score"], abs=1e-9)
        assert sha256_file(Path(item["verification_receipt"])) == item["verification_receipt_sha256"]
        verifier_pids.add(item["verifier_pid"])

        run_dir = Path(item["run_dir"])
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["runtime"]["status"] == "completed"
        calls = [row for row in _rows(run_dir / "llm_calls.jsonl") if row.get("record_type") != "reward"]
        assert len(calls) == item["scripted_calls"]
        verification = json.loads(Path(item["verification_receipt"]).read_text(encoding="utf-8"))
        assert verification["schema"] == EXPORT_RECEIPT_SCHEMA
        assert verification["verifier_process"]["isolated_mode"] is True
        assert verification["reference"]["acceptance_usable"] is True
        assert verification["reference"]["expected_pin_checked"] is True
        assert verification["seed"]["expected_sha256_checked"] is True
        assert [check["check"] for check in verification["checks"]] == [
            "export_manifest", "artifact_digests", "run_record_digests",
            "run_manifest_consistency", "lineage", "validator_boundary", "seed_digest",
            "reference_verification", "score",
        ]
    assert len(verifier_pids) == len(FAMILIES)
    assert receipt["orchestrator_pid"] not in verifier_pids

    python = str(demo._venv_python(venv_dir))
    prepared = json.loads((workdir / "circle_packing" / "prepared.json").read_text(encoding="utf-8"))
    export_dir = workdir / "circle_packing" / "export"
    negatives = tmp_path / "negatives"
    negatives.mkdir()

    # Tampered exported artifact.
    tampered = negatives / "artifact"
    shutil.copytree(export_dir, tampered)
    primary = json.loads((tampered / "export_manifest.json").read_text(encoding="utf-8"))["primary_file"]
    with (tampered / "workspace" / primary).open("a", encoding="utf-8") as stream:
        stream.write("\n# tampered\n")
    code, result = _fresh_verify(python, prepared, tampered, negatives / "artifact.json")
    assert code == 1
    assert result["reason"] == ExportVerificationFailure.ARTIFACT_DIGEST_MISMATCH.value

    # Tampered run manifest.
    tampered = negatives / "manifest"
    shutil.copytree(export_dir, tampered)
    run_manifest = json.loads((tampered / "run" / "manifest.json").read_text(encoding="utf-8"))
    run_manifest["runtime"]["status"] = "cancelled"
    (tampered / "run" / "manifest.json").write_text(json.dumps(run_manifest), encoding="utf-8")
    code, result = _fresh_verify(python, prepared, tampered, negatives / "manifest.json")
    assert code == 1
    assert result["reason"] == ExportVerificationFailure.RUN_MANIFEST_DIGEST_MISMATCH.value

    # Mutated seed in the problem directory the verifier rereads.
    mutated = dict(prepared, problem_dir=str(negatives / "problem"))
    shutil.copytree(prepared["problem_dir"], mutated["problem_dir"])
    seed = Path(mutated["problem_dir"]) / "initial_programs" / "seed.py"
    seed.write_text(seed.read_text(encoding="utf-8").replace("r = 0.08\n", "r = 0.07\n"), encoding="utf-8")
    code, result = _fresh_verify(python, mutated, export_dir, negatives / "seed.json")
    assert code == 1
    assert result["reason"] == ExportVerificationFailure.SEED_DIGEST_MISMATCH.value
    assert result["reference"] is None, "the candidate must not run after a seed failure"


# --------------------------------------------------------------------------
# In-process checks on one cheap run


@pytest.fixture
def circle_run(tmp_path, no_network, monkeypatch):
    """One scripted circle-packing generation through the CLI ``run`` command."""
    import libreevolve.cli as cli_module
    import libreevolve.core.loop as loop_module
    from libreevolve.core.reference_verifier import pin_reference_bundle
    from libreevolve.problems.abstractions import problem_seed_workspace, workspace_sha256
    from libreevolve.problems.loader import load_problem

    problem_dir = tmp_path / "problem"
    shutil.copytree(EXAMPLES / "circle_packing", problem_dir,
                    ignore=shutil.ignore_patterns("__pycache__", "runs"))
    reference = tmp_path / "reference"
    reference.mkdir()
    shutil.copyfile(problem_dir / "validate.py", reference / "verify.py")
    seed = problem_seed_workspace(load_problem(problem_dir), 0)
    provider = demo.ScriptedProvider(
        [demo._improve_circle_packing(seed.files[seed.primary_file])]
    )
    monkeypatch.chdir(tmp_path)
    with patch.object(loop_module, "build_llm", return_value=provider), patch.object(
        cli_module, "_preflight_llm_backends_if_needed", lambda *_a, **_k: None
    ):
        cli_module.cli.main(
            ["run", str(problem_dir), "-g", "1", "--seed", "279", "--run-name", "cp"],
            prog_name="libreevolve", standalone_mode=False,
        )
    run_dir = tmp_path / "runs" / "cp"
    export_dir = tmp_path / "export"
    export_best_artifact(run_dir, export_dir)
    return {
        "tmp": tmp_path,
        "run_dir": run_dir,
        "export": export_dir,
        "problem": problem_dir,
        "reference": reference,
        "reference_digest": pin_reference_bundle(reference, "verify.py").digest,
        "seed_sha256": workspace_sha256(seed),
    }


def _verify(ctx: dict, export_dir: Path | None = None, **overrides) -> dict:
    kwargs = {
        "entrypoint": "solve",
        "expected_reference_digest": ctx["reference_digest"],
        "expected_seed_sha256": ctx["seed_sha256"],
    }
    kwargs.update(overrides)
    problem = kwargs.pop("problem", ctx["problem"])
    reference = kwargs.pop("reference", ctx["reference"])
    return verify_export(export_dir or ctx["export"], problem, reference, **kwargs)


def _copy_export(ctx: dict, name: str) -> Path:
    target = ctx["tmp"] / name
    shutil.copytree(ctx["export"], target)
    return target


def _rewrite_run_record(export_dir: Path, name: str, transform) -> None:
    """Edit a copied run record and re-digest it, so later checks are reached."""
    path = export_dir / "run" / name
    path.write_text(transform(path.read_text(encoding="utf-8")), encoding="utf-8")
    key = "run_manifest_sha256" if name == "manifest.json" else "run_history_sha256"
    manifest_path = export_dir / "export_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest[key] = sha256_file(path)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")


def test_export_manifest_records_lineage_seed_and_digests(circle_run):
    manifest = json.loads((circle_run["export"] / "export_manifest.json").read_text(encoding="utf-8"))
    history = _rows(circle_run["run_dir"] / "history.jsonl")

    assert manifest["schema"] == EXPORT_MANIFEST_SCHEMA
    assert manifest["primary_metric"] == "sum_radii"
    assert manifest["claimed_score"] == pytest.approx(26 * 0.083)
    assert manifest["lineage"] == [history[0]["id"], manifest["best_program_id"]]
    assert manifest["seed"] == {
        "program_id": history[0]["id"], "seed_index": 0,
        "workspace_sha256": circle_run["seed_sha256"],
    }
    assert manifest["run_manifest_sha256"] == sha256_file(circle_run["run_dir"] / "manifest.json")
    for rel, digest in manifest["files"].items():
        assert sha256_file(circle_run["export"] / "workspace" / rel) == digest


def test_untampered_export_passes(circle_run):
    receipt = _verify(circle_run)
    assert receipt["status"] == "passed", receipt["detail"]
    assert receipt["reason"] is None
    assert receipt["recomputed_score"] == pytest.approx(receipt["claimed_score"], abs=1e-9)
    assert receipt["reference"]["status"] == "completed"
    json.dumps(receipt, allow_nan=False)


def test_extra_exported_file_fails_artifact_digest(circle_run):
    export_dir = _copy_export(circle_run, "extra")
    (export_dir / "workspace" / "helper.py").write_text("X = 1\n", encoding="utf-8")
    assert _verify(circle_run, export_dir)["reason"] == "artifact_digest_mismatch"


def test_tampered_history_fails_history_digest(circle_run):
    export_dir = _copy_export(circle_run, "history")
    with (export_dir / "run" / "history.jsonl").open("a", encoding="utf-8") as stream:
        stream.write("\n")
    assert _verify(circle_run, export_dir)["reason"] == "run_history_digest_mismatch"


def test_redigested_manifest_still_fails_consistency(circle_run):
    export_dir = _copy_export(circle_run, "manifest")

    def cancel(text: str) -> str:
        record = json.loads(text)
        record["runtime"]["status"] = "cancelled"
        return json.dumps(record)

    _rewrite_run_record(export_dir, "manifest.json", cancel)
    assert _verify(circle_run, export_dir)["reason"] == "manifest_inconsistent"


def test_redigested_history_with_broken_parent_fails_lineage(circle_run):
    export_dir = _copy_export(circle_run, "lineage")

    def orphan(text: str) -> str:
        rows = [json.loads(line) for line in text.splitlines() if line.strip()]
        rows[-1]["parent_id"] = "candidate-missing"
        return "".join(json.dumps(row) + "\n" for row in rows)

    _rewrite_run_record(export_dir, "history.jsonl", orphan)
    receipt = _verify(circle_run, export_dir)
    assert receipt["reason"] == "lineage_inconsistent"
    assert "candidate-missing" in receipt["detail"]


def test_inflated_claimed_score_fails(circle_run):
    export_dir = _copy_export(circle_run, "claim")
    path = export_dir / "export_manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["claimed_score"] = 2.9
    path.write_text(json.dumps(manifest), encoding="utf-8")
    assert _verify(circle_run, export_dir)["reason"] == "lineage_inconsistent"


def test_unexpected_seed_pin_fails(circle_run):
    receipt = _verify(circle_run, expected_seed_sha256="0" * 64)
    assert receipt["reason"] == "seed_digest_mismatch"


def test_changed_reference_fails_pin_before_running_candidate(circle_run):
    reference = circle_run["tmp"] / "reference_changed"
    shutil.copytree(circle_run["reference"], reference)
    with (reference / "verify.py").open("a", encoding="utf-8") as stream:
        stream.write("\n# changed\n")
    receipt = _verify(circle_run, reference=reference)
    assert receipt["reason"] == "reference_pin_mismatch"
    assert receipt["reference"] is None


def test_reference_inside_export_is_rejected(circle_run):
    export_dir = _copy_export(circle_run, "nested")
    reference = export_dir / "reference"
    shutil.copytree(circle_run["reference"], reference)
    receipt = _verify(circle_run, export_dir, reference=reference, expected_reference_digest=None)
    assert receipt["reason"] == "reference_rejected"
    assert receipt["detail"].startswith("reference_inside_workspace")


def test_malformed_export_manifest_fails(circle_run):
    export_dir = _copy_export(circle_run, "malformed")
    (export_dir / "export_manifest.json").write_text("{\"schema\": \"other\"}", encoding="utf-8")
    assert _verify(circle_run, export_dir)["reason"] == "export_manifest_malformed"


def test_export_refuses_existing_destination_and_changed_best_workspace(circle_run):
    with pytest.raises(ExportError) as exists:
        export_best_artifact(circle_run["run_dir"], circle_run["export"])
    assert exists.value.reason == "destination_exists"

    run_copy = circle_run["tmp"] / "run_copy"
    shutil.copytree(circle_run["run_dir"], run_copy)
    best = next((run_copy / "best_workspace").iterdir())
    best.write_text(best.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    with pytest.raises(ExportError) as changed:
        export_best_artifact(run_copy, circle_run["tmp"] / "never")
    assert changed.value.reason == "best_workspace_changed"
    assert not (circle_run["tmp"] / "never").exists()


def test_cli_entry_writes_receipt_and_exit_code(circle_run, capsys):
    receipt_path = circle_run["tmp"] / "receipt.json"
    args = ["verify", "--export", str(circle_run["export"]), "--problem", str(circle_run["problem"]),
            "--reference", str(circle_run["reference"]), "--entrypoint", "solve",
            "--receipt", str(receipt_path)]
    assert verification_main(args) == 0
    assert json.loads(receipt_path.read_text(encoding="utf-8"))["status"] == "passed"
    assert verification_main(args) == 2, "an existing receipt is never overwritten"


def test_network_guard_blocks_connections_in_a_child_process():
    code = (
        "import importlib.util, socket, sys\n"
        f"spec = importlib.util.spec_from_file_location('demo', {str(DEMO_SCRIPT)!r})\n"
        "demo = importlib.util.module_from_spec(spec); spec.loader.exec_module(demo)\n"
        "demo.install_network_guard()\n"
        "for call in (lambda: socket.create_connection(('127.0.0.1', 9)),\n"
        "             lambda: socket.getaddrinfo('localhost', 80)):\n"
        "    try:\n"
        "        call()\n"
        "    except demo.NetworkBlockedError:\n"
        "        continue\n"
        "    sys.exit('network call was not blocked')\n"
    )
    proc = subprocess.run([sys.executable, "-B", "-c", code], env=_env(),
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr


def test_scripted_edits_fail_loudly_when_seeds_change():
    with pytest.raises(ValueError):
        demo._improve_circle_packing("def solve(n=26):\n    return []\n")
    with pytest.raises(ValueError):
        demo._improve_sorting_network_8("def network(n=8):\n    return []\n")
