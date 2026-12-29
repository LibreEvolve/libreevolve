from dataclasses import asdict
import json
from pathlib import Path

import pytest

from libreevolve.core.prompt_guards import HoldoutLeakGuard
from libreevolve.population.negative_failure_memory import FailedAttempt
from libreevolve.population.semantic_failure_retrieval import SemanticFailureRetrieval
from libreevolve.tools.proposal_lifecycle_report import build_proposal_lifecycle_report


def attempt(key, signature="ValueError: bad value", **kwargs):
    return FailedAttempt(key, "runtime", signature, kwargs.pop("feedback_excerpt", ""), **kwargs)


def test_structure_and_normalized_exceptions():
    entries = [attempt("similar", "ValueError: bad value 12"), attempt("other", "ValueError: bad value 33")]
    sources = {"similar": "def f(x):\n return x + 1", "other": "while True:\n pass"}
    index = SemanticFailureRetrieval(entries, sources)
    results = index.search("def g(y):\n return y + 2", "ValueError: bad value 99")
    assert results[0].identifier == "similar"
    assert results[0].score > results[1].score
    assert set(asdict(results[0])) == {"identifier", "score"}


def test_absent_malformed_and_empty():
    index = SemanticFailureRetrieval([attempt("missing"), attempt("broken")], {"broken": "def ("})
    assert [r.identifier for r in index.search(None, "ValueError: bad value")] == ["broken", "missing"]
    assert index.search("def (", "") == []
    assert SemanticFailureRetrieval([], {}).search("x = 1", "") == []
    assert index.search(None, None) == []


def test_json_surrogate_exception_is_indexed_and_searchable():
    exception = json.loads('"ValueError: bad byte \\udcff"')
    index = SemanticFailureRetrieval([attempt("surrogate", exception)], {"surrogate": "x = 1"})
    results = index.search(None, exception)
    assert [result.identifier for result in results] == ["surrogate"]
    assert results[0].score > 0


def test_holdout_excluded_before_weights_and_queries():
    guard = HoldoutLeakGuard.from_partition(None, ["SECRET_CASE"])
    clean = attempt("clean")
    source = "x = 1"
    baseline = SemanticFailureRetrieval([clean], {"clean": source}, holdout_guard=guard)
    entries = [clean, attempt("leak"), attempt("feedback", feedback_excerpt="SECRET_CASE")]
    index = SemanticFailureRetrieval(entries, {"clean": source, "leak": "# SECRET_CASE\nx = 1"}, holdout_guard=guard)
    assert index.search(source, "") == baseline.search(source, "")
    assert index.search("# SECRET_CASE\nx = 1", "") == []
    assert index.search(source, "SECRET_CASE") == []


def test_stable_ties_limits_and_duplicate_ids():
    entries = [attempt("z"), attempt("a"), attempt("m")]
    a = SemanticFailureRetrieval(entries, {})
    b = SemanticFailureRetrieval(reversed(entries), {})
    assert a.search(None, "ValueError: bad value", limit=2) == b.search(None, "ValueError: bad value", limit=2)
    assert [r.identifier for r in a.search(None, "ValueError: bad value", limit=2)] == ["a", "m"]
    assert a.search(None, "ValueError: bad value", limit=0) == []
    with pytest.raises(ValueError):
        a.search(None, "", limit=10000)
    with pytest.raises(ValueError):
        SemanticFailureRetrieval([entries[0], entries[0]], {})


def _seeded_database(tmp_path):
    from libreevolve.core.config import Config
    from libreevolve.core.database import ProgramDatabase
    from libreevolve.population.program import Program

    config = Config(log_dir=str(tmp_path), problem_name="audit", n_islands=1,
                    map_elites_bins=1, elite_archive_size=1)
    schema = {"metrics": [{"name": "score", "direction": "maximize", "primary": True,
                           "bounds": [0.0, 1.0]}], "primary_metric": "score",
              "primary_bounds": [0.0, 1.0], "metric_count": 1}
    db = ProgramDatabase(config, objective_schema=schema)
    seed = Program(id="root", code="x = 1", fitness=0.5, metrics={"score": 0.5},
                   evaluation={"is_valid": True})
    db.admit(seed)
    db.log(seed)
    return db, seed


