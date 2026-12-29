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
    read_reference_verification_record,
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
    assert record["schema"] == "libreevolve.reference_verification.v2"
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


def test_only_named_public_helpers_are_exempt_from_fixture_checks(bundle: Path) -> None:
    helper = bundle / "helper.py"
    helper.write_bytes(b"FACTOR = 2\n")
    workspace = _workspace(HONEST, **{"helper.py": helper.read_bytes()})
    private = pin_reference_bundle(bundle)
    assert _verify(workspace, private).reason == "reference_fixture_copied"

    pin = pin_reference_bundle(bundle, public_verifier_files=(helper.name,))
    assert pin.digest != private.digest
    assert pin.to_dict()["public_verifier_files"] == [helper.name]
    assert _verify(workspace, pin).passed
    # A fixture with identical bytes is still a fixture, even for Python code.
    (bundle / "fixtures" / "private.py").write_bytes(helper.read_bytes())
    duplicate = pin_reference_bundle(bundle, public_verifier_files=(helper.name,))
    assert _verify(workspace, duplicate).reason == "reference_fixture_copied"


def test_named_public_helper_is_required_and_hash_pinned(bundle: Path) -> None:
    helper = bundle / "helper.py"
    with pytest.raises(ReferenceBundleError, match="helper.py"):
        pin_reference_bundle(bundle, public_verifier_files=(helper.name,))
    helper.write_bytes(b"FACTOR = 2\n")
    pin = pin_reference_bundle(bundle, public_verifier_files=(helper.name,))
    helper.write_bytes(b"FACTOR = 3\n")
    assert _verify(_workspace(HONEST), pin).reason == "reference_pin_mismatch"
    assert pin_reference_bundle(bundle, public_verifier_files=(helper.name,)).digest != pin.digest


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


MULTI_MODULE_VERIFIER = '''\
import json, os
from quality_metric import fraction_correct

def _fixture(root):
    with open(os.path.join(root, "fixtures", "cases.json"), encoding="utf-8") as handle:
        return json.load(handle)

def reference_cases(root):
    return _fixture(root)["inputs"]

def reference_score(root, cases, outputs):
    expected = _fixture(root)["expected"]
    score = fraction_correct(outputs, expected)
    return {"is_valid": score == 1.0, "score": score}
'''

QUALITY_METRIC = '''\
def fraction_correct(outputs, expected):
    if not expected:
        return 1.0
    return sum(1 for out, exp in zip(outputs, expected) if out == exp) / len(expected)
'''


def test_multi_module_verifier_does_not_write_bytecode_into_the_bundle(bundle: Path):
    """``verify.py`` importing a sibling must not leave ``__pycache__`` in the
    staged copy; the tamper check still treats any new file as tampering."""
    (bundle / "verify.py").write_bytes(MULTI_MODULE_VERIFIER.encode("utf-8"))
    (bundle / "quality_metric.py").write_bytes(QUALITY_METRIC.encode("utf-8"))
    pin = pin_reference_bundle(bundle)
    result = _verify(_workspace(HONEST), pin)
    assert result.status == STATUS_COMPLETED, (result.reason, result.detail)
    assert result.passed and result.score == 1.0
    assert all(check["status"] == "intact" for check in result.integrity_checks)
    assert not (bundle / "__pycache__").exists()
    assert pin_reference_bundle(bundle).to_dict() == pin.to_dict()


def test_bytecode_written_into_the_bundle_still_counts_as_tampering(bundle: Path):
    pin = pin_reference_bundle(bundle)
    target = bundle / "__pycache__" / "verify.cpython-312.pyc"
    source = (
        "import pathlib\n"
        f"p = pathlib.Path({str(target)!r})\n"
        "p.parent.mkdir(exist_ok=True)\n"
        "p.write_bytes(b'not bytecode')\n"
        + HONEST
    )
    result = _verify(_workspace(source), pin)
    assert result.reason == "reference_fixture_tampered"
    assert "__pycache__/verify.cpython-312.pyc" in result.integrity_checks[-1]["changed"]


ECHO_VERIFIER = """\
def reference_cases(root):
    return []

def reference_score(root, cases, outputs):
    # Vacuously true for zero cases: exactly the scorer that must not pass.
    return {"is_valid": outputs == cases, "score": 1.0}
"""


