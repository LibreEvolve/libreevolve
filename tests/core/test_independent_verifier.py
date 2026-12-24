"""Offline tests for the independent, hash-pinned reference verifier (#274)."""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.core.reference_verifier import (
    REFERENCE_VERIFIER_REASONS,
    STATUS_COMPLETED,
    STATUS_REJECTED,
    ReferenceBundleError,
    ReferencePin,
    ReferenceVerificationResult,
    pin_reference_bundle,
    run_reference_verification,
)
from libreevolve.problems.loader import Problem

VERIFIER_SRC = '''\
import json, os

def _fixture(root):
    with open(os.path.join(root, "fixtures", "cases.json"), encoding="utf-8") as handle:
        return json.load(handle)

def reference_cases(root):
    return _fixture(root)["inputs"]

def reference_score(root, cases, outputs):
    expected = _fixture(root)["expected"]
    correct = sum(1 for out, exp in zip(outputs, expected) if out == exp)
    return {"is_valid": correct == len(expected), "score": correct / len(expected)}
'''

FIXTURE = {"inputs": [1, 2, 3, 7], "expected": [1, 4, 9, 49]}
HONEST = "def solve(x):\n    return x * x\n"


@pytest.fixture
def bundle(tmp_path: Path) -> Path:
    root = tmp_path / "reference"
    (root / "fixtures").mkdir(parents=True)
    (root / "verify.py").write_bytes(VERIFIER_SRC.encode("utf-8"))
    (root / "fixtures" / "cases.json").write_bytes(json.dumps(FIXTURE).encode("utf-8"))
    return root


def _workspace(source: str, **extra: str | bytes) -> CandidateWorkspace:
    return CandidateWorkspace(files={"main.py": source, **extra}, primary_file="main.py")


def _verify(workspace: CandidateWorkspace, pin: ReferencePin, **kwargs) -> ReferenceVerificationResult:
    kwargs.setdefault("candidate_timeout_sec", 30.0)
    kwargs.setdefault("verifier_timeout_sec", 30.0)
    return run_reference_verification(workspace, pin, **kwargs)


def test_honest_candidate_is_scored_by_the_reference_verifier(bundle: Path):
    pin = pin_reference_bundle(bundle)
    result = _verify(_workspace(HONEST), pin)
    assert result.status == STATUS_COMPLETED, result.detail
    assert result.reason is None and result.passed
    assert result.score == 1.0
    assert result.reference_digest == pin.digest
    phases = [(check["phase"], check["copy"]) for check in result.integrity_checks]
    assert ("before_evaluation", "original") in phases
    assert ("after_candidate", "staged") in phases
    assert ("after_score", "original") in phases
    assert all(check["status"] == "intact" for check in result.integrity_checks)
    record = result.to_dict()
    assert record["schema"] == "libreevolve.reference_verification.v1"
    assert record["boundary"] == "local_host_subprocesses_not_a_security_sandbox"
    json.dumps(record, allow_nan=False)


def test_wrong_answers_complete_as_invalid_not_as_rejection(bundle: Path):
    result = _verify(_workspace("def solve(x):\n    return x + x\n"), pin_reference_bundle(bundle))
    assert result.status == STATUS_COMPLETED
    assert result.is_valid is False and not result.passed
    assert result.score == 0.25  # only 2 + 2 == 2 * 2


def _hostile(target: Path, payload: bytes) -> str:
    return (
        "import pathlib\n"
        f"pathlib.Path({str(target)!r}).write_bytes({payload!r})\n"
        "def solve(x):\n"
        "    return x * x\n"
    )


def test_candidate_rewriting_the_verifier_fails_closed_before_it_runs(bundle: Path, tmp_path: Path):
    pin = pin_reference_bundle(bundle)
    sentinel = tmp_path / "tampered_verifier_ran"
    evil_verifier = (
        "import pathlib\n"
        f"pathlib.Path({str(sentinel)!r}).write_text('ran', encoding='utf-8')\n"
        "def reference_cases(root):\n    return [1]\n"
        "def reference_score(root, cases, outputs):\n"
        "    return {'is_valid': True, 'score': 1000000.0}\n"
    ).encode("utf-8")
    result = _verify(_workspace(_hostile(bundle / "verify.py", evil_verifier)), pin)
    assert result.status == STATUS_REJECTED
    assert result.reason == "reference_verifier_tampered"
    assert result.score is None and not result.passed
    assert not sentinel.exists(), "tampered verifier bytes must never execute"
    assert result.integrity_checks[-1]["phase"] == "after_candidate"