def test_lifecycle_joins_native_history_and_failures_once(tmp_path):
    from libreevolve.population.program import Program

    db, seed = _seeded_database(tmp_path)
    for pid, error, mode, backend in [
        ("bad-diff", "no_diff_blocks", "diff", 0),
        ("syntax", "syntax_error", "full", 1),
        ("slow", "timeout", "diff", 1),
        ("crash", "subprocess_error", "full", 0),
        ("constraint", "constraint_violation", "full", 0),
        ("winner", None, "diff", 0),
    ]:
        score = -0.1 if error else 0.9
        child = Program(
            id=pid, parent_id=seed.id, lineage=[seed.id], generation=1,
            code="x = 2", fitness=score, metrics={"score": score},
            evaluation={"is_valid": not error, "error": error},
            metadata={"mutation_mode": mode, "backend_idx": backend,
                      "candidate_family": "rewrite" if mode == "full" else "local"},
        )
        admission = db.admit(child)
        if error:
            db.log_failure(child, seed, "private edit", error if pid == "bad-diff" else None, admission)
        db.log(child)

    run = tmp_path / "audit"
    report = build_proposal_lifecycle_report(run)
    assert report == build_proposal_lifecycle_report(run)
    assert report["schema"] == "libreevolve.proposal_lifecycle_report.v1"
    assert report["overall"]["proposals"] == 6
    for outcome in ("diff_invalid", "syntax_error", "timeout", "runtime", "invariant", "accepted"):
        assert report["overall"]["rates"][outcome] == 1 / 6
    assert report["by_candidate_family"]["local"]["rates"]["accepted"] == 1 / 3
    assert report["by_mutation_mode"]["full"]["rates"]["runtime"] == 1 / 3
    assert report["by_backend"]["0"]["rates"]["invariant"] == 1 / 4
    assert report["by_backend"]["1"]["rates"]["timeout"] == 1 / 2
    assert report["overall"]["distance_beyond_seed"]["measured"] == 5
    assert "private edit" not in json.dumps(report, allow_nan=False)


@pytest.mark.parametrize("attempts", [1, 2])
def test_lifecycle_counts_native_failed_mutation_once_per_proposal(tmp_path, attempts):
    from libreevolve.population.program import Program

    db, seed = _seeded_database(tmp_path)
    calls = [{"role": "mutation", "backend_idx": 0, "status": "error", "attempt_index": i}
             for i in range(attempts)]
    failed = Program(
        id="failed", parent_id=seed.id, lineage=[seed.id], generation=1,
        code=seed.code, fitness=0.0, evaluation={"is_valid": False, "error": "llm_mutation_failed"},
        metadata={"backend_idx": None, "llm_calls": calls, "llm_failure": {"llm_call": calls[-1]}},
    )
    # Like the loop, write only a failure record when generation raises.
    record = db.log_failure(failed, seed, "", "llm_mutation_failed")
    assert "backend_idx" not in record["llm"]
    winner = Program(
        id="winner", parent_id=seed.id, lineage=[seed.id], generation=1,
        code="x = 2", fitness=0.9, metrics={"score": 0.9},
        evaluation={"is_valid": True}, metadata={"backend_idx": 0},
    )
    db.admit(winner)
    db.log(winner)

    backends = build_proposal_lifecycle_report(tmp_path / "audit")["by_backend"]
    assert set(backends) == {"0"}
    assert backends["0"]["proposals"] == 2
    assert backends["0"]["rates"]["accepted"] == backends["0"]["rates"]["other"] == 0.5


