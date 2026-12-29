"""Offline tests for the fictional model-update declaration contract.

No model, provider, training run or evaluator is involved.
"""
from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from libreevolve import model_update_contract as contract
from libreevolve.model_update_contract import ModelUpdateContractError

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "docs" / "research" / "thetaevolve" / "model-update-declaration.fictional.json"


def _declaration() -> dict[str, Any]:
    return json.loads(EXAMPLE.read_text(encoding="utf-8"))


def _raw(data: Any) -> bytes:
    return json.dumps(data, indent=2).encode("utf-8")


def _reason(data: Any) -> tuple[str, str]:
    with pytest.raises(ModelUpdateContractError) as info:
        contract.validate(data)
    return info.value.reason, info.value.path


def _approved() -> dict[str, Any]:
    data = _declaration()
    data["review"] = {"status": "approved", "author": "fictional-author", "reviewer": "fictional-reviewer", "reviewed_commit": "6" * 40}
    return data


def test_fictional_example_is_valid_and_not_executable() -> None:
    summary = contract.validate(_declaration())
    assert summary["candidates_per_batch"] == 6
    assert summary["review_status"] == "pending"
    assert summary["open_gates"] == ["adapter_not_implemented", "independent_review_not_approved", "no_authorized_live_evidence"]


def test_approved_review_still_leaves_execution_gates_open() -> None:
    summary = contract.validate(_approved())
    assert summary["open_gates"] == list(contract.OPEN_GATES)
    result = contract.receipt(_raw(_approved()))
    assert result["status"] == "declared_not_executed"
    assert result["execution_permitted"] is False


def test_receipt_is_deterministic_and_canonical() -> None:
    data = _declaration()
    first = contract.receipt(_raw(data))
    assert first == contract.receipt(_raw(data))
    compact = json.dumps(data, separators=(",", ":")).encode("utf-8")
    second = contract.receipt(compact)
    assert second["input_sha256"] == hashlib.sha256(compact).hexdigest()
    assert second["input_sha256"] != first["input_sha256"]
    assert second["canonical_sha256"] == first["canonical_sha256"]


def test_matched_and_mismatched_identities() -> None:
    data = _declaration()
    other = copy.deepcopy(data)
    other["rollouts"]["seed"] = 8
    other["base_model"]["model_id"] = "fictional-model-b"
    assert contract.compare_identity(data, other) == contract.IdentityComparison(True, ())
    other["evaluator"]["sha256"] = "7" * 64
    other["task"]["version"] = "2"
    other["evaluator"]["tolerance"] = 1e-6
    comparison = contract.compare_identity(data, other)
    assert not comparison.matched
    assert comparison.mismatched_fields == ("task.version", "evaluator.sha256", "evaluator.tolerance")
    result = contract.receipt(_raw(data), _raw(other))
    assert result["baseline"]["identity_matched"] is False
    assert result["baseline"]["mismatched_fields"] == ["task.version", "evaluator.sha256", "evaluator.tolerance"]


def test_invalid_baseline_is_rejected() -> None:
    baseline = _declaration()
    baseline["evaluator"]["sha256"] = "not-a-digest"
    with pytest.raises(ModelUpdateContractError) as info:
        contract.receipt(_raw(_declaration()), _raw(baseline))
    assert info.value.reason == "invalid_digest"


def _set(data: dict[str, Any], path: str, value: Any) -> None:
    *parents, last = path.split(".")
    target = data
    for part in parents:
        target = target[part]
    target[last] = value


@pytest.mark.parametrize(
    ("path", "value", "reason"),
    [
        ("schema", "libreevolve.model_update_contract.v2", "unsupported_schema"),
        ("adapter_id", " padded ", "invalid_text"),
        ("source.paper_id", "2506.13131", "invalid_choice"),
        ("source.version", "v2", "invalid_choice"),
        ("source.pdf_sha256", "A" * 64, "invalid_digest"),
        ("source.upstream_repository", "http://example.invalid/x", "invalid_text"),
        ("source.upstream_commit", "2222222", "unpinned_revision"),
        ("task.sha256", None, "invalid_digest"),
        ("evaluator.direction", "best", "invalid_choice"),
        ("evaluator.tolerance", -1e-6, "invalid_bound"),
        ("evaluator.tolerance", 1e999, "nonfinite_number"),
        ("base_model.revision", "main", "unpinned_revision"),
        ("base_model.revision", "Latest", "unpinned_revision"),
        ("rollouts.schema", "fictional.rollouts.v0", "unsupported_schema"),
        ("rollouts.parents_per_batch", 0, "invalid_bound"),
        ("rollouts.responses_per_parent", True, "invalid_bound"),
        ("rollouts.max_response_tokens", 1.5, "invalid_bound"),
        ("rollouts.seed", -1, "invalid_bound"),
        ("reward.mode", "default_low_reward", "invalid_choice"),
        ("reward.preserve_negative_penalties", False, "penalty_not_preserved"),
        ("reward.clip_max", 0, "invalid_bound"),
        ("optimizer.algorithm", "ppo", "invalid_choice"),
        ("optimizer.clip_low", 0.3, "invalid_bound"),
        ("optimizer.learning_rate", 0, "invalid_bound"),
        ("resources.max_update_steps", 0, "invalid_bound"),
        ("resources.max_accelerator_hours", "1", "invalid_type"),
        ("resources.network", "unrestricted", "invalid_choice"),
        ("resources.held_out_cases_in_rollouts", True, "held_out_exposed"),
        ("failure_handling.missing_metric", "assign_default", "invalid_choice"),
        ("failure_handling.cancellation", "quarantine_sample", "unsafe_failure_action"),
        ("failure_handling.checkpoint_write_failure", "quarantine_sample", "unsafe_failure_action"),
        ("failure_handling.resource_limit", "quarantine_sample", "unsafe_failure_action"),
        ("review.status", "self_approved", "invalid_choice"),
        ("review.reviewer", "someone", "invalid_review"),
        ("authorization.training", True, "execution_not_authorized"),
        ("authorization.live_evaluation", True, "execution_not_authorized"),
        ("authorization.model_download", True, "execution_not_authorized"),
        ("authorization.reference", "fictional approval", "execution_not_authorized"),
        ("authorization.training", "false", "invalid_type"),
    ],
)
def test_negative_declarations(path: str, value: Any, reason: str) -> None:
    data = _declaration()
    _set(data, path, value)
    assert _reason(data)[0] == reason


