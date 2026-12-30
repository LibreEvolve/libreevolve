"""Offline cascade evaluations through a spawned leased worker."""

from pathlib import Path
from pickle import dumps, loads

import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.cascade_worker import build_cascade_job, evaluate_cascade_task
from libreevolve.core.evaluator import CascadeEvaluator, EvaluationResult
from libreevolve.core.worker_pool import (
    STATUS_EVALUATED,
    STATUS_FAILED,
    ProcessWorkerPool,
    WorkerLeaseManager,
    WorkerTask,
    validate_worker_pool_report,
)
from libreevolve.problems.loader import load_problem


@pytest.fixture
def local_problem(tmp_path: Path) -> tuple[Path, Path]:
    problem_dir = tmp_path / "problem"
    seeds = problem_dir / "initial_programs"
    seeds.mkdir(parents=True)
    (seeds / "seed.py").write_text("BASELINE = 0\n", encoding="utf-8")
    (problem_dir / "task_description.txt").write_text(
        "Evaluate a tiny multi-file candidate.\n", encoding="utf-8"
    )
    (problem_dir / "metrics.yaml").write_text(
        "metrics:\n  - name: quality\n    primary: true\n", encoding="utf-8"
    )
    marker = tmp_path / "validator_calls.txt"
    (problem_dir / "validate.py").write_text(
        "from pathlib import Path\n"
        "def evaluate(code, workspace, stage):\n"
        f"    with Path({str(marker)!r}).open('a', encoding='utf-8') as calls:\n"
        "        calls.write(stage['name'] + '\\n')\n"
        "    root = Path(workspace)\n"
        "    valid = (\n"
        "        code == 'VALUE = 7\\n'\n"
        "        and (root / 'candidate.py').read_text() == code\n"
        "        and (root / 'helpers' / 'value.py').read_text() == 'BONUS = 5\\n'\n"
        "        and (root / 'fixtures' / 'marker.bin').read_bytes() == b'\\x00\\xff'\n"
        "    )\n"
        "    return {'quality': 0.75 if valid else 0.0, 'is_valid': valid}\n",
        encoding="utf-8",
    )
    return problem_dir, marker


@pytest.fixture
def workspace() -> CandidateWorkspace:
    return CandidateWorkspace(
        files={
            "candidate.py": "VALUE = 7\n",
            "helpers/value.py": "BONUS = 5\n",
            "fixtures/marker.bin": b"\x00\xff",
        },
        primary_file="candidate.py",
    )


def _run_spawned(jobs):
    manager = WorkerLeaseManager(
        ttl_seconds=15.0, max_attempts_per_item=1, max_dispatches=len(jobs)
    )
    admitted = []

    def admit_candidate(work_id, status, result, _sequence):
        if (
            status == STATUS_EVALUATED
            and isinstance(result, EvaluationResult)
            and result.is_valid
        ):
            admitted.append(work_id)

    for work_id, payload in jobs.items():
        manager.add(work_id, payload)
    with ProcessWorkerPool(
        evaluate_cascade_task,
        manager=manager,
        workers=1,
        heartbeat_interval_seconds=0.1,
        on_admit=admit_candidate,
        start_method="spawn",
    ) as pool:
        validate_worker_pool_report(pool.run(timeout_seconds=120.0))
    return manager.results(), admitted


def test_spawned_cascade_matches_direct_for_multi_file_workspace(
    local_problem, workspace
):
    problem_dir, marker = local_problem
    options = {"timeout_sec": 10.0, "stages": [{"name": "screen", "min_score": 0.5}]}
    expected = CascadeEvaluator(load_problem(problem_dir), **options).evaluate(
        workspace, None
    )
    job = build_cascade_job(problem_dir, workspace, evaluator_options=options)
    results, admitted = _run_spawned({"candidate": job})

    status, result = results["candidate"]
    assert status == STATUS_EVALUATED
    assert isinstance(result, EvaluationResult)
    assert result.is_valid is expected.is_valid is True
    assert result.fitness == expected.fitness == 0.75
    assert result.metrics == expected.metrics
    assert result.error is expected.error is None
    assert [(s.name, s.passed, s.score, s.metrics) for s in result.stages] == [
        (s.name, s.passed, s.score, s.metrics) for s in expected.stages
    ]
    assert [stage.name for stage in result.stages] == ["syntax", "screen"]
    assert result.metadata["cascade_exit"] == expected.metadata["cascade_exit"]
    assert marker.read_text(encoding="utf-8").splitlines() == ["screen", "screen"]
    assert admitted == ["candidate"]