def _stream(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


@pytest.mark.parametrize("span", [
    {},  # The last call may belong to a previous proposal.
    {"calls": [{"role": "feedback", "backend_idx": 0}]},
    {"calls": [{"role": "mutation", "backend_idx": 1}, {"role": "mutation", "backend_idx": 0}]},
    {"calls": [{"role": "mutation", "backend_idx": 0}, {"role": "mutation"}]},
    {"calls": [{"role": "mutation", "backend_idx": 0}], "calls_truncated": True},
    {"calls": [{"role": "mutation", "backend_idx": 0}], "call_count": 2},
])
def test_lifecycle_does_not_guess_failed_backend_from_last_call(tmp_path, span):
    _stream(tmp_path / "history.jsonl", [{"id": "root"}])
    _stream(tmp_path / "failure_history.jsonl", [
        {"program_id": "failed", "parent_id": "root", "diff_error": "llm_mutation_failed",
         "llm": {**span, "failure_call": {"role": "mutation", "backend_idx": 0, "status": "error"}}},
    ])
    backends = build_proposal_lifecycle_report(tmp_path)["by_backend"]
    assert set(backends) == {"unknown"}
    assert backends["unknown"]["proposals"] == 1


@pytest.mark.parametrize(("code", "outcome"), [
    ("candidate_runner_timeout", "timeout"),
    ("candidate_build_timeout", "timeout"),
    ("candidate_toolchain_probe_timeout", "timeout"),
    ("candidate_runner_run_failed", "runtime"),
])
def test_lifecycle_native_runner_failures(tmp_path, code: str, outcome: str) -> None:
    stage = {"name": "run", "passed": False, "stderr": "", "error": code}
    _stream(tmp_path / "history.jsonl", [
        {"id": "root"},
        {"id": "native", "parent_id": "root", "metadata": {"backend_idx": 0},
         "evaluation": {"is_valid": False, "stderr": "", "error": code, "stages": [stage]}},
        {"id": "stage-only", "parent_id": "root", "metadata": {"backend_idx": 1},
         "evaluation": {"is_valid": False, "stderr": "", "stages": [stage]}},
    ])
    _stream(tmp_path / "failure_history.jsonl", [
        {"program_id": "failure-only", "parent_id": "root", "error": code, "llm": {"backend_idx": 2}},
    ])
    report = build_proposal_lifecycle_report(tmp_path)
    assert report["overall"]["counts"][outcome] == 3
    assert report["overall"]["counts"]["other"] == 0
    for backend in ("0", "1", "2"):
        assert report["by_backend"][backend]["rates"][outcome] == 1


@pytest.mark.parametrize(("body", "reason", "outcome"), [
    ("raise RuntimeError('candidate failed')", "evaluate_raised", "runtime"),
    ("return {'score': 0.1}", "missing_declared_metrics", "other"),
    ("return [0.1, True]", "non_mapping_result", "other"),
])
def test_lifecycle_embedded_evaluate_failures(
    tmp_path: Path, body: str, reason: str, outcome: str,
) -> None:
    from libreevolve.core.evaluator import CascadeEvaluator
    from libreevolve.population.program import Program
    from libreevolve.problems.loader import Problem

    problem = Problem(
        name="audit", task_description="embedded evaluation fixture",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score", primary_bounds=(0.0, 1.0), initial_programs=[],
        problem_dir=tmp_path, validate_path=tmp_path / "validate.py",
    )
    stage = {"name": "candidate_eval", "mode": "embedded_evaluate"}
    code = f"def evaluate(eval_inputs):\n    {body}\n"
    result = CascadeEvaluator(problem, stages=[stage]).evaluate(code, None)
    assert result.error == "malformed_metrics"
    assert result.stderr == ""
    assert result.metadata["malformed_metrics"]["reason"] == reason

    db, seed = _seeded_database(tmp_path)
    child = Program(
        id="child", parent_id=seed.id, lineage=[seed.id], generation=1, code=code,
        fitness=result.fitness, metrics=result.metrics, evaluation=result.to_dict(),
        metadata={"backend_idx": 0, "mutation_mode": "full"},
    )
    db.log_failure(child, seed, code, None, db.admit(child))
    db.log(child)
    report = build_proposal_lifecycle_report(tmp_path / "audit")
    assert report["overall"]["proposals"] == 1
    assert report["overall"]["counts"][outcome] == 1
    assert report["by_backend"]["0"]["rates"][outcome] == 1
    assert "candidate failed" not in json.dumps(report)


def test_lifecycle_distances_use_root_not_parent_and_exclude_unmeasured(tmp_path):
    original = {"main.py": "a", "old.py": "b"}
    _stream(tmp_path / "history.jsonl", [
        {"id": "s", "files": original},
        {"id": "c", "parent_id": "s", "files": {"main.py": "c", "new.py": "d"},
         "metadata": {"archive_admission": {"admitted": True, "sampling_eligible": False}}},
        {"id": "revert", "parent_id": "c", "files": original, "evaluation": {"is_valid": True},
         "metadata": {"archive_admission": {"admitted": False, "reason": "not_improving_cell"}}},
        {"id": "orphan", "parent_id": "absent", "code": "x", "evaluation": {"error": "timeout"}},
    ])
    _stream(tmp_path / "failure_history.jsonl", [
        {"program_id": "bad-seed", "record_type": "seed"},
        {"program_id": "failed-call", "parent_id": "c", "diff_error": "llm_mutation_failed",
         "llm": {"calls": [{"role": "mutation", "backend_idx": 3}]}, "mutation_mode": "diff"},
        {"program_id": "excluded", "parent_id": "s", "error": "held_out_case", "mutation_mode": "full"},
    ])
    report = build_proposal_lifecycle_report(tmp_path)
    assert report["overall"]["proposals"] == 4
    family = report["by_candidate_family"]["seed:s"]
    assert family["distance_beyond_seed"] == {"measured": 2, "changed": 1, "mean_changed_files": 1.5}
    assert family["rates"]["accepted"] == family["rates"]["not_admitted"] == 1 / 3
    assert report["by_backend"]["3"]["rates"]["other"] == 1
    assert report["by_candidate_family"]["unknown"]["distance_beyond_seed"]["mean_changed_files"] is None
    assert "full" not in report["by_mutation_mode"]


def test_history_only_report_uses_embedded_failure_and_skips_held_out_rows(tmp_path):
    _stream(tmp_path / "history.jsonl", [
        {"id": "root", "code": "original"},
        {"id": "bad", "parent_id": "root", "code": "original",
         "metadata": {"failure_record": {"program_id": "bad", "diff_error": "no_diff_blocks"}}},
        {"id": "hidden", "parent_id": "root", "metadata": {"partition": "held_out"},
         "evaluation": {"error": "timeout"}},
        {"id": "crash", "parent_id": "root", "code": "changed",
         "evaluation": {"stderr": "ValueError: private detail"}},
    ])
    report = build_proposal_lifecycle_report(tmp_path)
    assert report["overall"]["proposals"] == 2
    assert report["overall"]["rates"]["diff_invalid"] == 0.5
    assert report["overall"]["rates"]["runtime"] == 0.5
    assert report["overall"]["distance_beyond_seed"]["mean_changed_files"] == 1
    assert "private detail" not in json.dumps(report)


@pytest.mark.parametrize("metadata", [
    {"backend_idx": True},
    {"failure_record": []},
    {"failure_record": {"llm": {"calls": [None]}}},
    {"failure_record": {"llm": {"calls": [{"role": "mutation", "backend_idx": False}]}}},
])
def test_lifecycle_malformed_metadata_rejected(tmp_path, metadata):
    _stream(tmp_path / "history.jsonl", [{"id": "c", "parent_id": "s", "metadata": metadata}])
    with pytest.raises(ValueError, match="invalid"):
        build_proposal_lifecycle_report(tmp_path)


def test_lifecycle_empty_and_inconsistent_streams(tmp_path):
    history = tmp_path / "history.jsonl"
    _stream(history, [{"id": "seed"}])
    assert build_proposal_lifecycle_report(tmp_path)["overall"]["rates"]["accepted"] is None
    child = {"id": "c", "parent_id": "seed", "metadata": {"archive_admission": {"admitted": True}}}
    _stream(history, [child, child])
    with pytest.raises(ValueError, match="duplicate history"):
        build_proposal_lifecycle_report(tmp_path)
    _stream(history, [child])
    failure = {"program_id": "c", "parent_id": "seed", "error": "timeout"}
    _stream(tmp_path / "failure_history.jsonl", [failure, failure])
    with pytest.raises(ValueError, match="duplicate failure"):
        build_proposal_lifecycle_report(tmp_path)
    _stream(tmp_path / "failure_history.jsonl", [failure])
    with pytest.raises(ValueError, match="conflicts"):
        build_proposal_lifecycle_report(tmp_path)
    history.write_bytes(b'{"id": "c"')
    with pytest.raises(ValueError, match="unterminated"):
        build_proposal_lifecycle_report(tmp_path)
