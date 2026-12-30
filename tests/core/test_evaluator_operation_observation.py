from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import pytest

from libreevolve.core.compute_budget import ResourceRequest
from libreevolve.core.evaluation_operation import (
    EvaluationCheckpoint,
    EvaluationObservationError,
    EvaluationOperationContext,
    durable_acknowledgement,
)
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.loader import Problem


def _problem(source: str) -> tuple[Problem, Path]:
    root = Path(tempfile.mkdtemp(prefix="libreevolve-evaluator-observation-"))
    validate_path = root / "validate.py"
    validate_path.write_text(source, encoding="utf-8")
    problem = Problem(
        name="evaluator-observation",
        task_description="evaluator observation",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=validate_path,
        initial_programs=[],
        problem_dir=root,
    )
    return problem, root


def _context() -> EvaluationOperationContext:
    return EvaluationOperationContext(
        operation_id="operation-1",
        budget_id="budget-1",
        candidate_id="candidate-1",
        lineage_id="lineage-1",
        shard_index=0,
        shard_count=2,
        resource_request=ResourceRequest(cpu_cores=1, memory_gib=2, gpu_count=0),
        candidate_generation=3,
        parent_id="parent-1",
        mutation_chain_depth=2,
        shard_seed="seed-1",
        lease_id="lease-1",
    )


def test_real_success_observation_binds_identity_and_keeps_context_out_of_validator():
    problem, root = _problem(
        "def evaluate(code, workspace, stage):\n"
        "    assert 'operation_context' not in stage\n"
        "    return {'score': 1.0, 'is_valid': True}\n"
    )
    observations = []
    try:
        evaluator = CascadeEvaluator(problem)

        def record(observation):
            observations.append(observation.to_dict())
            return durable_acknowledgement(observation, receipt="receipt-1")

        first = evaluator.evaluate(
            "x = 1",
            None,
            operation_context=_context(),
            observation_callback=record,
        )
        second = evaluator.evaluate(
            "x = 1",
            None,
            operation_context=_context(),
            observation_callback=record,
        )

        assert first.is_valid is True
        assert second.is_valid is True
        assert len(observations) == 2
        observation = observations[0]
        assert observation["schema"] == "libreevolve.evaluation_operation_observation.v1"
        assert observation["operation_id"] == "operation-1"
        assert observation["context"]["operation_id"] == "operation-1"
        assert observation["context"]["budget_id"] == "budget-1"
        assert observation["context"]["candidate_id"] == "candidate-1"
        assert observation["context"]["lineage_id"] == "lineage-1"
        assert observation["context"]["shard_index"] == 0
        assert observation["context"]["candidate_generation"] == 3
        assert observation["context"]["parent_id"] == "parent-1"
        assert observation["context"]["mutation_chain_depth"] == 2
        assert observation["context"]["shard_seed"] == "seed-1"
        assert observation["context"]["lease_id"] == "lease-1"
        assert observation["worker_id"] == "evaluator:local:000"
        assert observation["context"]["resource_request"]["memory_gib"] == 2.0
        assert len(observation["context"]["workspace_sha256"]) == 64
        assert len(observation["context"]["evaluator_sha256"]) == 64
        assert observation["status"] == "completed"
        assert observation["accounting"]["subprocess_attempts"] == 1
        assert observation["wall_clock_elapsed_sec"] > 0
        assert first.metadata["evaluation_observation"]["acknowledgements"][0][
            "durable"
        ] is True
        assert observation["resource_observation"]["usage"] == {
            "cpu_seconds": None,
            "memory_peak_bytes": None,
            "gpu_seconds": None,
        }
        assert all(
            capability["status"] == "unavailable"
            and capability["measured"] is False
            and capability["enforced"] is False
            for capability in observation["resource_observation"]["capabilities"].values()
        )
        assert observation["compute_hours"] is None
        assert observation["compute_hours_observation"] == {
            "status": "unavailable",
            "measurement": "unavailable",
            "measured": False,
            "enforced": False,
        }
        assert observation["resources_observed"] == {
            "cpu_cores": None,
            "memory_gib": None,
            "gpu_count": None,
        }
        assert observation["wall_seconds"] == observation["evaluator_elapsed_sec"]
        assert observation["evaluator_accounting"] == observation["accounting"]
        assert observations[0]["observation_id"] == observations[1]["observation_id"]
        first_observation = dict(first.metadata["evaluation_observation"])
        second_observation = dict(second.metadata["evaluation_observation"])
        for payload in (first_observation, second_observation):
            payload.pop("evaluator_elapsed_sec")
            payload.pop("wall_clock_elapsed_sec")
            payload.pop("wall_seconds")
            payload.pop("acknowledgements")
        assert first_observation == second_observation
    finally:
        shutil.rmtree(root)