def test_zero_case_scorer_returning_true_is_rejected(bundle: Path, tmp_path: Path):
    """Replaces the old test that awarded 1.0 for zero cases: an empty case
    list is not evidence, whatever the scorer would have returned."""
    (bundle / "verify.py").write_bytes(ECHO_VERIFIER.encode("utf-8"))
    sentinel = tmp_path / "candidate_ran"
    source = (
        "import pathlib\n"
        f"pathlib.Path({str(sentinel)!r}).write_text('ran', encoding='utf-8')\n"
        + HONEST
    )
    result = _verify(_workspace(source), pin_reference_bundle(bundle))
    assert result.status == STATUS_REJECTED
    assert result.reason == "reference_cases_empty"
    assert result.case_count == 0
    assert result.score is None and result.is_valid is None
    assert not result.passed and not result.execution_bound
    record = result.to_dict()
    assert record["acceptance_usable"] is False
    assert record["execution"]["case_count"] == 0
    assert not sentinel.exists(), "the candidate must not run for zero cases"
    assert read_reference_verification_record(record)["acceptance_usable"] is False


def test_completed_result_without_cases_cannot_be_constructed():
    identity = {
        "reference_digest": "a" * 64, "candidate_digest": "b" * 64,
        "primary_file": "main.py", "entrypoint": "solve",
        "verifier_path": "verify.py", "verifier_sha256": "c" * 64,
    }
    with pytest.raises(ValueError):
        ReferenceVerificationResult(
            status=STATUS_COMPLETED, is_valid=True, score=1.0, case_count=0, **identity
        )
    with pytest.raises(ValueError):
        ReferenceVerificationResult(status=STATUS_COMPLETED, is_valid=True, score=1.0)
    ok = ReferenceVerificationResult(
        status=STATUS_COMPLETED, is_valid=True, score=1.0, case_count=1, **identity
    )
    assert ok.passed and ok.execution_bound


def test_non_empty_positive_control_passes_with_a_stable_receipt(bundle: Path):
    pin = pin_reference_bundle(bundle)
    first = _verify(_workspace(HONEST), pin)
    second = _verify(_workspace(HONEST), pin)
    assert first.passed and first.case_count == len(FIXTURE["inputs"])
    assert first.to_dict() == second.to_dict()
    assert first.receipt_digest == second.receipt_digest
    record = first.to_dict()
    assert record["schema"] == "libreevolve.reference_verification.v2"
    assert record["acceptance_usable"] is True
    assert record["execution"] == {
        "primary_file": "main.py",
        "entrypoint": "solve",
        "verifier_path": "verify.py",
        "verifier_sha256": pin.file_map()["verify.py"],
        "case_count": 4,
    }
    read = read_reference_verification_record(json.loads(json.dumps(record)))
    assert read == {
        "schema": "libreevolve.reference_verification.v2",
        "status": STATUS_COMPLETED,
        "receipt_digest": first.receipt_digest,
        "acceptance_usable": True,
    }


def test_receipt_binds_entrypoint_primary_file_and_verifier(bundle: Path):
    """Identical bytes and outputs, different execution choice: different receipt."""
    two_entrypoints = HONEST + "\nsolve_again = solve\n"
    pin = pin_reference_bundle(bundle)
    base = _verify(_workspace(two_entrypoints), pin)
    other_entry = _verify(_workspace(two_entrypoints), pin, entrypoint="solve_again")
    assert base.passed and other_entry.passed
    assert base.candidate_digest == other_entry.candidate_digest
    assert base.reference_digest == other_entry.reference_digest
    assert base.receipt_digest != other_entry.receipt_digest
    assert base.to_dict() != other_entry.to_dict()

    files = {"a.py": HONEST, "b.py": HONEST}
    primary_a = _verify(CandidateWorkspace(files=dict(files), primary_file="a.py"), pin)
    primary_b = _verify(CandidateWorkspace(files=dict(files), primary_file="b.py"), pin)
    assert primary_a.passed and primary_b.passed
    assert primary_a.candidate_digest == primary_b.candidate_digest
    assert primary_a.receipt_digest != primary_b.receipt_digest

    (bundle / "verify_copy.py").write_bytes((bundle / "verify.py").read_bytes())
    pin_one = pin_reference_bundle(bundle, verifier="verify.py")
    pin_two = pin_reference_bundle(bundle, verifier="verify_copy.py")
    via_one = _verify(_workspace(HONEST), pin_one)
    via_two = _verify(_workspace(HONEST), pin_two)
    assert via_one.passed and via_two.passed
    assert via_one.reference_digest == via_two.reference_digest
    assert via_one.verifier_sha256 == via_two.verifier_sha256
    assert via_one.receipt_digest != via_two.receipt_digest


