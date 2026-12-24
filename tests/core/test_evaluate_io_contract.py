"""Offline tests for the fixed evaluate() input/output dictionary contract.

Every evaluator here is a local fixture run in a subprocess; no model requests.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import pytest

import libreevolve.core.evaluator as evaluator
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import (
    EVALUATE_CONTRACT_REASONS,
    EVALUATE_IO_CONTRACT,
    CascadeEvaluator,
    EvaluateContractError,
    preflight_evaluator_contracts,
)
from libreevolve.problems.loader import Problem, load_problem

BIN_PACKING = (
    Path(__file__).resolve().parents[2] / "libreevolve/problems/examples/bin_packing"
)
_PRIMARY_ONLY_VALIDATOR = "def evaluate(code): return {'score': 0.0, 'is_valid': False}\n"


@pytest.fixture
def make_problem():
    created: list[Path] = []

    def _make(validate_src: str, metrics: list[dict] | None = None) -> Problem:
        root = Path(tempfile.mkdtemp(prefix="libreevolve-io-contract-"))
        created.append(root)
        (root / "validate.py").write_text(validate_src, encoding="utf-8")
        schema = metrics or [{"name": "score", "primary": True, "bounds": [0.0, 1.0]}]
        return Problem(
            name="io_contract",
            task_description="io contract fixture",
            metrics=schema,
            primary_metric="score",
            primary_bounds=(0.0, 1.0),
            validate_path=root / "validate.py",
            initial_programs=[],
            problem_dir=root,
        )

    yield _make
    for root in created:
        shutil.rmtree(root, ignore_errors=True)


def _assert_contract_rejection(result, reason: str, fragment: str | None = None) -> None:
    assert result.is_valid is False
    assert result.fitness == -0.2
    assert result.error == "malformed_metrics"
    assert result.stages[-1].error == "malformed_metrics"
    diagnostic = result.metadata["malformed_metrics"]
    assert diagnostic["reason"] == reason
    assert diagnostic["reason"] in EVALUATE_CONTRACT_REASONS
    assert diagnostic["contract"] == EVALUATE_IO_CONTRACT
    if fragment is not None:
        assert fragment in diagnostic["message"]


def _embedded(problem: Problem, candidate_src: str, stage: dict | None = None):
    workspace = CandidateWorkspace(files={"main.py": candidate_src}, primary_file="main.py")
    stage_config = {"name": "candidate_eval", "mode": "embedded_evaluate", **(stage or {})}
    return CascadeEvaluator(problem, stages=[stage_config]).evaluate(workspace, None)


# --- typed error ---------------------------------------------------------


def test_contract_error_is_typed_value_error_with_known_reason():
    exc = EvaluateContractError("missing_declared_metrics", "missing ['score']")
    assert isinstance(exc, ValueError)
    assert exc.reason == "missing_declared_metrics"
    assert exc.contract == EVALUATE_IO_CONTRACT
    assert str(exc) == "missing ['score']"


def test_contract_error_rejects_unknown_reason():
    with pytest.raises(ValueError, match="unknown evaluate contract reason"):
        EvaluateContractError("made_up_reason", "x")


# --- host-side output validation ------------------------------------------


@pytest.mark.parametrize(
    ("raw", "reason", "fragment"),
    [
        ([1.0, True], "non_mapping_result", "got list"),
        (1.0, "non_mapping_result", "got float"),
        ({1: 1.0, "score": 1.0, "is_valid": True}, "non_string_keys", "int"),
        ({"is_valid": True}, "missing_declared_metrics", "['score']"),
        ({"score": 1.0}, "missing_declared_metrics", "['is_valid']"),
        ({"score": 1.0, "is_valid": True, "extra": 1}, "undeclared_metrics", "['extra']"),
        ({"score": "1.0", "is_valid": True}, "invalid_metric_type", "got str"),
        ({"score": True, "is_valid": True}, "invalid_metric_type", "got bool"),
        ({"score": None, "is_valid": True}, "invalid_metric_type", "got NoneType"),
        ({"score": 1.0, "is_valid": 1}, "invalid_is_valid", "got int"),
        ({"score": float("inf"), "is_valid": True}, "nonfinite_metric", "finite"),
    ],
)
def test_validate_metrics_raises_typed_reasons(make_problem, raw, reason, fragment):
    problem = make_problem(_PRIMARY_ONLY_VALIDATOR)
    with pytest.raises(EvaluateContractError) as caught:
        evaluator._validate_metrics(raw, problem)
    assert caught.value.reason == reason
    assert fragment in str(caught.value)


def test_validate_metrics_accepts_exact_contract_and_coerces_numbers(make_problem):
    problem = make_problem(_PRIMARY_ONLY_VALIDATOR)
    assert evaluator._validate_metrics({"score": 1, "is_valid": True}, problem) == {
        "score": 1.0,
        "is_valid": True,
    }


def test_split_result_rejects_both_output_keys_with_typed_reason():
    with pytest.raises(EvaluateContractError) as caught:
        evaluator._split_evaluator_result(
            {"score": 1.0, "is_valid": True, "outputs": {}, "program_output": {}}
        )
    assert caught.value.reason == "malformed_outputs"


# --- external validator evaluate(code[, workspace[, stage]]) -------------


@pytest.mark.parametrize(
    "validate_src",
    [
        "def evaluate(code):\n    return {'score': 0.5, 'is_valid': True}\n",
        "def evaluate(code, workspace):\n"
        "    assert isinstance(workspace, str)\n"
        "    return {'score': 0.5, 'is_valid': True}\n",
        "def evaluate(code, workspace, stage, /):\n"
        "    assert isinstance(stage, dict) and stage['name'] == 'validate'\n"
        "    return {'score': 0.5, 'is_valid': True, 'outputs': {'n': [1, 2]}}\n",
    ],
)
def test_validator_signatures_in_contract_are_accepted(make_problem, validate_src):
    result = CascadeEvaluator(make_problem(validate_src)).evaluate("x = 1\n", None)
    assert result.is_valid is True, result.metadata.get("malformed_metrics")
    assert result.fitness == pytest.approx(0.5)
    assert result.metrics == {"score": 0.5, "is_valid": True}
    assert "malformed_metrics" not in result.metadata


@pytest.mark.parametrize(
    ("body", "reason", "fragment"),
    [
        ("return [0.5, True]", "non_mapping_result", "got list"),
        ("return None", "non_mapping_result", "got NoneType"),
        ("return {'is_valid': True}", "missing_declared_metrics", "['score']"),
        ("return {'score': 0.5}", "missing_declared_metrics", "['is_valid']"),
        (
            "return {'score': 0.5, 'is_valid': True, 'notes': 'hi'}",
            "undeclared_metrics",
            "['notes']",
        ),
        ("return {'score': '0.5', 'is_valid': True}", "invalid_metric_type", "got str"),
        ("return {'score': [0.5], 'is_valid': True}", "invalid_metric_type", "got list"),
        ("return {'score': 0.5, 'is_valid': 'yes'}", "invalid_is_valid", "got str"),
        (
            "return {'score': float('nan'), 'is_valid': True}",
            "not_json_serializable",
            "Out of range float",
        ),
        ("return {'score': 0.5, 'is_valid': True, 7: 1}", "non_string_keys", "int"),
        (
            "return {'score': 0.5, 'is_valid': True, 'outputs': {'v': (1, 2)}}",
            "malformed_outputs",
            "$.outputs.v",
        ),
        (
            "return {'score': 0.5, 'is_valid': True, 'outputs': 1, 'program_output': 2}",
            "malformed_outputs",
            "not both",
        ),
    ],
)
def test_validator_malformed_results_are_rejected_with_typed_reason(
    make_problem, body, reason, fragment
):
    problem = make_problem(f"def evaluate(code):\n    {body}\n")
    result = CascadeEvaluator(problem).evaluate("x = 1\n", None)
    _assert_contract_rejection(result, reason, fragment)


def test_validator_missing_declared_secondary_metric_is_rejected(make_problem):
    problem = make_problem(
        "def evaluate(code):\n    return {'score': 0.5, 'is_valid': True}\n",
        metrics=[
            {"name": "score", "primary": True, "bounds": [0.0, 1.0]},
            {"name": "runtime", "bounds": [0.0, 10.0]},
        ],
    )
    result = CascadeEvaluator(problem).evaluate("x = 1\n", None)
    _assert_contract_rejection(result, "missing_declared_metrics", "['runtime']")


@pytest.mark.parametrize(
    ("validate_src", "reason", "fragment"),
    [
        ("VALUE = 1\n", "missing_evaluate", "missing callable evaluate"),
        ("evaluate = 3\n", "missing_evaluate", "missing callable evaluate"),
        ("def evaluate():\n    return {}\n", "unsupported_evaluate_signature", "()"),
        ("def evaluate(*args):\n    return {}\n", "unsupported_evaluate_signature", "*args"),
        (
            "def evaluate(code, *, stage=None):\n    return {}\n",
            "unsupported_evaluate_signature",
            "stage=None",
        ),
        (
            "def evaluate(a, b, c, d):\n    return {}\n",
            "unsupported_evaluate_signature",
            "(a, b, c, d)",
        ),
        (
            "async def evaluate(code):\n    return {}\n",
            "unsupported_evaluate_signature",
            "async",
        ),
        (
            "def evaluate(code):\n    yield {}\n",
            "unsupported_evaluate_signature",
            "generator",
        ),
    ],
)
def test_preflight_rejects_malformed_validator_signatures_with_typed_reason(
    make_problem, validate_src, reason, fragment
):
    problem = make_problem(validate_src)
    with pytest.raises(EvaluateContractError) as caught:
        preflight_evaluator_contracts(problem)
    assert caught.value.reason == reason
    assert fragment in str(caught.value)
    assert "Evaluator preflight failed" in str(caught.value)


def test_preflight_import_failure_stays_untyped_value_error(make_problem):
    problem = make_problem("raise RuntimeError('boom')\n")
    with pytest.raises(ValueError) as caught:
        preflight_evaluator_contracts(problem)
    assert not isinstance(caught.value, EvaluateContractError)
    assert "import failed" in str(caught.value)


@pytest.mark.parametrize(
    ("validate_src", "reason", "fragment"),
    [
        ("VALUE = 1\n", "missing_evaluate", "must define callable evaluate"),
        (
            "def evaluate(code, *rest):\n    return {}\n",
            "unsupported_evaluate_signature",
            "*rest",
        ),
        (
            "async def evaluate(code):\n    return {}\n",
            "unsupported_evaluate_signature",
            "synchronous",
        ),
    ],
)
def test_validator_runner_enforces_signature_contract_without_preflight(
    make_problem, validate_src, reason, fragment
):
    # Preflight normally rejects these first; the subprocess runner enforces the
    # same contract itself so a bypassed or stale preflight cannot widen it.
    cascade = CascadeEvaluator(make_problem(validate_src))
    cascade._preflight_validated = True
    result = cascade.evaluate("x = 1\n", None)
    _assert_contract_rejection(result, reason, fragment)


# --- candidate embedded evaluate(eval_inputs) -----------------------------


def test_embedded_evaluate_receives_eval_inputs_dict(make_problem):
    result = _embedded(
        make_problem(_PRIMARY_ONLY_VALIDATOR),
        "def evaluate(eval_inputs):\n"
        "    assert isinstance(eval_inputs, dict)\n"
        "    return {'score': eval_inputs['target'], 'is_valid': True}\n",
        {"eval_inputs": {"target": 0.25}},
    )
    assert result.is_valid is True, result.metadata.get("malformed_metrics")
    assert result.metrics == {"score": 0.25, "is_valid": True}


@pytest.mark.parametrize(
    ("candidate_src", "stage", "reason", "fragment"),
    [
        ("VALUE = 1\n", None, "missing_evaluate", "evaluate(eval_inputs)"),
        (
            "def evaluate(eval_inputs, extra):\n    return {}\n",
            None,
            "unsupported_evaluate_signature",
            "(eval_inputs, extra)",
        ),
        (
            "def evaluate(**eval_inputs):\n    return {}\n",
            None,
            "unsupported_evaluate_signature",
            "**eval_inputs",
        ),
        (
            "async def evaluate(eval_inputs):\n    return {}\n",
            None,
            "unsupported_evaluate_signature",
            "synchronous",
        ),
        (
            "import missing_module_for_io_contract\n"
            "def evaluate(eval_inputs):\n    return {}\n",
            None,
            "evaluate_import_error",
            "ModuleNotFoundError",
        ),
        (
            "def evaluate(eval_inputs):\n    raise RuntimeError('candidate failed')\n",
            None,
            "evaluate_raised",
            "RuntimeError: candidate failed",
        ),
        (
            "def evaluate(eval_inputs):\n    return {'score': 0.1, 'is_valid': True}\n",
            {"eval_inputs": [1, 2]},
            "invalid_eval_inputs",
            "got list",
        ),
        (
            "def evaluate(eval_inputs):\n    return {'score': 0.1}\n",
            None,
            "missing_declared_metrics",
            "['is_valid']",
        ),
        (
            "def evaluate(eval_inputs):\n    return {'score': 0.1, 'is_valid': True, 'x': 0}\n",
            None,
            "undeclared_metrics",
            "['x']",
        ),
        (
            "def evaluate(eval_inputs):\n    return [0.1, True]\n",
            None,
            "non_mapping_result",
            "got list",
        ),
    ],
)
def test_embedded_contract_violations_are_rejected_with_typed_reason(
    make_problem, candidate_src, stage, reason, fragment
):
    result = _embedded(make_problem(_PRIMARY_ONLY_VALIDATOR), candidate_src, stage)
    _assert_contract_rejection(result, reason, fragment)


# --- bundled problem stays within the contract ----------------------------


def test_bundled_bin_packing_seed_satisfies_contract():
    problem = load_problem(BIN_PACKING)
    preflight_evaluator_contracts(problem)
    seed = (BIN_PACKING / "initial_programs/seed.py").read_text(encoding="utf-8")
    result = CascadeEvaluator(problem).evaluate(seed, None)
    assert result.is_valid is True, result.metadata.get("malformed_metrics")
    assert "malformed_metrics" not in result.metadata
    declared = {
        str(metric["name"])
        for metric in problem.metrics
        if str(metric.get("source", "evaluator")) == "evaluator"
    }
    assert set(result.metrics) == declared | {"is_valid"}
