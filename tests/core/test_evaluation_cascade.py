"""Offline end-to-end tests for the staged evaluation cascade and exit reasons.

The cascade runs the built-in ``diff`` and ``syntax`` checks first, then the
configured stages in declared (increasing difficulty) order. A stage promotes
only a valid candidate that meets its threshold, the first failing stage
short-circuits the rest, and every evaluation records one stable exit
category in ``metadata["cascade_exit"]``.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

import libreevolve.core.evaluator as evaluator_module
from libreevolve.core.anti_cheat import AntiCheatPolicy
from libreevolve.core.compute_budget import RESOURCE_BUDGET_EXHAUSTED_ERROR
from libreevolve.core.config import ConfigError
from libreevolve.core.evaluator import (
    CASCADE_EXIT_BELOW_THRESHOLD,
    CASCADE_EXIT_BOUNDARY_REFUSED,
    CASCADE_EXIT_BUDGET_EXHAUSTED,
    CASCADE_EXIT_CATEGORIES,
    CASCADE_EXIT_ERROR,
    CASCADE_EXIT_GATE_REJECTED,
    CASCADE_EXIT_INTEGRITY_VIOLATION,
    CASCADE_EXIT_INVALID,
    CASCADE_EXIT_PASSED,
    CASCADE_EXIT_SCHEMA,
    CASCADE_EXIT_TIMEOUT,
    CONSTRAINT_VIOLATION_ERROR,
    STAGE_INVALID_ERROR,
    UNTRUSTED_BOUNDARY_ERROR,
    CascadeEvaluator,
    EvaluationResult,
    EvaluationStageResult,
    UntrustedEvaluatorBoundary,
    cascade_exit_category,
)
from libreevolve.core.sandbox_oci import OciCandidateRunner, OciSandboxConfig
from libreevolve.problems.loader import Problem


def _validator(score: float, *, is_valid: bool = True, marker: str | None = None) -> str:
    lines = ["def evaluate(code, workspace, stage):\n"]
    if marker is not None:
        lines.append(
            f"    open({marker!r}, 'a', encoding='utf-8').write(stage['name'] + '\\n')\n"
        )
    lines.append(f"    return {{'score': {score!r}, 'is_valid': {is_valid!r}}}\n")
    return "".join(lines)


SEED_VALIDATOR = (
    "def evaluate(code, workspace, stage):\n"
    "    seed = stage['seed']\n"
    "    return {'score': seed, 'is_valid': True}\n"
)
RAISING_VALIDATOR = (
    "def evaluate(code, workspace, stage):\n"
    "    raise RuntimeError('validator crashed')\n"
)
SLEEPING_VALIDATOR = (
    "import time\n"
    "def evaluate(code, workspace, stage):\n"
    "    time.sleep(30)\n"
    "    return {'score': 1.0, 'is_valid': True}\n"
)


@pytest.fixture
def problem(tmp_path: Path) -> Problem:
    problem_dir = tmp_path / "problem"
    problem_dir.mkdir()
    (problem_dir / "validate.py").write_text(_validator(0.5), encoding="utf-8")
    return Problem(
        name="cascade",
        task_description="cascade exit reasons",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=problem_dir / "validate.py",
        initial_programs=[],
        problem_dir=problem_dir,
    )


def _write(problem: Problem, name: str, source: str) -> str:
    (Path(problem.problem_dir) / name).write_text(source, encoding="utf-8")
    return name


def _marker(problem: Problem) -> Path:
    # Outside the problem directory: problem-local reads and writes by a
    # validator are limited to declared provenance.
    return Path(problem.problem_dir).parent / "stages_run.txt"


def _stage(name: str, validate_path: str, **extra) -> dict:
    return {"name": name, "validate_path": validate_path, **extra}


def _ran_stages(problem: Problem) -> list[str]:
    marker = _marker(problem)
    if not marker.exists():
        return []
    return marker.read_text(encoding="utf-8").split()


def _three_stage_cascade(problem: Problem, middle_score: float, middle_valid: bool = True):
    marker = str(_marker(problem))
    return [
        _stage("smoke", _write(problem, "smoke.py", _validator(0.9, marker=marker)), min_score=0.1),
        _stage(
            "medium",
            _write(
                problem,
                "medium.py",
                _validator(middle_score, is_valid=middle_valid, marker=marker),
            ),
            min_score=0.5,
        ),
        _stage("full", _write(problem, "full.py", _validator(0.8, marker=marker)), min_score=0.5),
    ]


# --- exit category taxonomy ----------------------------------------------------


def test_exit_categories_are_a_closed_documented_set():
    assert CASCADE_EXIT_CATEGORIES == (
        "passed",
        "below_threshold",
        "gate_rejected",
        "invalid",
        "timeout",
        "budget_exhausted",
        "boundary_refused",
        "integrity_violation",
        "error",
    )
    assert len(set(CASCADE_EXIT_CATEGORIES)) == len(CASCADE_EXIT_CATEGORIES)


@pytest.mark.parametrize(
    ("code", "category"),
    [
        ("stage_threshold_not_met", CASCADE_EXIT_BELOW_THRESHOLD),
        ("statistical_gate_rejected", CASCADE_EXIT_GATE_REJECTED),
        ("hypothesis_test_not_met", CASCADE_EXIT_GATE_REJECTED),
        ("timeout", CASCADE_EXIT_TIMEOUT),
        ("stage_budget_exhausted", CASCADE_EXIT_BUDGET_EXHAUSTED),
        ("sample_budget_exhausted", CASCADE_EXIT_BUDGET_EXHAUSTED),
        (RESOURCE_BUDGET_EXHAUSTED_ERROR, CASCADE_EXIT_BUDGET_EXHAUSTED),
        (UNTRUSTED_BOUNDARY_ERROR, CASCADE_EXIT_BOUNDARY_REFUSED),
        ("runner_tamper", CASCADE_EXIT_INTEGRITY_VIOLATION),
        ("held_out_isolation_violation", CASCADE_EXIT_INTEGRITY_VIOLATION),
        ("anti_cheat_static_violation", CASCADE_EXIT_INTEGRITY_VIOLATION),
        ("anti_cheat_integrity_violation", CASCADE_EXIT_INTEGRITY_VIOLATION),
        ("anti_cheat_holdout_violation", CASCADE_EXIT_INTEGRITY_VIOLATION),
        ("sample_invalid", CASCADE_EXIT_INVALID),
        ("domain_invalid", CASCADE_EXIT_INVALID),
        (CONSTRAINT_VIOLATION_ERROR, CASCADE_EXIT_INVALID),
        ("malformed_metrics", CASCADE_EXIT_INVALID),
        ("syntax_error", CASCADE_EXIT_INVALID),
        ("materialization_error", CASCADE_EXIT_INVALID),
        ("search_not_found", CASCADE_EXIT_INVALID),
        ("unknown_diff_error", CASCADE_EXIT_INVALID),
        ("subprocess_error", CASCADE_EXIT_ERROR),
        ("returncode_3", CASCADE_EXIT_ERROR),
        ("candidate_evaluate_error", CASCADE_EXIT_ERROR),
        ("something_new", CASCADE_EXIT_ERROR),
        ("anti_cheat_", CASCADE_EXIT_ERROR),
    ],
)
def test_detailed_codes_map_to_stable_categories(code, category):
    assert cascade_exit_category(code, is_valid=False) == category
    assert category in CASCADE_EXIT_CATEGORIES


def test_only_a_valid_result_without_a_code_is_passed():
    assert cascade_exit_category(None, is_valid=True) == CASCADE_EXIT_PASSED
    assert cascade_exit_category(None, is_valid=False) == CASCADE_EXIT_INVALID
    # No detailed code, valid or not, maps to passed.
    for code in ("passed_ish", "stage_threshold_not_met", ""):
        assert cascade_exit_category(code, is_valid=True) != CASCADE_EXIT_PASSED


# --- configured cascade: order, thresholds and short-circuit ------------------


def test_cascade_runs_stages_in_order_and_records_passed(problem):
    stages = _three_stage_cascade(problem, middle_score=0.7)
    result = CascadeEvaluator(problem, stages=stages).evaluate("x = 1\n", None)

    assert result.is_valid is True
    assert result.error is None
    assert _ran_stages(problem) == ["smoke", "medium", "full"]
    assert [stage.name for stage in result.stages] == ["syntax", "smoke", "medium", "full"]
    records = result.metadata["configured_stage_results"]
    assert [record["exit_reason"] for record in records] == [CASCADE_EXIT_PASSED] * 3
    assert [record["stage_index"] for record in records] == [0, 1, 2]
    assert result.metadata["cascade_exit"] == {
        "schema": CASCADE_EXIT_SCHEMA,
        "category": CASCADE_EXIT_PASSED,
        "code": "passed",
        "stage": "full",
        "configured_stage_index": None,
        "configured_stages_planned": 3,
        "configured_stages_run": 3,
        "promoted_stages": ["smoke", "medium", "full"],
        "promoted_stage_count": 3,
    }


def test_score_exactly_at_threshold_promotes(problem):
    stages = _three_stage_cascade(problem, middle_score=0.5)
    result = CascadeEvaluator(problem, stages=stages).evaluate("x = 1\n", None)

    assert result.is_valid is True
    assert _ran_stages(problem) == ["smoke", "medium", "full"]
    medium = result.metadata["configured_stage_results"][1]
    assert medium["threshold_result"]["score_threshold"] == {
        "metric": "fitness",
        "value": 0.5,
        "min": 0.5,
        "passed": True,
    }
    assert medium["exit_reason"] == CASCADE_EXIT_PASSED


def test_score_just_below_threshold_short_circuits(problem):
    below = math.nextafter(0.5, 0.0)
    stages = _three_stage_cascade(problem, middle_score=below)
    result = CascadeEvaluator(problem, stages=stages).evaluate("x = 1\n", None)

    assert result.is_valid is False
    assert result.error == "stage_threshold_not_met"
    # The expensive stage never runs once a cheaper stage rejects.
    assert _ran_stages(problem) == ["smoke", "medium"]
    assert [stage.name for stage in result.stages] == ["syntax", "smoke", "medium"]
    records = result.metadata["configured_stage_results"]
    assert [record["exit_reason"] for record in records] == [
        CASCADE_EXIT_PASSED,
        CASCADE_EXIT_BELOW_THRESHOLD,
    ]
    assert records[1]["stop_reason"] == "stage_threshold_not_met"
    exit_record = result.metadata["cascade_exit"]
    assert exit_record["category"] == CASCADE_EXIT_BELOW_THRESHOLD
    assert exit_record["code"] == "stage_threshold_not_met"
    assert exit_record["stage"] == "medium"
    assert exit_record["configured_stage_index"] == 1
    assert exit_record["configured_stages_run"] == 2
    assert exit_record["promoted_stages"] == ["smoke"]


def test_invalid_candidate_never_promotes_even_with_high_fitness(problem):
    stages = _three_stage_cascade(problem, middle_score=1.0, middle_valid=False)
    result = CascadeEvaluator(problem, stages=stages).evaluate("x = 1\n", None)

    assert result.is_valid is False
    assert _ran_stages(problem) == ["smoke", "medium"]
    medium = result.metadata["configured_stage_results"][1]
    assert medium["local_valid"] is False
    assert medium["stop_reason"] == "domain_invalid"
    assert medium["passed"] is False
    assert medium["exit_reason"] == CASCADE_EXIT_INVALID
    assert result.metadata["cascade_exit"]["category"] == CASCADE_EXIT_INVALID
    assert result.metadata["cascade_exit"]["promoted_stages"] == ["smoke"]


def test_invalid_stage_without_error_code_exits_invalid_not_below_threshold(
    problem, monkeypatch
):
    """Fitness above the threshold cannot promote a result marked invalid."""

    def fake_run_stage(self, workspace, stage, stage_index, stage_name):
        return EvaluationResult(
            fitness=1.0,
            metrics={"score": 1.0},
            is_valid=False,
            stages=[EvaluationStageResult(name=stage_name, passed=False, score=1.0)],
        )

    monkeypatch.setattr(CascadeEvaluator, "_run_stage", fake_run_stage)
    stages = _three_stage_cascade(problem, middle_score=0.7)
    result = CascadeEvaluator(problem, stages=stages).evaluate("x = 1\n", None)

    record = result.metadata["configured_stage_results"][0]
    assert record["threshold_passed"] is True
    assert record["passed"] is False
    assert record["stop_reason"] == STAGE_INVALID_ERROR
    assert record["exit_reason"] == CASCADE_EXIT_INVALID
    assert result.error == STAGE_INVALID_ERROR
    assert result.metadata["cascade_exit"]["category"] == CASCADE_EXIT_INVALID
    assert result.metadata["cascade_exit"]["stage"] == "smoke"
    assert result.metadata["cascade_exit"]["promoted_stages"] == []


def test_valid_low_fitness_candidate_passes_when_no_threshold_is_set(problem):
    stages = [_stage("only", _write(problem, "low.py", _validator(0.0)))]
    result = CascadeEvaluator(problem, stages=stages).evaluate("x = 1\n", None)

    assert result.is_valid is True
    assert result.fitness == 0.0
    assert result.metadata["cascade_exit"]["category"] == CASCADE_EXIT_PASSED


def test_cascade_exit_is_deterministic_across_repeat_evaluations(problem):
    below = math.nextafter(0.5, 0.0)
    evaluator = CascadeEvaluator(problem, stages=_three_stage_cascade(problem, below))
    first = evaluator.evaluate("x = 1\n", None)
    second = evaluator.evaluate("x = 1\n", None)

    assert first.metadata["cascade_exit"] == second.metadata["cascade_exit"]
    assert [
        (record["passed"], record["exit_reason"], record.get("stop_reason"))
        for record in first.metadata["configured_stage_results"]
    ] == [
        (record["passed"], record["exit_reason"], record.get("stop_reason"))
        for record in second.metadata["configured_stage_results"]
    ]
    json.dumps(first.metadata["cascade_exit"], allow_nan=False)


def test_declared_difficulty_levels_must_strictly_increase(problem):
    _write(problem, "easy.txt", "easy\n")
    _write(problem, "hard.txt", "hard\n")
    path = _write(problem, "v.py", _validator(0.5))

    def stage(name: str, level: int, data: str) -> dict:
        return _stage(
            name,
            path,
            data_include=[data],
            difficulty_or_scale={"label": name, "level": level, "rationale": "fixture"},
            test_set={"id": name, "source": "declared_data"},
        )

    with pytest.raises(ConfigError, match="strictly increasing"):
        CascadeEvaluator(
            problem, stages=[stage("hard", 2, "hard.txt"), stage("easy", 1, "easy.txt")]
        )
    CascadeEvaluator(
        problem, stages=[stage("easy", 1, "easy.txt"), stage("hard", 2, "hard.txt")]
    )


# --- one exit category per failure mode ---------------------------------------


def test_diff_error_exits_invalid_before_any_stage(problem):
    result = CascadeEvaluator(problem, stages=_three_stage_cascade(problem, 0.7)).evaluate(
        "x = 1\n", "search_not_found"
    )
    assert _ran_stages(problem) == []
    exit_record = result.metadata["cascade_exit"]
    assert exit_record["category"] == CASCADE_EXIT_INVALID
    assert exit_record["code"] == "search_not_found"
    assert exit_record["stage"] == "diff"
    assert exit_record["configured_stages_run"] == 0
    assert exit_record["configured_stages_planned"] == 3


def test_syntax_error_exits_invalid_before_any_stage(problem):
    result = CascadeEvaluator(problem, stages=_three_stage_cascade(problem, 0.7)).evaluate(
        "def broken(:\n", None
    )
    assert _ran_stages(problem) == []
    exit_record = result.metadata["cascade_exit"]
    assert exit_record["category"] == CASCADE_EXIT_INVALID
    assert exit_record["code"] == "syntax_error"
    assert exit_record["stage"] == "syntax"


def test_validator_crash_exits_error(problem):
    stages = [_stage("crash", _write(problem, "crash.py", RAISING_VALIDATOR), min_score=0.0)]
    result = CascadeEvaluator(problem, stages=stages).evaluate("x = 1\n", None)

    assert result.is_valid is False
    record = result.metadata["configured_stage_results"][0]
    assert record["stop_reason"] == result.error
    assert record["exit_reason"] == CASCADE_EXIT_ERROR
    assert result.metadata["cascade_exit"]["category"] == CASCADE_EXIT_ERROR


def test_validator_timeout_exits_timeout(problem):
    stages = [
        _stage("slow", _write(problem, "slow.py", SLEEPING_VALIDATOR), timeout_sec=0.5),
    ]
    result = CascadeEvaluator(problem, stages=stages).evaluate("x = 1\n", None)

    assert result.is_valid is False
    assert result.error == "timeout"
    assert result.metadata["configured_stage_results"][0]["exit_reason"] == CASCADE_EXIT_TIMEOUT
    assert result.metadata["cascade_exit"]["category"] == CASCADE_EXIT_TIMEOUT


def test_statistical_gate_rejection_exits_gate_rejected(problem):
    marker = str(_marker(problem))
    stages = [
        _stage(
            "noisy",
            _write(problem, "seed.py", SEED_VALIDATOR),
            samples=3,
            seeds=[0.1, 0.2, 0.3],
            gate_policy="threshold",
            gate={"metric": "score", "min": 0.5},
        ),
        _stage("after", _write(problem, "after.py", _validator(0.9, marker=marker))),
    ]
    result = CascadeEvaluator(problem, stages=stages).evaluate("x = 1\n", None)

    assert result.is_valid is False
    assert result.error == "statistical_gate_rejected"
    assert _ran_stages(problem) == []
    record = result.metadata["configured_stage_results"][0]
    assert record["exit_reason"] == CASCADE_EXIT_GATE_REJECTED
    assert result.metadata["cascade_exit"]["category"] == CASCADE_EXIT_GATE_REJECTED
    assert result.metadata["cascade_exit"]["stage"] == "noisy"


def test_statistical_gate_promotion_continues_the_cascade(problem):
    marker = str(_marker(problem))
    stages = [
        _stage(
            "noisy",
            _write(problem, "seed.py", SEED_VALIDATOR),
            samples=3,
            seeds=[0.5, 0.6, 0.7],
            gate_policy="threshold",
            gate={"metric": "score", "min": 0.5},
        ),
        _stage("after", _write(problem, "after.py", _validator(0.9, marker=marker))),
    ]
    result = CascadeEvaluator(problem, stages=stages).evaluate("x = 1\n", None)

    assert result.is_valid is True
    assert _ran_stages(problem) == ["after"]
    assert result.metadata["cascade_exit"]["promoted_stages"] == ["noisy", "after"]


def test_hypothesis_test_failure_exits_gate_rejected(problem):
    stages = [
        _stage(
            "lcb",
            _write(problem, "seed.py", SEED_VALIDATOR),
            samples=3,
            seeds=[0.5, 0.9, 0.1],
            hypothesis_test={
                "type": "one_sided_lower_confidence_bound",
                "metric": "score",
                "min": 0.5,
                "confidence": 0.95,
                "min_samples": 3,
            },
        )
    ]
    result = CascadeEvaluator(problem, stages=stages).evaluate("x = 1\n", None)

    assert result.is_valid is False
    assert result.error == "hypothesis_test_not_met"
    assert result.metadata["cascade_exit"]["category"] == CASCADE_EXIT_GATE_REJECTED


def test_strict_boundary_refusal_exits_boundary_refused(problem, monkeypatch):
    def _no_host_spawn(*_args, **_kwargs):
        raise AssertionError("strict boundary must not start a host validator")

    monkeypatch.setattr(evaluator_module, "_run_validator_process", _no_host_spawn)
    runner = OciCandidateRunner(
        OciSandboxConfig(image="registry.invalid/fixture@sha256:" + "0" * 64, runtime="podman"),
        which=lambda _name: None,
        run_process=_no_host_spawn,
    )
    evaluator = CascadeEvaluator(
        problem,
        stages=_three_stage_cascade(problem, 0.7),
        validator_network_policy="deny",
        execution_boundary=UntrustedEvaluatorBoundary(mode="strict_untrusted", runner=runner),
    )
    result = evaluator.evaluate("x = 1\n", None)

    assert result.is_valid is False
    assert result.error == UNTRUSTED_BOUNDARY_ERROR
    assert _ran_stages(problem) == []
    exit_record = result.metadata["cascade_exit"]
    assert exit_record["category"] == CASCADE_EXIT_BOUNDARY_REFUSED
    assert exit_record["stage"] == "untrusted_boundary"
    assert exit_record["configured_stages_run"] == 0


def test_default_single_validate_stage_records_exit(problem):
    result = CascadeEvaluator(problem).evaluate("x = 1\n", None)

    assert result.is_valid is True
    assert result.metadata["cascade_exit"] == {
        "schema": CASCADE_EXIT_SCHEMA,
        "category": CASCADE_EXIT_PASSED,
        "code": "passed",
        "stage": "validate",
        "configured_stage_index": None,
        "configured_stages_planned": 0,
        "configured_stages_run": 0,
        "promoted_stages": [],
        "promoted_stage_count": 0,
    }


# --- promotion needs valid AND error-free AND a passing configured gate -------


def _fake_stage_runner(results_by_name: dict):
    def fake_run_stage(self, workspace, stage, stage_index, stage_name):
        spec = results_by_name[stage_name]
        metadata = {}
        if "statistical_gate" in spec:
            metadata["statistical_gate"] = spec["statistical_gate"]
        return EvaluationResult(
            fitness=spec.get("fitness", 0.9),
            metrics={"score": spec.get("fitness", 0.9)},
            is_valid=spec.get("is_valid", True),
            stages=[EvaluationStageResult(name=stage_name, passed=spec.get("is_valid", True), score=0.9)],
            error=spec.get("error"),
            metadata=metadata,
        )

    return fake_run_stage


def _two_plain_stages(problem: Problem, **first_extra) -> list[dict]:
    path = _write(problem, "plain.py", _validator(0.9))
    return [
        _stage("first", path, min_score=0.5, **first_extra),
        _stage("second", path, min_score=0.5),
    ]


def test_valid_result_with_error_code_never_promotes(problem, monkeypatch):
    monkeypatch.setattr(
        CascadeEvaluator,
        "_run_stage",
        _fake_stage_runner(
            {"first": {"is_valid": True, "error": "limit_enforcement_error"}, "second": {}}
        ),
    )
    result = CascadeEvaluator(problem, stages=_two_plain_stages(problem)).evaluate(
        "x = 1\n", None
    )

    assert result.is_valid is False
    records = result.metadata["configured_stage_results"]
    assert len(records) == 1, "the cascade must stop at the stage carrying an error"
    record = records[0]
    assert record["local_valid"] is True
    assert record["threshold_passed"] is True
    assert record["passed"] is False
    assert record["stop_reason"] == "limit_enforcement_error"
    assert record["exit_reason"] == CASCADE_EXIT_ERROR
    exit_record = result.metadata["cascade_exit"]
    assert exit_record["code"] == "limit_enforcement_error"
    assert exit_record["category"] == CASCADE_EXIT_ERROR
    assert exit_record["promoted_stage_count"] == 0


def test_error_free_result_with_failing_configured_gate_never_promotes(problem, monkeypatch):
    monkeypatch.setattr(
        CascadeEvaluator,
        "_run_stage",
        _fake_stage_runner(
            {"first": {"statistical_gate": {"passed": False, "decision": "reject"}}, "second": {}}
        ),
    )
    stages = _two_plain_stages(
        problem, gate_policy="threshold", gate={"metric": "score", "min": 0.5}
    )
    result = CascadeEvaluator(problem, stages=stages).evaluate("x = 1\n", None)

    assert result.is_valid is False
    record = result.metadata["configured_stage_results"][0]
    assert record["passed"] is False
    assert record["stop_reason"] == "statistical_gate_rejected"
    assert record["exit_reason"] == CASCADE_EXIT_GATE_REJECTED
    assert result.metadata["cascade_exit"]["category"] == CASCADE_EXIT_GATE_REJECTED
    assert len(result.metadata["configured_stage_results"]) == 1


def test_configured_gate_without_recorded_decision_fails_closed(problem, monkeypatch):
    monkeypatch.setattr(
        CascadeEvaluator, "_run_stage", _fake_stage_runner({"first": {}, "second": {}})
    )
    stages = _two_plain_stages(
        problem, gate_policy="threshold", gate={"metric": "score", "min": 0.5}
    )
    result = CascadeEvaluator(problem, stages=stages).evaluate("x = 1\n", None)

    assert result.is_valid is False
    assert result.metadata["configured_stage_results"][0]["exit_reason"] == (
        CASCADE_EXIT_GATE_REJECTED
    )


def test_valid_error_free_result_with_passing_gate_promotes(problem, monkeypatch):
    monkeypatch.setattr(
        CascadeEvaluator,
        "_run_stage",
        _fake_stage_runner(
            {"first": {"statistical_gate": {"passed": True, "decision": "promote"}}, "second": {}}
        ),
    )
    stages = _two_plain_stages(
        problem, gate_policy="threshold", gate={"metric": "score", "min": 0.5}
    )
    result = CascadeEvaluator(problem, stages=stages).evaluate("x = 1\n", None)

    assert result.is_valid is True
    assert [r["exit_reason"] for r in result.metadata["configured_stage_results"]] == [
        CASCADE_EXIT_PASSED,
        CASCADE_EXIT_PASSED,
    ]
    assert result.metadata["cascade_exit"]["promoted_stage_count"] == 2


# --- integrity rejection after the configured stages ---------------------------

TAMPERING_VALIDATOR = (
    "def evaluate(code, workspace, stage):\n"
    "    with open(__file__, 'a', encoding='utf-8') as handle:\n"
    "        handle.write('\\n# changed during evaluation\\n')\n"
    "    return {'score': 0.9, 'is_valid': True}\n"
)


def _permissive_anti_cheat() -> AntiCheatPolicy:
    return AntiCheatPolicy(
        forbid_dynamic_execution=False,
        forbid_native_access=False,
        forbid_introspection=False,
        forbid_monkeypatching=False,
        forbid_process_spawning=False,
        forbid_outside_workspace_paths=False,
        protected_names=(),
    )


def test_integrity_rejection_keeps_completed_configured_stage_results(problem):
    stages = [
        _stage("smoke", _write(problem, "smoke.py", _validator(0.9)), min_score=0.1),
        _stage("medium", _write(problem, "medium.py", _validator(0.8)), min_score=0.5),
        _stage("full", _write(problem, "full.py", TAMPERING_VALIDATOR), min_score=0.5),
    ]
    evaluator = CascadeEvaluator(problem, stages=stages, anti_cheat=_permissive_anti_cheat())
    result = evaluator.evaluate("x = 1\n", None)

    # The candidate is ineligible.
    assert result.is_valid is False
    assert result.error == "anti_cheat_integrity_violation"
    # All three configured stages ran and their promotion decisions survive.
    records = result.metadata["configured_stage_results"]
    assert [record["name"] for record in records] == ["smoke", "medium", "full"]
    assert [record["stage_index"] for record in records] == [0, 1, 2]
    assert [record["passed"] for record in records] == [True, True, True]
    assert [record["exit_reason"] for record in records] == [CASCADE_EXIT_PASSED] * 3
    # The terminal rejection is its own anti_cheat stage, not a configured one.
    assert result.stages[-1].name == "anti_cheat"
    assert result.stages[-1].passed is False
    exit_record = result.metadata["cascade_exit"]
    assert exit_record["category"] == CASCADE_EXIT_INTEGRITY_VIOLATION
    assert exit_record["code"] == "anti_cheat_integrity_violation"
    assert exit_record["stage"] == "anti_cheat"
    assert exit_record["configured_stage_index"] is None
    assert exit_record["configured_stages_planned"] == 3
    assert exit_record["configured_stages_run"] == 3
    assert exit_record["promoted_stages"] == ["smoke", "medium", "full"]
    assert exit_record["promoted_stage_count"] == 3
    assert result.metadata["anti_cheat"]["violation_codes"] == ["protected_file_modified"]