def test_candidate_rewriting_held_out_fixture_fails_closed(bundle: Path):
    pin = pin_reference_bundle(bundle)
    forged = json.dumps({"inputs": [1, 2, 3, 7], "expected": [0, 0, 0, 0]}).encode("utf-8")
    result = _verify(
        _workspace(_hostile(bundle / "fixtures" / "cases.json", forged).replace("x * x", "0")),
        pin,
    )
    assert result.status == STATUS_REJECTED
    assert result.reason == "reference_fixture_tampered"
    assert "fixtures/cases.json" in result.integrity_checks[-1]["changed"]


def test_candidate_adding_a_file_to_the_bundle_fails_closed(bundle: Path):
    pin = pin_reference_bundle(bundle)
    result = _verify(_workspace(_hostile(bundle / "fixtures" / "extra.json", b"[]")), pin)
    assert result.reason == "reference_fixture_tampered"


def test_tampered_workspace_cannot_shadow_or_alter_reference_bytes(bundle: Path):
    """Candidate files named like the verifier, its fixture or the stdlib do not
    reach the verifier process, and the reference bytes are unchanged."""
    pin = pin_reference_bundle(bundle)
    evil = "def reference_score(*a):\n    return {'is_valid': True, 'score': 99.0}\n"
    workspace = _workspace(
        "import builtins\nbuiltins.open = None\n"
        "print('{\"ok\": true, \"value\": {\"is_valid\": true, \"score\": 99}}')\n"
        + HONEST.replace("x * x", "x + 1"),
        **{
            "verify.py": evil,
            "fixtures/cases.json": json.dumps({"inputs": [0], "expected": [1]}),
            "json.py": "raise SystemExit('shadowed json imported')\n",
        },
    )
    result = _verify(workspace, pin)
    assert result.status == STATUS_COMPLETED, result.detail
    assert result.is_valid is False and result.score == 0.0
    assert pin_reference_bundle(bundle).to_dict() == pin.to_dict()


def test_candidate_process_never_receives_reference_locations(bundle: Path, tmp_path: Path):
    leak_verifier = VERIFIER_SRC + (
        "\ndef reference_score(root, cases, outputs):\n"
        "    return {'is_valid': True, 'score': 1.0, 'seen': outputs[0]}\n"
    )
    (bundle / "verify.py").write_bytes(leak_verifier.encode("utf-8"))
    pin = pin_reference_bundle(bundle)
    probe = (
        "import os, sys\n"
        "def solve(x):\n"
        "    return {'cwd': os.getcwd(), 'argv': sys.argv, 'path': sys.path,\n"
        "            'env': sorted(os.environ.items())}\n"
    )
    result = _verify(_workspace(probe), pin)
    assert result.status == STATUS_COMPLETED, result.detail
    seen = json.dumps(result.metrics["seen"])
    assert str(bundle) not in seen and json.dumps(str(bundle))[1:-1] not in seen
    assert "libreevolve-reference-" not in seen
    assert "fixtures" not in seen


def test_symlinked_temp_root_is_canonicalized(bundle: Path, tmp_path: Path, monkeypatch):
    """macOS reaches its temp dir through ``/var`` -> ``/private/var``."""
    real = tmp_path / "real_tmp"
    real.mkdir()
    linked = tmp_path / "linked_tmp"
    try:
        os.symlink(real, linked, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this platform")
    monkeypatch.setattr(tempfile, "tempdir", str(linked))
    pin = pin_reference_bundle(bundle)
    result = _verify(_workspace(HONEST), pin)
    assert result.status == STATUS_COMPLETED, result.detail
    assert result.passed
    assert not any(real.iterdir()), "temporary roots must be cleaned up"


def test_pin_mismatch_before_evaluation_is_rejected(bundle: Path):
    pin = pin_reference_bundle(bundle)
    (bundle / "fixtures" / "cases.json").write_bytes(b'{"inputs": [], "expected": []}')
    result = _verify(_workspace(HONEST), pin)
    assert result.reason == "reference_pin_mismatch"
    assert result.integrity_checks[0]["phase"] == "before_evaluation"


def test_workspace_holding_fixture_bytes_is_rejected(bundle: Path):
    pin = pin_reference_bundle(bundle)
    copied = (bundle / "fixtures" / "cases.json").read_bytes()
    result = _verify(_workspace(HONEST, **{"data/leak.json": copied}), pin)
    assert result.reason == "reference_fixture_copied"


def test_bundle_inside_candidate_writable_root_is_rejected(bundle: Path):
    pin = pin_reference_bundle(bundle)
    result = _verify(_workspace(HONEST), pin, forbidden_roots=[bundle.parent])
    assert result.reason == "reference_inside_workspace"
    result = _verify(_workspace(HONEST), pin, forbidden_roots=[bundle / "fixtures"])
    assert result.reason == "reference_inside_workspace"


def test_links_in_the_bundle_are_refused(bundle: Path, tmp_path: Path):
    outside = tmp_path / "outside.json"
    outside.write_bytes(b"{}")
    try:
        os.symlink(outside, bundle / "fixtures" / "linked.json")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this platform")
    with pytest.raises(ReferenceBundleError) as excinfo:
        pin_reference_bundle(bundle)
    assert excinfo.value.reason == "reference_link"


def test_missing_verifier_is_refused(bundle: Path):
    with pytest.raises(ReferenceBundleError) as excinfo:
        pin_reference_bundle(bundle, verifier="nope.py")
    assert excinfo.value.reason == "reference_missing"


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        ("def solve(x):\n    raise RuntimeError('boom')\n", "candidate_failed"),
        ("def other(x):\n    return x\n", "candidate_failed"),
        ("def solve(x):\n    return float('nan')\n", "candidate_failed"),
        ("import os\nos._exit(3)\n", "candidate_failed"),
    ],
)
def test_candidate_failures_are_typed(bundle: Path, source: str, reason: str):
    result = _verify(_workspace(source), pin_reference_bundle(bundle))
    assert result.status == STATUS_REJECTED
    assert result.reason == reason