def test_spawned_diff_failures_preserve_results_and_skip_validator(
    local_problem, workspace
):
    problem_dir, marker = local_problem
    errors = {"known": "search_not_found", "malformed": {"reason": "bad edit"}}
    cascade = CascadeEvaluator(load_problem(problem_dir))
    results, admitted = _run_spawned(
        {
            work_id: build_cascade_job(problem_dir, workspace, diff_error=error)
            for work_id, error in errors.items()
        }
    )

    for work_id, error in errors.items():
        status, result = results[work_id]
        expected = cascade.evaluate(workspace, error)
        assert status == STATUS_EVALUATED
        assert isinstance(result, EvaluationResult)
        assert result.to_dict() == expected.to_dict()
        assert result.is_valid is False
        assert [stage.name for stage in result.stages] == ["diff"]
    assert results["known"][1].error == "search_not_found"
    assert results["malformed"][1].error == "malformed_diff_error"
    assert admitted == []
    assert not marker.exists()


def test_spawned_cascade_rejects_malformed_jobs_without_candidate_admission(
    local_problem, workspace
):
    problem_dir, marker = local_problem
    job = build_cascade_job(problem_dir, workspace)
    invalid_jobs = {
        "unknown-field": {**job, "candidate_id": "extra"},
        "missing-field": {
            key: value for key, value in job.items() if key != "workspace"
        },
        "bad-workspace": {
            **job,
            "workspace": {
                "primary_file": "absent.py",
                "files": {"candidate.py": "x = 1"},
            },
        },
        "owned-option": {**job, "evaluator_options": {"operation_context": None}},
    }
    results, admitted = _run_spawned(invalid_jobs)

    assert results.keys() == invalid_jobs.keys()
    for status, detail in results.values():
        assert status == STATUS_FAILED
        assert isinstance(detail, str)
    assert admitted == []
    assert not marker.exists()


def test_cascade_job_is_a_serializable_snapshot(local_problem, workspace):
    problem_dir, marker = local_problem
    stages = [{"name": "screen", "min_score": 0.5}]
    diff_error = {"reason": "bad edit", "attempts": [2, 1]}
    job = build_cascade_job(
        problem_dir,
        workspace,
        evaluator_options={"stages": stages, "artifact_dir": problem_dir / "artifacts"},
        diff_error=diff_error,
    )

    stages[0]["name"] = "changed"
    workspace.files[workspace.primary_file] = "VALUE = 0\n"
    diff_error["attempts"] = []

    received = loads(dumps(WorkerTask("candidate", 1, 1, job))).payload
    assert received == job
    assert received["workspace"]["files"][workspace.primary_file] == "VALUE = 7\n"
    assert received["evaluator_options"] == {
        "stages": [{"name": "screen", "min_score": 0.5}],
        "artifact_dir": str(problem_dir / "artifacts"),
    }
    assert received["diff_error"] == {"reason": "bad edit", "attempts": [2, 1]}
    assert not marker.exists()


@pytest.mark.parametrize(
    "options",
    [
        {"typo": 1},
        {"timeout_sec": "10"},
        {"timeout_sec": float("nan")},
        {"artifact_max_bytes": True},
        {"stages": [{"name": "screen", "min_score": object()}]},
        {"checkpoint_callback": None},
        {"observation_callback": None},
        {"operation_context": {}},
        {"resource_budget": None},
        {"warm_worker_pool": None},
    ],
)
def test_job_builder_rejects_unsupported_evaluator_options(
    local_problem, workspace, options
):
    problem_dir, marker = local_problem
    with pytest.raises((TypeError, ValueError)):
        build_cascade_job(problem_dir, workspace, evaluator_options=options)
    assert not marker.exists()


def test_job_builder_rejects_nonserializable_diff_error(local_problem, workspace):
    problem_dir, marker = local_problem
    with pytest.raises((TypeError, ValueError)):
        build_cascade_job(problem_dir, workspace, diff_error=lambda: None)
    assert not marker.exists()