@pytest.mark.parametrize(
    ("source", "timeout_sec", "expected_status", "expected_error", "expected_timeout"),
    [
        (
            "def evaluate(code): return {'score': 0.0, 'is_valid': False}\n",
            5.0,
            "failed",
            "domain_invalid",
            0,
        ),
        (
            "import time\n"
            "def evaluate(code):\n"
            "    time.sleep(30)\n"
            "    return {'score': 1.0, 'is_valid': True}\n",
            0.1,
            "failed",
            "timeout",
            1,
        ),
    ],
)
def test_real_failure_and_timeout_observations(
    source,
    timeout_sec,
    expected_status,
    expected_error,
    expected_timeout,
):
    problem, root = _problem(source)
    observations = []
    try:
        result = CascadeEvaluator(problem, timeout_sec=timeout_sec).evaluate(
            "x = 1",
            None,
            operation_context=_context(),
            observation_callback=lambda observation: (
                observations.append(observation.to_dict())
                or durable_acknowledgement(observation, receipt="receipt-1")
            ),
        )

        assert result.error == expected_error
        assert observations[0]["status"] == expected_status
        assert observations[0]["error"] == expected_error
        assert observations[0]["accounting"]["subprocess_attempts"] == 1
        assert observations[0]["accounting"]["timeout_count"] == expected_timeout
    finally:
        shutil.rmtree(root)


def test_real_multistage_sample_retry_observation_uses_actual_accounting():
    problem, root = _problem(
        "def evaluate(code, workspace, stage):\n"
        "    ok = stage['attempt'] == 1\n"
        "    return {'score': 1.0 if ok else 0.0, 'is_valid': ok}\n"
    )
    observations = []
    try:
        result = CascadeEvaluator(
            problem,
            stages=[{"name": "sampled", "samples": 2, "retries": 1}],
        ).evaluate(
            "x = 1",
            None,
            operation_context=_context(),
            observation_callback=lambda observation: (
                observations.append(observation.to_dict())
                or durable_acknowledgement(observation, receipt="receipt-1")
            ),
        )

        assert result.is_valid is True
        accounting = observations[0]["accounting"]
        assert accounting["configured_stage_samples"] == 2
        assert accounting["subprocess_attempts"] == 4
        assert accounting["retry_attempts"] == 2
        assert observations[0]["stage_names"] == [
            "syntax",
            "sampled[0]",
            "sampled[1]",
        ]
    finally:
        shutil.rmtree(root)


def test_checkpoint_and_observation_callbacks_require_durable_acknowledgements():
    problem, root = _problem(
        "def evaluate(code): return {'score': 1.0, 'is_valid': True}\n"
    )
    callback_kinds = []
    try:
        def checkpoint(checkpoint):
            assert isinstance(checkpoint, EvaluationCheckpoint)
            checkpoint_payload = checkpoint.to_dict()
            assert checkpoint_payload["operation_id"] == "operation-1"
            assert checkpoint_payload["lease_id"] == "lease-1"
            assert len(checkpoint_payload["workspace_sha256"]) == 64
            assert len(checkpoint_payload["evaluator_sha256"]) == 64
            assert len(checkpoint_payload["state_artifact_sha256"]) == 64
            assert checkpoint_payload["accounting_prefix"] == checkpoint.observation.accounting
            callback_kinds.append("checkpoint")
            return durable_acknowledgement(checkpoint, receipt="checkpoint-receipt")

        def observation(observation):
            callback_kinds.append("observation")
            return durable_acknowledgement(observation, receipt="observation-receipt")

        result = CascadeEvaluator(problem).evaluate(
            "x = 1",
            None,
            operation_context=_context(),
            checkpoint_callback=checkpoint,
            observation_callback=observation,
        )
        assert callback_kinds == ["checkpoint", "observation"]
        assert len(result.metadata["evaluation_observation"]["acknowledgements"]) == 2
    finally:
        shutil.rmtree(root)


