from __future__ import annotations

import json
import random
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

import libreevolve.core.loop as loop_module
from libreevolve.core.artifact_schema import validate_run_artifact_bundle_report
from libreevolve.core.config import Config
from libreevolve.core.evaluator import (
    EvaluationResult,
    EvaluationStageResult,
    _validator_boundary_metadata,
)
from libreevolve.core.loop import evolve
from libreevolve.problems.loader import Problem


DIFF = "<<<SEARCH\nx=1\n===\nx=2\n>>>REPLACE"


def _problem(tmp_path: Path, *, score_by_code: bool = True) -> Problem:
    problem_dir = tmp_path / "problem"
    problem_dir.mkdir(parents=True)
    (problem_dir / "validate.py").write_text(
        "def evaluate(code):\n"
        "    valid = 'INVALID' not in code\n"
        "    score = 1.0 if 'x=2' in code else 0.2 if 'x=1.0' in code else 0.25\n"
        "    return {'score': score, 'is_valid': valid}\n",
        encoding="utf-8",
    )
    if not score_by_code:
        (problem_dir / "validate.py").write_text(
            "def evaluate(code):\n"
            "    return {'score': 1.0, 'is_valid': True}\n",
            encoding="utf-8",
        )
    return Problem(
        name="characterization",
        task_description="Improve x.",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=problem_dir / "validate.py",
        initial_programs=["x=1\n"],
        problem_dir=problem_dir,
    )


def _config(tmp_path: Path, name: str, **overrides) -> Config:
    values = {
        "max_generations": 1,
        "mutation_mode": "diff",
        "log_dir": str(tmp_path / "runs"),
        "problem_name": name,
    }
    values.update(overrides)
    return Config(**values)


def _rows(run_dir: Path, filename: str) -> list[dict]:
    path = run_dir / filename
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class _FakeLLM:
    def __init__(self, responses=(DIFF,)):
        self.responses = list(responses)
        self.response_index = 0
        self.call_history: list[dict] = []
        self.last_call = None
        self._sink = None
        self._lock = threading.Lock()
        self.namespace = "fake"

    @property
    def call_history_retention(self):
        return {"total_records": len(self.call_history), "dropped_records": 0}

    def set_call_record_sink(self, sink):
        self._sink = sink

    def set_call_id_namespace(self, namespace):
        self.namespace = namespace

    def generate(self, prompt, role="mutation"):
        response = self.responses[min(self.response_index, len(self.responses) - 1)]
        self.response_index += 1
        with self._lock:
            sequence = len(self.call_history) + 1
            call = {
                "id": f"{self.namespace}:call:{sequence}",
                "sequence_id": sequence,
                "role": role,
                "backend_idx": 0,
                "status": "ok",
                "prompt_chars": len(prompt),
                "output_chars": len(response),
            }
            self.call_history.append(call)
            self.last_call = call
        if self._sink is not None:
            self._sink(call)
        return response, 0

    def record_reward(self, idx, reward, call_id=None):
        return {
            "record_type": "reward",
            "call_id": call_id,
            "backend_idx": idx,
            "reward": reward,
            "reward_raw": reward,
            "rewarded": True,
        }


def test_zero_generation_has_seed_only_terminal_trace(tmp_path):
    problem = _problem(tmp_path)
    run_dir = tmp_path / "runs" / "zero"

    with patch.object(loop_module, "build_llm", side_effect=AssertionError("provider")):
        best = evolve(problem, _config(tmp_path, "zero", max_generations=0))

    history = _rows(run_dir, "history.jsonl")
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    runtime = manifest["runtime"]

    assert best.id == history[0]["id"]
    assert len(history) == 1
    assert history[0]["generation"] == 0
    assert runtime["status"] == "completed"
    assert runtime["consumed"]["generations_started"] == 0
    assert runtime["history"]["controller_state"]["pending_work"] == {
        "queued_proposals": 0,
        "running_proposals": 0,
        "queued_evaluations": 0,
        "running_evaluations": 0,
        "in_flight_llm_calls": 0,
        "pending_archive_admissions": 0,
        "partially_completed_generation": False,
    }


