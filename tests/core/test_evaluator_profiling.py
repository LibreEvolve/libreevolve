"""Deterministic coverage of subprocess resource accounting."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import libreevolve.core.evaluator as evaluator
from libreevolve.core.anti_cheat import AntiCheatPolicy, AntiCheatViolation
from libreevolve.core.compute_budget import (
    EvaluatorResourceAllocation,
    EvaluatorResourceBudget,
    EvaluatorResourceCaps,
)
from libreevolve.problems.loader import Problem, load_problem


@pytest.fixture
def scope():
    allocation = EvaluatorResourceAllocation(
        allocation_id="attempt",
        stage_name="validate",
        granted=True,
        refusal_reason=None,
        requested_elapsed_sec=10,
        elapsed_limit_sec=None,
        cpu_limit_sec=None,
        memory_limit_bytes=None,
        lease_id=None,
        plan={},
    )
    return evaluator._AttemptResourceScope(allocation)


@pytest.mark.parametrize(("platform", "rss"), [("linux", 4), ("darwin", 4096)])
def test_children_rusage_normalizes_peak_to_bytes(monkeypatch, platform, rss):
    calls = []
    fake_resource = SimpleNamespace(
        RUSAGE_CHILDREN=-1,
        getrusage=lambda who: calls.append(who)
        or SimpleNamespace(ru_utime=1.25, ru_stime=0.5, ru_maxrss=rss),
    )
    monkeypatch.setitem(sys.modules, "resource", fake_resource)
    monkeypatch.setattr(evaluator, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(sys, "platform", platform)

    assert evaluator._children_rusage() == (1.25, 0.5, 4096)
    assert calls == [-1]


def test_children_rusage_unavailable_on_windows_or_without_resource(monkeypatch):
    monkeypatch.setattr(evaluator, "os", SimpleNamespace(name="nt"))
    assert evaluator._children_rusage() is None

    monkeypatch.setattr(evaluator, "os", SimpleNamespace(name="posix"))
    monkeypatch.setitem(sys.modules, "resource", None)
    assert evaluator._children_rusage() is None


def test_process_observations_aggregate_and_keep_attribution(monkeypatch, scope):
    # The second window can include another candidate's reaped child; the
    # unchanged high-water mark does not reveal this child's own peak.
    readings = iter([(2.0, 1.0, 4096), (3.5, 1.25, 4096), (4.0, 2.0, 8192)])
    monkeypatch.setattr(evaluator, "_children_rusage", lambda: next(readings))
    first = evaluator._record_process_usage(scope, (1.0, 0.5, 1024), None, None, 0)
    second = evaluator._record_process_usage(scope, (2.0, 1.0, 4096), None, None, 0)
    third = evaluator._record_process_usage(scope, (3.5, 1.25, 4096), None, None, 0)

    assert [first["cpu_user_sec"], second["cpu_user_sec"], third["cpu_user_sec"]] == [
        1.0, 1.5, 0.5
    ]
    assert [first["cpu_system_sec"], second["cpu_system_sec"], third["cpu_system_sec"]] == [
        0.5, 0.25, 0.75
    ]
    assert [first["peak_memory_bytes"], second["peak_memory_bytes"], third["peak_memory_bytes"]] == [
        4096, None, 8192
    ]
    assert scope.process_usage == [first, second, third]
    assert [item["peak_rss_kb"] for item in scope.process_usage] == [4, None, 8]
    assert scope.profiling_metrics(scope.usage(7.5))["peak_rss_kb"] is None
    assert all(r["attribution"] == "process_wide_children_window" for r in scope.process_usage)
    assert all(r["measurement"] == "posix_rusage_children_delta" for r in scope.process_usage)
    usage = scope.usage(7.5)
    assert usage.elapsed_sec == 7.5
    assert usage.cpu_user_sec == 3.0
    assert usage.cpu_system_sec == 1.5
    assert usage.cpu_sec == 4.5
    assert usage.peak_memory_bytes == 8192
    assert usage.measurement == "posix_rusage_children_delta"


def test_missing_measurements_are_distinct_from_measured_zero(monkeypatch, scope):
    empty = scope.usage(0)
    assert (empty.cpu_user_sec, empty.cpu_system_sec, empty.cpu_sec, empty.peak_memory_bytes) == (
        None, None, None, None
    )
    assert empty.measurement == "wall_clock_only"

    monkeypatch.setattr(evaluator, "_children_rusage", lambda: None)
    missing = evaluator._record_process_usage(scope, (1.0, 2.0, 4096), None, None, 0)
    assert missing["measurement"] == "unmeasured"
    assert (missing["cpu_user_sec"], missing["cpu_system_sec"], missing["peak_memory_bytes"]) == (
        None, None, None
    )
    assert scope.usage(1).cpu_sec is None

    monkeypatch.setattr(evaluator, "_children_rusage", lambda: (1.0, 2.0, 4096))
    zero = evaluator._record_process_usage(scope, (1.0, 2.0, 4096), None, None, 0)
    assert (zero["cpu_user_sec"], zero["cpu_system_sec"], zero["peak_memory_bytes"]) == (
        0.0, 0.0, None
    )
    usage = scope.usage(1.25)
    assert (usage.cpu_user_sec, usage.cpu_system_sec, usage.cpu_sec) == (0.0, 0.0, 0.0)
    assert usage.peak_memory_bytes is None
    assert usage.measurement == "posix_rusage_children_delta+unmeasured"


@pytest.mark.parametrize("missing", [
    ("cpu_user_sec", "cpu_system_sec", "peak_memory_bytes"),
    ("cpu_user_sec",),
    ("cpu_system_sec",),
    ("peak_memory_bytes",),
])
def test_profile_suppresses_each_incomplete_resource(scope, missing):
    measured = {
        "measurement": "warm_worker_wait4", "attribution": "single_child_wait4",
        "cpu_user_sec": 2.0, "cpu_system_sec": 1.0, "peak_memory_bytes": 4096,
    }
    partial = {**measured, **{key: None for key in missing}}
    if len(missing) == 3:
        partial["measurement"] = "unmeasured"
    scope.record(partial)  # build
    scope.record(measured.copy())  # candidate
    scope.record(measured.copy())  # scorer

    profile = scope.profiling_metrics(scope.usage(4.0))
    assert profile["wall_sec"] == 4.0
    assert profile["cpu_user_sec"] == (None if "cpu_user_sec" in missing else 6.0)
    assert profile["cpu_system_sec"] == (None if "cpu_system_sec" in missing else 3.0)
    assert profile["peak_rss_kb"] == (None if "peak_memory_bytes" in missing else 4.0)
    assert partial["measurement"] in profile["measurement"]


def test_overlapping_candidate_windows_are_marked_process_wide(monkeypatch, scope):
    other = evaluator._AttemptResourceScope(scope.allocation)
    # Both candidates start before either child is reaped. The first ending
    # window includes both children, so its total cannot be assigned solely
    # to the first candidate even though it is stored in that scope.
    before = (5.0, 1.0, 2048)
    readings = iter([(8.0, 2.0, 8192), (8.0, 2.0, 8192)])
    monkeypatch.setattr(evaluator, "_children_rusage", lambda: next(readings))
    first = evaluator._record_process_usage(scope, before, None, None, 0)
    second = evaluator._record_process_usage(other, before, None, None, 0)
    assert first["cpu_user_sec"] == second["cpu_user_sec"] == 3.0
    assert first["attribution"] == second["attribution"] == "process_wide_children_window"
    assert scope.process_usage[0] is first
    assert other.process_usage[0] is second


def test_no_scope_does_not_collect_or_record_usage(monkeypatch):
    def unexpected_read():
        pytest.fail("resource readings must not be requested without a scope")

    monkeypatch.setattr(evaluator, "_children_rusage", unexpected_read)
    assert evaluator._record_process_usage(None, (1.0, 1.0, 1024), None, None, 0) is None


def _problem(root: Path, setting: str = "profiling: true") -> Problem:
    (root / "task_description.txt").write_text("Score the candidate.", encoding="utf-8")
    (root / "metrics.yaml").write_text(
        "metrics:\n  - {name: score, primary: true, bounds: [0, 1]}\n" + setting + "\n",
        encoding="utf-8",
    )
    (root / "initial_programs").mkdir()
    (root / "initial_programs/seed.py").write_text("x = 1", encoding="utf-8")
    (root / "validate.py").write_text(
        "import sys\n"
        "def evaluate(candidate):\n"
        "    line = 'sk-' + 'proj-' + 'testonly' * 4 + ' ' + 'x' * 200\n"
        "    print(line)\n"
        "    print(line, file=sys.stderr)\n"
        "    return {'is_valid': True, 'score': 0.75}\n",
        encoding="utf-8",
    )
    return load_problem(root)


@pytest.mark.parametrize("setting", ["", "profiling: false"])
def test_unbudgeted_profiling_is_opt_in(tmp_path, monkeypatch, setting):
    problem = _problem(tmp_path, setting)
    monkeypatch.setattr(evaluator, "_children_rusage", lambda: pytest.fail("unexpected read"))
    result = evaluator.CascadeEvaluator(problem).evaluate("x = 1", None)
    assert result.is_valid
    assert "profiling_metrics" not in result.metadata
    assert "resource_accounting" not in result.metadata


@pytest.mark.parametrize("value", ["1", "null", '"false"', "[cpu_user_sec]"])
def test_profiling_rejects_non_boolean_settings(tmp_path, value):
    with pytest.raises(ValueError, match="profiling must be boolean"):
        _problem(tmp_path, f"profiling: {value}")


def test_opt_in_profiles_without_changing_scoring_or_output_policy(tmp_path, monkeypatch):
    problem = _problem(tmp_path)
    readings = iter([(1.0, 0.5, 1024), (1.25, 0.5, 8192)])
    monkeypatch.setattr(evaluator, "_children_rusage", lambda: next(readings))
    monkeypatch.setattr(evaluator, "_query_windows_job_usage", lambda job: {})
    result = evaluator.CascadeEvaluator(problem, output_max_chars=40).evaluate("x = 1", None)

    assert result.is_valid and result.fitness == 0.75
    assert result.metrics == {"is_valid": True, "score": 0.75}
    assert "resource_accounting" not in result.metadata
    profile = result.to_dict()["metadata"]["profiling_metrics"]
    assert profile["wall_sec"] > 0
    assert profile["cpu_user_sec"] == 0.25
    assert profile["cpu_system_sec"] == 0.0
    assert profile["peak_rss_kb"] == 8
    assert profile["measurement"] == "posix_rusage_children_delta"
    assert profile["attribution"] == "process_wide_children_window"
    assert "testonly" not in json.dumps(result.to_dict())
    for stream in (result.stdout, result.stderr):
        assert "[REDACTED]" in stream
        assert len(stream) == 40 and stream.endswith("...<truncated>")


def test_integrity_rejection_retains_unstaged_attempt_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = evaluator.CascadeEvaluator(_problem(tmp_path), anti_cheat=AntiCheatPolicy())
    violation = AntiCheatViolation("protected_file_modified", "mock integrity verdict")
    monkeypatch.setattr(evaluator.IntegritySnapshot, "verify", lambda self: [violation])
    readings = iter([(1.0, 0.5, 1024), (1.25, 0.625, 8192)])
    monkeypatch.setattr(evaluator, "_children_rusage", lambda: next(readings))
    monkeypatch.setattr(evaluator, "_query_windows_job_usage", lambda job: {})

    result = runner.evaluate("x = 1", None)

    assert not result.is_valid
    assert result.error == "anti_cheat_integrity_violation"
    assert result.stages[-1].name == "anti_cheat"
    profile = result.to_dict()["metadata"]["profiling_metrics"]
    assert profile["wall_sec"] > 0
    assert profile["cpu_user_sec"] == 0.25
    assert profile["cpu_system_sec"] == 0.125
    assert profile["peak_rss_kb"] == 8


def test_unavailable_resource_readings_leave_wall_time(tmp_path, monkeypatch):
    problem = _problem(tmp_path)

    def unavailable(who):
        raise OSError("unavailable")

    fake_resource = SimpleNamespace(RUSAGE_CHILDREN=-1, getrusage=unavailable)
    monkeypatch.setitem(sys.modules, "resource", fake_resource)
    monkeypatch.setattr(evaluator, "_query_windows_job_usage", lambda job: {})
    result = evaluator.CascadeEvaluator(problem).evaluate("x = 1", None)
    assert result.is_valid
    profile = result.metadata["profiling_metrics"]
    assert profile["wall_sec"] > 0
    assert profile["measurement"] == "unmeasured"
    assert profile["cpu_user_sec"] is profile["cpu_system_sec"] is profile["peak_rss_kb"] is None


def test_warm_child_profile_preserves_wait4_attribution(scope):
    from libreevolve.core.warm_worker import WarmProcessOutcome

    outcome = WarmProcessOutcome(
        0, b"", b"", rusage={"cpu_user_sec": 0.125, "peak_memory_bytes": 4096}
    )
    process = evaluator._warm_validator_process_result(outcome, scope)
    assert process.resource_usage["peak_rss_kb"] == 4
    profile = scope.profiling_metrics(scope.usage(0.5))
    assert profile["attribution"] == "single_child_wait4"
    assert profile["peak_rss_kb"] == 4
    assert profile["cpu_user_sec"] == 0.125


def test_windows_peak_job_commit_is_not_rss(scope):
    job_usage = {"queried": True, "cpu_user_sec": 0.5, "peak_job_memory_bytes": 8192}
    evaluator._record_process_usage(scope, None, None, job_usage, 0)
    profile = scope.profiling_metrics(scope.usage(1.5))
    assert profile["cpu_user_sec"] == 0.5
    assert profile["peak_rss_kb"] is None


def test_retries_share_budget_observations_and_skip_refused_attempt(tmp_path):
    problem = _problem(tmp_path)
    budget = EvaluatorResourceBudget(EvaluatorResourceCaps(max_attempts=2))
    runner = evaluator.CascadeEvaluator(
        problem,
        stages=[{"name": "gate", "min_score": 0.9, "retries": 2}],
        resource_budget=budget,
    )
    result = runner.evaluate("x = 1", None)
    first, retry, refused = result.metadata["attempts"]
    for attempt in (first, retry):
        usage = attempt["resource_accounting"]["usage"]
        profile = attempt["profiling_metrics"]
        assert profile["wall_sec"] == usage["elapsed_sec"]
        assert profile["cpu_user_sec"] == usage["cpu_user_sec"]
    assert refused["resource_accounting"]["status"] == "refused"
    assert "profiling_metrics" not in refused
    assert "profiling_metrics" not in result.metadata


def test_unbudgeted_profile_scope_is_reset_on_cancellation(tmp_path, monkeypatch):
    runner = evaluator.CascadeEvaluator(_problem(tmp_path))

    def cancel(*args, **kwargs):
        assert evaluator._ATTEMPT_RESOURCE_SCOPE.get() is not None
        raise KeyboardInterrupt("cancelled")

    monkeypatch.setattr(runner, "_run_subprocess", cancel)
    with pytest.raises(KeyboardInterrupt, match="cancelled"):
        runner.evaluate("x = 1", None)
    assert evaluator._ATTEMPT_RESOURCE_SCOPE.get() is None


@pytest.mark.parametrize("environment", ["host_restricted_v1", "oci_container_v1"])
@pytest.mark.parametrize("failure", [None, "build", "runner"])
def test_candidate_runner_profiles_mark_unmeasured_commands(tmp_path, monkeypatch, environment, failure):
    from libreevolve.core import candidate_runner as cr
    from libreevolve.core.sandbox_oci import OciRunResult, OciRuntime

    problem = _problem(tmp_path)
    calls = []

    def outcome(command):
        kind = command[0]
        calls.append(kind)
        return 1 if kind == failure else 0

    def restricted(command, **kwargs):
        code = outcome(command)
        return SimpleNamespace(returncode=code, stdout="", stderr="", timed_out=False,
                               elapsed_sec=0.01, spawn_error=None, isolation={},
                               failure_reason=None)

    class FakeOci:
        def __init__(self, config):
            pass

        def runtime(self):
            return OciRuntime(name="fake", executable="fake", rootless=True, version="fake")

        def run(self, root, command, *, timeout_sec):
            return OciRunResult(outcome(command), "", "", tuple(command), "fake")

    monkeypatch.setattr(cr, "launch_restricted", restricted)
    monkeypatch.setattr(cr, "_default_oci_runner_factory", lambda config: FakeOci(config))
    # The executor's default argument is bound at definition time.
    monkeypatch.setattr(cr, "OciCandidateRunner", FakeOci)
    monkeypatch.setattr(cr, "authorize_host_command", lambda *args, **kwargs: None)
    monkeypatch.setattr(evaluator, "_children_rusage", lambda: (1.0, 1.0, 4096))
    monkeypatch.setattr(evaluator, "_query_windows_job_usage", lambda job: {})
    declaration = {"type": environment}
    if environment == "oci_container_v1":
        declaration.update(image="example.invalid/image@sha256:" + "a" * 64,
                           runtime_candidates=["podman"])
    stage = {"name": "run", "mode": "candidate_runner", "language_runner": "python",
             "build_system": "build", "timeout_sec": 10}
    language = {"language": "python", "file_patterns": ["*.py"],
                "runner_command": ["runner"], "execution_status": cr.CANDIDATE_RUNNER_EXECUTION_STATUS}
    build = {"name": "build", "build_files": ["*.py"], "build_command": ["build"],
             "artifact_patterns": [], "execution_environment": declaration,
             "execution_status": cr.CANDIDATE_RUNNER_EXECUTION_STATUS}
    runner = evaluator.CascadeEvaluator(problem, stages=[stage],
                                       candidate_language_runners=[language],
                                       candidate_build_systems=[build])
    result = runner.evaluate("x = 1", None)
    assert calls == (["build"] if failure == "build" else ["build", "runner"])
    assert result.is_valid == (failure is None)
    profile = result.metadata["attempts"][0]["profiling_metrics"]
    assert profile["wall_sec"] > 0
    assert "candidate_process_unmeasured" in profile["measurement"]
    assert "candidate_measurements_unavailable" in profile["attribution"]
    assert profile["cpu_user_sec"] is profile["cpu_system_sec"] is profile["peak_rss_kb"] is None