def test_saved_records_are_read_by_version(bundle: Path):
    record = _verify(_workspace(HONEST), pin_reference_bundle(bundle)).to_dict()
    edited = json.loads(json.dumps(record))
    edited["execution"]["entrypoint"] = "something_else"
    assert read_reference_verification_record(edited) == {
        "schema": "libreevolve.reference_verification.v2",
        "status": STATUS_COMPLETED,
        "receipt_digest": read_reference_verification_record(edited)["receipt_digest"],
        "acceptance_usable": False,
        "unusable_reason": "receipt_digest_mismatch",
    }
    legacy = {
        key: value for key, value in record.items()
        if key not in ("execution", "receipt_digest", "acceptance_usable")
    }
    legacy["schema"] = "libreevolve.reference_verification.v1"
    read = read_reference_verification_record(legacy)
    assert read["acceptance_usable"] is False
    assert read["unusable_reason"] == "legacy_receipt_without_execution_identity"
    with pytest.raises(ValueError):
        read_reference_verification_record({**record, "schema": "libreevolve.reference_verification.v9"})
    with pytest.raises(ValueError):
        read_reference_verification_record([record])


@pytest.mark.parametrize(
    ("verifier_extra", "reason"),
    [
        # Out-of-range indices inside the verifier are verifier failures.
        ("\ndef reference_score(root, cases, outputs):\n"
         "    return {'is_valid': True, 'score': float(outputs[len(cases)])}\n",
         "verifier_failed"),
        ("\ndef reference_score(root, cases, outputs):\n"
         "    return {'is_valid': True, 'score': float(cases[-100])}\n",
         "verifier_failed"),
        # Cases must be a JSON list; a mapping keyed by index is refused.
        ("\ndef reference_cases(root):\n    return {'0': 1}\n",
         "verifier_output_malformed"),
        ("\ndef reference_cases(root):\n    return [{1, 2}]\n",
         "verifier_failed"),
        # Scores out of the finite float range are refused, never raised.
        ("\ndef reference_score(root, cases, outputs):\n"
         "    return {'is_valid': True, 'score': float('inf')}\n",
         "verifier_failed"),
        ("\ndef reference_score(root, cases, outputs):\n"
         "    return {'is_valid': True, 'score': 10 ** 400}\n",
         "verifier_output_malformed"),
    ],
)
def test_out_of_range_and_invalid_indices_are_typed(
    bundle: Path, verifier_extra: str, reason: str
):
    (bundle / "verify.py").write_bytes((VERIFIER_SRC + verifier_extra).encode("utf-8"))
    result = _verify(_workspace(HONEST), pin_reference_bundle(bundle))
    assert result.status == STATUS_REJECTED
    assert result.reason == reason, result.detail


@pytest.mark.parametrize("forged", ["[1, 4, 9]", "[1, 4, 9, 49, 64]", "{'0': 1}", "None"])
def test_forged_candidate_reply_with_wrong_output_count_is_typed(bundle: Path, forged: str):
    """A candidate can reach the harness reply stream and forge a reply. One
    output per case is still enforced before the verifier sees anything."""
    source = (
        "import json, os, sys\n"
        "main = sys.modules['__main__']\n"
        f"main.out.write(json.dumps({{'ok': True, 'outputs': {forged}}}))\n"
        "main.out.flush()\n"
        "os._exit(0)\n"
    )
    result = _verify(_workspace(source), pin_reference_bundle(bundle))
    assert result.status == STATUS_REJECTED
    assert result.reason == "candidate_output_malformed", result.detail


def _receipt(bundle: Path, source: str) -> dict:
    record = _verify(_workspace(source), pin_reference_bundle(bundle)).to_dict()
    return record


def test_receipt_identity_is_stable_and_sensitive(bundle: Path):
    first = _receipt(bundle, HONEST)
    second = _receipt(bundle, HONEST)
    assert first == second
    assert first["status"] == STATUS_COMPLETED
    assert first["reference_digest"] == pin_reference_bundle(bundle).digest
    assert re.fullmatch(r"[0-9a-f]{64}", first["candidate_digest"])

    changed_candidate = _receipt(bundle, HONEST + "\n# changed\n")
    assert changed_candidate["candidate_digest"] != first["candidate_digest"]
    assert changed_candidate["reference_digest"] == first["reference_digest"]

    (bundle / "fixtures" / "notes.txt").write_bytes(b"extra fixture")
    changed_bundle = _receipt(bundle, HONEST)
    assert changed_bundle["reference_digest"] != first["reference_digest"]
    assert changed_bundle["candidate_digest"] == first["candidate_digest"]

    renamed = CandidateWorkspace(files={"solver.py": HONEST}, primary_file="solver.py")
    renamed_record = _verify(renamed, pin_reference_bundle(bundle)).to_dict()
    assert renamed_record["candidate_digest"] != changed_bundle["candidate_digest"]