def test_finalization_fault_is_recorded_as_terminal_abort_metadata(tmp_path):
    problem = _problem(tmp_path)
    config = _config(tmp_path, "export_fault")
    with (
        patch.object(loop_module, "build_llm", return_value=_FakeLLM()),
        patch.object(loop_module, "export_best_artifacts", side_effect=OSError("export fault")),
        pytest.raises(OSError, match="export fault"),
    ):
        evolve(problem, config)

    runtime = json.loads(
        (tmp_path / "runs" / "export_fault" / "manifest.json").read_text(encoding="utf-8")
    )["runtime"]
    assert runtime["status"] == "aborted"
    assert runtime["abort"]["phase"] == "normal_finalization"
    assert runtime["abort"]["exception_type"] == "OSError"
    assert "export fault" in runtime["abort"]["message"]


def test_durable_streams_and_runtime_summary_are_ordered_and_joinable(tmp_path):
    problem = _problem(tmp_path)
    with patch.object(loop_module, "build_llm", return_value=_FakeLLM()):
        evolve(problem, _config(tmp_path, "durable"))

    run_dir = tmp_path / "runs" / "durable"
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    runtime = manifest["runtime"]
    history = _rows(run_dir, "history.jsonl")
    prompt_history = _rows(run_dir, "prompt_history.jsonl")
    budget_events = _rows(run_dir, "controller_budget_events.jsonl")

    assert [row["generation"] for row in history] == [0, 1]
    assert runtime["status"] == "completed"
    assert runtime["history"]["programs_logged"] == len(history)
    assert runtime["consumed"]["candidate_evaluations"] == 1
    assert [row["event"] for row in prompt_history] == ["add", "score"]
    assert [row["kind"] for row in budget_events][-1] == "stop"
    assert runtime["history"]["controller_state"]["validation"]["ok"] is True
    assert runtime["run_artifact_bundle_report"]["validation"]["ok"] is True


@pytest.fixture
def fictional_boundary_run(tmp_path, monkeypatch):
    problem = _problem(tmp_path)
    problem.initial_programs = ["# Fictional seed.\n"]
    config = _config(tmp_path, "boundary", max_generations=0)

    def unexpected_execution(*args, **kwargs):
        pytest.fail("the fictional result test attempted evaluation or a provider call")

    monkeypatch.setattr(
        loop_module, "preflight_evaluator_contracts", lambda *args, **kwargs: []
    )
    monkeypatch.setattr(loop_module, "build_llm", unexpected_execution)
    monkeypatch.setattr(loop_module.CascadeEvaluator, "evaluate", unexpected_execution)
    return problem, config, tmp_path / "runs" / "boundary"


def _fictional_evaluation(
    network_policy: str | None = "host", *, is_valid: bool = True
) -> EvaluationResult:
    score = 0.25 if is_valid else -1.0
    metrics = {"score": score, "is_valid": is_valid}
    metadata = {"validate_path": "fictional_validator.py"}
    if network_policy is not None:
        metadata["validator_boundary"] = _validator_boundary_metadata(network_policy)
    return EvaluationResult(
        fitness=score,
        metrics=metrics,
        is_valid=is_valid,
        stages=[EvaluationStageResult("validate", is_valid, score, metrics)],
        metadata=metadata,
    )


def _fictional_run_runtime(run_dir: Path) -> dict:
    return json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))["runtime"]


def _assert_boundary_abort(run_dir: Path) -> dict:
    runtime = _fictional_run_runtime(run_dir)
    assert runtime["status"] == "aborted"
    assert "best_artifact_export" not in runtime
    assert not (run_dir / "best.py").exists()
    stops = [
        row["stop_reason"]
        for row in _rows(run_dir, "controller_budget_events.jsonl")
        if row["kind"] == "stop"
    ]
    assert stops == ["aborted"]
    return runtime


def _assert_failed_boundary_report(runtime: dict) -> dict:
    report = runtime["run_artifact_bundle_report"]
    assert report["validation"]["ok"] is False
    assert report["promotion_gate"]["status"] == "failed"
    assert "validator_boundary_validation_failed" in report["promotion_gate"][
        "issue_codes"
    ]
    boundary = report["validator_boundary_validation"]
    assert boundary["ok"] is False
    assert boundary["issue_count"] >= len(boundary["issues"]) > 0
    assert all(
        set(issue) <= {"code", "stream", "line_number"} for issue in boundary["issues"]
    )
    return boundary