def test_callback_failure_does_not_return_a_completed_candidate():
    marker = Path(tempfile.mkdtemp(prefix="libreevolve-observation-marker-")) / "done"
    problem, root = _problem(
        "import pathlib\n"
        "def evaluate(code):\n"
        f"    pathlib.Path({str(marker)!r}).write_text('done', encoding='utf-8')\n"
        "    return {'score': 1.0, 'is_valid': True}\n"
    )
    try:
        def failing_callback(observation):
            assert observation.status == "completed"
            return True

        with pytest.raises(EvaluationObservationError, match="durable acknowledgement") as error:
            CascadeEvaluator(problem).evaluate(
                "x = 1",
                None,
                operation_context=_context(),
                observation_callback=failing_callback,
            )
        assert error.value.callback_kind == "observation"
        assert error.value.result.is_valid is True
        assert error.value.result.metadata["evaluation_observation"]["status"] == "completed"
        assert marker.read_text(encoding="utf-8") == "done"
    finally:
        shutil.rmtree(root)
        shutil.rmtree(marker.parent)


def test_operation_context_rejects_hash_mismatch_before_running_validator():
    marker = Path(tempfile.mkdtemp(prefix="libreevolve-observation-mismatch-")) / "ran"
    problem, root = _problem(
        "import pathlib\n"
        f"pathlib.Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
        "def evaluate(code): return {'score': 1.0, 'is_valid': True}\n"
    )
    try:
        context = EvaluationOperationContext(
            operation_id="operation-1",
            budget_id="budget-1",
            candidate_id="candidate-1",
            workspace_sha256="a" * 64,
        )
        with pytest.raises(ValueError, match="workspace_sha256"):
            CascadeEvaluator(problem).evaluate("x = 1", None, operation_context=context)
        assert not marker.exists()
    finally:
        shutil.rmtree(root)
        shutil.rmtree(marker.parent)


def test_operation_context_round_trip_preserves_contract_identity_and_rejects_unknown_fields():
    context = _context()
    round_trip = EvaluationOperationContext.from_mapping(context.to_dict())
    assert round_trip.to_dict() == context.to_dict()
    with pytest.raises(ValueError, match="unsupported fields"):
        EvaluationOperationContext.from_mapping(
            {**context.to_dict(), "unexpected": "field"}
        )


@pytest.mark.parametrize("resource_request,expected", [
    (None, {"cpu_cores": None, "memory_gib": None, "gpu_count": None}),
    ({}, {"cpu_cores": 0.0, "memory_gib": 0.0, "gpu_count": 0.0}),
    ({"cpu_cores": 2}, {"cpu_cores": 2.0, "memory_gib": 0.0, "gpu_count": 0.0}),
    ({"cpu_cores": None, "memory_gib": 2},
     {"cpu_cores": None, "memory_gib": 2.0, "gpu_count": 0.0}),
])
def test_optional_resource_request_round_trip_and_binding(resource_request, expected):
    context = EvaluationOperationContext(
        operation_id="op", budget_id="budget", candidate_id="candidate",
        resource_request=resource_request,
    )
    assert context.resource_request == expected
    payload = context.to_dict()
    assert EvaluationOperationContext.from_mapping(payload).to_dict() == payload
    bound = context.with_hashes(workspace_sha256="a" * 64, evaluator_sha256="b" * 64)
    assert bound.resource_request == expected
    assert EvaluationOperationContext.from_mapping(bound.to_dict()).to_dict() == bound.to_dict()
    assert bound.with_hashes(workspace_sha256="a" * 64, evaluator_sha256="b" * 64) == bound


@pytest.mark.parametrize("invalid", [True, False, -1, float("nan"), float("inf"), "2", []])
def test_optional_resource_request_still_rejects_invalid_numeric_values(invalid):
    with pytest.raises(ValueError, match="resource_request.cpu_cores"):
        EvaluationOperationContext(
            operation_id="op", budget_id="budget", candidate_id="candidate",
            resource_request={"cpu_cores": invalid},
        )