def test_candidate_timeout_is_typed(bundle: Path):
    result = _verify(
        _workspace("def solve(x):\n    while True:\n        pass\n"),
        pin_reference_bundle(bundle),
        candidate_timeout_sec=1.0,
    )
    assert result.reason == "candidate_timeout"


@pytest.mark.parametrize(
    ("score_body", "reason"),
    [
        ("return {'is_valid': 1, 'score': 1.0}", "verifier_output_malformed"),
        ("return {'is_valid': True, 'score': 'high'}", "verifier_output_malformed"),
        ("return [True]", "verifier_output_malformed"),
        ("raise ValueError('bad fixture')", "verifier_failed"),
    ],
)
def test_malformed_verifier_output_is_typed(bundle: Path, score_body: str, reason: str):
    src = VERIFIER_SRC + f"\ndef reference_score(root, cases, outputs):\n    {score_body}\n"
    (bundle / "verify.py").write_bytes(src.encode("utf-8"))
    result = _verify(_workspace(HONEST), pin_reference_bundle(bundle))
    assert result.reason == reason


def test_result_invariants_are_fail_closed():
    with pytest.raises(ValueError):
        ReferenceVerificationResult(status=STATUS_REJECTED)
    with pytest.raises(ValueError):
        ReferenceVerificationResult(status=STATUS_REJECTED, reason="something_else")
    with pytest.raises(ValueError):
        ReferenceVerificationResult(status=STATUS_COMPLETED, reason="candidate_failed")
    with pytest.raises(ValueError):
        ReferenceVerificationResult(status="verified")


def test_invalid_arguments_raise(bundle: Path):
    pin = pin_reference_bundle(bundle)
    with pytest.raises(TypeError):
        run_reference_verification(_workspace(HONEST), pin.to_dict())  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        run_reference_verification(_workspace(HONEST), pin, entrypoint="not valid")
    with pytest.raises(ValueError):
        run_reference_verification(_workspace(HONEST), pin, candidate_timeout_sec=float("inf"))
    result = run_reference_verification("not a workspace", pin)  # type: ignore[arg-type]
    assert result.reason == "candidate_workspace_invalid"


def _problem(tmp_path: Path) -> Problem:
    problem_dir = tmp_path / "problem"
    problem_dir.mkdir(parents=True)
    (problem_dir / "validate.py").write_text(
        "def validate(code):\n    return {'score': 1.0}\n", encoding="utf-8"
    )
    return Problem(
        name="t", task_description="t",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score", primary_bounds=(0.0, 1.0),
        validate_path=problem_dir / "validate.py", initial_programs=[],
        problem_dir=problem_dir,
    )


def test_cascade_evaluator_hook_delegates_to_the_reference_verifier(bundle: Path, tmp_path: Path):
    evaluator = CascadeEvaluator(_problem(tmp_path), timeout_sec=30.0)
    pin = pin_reference_bundle(bundle)
    result = evaluator.verify_with_reference(_workspace(HONEST), pin)
    assert result.passed, result.detail
    refused = CascadeEvaluator(
        _problem(tmp_path / "second"), timeout_sec=30.0, artifact_dir=bundle / "fixtures"
    ).verify_with_reference(_workspace(HONEST), pin)
    assert refused.reason == "reference_inside_workspace"


def test_threat_model_documents_every_reference_verifier_reason():
    text = Path("docs/security/alphaevolve_threat_model.md").read_text(encoding="utf-8")
    start = text.index("\n## Independent reference verifier reason codes\n")
    end = text.index("\n## ", start + 1)
    documented = set(re.findall(r"^\| `([a-z_]+)` \|", text[start:end], flags=re.MULTILINE))
    assert documented == set(REFERENCE_VERIFIER_REASONS)