def test_validator_boundary_finalization_promotes_consistent_result(fictional_boundary_run):
    problem, config, run_dir = fictional_boundary_run
    with patch.object(
        loop_module.CascadeEvaluator, "evaluate", return_value=_fictional_evaluation()
    ):
        best = evolve(problem, config)

    runtime = _fictional_run_runtime(run_dir)
    assert best.id == _rows(run_dir, "history.jsonl")[0]["id"]
    assert runtime["status"] == "completed"
    assert runtime["best_artifact_export"]["status"] == "completed"
    report = runtime["run_artifact_bundle_report"]
    assert report["validation"]["ok"] is True
    assert report["promotion_gate"]["status"] == "passed"
    boundary = report["validator_boundary_validation"]
    assert boundary["ok"] is True
    assert boundary["checked_attempts"] == 1
    assert boundary["checked_streams"] == ["history.jsonl"]
    assert boundary["issues"] == []

    del report["validator_boundary_validation"]
    assert validate_run_artifact_bundle_report(report)["ok"] is True


@pytest.mark.parametrize(
    ("sample_count", "threshold", "retained"),
    [(1, 0.0, True), (2, 0.0, True), (2, 0.5, False)],
    ids=["single", "aggregate", "aggregate_below_threshold"],
)
def test_validator_boundary_finalization_accepts_configured_stage_result(
    fictional_boundary_run, monkeypatch, sample_count, threshold, retained
):
    problem, config, run_dir = fictional_boundary_run
    config.eval_stages = [
        {"name": "quality_check", "samples": sample_count, "min_score": threshold}
    ]

    def assemble_result(evaluator, workspace, diff_error):
        syntax = EvaluationStageResult("syntax", True)
        return evaluator._run_configured_stages(workspace, syntax)

    def fictional_sample(evaluator, *, stage_name, stage_index, sample_index, **kwargs):
        sample = _fictional_evaluation()
        sample.stages[0].name = (
            f"{stage_name}[{sample_index}]" if sample_count > 1 else stage_name
        )
        sample.metadata["stage"] = {
            "name": stage_name,
            "stage_index": stage_index,
            "sample_index": sample_index,
        }
        return sample

    monkeypatch.setattr(loop_module.CascadeEvaluator, "evaluate", assemble_result)
    monkeypatch.setattr(loop_module.CascadeEvaluator, "_run_stage_sample", fictional_sample)
    best = evolve(problem, config)

    runtime = _fictional_run_runtime(run_dir)
    assert runtime["status"] == "completed"
    assert (best is not None) is retained
    evaluation = _rows(run_dir, "history.jsonl")[0]["evaluation"]
    metadata = evaluation["metadata"]
    assert metadata["configured_stage_results"][0]["name"] == "quality_check"
    assert metadata["sample_execution"]["completed_samples"] == sample_count
    assert metadata["validator_boundary"] == _validator_boundary_metadata()

    expected_streams = ["history.jsonl"]
    if not retained:
        expected_streams.append("failure_history.jsonl")
        rejected = _rows(run_dir, "failure_history.jsonl")[0]["evaluation"]
        assert rejected["error"] == "stage_threshold_not_met"
        assert rejected["metadata"]["validator_boundary"] == metadata["validator_boundary"]

    report = runtime["run_artifact_bundle_report"]
    assert report["promotion_gate"]["status"] == "passed"
    boundary = report["validator_boundary_validation"]
    assert boundary["ok"] is True
    assert boundary["checked_streams"] == expected_streams
    assert boundary["checked_attempts"] == len(expected_streams)


@pytest.mark.parametrize(
    ("network_policy", "issue_code"),
    [(None, "missing_validator_boundary"), ("deny", "boundary_network_policy_mismatch")],
    ids=["missing", "disagreement"],
)
def test_validator_boundary_finalization_rejects_attempt_record(
    fictional_boundary_run, network_policy, issue_code
):
    problem, config, run_dir = fictional_boundary_run
    with (
        patch.object(
            loop_module.CascadeEvaluator, "evaluate", return_value=_fictional_evaluation(network_policy)
        ),
        pytest.raises(RuntimeError, match="Validator boundary artifact validation failed"),
    ):
        evolve(problem, config)

    boundary = _assert_failed_boundary_report(_assert_boundary_abort(run_dir))
    assert {
        "code": issue_code,
        "stream": "history.jsonl",
        "line_number": 1,
    } in boundary["issues"]