@pytest.mark.parametrize("resource_request", [None, {"cpu_cores": None, "memory_gib": 2}])
def test_optional_request_real_evaluator_checkpoint_and_observation(resource_request):
    problem, root = _problem("def evaluate(code): return {'score': 1.0, 'is_valid': True}\n")
    checkpoints, observations = [], []
    context = EvaluationOperationContext(
        operation_id="op", budget_id="budget", candidate_id="candidate",
        resource_request=resource_request,
    )
    try:
        result = CascadeEvaluator(problem).evaluate(
            "x = 1", None, operation_context=context.to_dict(),
            checkpoint_callback=lambda item: (
                checkpoints.append(item.to_dict()) or durable_acknowledgement(item, receipt="checkpoint")
            ),
            observation_callback=lambda item: (
                observations.append(item.to_dict()) or durable_acknowledgement(item, receipt="observation")
            ),
        )
        assert result.is_valid
        assert len(checkpoints) == len(observations) == 1
        bound = EvaluationOperationContext.from_mapping(observations[0]["context"])
        assert bound.resource_request == context.resource_request
        assert bound.workspace_sha256 and bound.evaluator_sha256
        assert observations[0]["compute_hours"] is None
        assert all(value is None for value in observations[0]["resources_observed"].values())
    finally:
        shutil.rmtree(root)


@pytest.mark.parametrize("resource_request,expected_hash", [
    (None, "e3ee3a1fc7fe6c9949de8e5b9525acfae68229565f56003ed1e6a8def29f600e"),  # pragma: allowlist secret
    ({}, "5ba419bfd8a9398077ff9ce6c2b6c80791dfd927ad011d9e1879b446dee7c8f1"),  # pragma: allowlist secret
    ({"cpu_cores": 2}, "85c8fb7cd15f8e322c5957bdc1d49af324b7e5ec4ce442b454800332f8a62536"),  # pragma: allowlist secret
    (ResourceRequest(cpu_cores=1, memory_gib=2),
     "7e424952690029689b203cefd25c27e62a9f10e45e7045038c83a3a12a19fb35"),  # pragma: allowlist secret
])
def test_resource_request_preserves_historical_context_hashes(resource_request, expected_hash):
    # Golden identities carried over from the experimental reference implementation.
    context = EvaluationOperationContext(
        operation_id="op", budget_id="budget", candidate_id="candidate",
        resource_request=resource_request,
    )
    assert context.context_sha256 == expected_hash
    assert EvaluationOperationContext.from_mapping(context.to_dict()).context_sha256 == expected_hash


def test_omitted_resource_request_preserves_unknowns_and_rejects_tampered_identity():
    context = EvaluationOperationContext(operation_id="op", budget_id="budget", candidate_id="candidate")
    assert all(value is None for value in context.resource_request.values())
    payload = context.to_dict()
    payload["resource_request"]["cpu_cores"] = 0
    with pytest.raises(ValueError, match="context_sha256"):
        EvaluationOperationContext.from_mapping(payload)


def test_canonical_workspace_sha256_is_order_independent_and_content_sensitive():
    from libreevolve.core.candidate import CandidateWorkspace
    from libreevolve.core.evaluation_operation import canonical_workspace_sha256

    first = CandidateWorkspace(primary_file="main.py", files={"main.py": "x = 1", "b.py": "y"})
    second = CandidateWorkspace(primary_file="main.py", files={"b.py": "y", "main.py": "x = 1"})
    changed = CandidateWorkspace(primary_file="main.py", files={"main.py": "x = 2", "b.py": "y"})
    assert canonical_workspace_sha256(first) == canonical_workspace_sha256(second)
    assert canonical_workspace_sha256(first) != canonical_workspace_sha256(changed)
    with pytest.raises(ValueError, match="primary_file"):
        canonical_workspace_sha256(object())


def test_evaluator_contract_sha256_tracks_validator_and_timeout():
    from libreevolve.core.evaluation_operation import evaluator_contract_sha256

    problem, root = _problem("def evaluate(code): return {'score': 1.0, 'is_valid': True}\n")
    try:
        base = evaluator_contract_sha256(CascadeEvaluator(problem))
        assert base == evaluator_contract_sha256(CascadeEvaluator(problem))
        assert base != evaluator_contract_sha256(CascadeEvaluator(problem, timeout_sec=5.0))
        problem.validate_path.write_text(
            "def evaluate(code): return {'score': 0.5, 'is_valid': True}\n", encoding="utf-8"
        )
        assert base != evaluator_contract_sha256(CascadeEvaluator(problem))
    finally:
        shutil.rmtree(root)