@pytest.mark.parametrize(
    "path", ["evaluator.tolerance", "rollouts.temperature", "resources.max_accelerator_hours"]
)
def test_oversized_integer_is_rejected_as_nonfinite(path: str) -> None:
    data = _declaration()
    _set(data, path, 10**400)
    assert _reason(data) == ("nonfinite_number", path)


def test_large_finite_integer_is_accepted() -> None:
    data = _declaration()
    tolerance = 2**1023
    data["evaluator"]["tolerance"] = tolerance
    summary = contract.validate(data)
    assert summary["identity"]["evaluator.tolerance"] == tolerance


def test_reward_clip_order_and_section_shapes() -> None:
    data = _declaration()
    data["reward"]["clip_min"] = 1
    assert _reason(data) == ("invalid_bound", "reward.clip_max")
    data = _declaration()
    del data["resources"]["network"]
    assert _reason(data) == ("invalid_fields", "resources")
    data = _declaration()
    data["failure_handling"]["unknown_failure"] = "abort"
    assert _reason(data) == ("invalid_fields", "failure_handling")
    data = _declaration()
    data["extra"] = True
    assert _reason(data) == ("invalid_fields", "$")
    data = _declaration()
    data["task"] = []
    assert _reason(data) == ("invalid_type", "task")
    assert _reason([]) == ("invalid_type", "$")


def test_approved_review_must_be_independent_and_pinned() -> None:
    data = _approved()
    data["review"]["reviewer"] = "Fictional-Author"
    assert _reason(data) == ("review_not_independent", "review.reviewer")
    data = _approved()
    data["review"]["reviewed_commit"] = None
    assert _reason(data) == ("unpinned_revision", "review.reviewed_commit")
    data = _approved()
    data["review"]["status"] = "changes_requested"
    assert "independent_review_not_approved" in contract.validate(data)["open_gates"]


def test_strict_json_loading() -> None:
    with pytest.raises(ModelUpdateContractError) as info:
        contract.load(b'{"schema": 1, "schema": 2}')
    assert info.value.reason == "duplicate_key"
    with pytest.raises(ModelUpdateContractError) as info:
        contract.load(b'{"x": NaN}')
    assert info.value.reason == "nonfinite_number"
    with pytest.raises(UnicodeError):
        contract.load(b"\xff")


def _cli(tmp_path: Path, *payloads: bytes) -> subprocess.CompletedProcess[str]:
    paths = []
    for index, payload in enumerate(payloads):
        path = tmp_path / f"declaration-{index}.json"
        path.write_bytes(payload)
        paths.append(str(path))
    return subprocess.run(
        [sys.executable, "-m", "libreevolve.model_update_contract", *paths],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )


def test_cli_receipt_and_failures(tmp_path: Path) -> None:
    raw = _raw(_declaration())
    result = _cli(tmp_path, raw, raw)
    assert result.returncode == 0, result.stderr
    receipt = json.loads(result.stdout)
    assert receipt["execution_permitted"] is False
    assert receipt["baseline"]["identity_matched"] is True
    bad = _declaration()
    bad["authorization"]["training"] = True
    result = _cli(tmp_path, _raw(bad))
    assert result.returncode == 1
    assert "reason=execution_not_authorized" in result.stderr
    assert _cli(tmp_path, b"not json").returncode == 1
    missing = subprocess.run(
        [sys.executable, "-m", "libreevolve.model_update_contract", str(tmp_path / "absent.json")],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert missing.returncode == 1


@pytest.mark.parametrize("as_baseline", [False, True], ids=["proposal", "baseline"])
def test_cli_rejects_oversized_integer(tmp_path: Path, as_baseline: bool) -> None:
    data = _declaration()
    data["evaluator"]["tolerance"] = 10**400
    invalid = _raw(data)
    payloads = (EXAMPLE.read_bytes(), invalid) if as_baseline else (invalid,)
    result = _cli(tmp_path, *payloads)

    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.startswith("invalid model-update declaration: evaluator.tolerance: nonfinite_number:")
    assert "[reason=nonfinite_number]" in result.stderr
    assert "Traceback" not in result.stderr


def test_documentation_states_boundaries() -> None:
    text = (ROOT / "docs" / "model-update-contract.md").read_text(encoding="utf-8")
    for phrase in ("not an adapter", "no training", "independent review", contract.SCHEMA, "2511.23473v1"):
        assert phrase in text