def test_validator_boundary_finalization_requires_manifest_policy(
    fictional_boundary_run, monkeypatch
):
    problem, config, run_dir = fictional_boundary_run
    write_manifest = loop_module.ProgramDatabase._write_manifest

    def write_without_policy(database, manifest):
        del manifest["policies"]["validator_execution"]
        write_manifest(database, manifest)

    monkeypatch.setattr(loop_module.ProgramDatabase, "_write_manifest", write_without_policy)
    with (
        patch.object(loop_module.CascadeEvaluator, "evaluate", return_value=_fictional_evaluation()),
        pytest.raises(RuntimeError, match="Validator boundary artifact validation failed"),
    ):
        evolve(problem, config)

    boundary = _assert_failed_boundary_report(_assert_boundary_abort(run_dir))
    assert any(
        issue["code"] == "missing_validator_execution_policy" for issue in boundary["issues"]
    )


def test_validator_boundary_finalization_checks_failure_history(
    fictional_boundary_run, monkeypatch
):
    problem, config, run_dir = fictional_boundary_run
    problem.initial_programs.append("# Fictional rejected seed.\n")
    log_seed_failure = loop_module.ProgramDatabase.log_seed_failure

    def log_failure_with_disagreement(database, program, admission):
        record = log_seed_failure(database, program, admission)
        rows = _rows(run_dir, "failure_history.jsonl")
        rows[-1]["evaluation"]["metadata"]["validator_boundary"] = (
            _validator_boundary_metadata("deny")
        )
        (run_dir / "failure_history.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
        )
        return record

    monkeypatch.setattr(
        loop_module.ProgramDatabase, "log_seed_failure", log_failure_with_disagreement
    )
    with (
        patch.object(
            loop_module.CascadeEvaluator,
            "evaluate",
            side_effect=[_fictional_evaluation(), _fictional_evaluation(is_valid=False)],
        ),
        pytest.raises(RuntimeError, match="Validator boundary artifact validation failed"),
    ):
        evolve(problem, config)

    boundary = _assert_failed_boundary_report(_assert_boundary_abort(run_dir))
    assert boundary["checked_streams"] == ["history.jsonl", "failure_history.jsonl"]
    assert {
        "code": "boundary_network_policy_mismatch",
        "stream": "failure_history.jsonl",
        "line_number": 1,
    } in boundary["issues"]
    assert all(issue["stream"] == "failure_history.jsonl" for issue in boundary["issues"])


@pytest.mark.parametrize("history_summary_fails", [False, True], ids=["report", "fallback"])
def test_validator_boundary_abort_preserves_original_exception(
    fictional_boundary_run, monkeypatch, history_summary_fails
):
    problem, config, run_dir = fictional_boundary_run
    original = KeyboardInterrupt("fictional interrupted run")
    log_candidate = loop_module.ProgramDatabase.log

    def log_then_interrupt(database, program):
        log_candidate(database, program)
        raise original

    monkeypatch.setattr(loop_module.ProgramDatabase, "log", log_then_interrupt)
    if history_summary_fails:
        def fail_history_summary(*args, **kwargs):
            raise OSError("fictional fault")

        monkeypatch.setattr(loop_module, "_runtime_history_summary", fail_history_summary)

    with (
        patch.object(
            loop_module.CascadeEvaluator, "evaluate", return_value=_fictional_evaluation(None)
        ),
        pytest.raises(KeyboardInterrupt) as interrupted,
    ):
        evolve(problem, config)

    assert interrupted.value is original
    runtime = _assert_boundary_abort(run_dir)
    if history_summary_fails:
        boundary = runtime["abort"]["validator_boundary_validation"]
        assert boundary["ok"] is False
    else:
        boundary = _assert_failed_boundary_report(runtime)
    assert {
        "code": "missing_validator_boundary",
        "stream": "history.jsonl",
        "line_number": 1,
    } in boundary["issues"]


def test_validator_boundary_finalization_allows_zero_evaluation_budget(fictional_boundary_run):
    problem, config, run_dir = fictional_boundary_run
    config.max_evaluations = 0
    assert evolve(problem, config) is None

    runtime = _fictional_run_runtime(run_dir)
    assert runtime["status"] == "completed"
    assert runtime["stop_reason"] == "max_evaluations"
    assert "best_artifact_export" not in runtime
    boundary = runtime["run_artifact_bundle_report"]["validator_boundary_validation"]
    assert boundary["ok"] is True
    assert boundary["checked_attempts"] == 0
    assert boundary["checked_streams"] == []