def test_subprocess_source_change_invalidates_bound_evaluator(monkeypatch, tmp_path):
    from libreevolve.core import evaluation_operation

    monkeypatch.setattr(evaluation_operation, "__file__", str(tmp_path / "evaluation_operation.py"))
    (tmp_path / "evaluator.py").write_bytes(b"# unchanged evaluator\n")
    runner = tmp_path / "evaluator_subprocess.py"
    runner.write_bytes(b"_RUNNER = 'first'\n")
    problem, root = _problem("def evaluate(code): return {'score': 1.0, 'is_valid': True}\n")
    try:
        evaluator = CascadeEvaluator(problem)
        original = evaluation_operation.evaluator_contract_sha256(evaluator)
        context = EvaluationOperationContext(
            operation_id="op", budget_id="budget", candidate_id="candidate",
            evaluator_sha256=original,
        )

        runner.write_bytes(b"_RUNNER = 'other'\n")
        assert evaluation_operation.evaluator_contract_sha256(evaluator) != original
        with pytest.raises(evaluation_operation.EvaluationOperationContextError, match="evaluator_sha256"):
            evaluator.evaluate("x = 1", None, operation_context=context)
    finally:
        shutil.rmtree(root)


def test_evaluator_contract_sha256_tracks_anti_cheat_policy_without_paths():
    from libreevolve.core.evaluation_operation import evaluator_contract_sha256

    problem, root = _problem("def evaluate(code): return {'score': 1.0, 'is_valid': True}\n")
    try:
        base = evaluator_contract_sha256(CascadeEvaluator(problem))
        guarded = evaluator_contract_sha256(CascadeEvaluator(problem, anti_cheat={}))
        assert base != guarded
        assert guarded == evaluator_contract_sha256(CascadeEvaluator(problem, anti_cheat={}))
        stricter = evaluator_contract_sha256(
            CascadeEvaluator(problem, anti_cheat={"forbidden_modules": ["socket"]})
        )
        assert stricter != guarded
    finally:
        shutil.rmtree(root)

def test_raising_callback_is_wrapped_with_redacted_message_and_result():
    problem, root = _problem("def evaluate(code): return {'score': 1.0, 'is_valid': True}\n")
    try:
        def boom(checkpoint):
            raise OSError("disk full")

        with pytest.raises(EvaluationObservationError, match="checkpoint callback failed") as error:
            CascadeEvaluator(problem).evaluate(
                "x = 1", None, operation_context=_context(), checkpoint_callback=boom,
            )
        assert error.value.callback_kind == "checkpoint"
        assert error.value.result.is_valid is True
        assert error.value.observation.status == "completed"
    finally:
        shutil.rmtree(root)


def test_callbacks_require_an_operation_context():
    problem, root = _problem("def evaluate(code): return {'score': 1.0, 'is_valid': True}\n")
    try:
        with pytest.raises(ValueError, match="operation_context is required"):
            CascadeEvaluator(problem, observation_callback=lambda item: None)
        with pytest.raises(ValueError, match="operation_context is required"):
            CascadeEvaluator(problem).evaluate(
                "x = 1", None, observation_callback=lambda item: None,
            )
    finally:
        shutil.rmtree(root)


def test_evaluation_without_context_has_no_observation_metadata():
    problem, root = _problem("def evaluate(code): return {'score': 1.0, 'is_valid': True}\n")
    try:
        result = CascadeEvaluator(problem).evaluate("x = 1", None)
        assert result.is_valid is True
        assert "evaluation_observation" not in result.metadata
    finally:
        shutil.rmtree(root)


def test_acknowledgement_mismatch_is_rejected():
    problem, root = _problem("def evaluate(code): return {'score': 1.0, 'is_valid': True}\n")
    try:
        def wrong_operation(observation):
            ack = durable_acknowledgement(observation, receipt="r").to_dict()
            ack["operation_id"] = "other-operation"
            return ack

        with pytest.raises(EvaluationObservationError, match="operation_id"):
            CascadeEvaluator(problem).evaluate(
                "x = 1", None, operation_context=_context(),
                observation_callback=wrong_operation,
            )
    finally:
        shutil.rmtree(root)
