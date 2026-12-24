from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest

import libreevolve.core.loop as loop_module
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.config import Config
from libreevolve.core.evaluator import EvaluationResult, EvaluationStageResult
from libreevolve.core.loop import evolve
from libreevolve.population.dedup_cache import (
    CANONICALIZER_ID,
    DEDUP_CACHE_RECORD_SCHEMA,
    DuplicateWorkCache,
    DuplicateWorkCacheError,
    canonical_python_source,
    python_ast_sha256,
    workspace_fingerprint,
)
from libreevolve.problems.abstractions import workspace_sha256
from libreevolve.problems.loader import Problem

CONTRACT = "a" * 64
OTHER_CONTRACT = "b" * 64
REPO_ROOT = Path(__file__).resolve().parents[2]

FORMATTED = textwrap.dedent(
    '''
    def pack(items, capacity):
        """Greedy first-fit."""
        bins = []   # open bins
        for item in sorted(items, reverse=True):
            for b in bins:
                if sum(b) + item <= capacity:
                    b.append(item)
                    break
            else:
                bins.append([item])
        return bins
    '''
)
REFORMATTED = (
    "def pack(items,capacity,):\n"
    "    '''Greedy first-fit.'''\n"
    "\n"
    "    # different comment, spacing, quotes and parentheses\n"
    "    bins=[]\n"
    "    for item in (sorted(items, reverse=True)):\n"
    "        for b in bins:\n"
    "            if (sum(b)+item) <= capacity:\n"
    "                b.append(item); break\n"
    "        else:\n"
    "            bins.append([item,])\n"
    "    return (bins)\n"
)


def _result(score: float = 0.5, *, is_valid: bool = True) -> EvaluationResult:
    metrics = {"score": score, "bins": 3}
    return EvaluationResult(
        fitness=score,
        metrics=metrics,
        is_valid=is_valid,
        stages=[EvaluationStageResult("validate", is_valid, score, metrics, stdout="noise")],
        stdout="evaluator output",
        elapsed_sec=1.25,
        metadata={"validate_path": "validate.py"},
    )


def _workspace(code: str, **files: str) -> CandidateWorkspace:
    return CandidateWorkspace({"main.py": code, **files}, "main.py")


def _store(cache: DuplicateWorkCache, code: str, *, contract: str = CONTRACT, program_id: str = "p1", score: float = 0.5) -> bool:
    return cache.store(
        workspace_fingerprint(_workspace(code)),
        contract,
        _result(score),
        run_id="run-a",
        program_id=program_id,
        generation=1,
        candidate_type="generated",
    )


# -- canonicalization ------------------------------------------------------


def test_canonicalizer_strips_formatting_comments_and_whitespace():
    assert canonical_python_source(FORMATTED) == canonical_python_source(REFORMATTED)
    assert python_ast_sha256(FORMATTED) == python_ast_sha256(REFORMATTED)
    assert FORMATTED != REFORMATTED


@pytest.mark.parametrize(
    "changed",
    [
        FORMATTED.replace("<= capacity", "< capacity"),
        FORMATTED.replace("reverse=True", "reverse=False"),
        FORMATTED.replace("Greedy first-fit.", "Greedy best-fit."),
        FORMATTED.replace("bins = []", "bins = ()"),
        FORMATTED.replace("def pack(items, capacity)", "def pack(capacity, items)"),
    ],
)
def test_canonicalizer_preserves_semantic_structure(changed):
    assert changed != FORMATTED
    assert python_ast_sha256(changed) != python_ast_sha256(FORMATTED)


def test_canonicalizer_is_deterministic_and_namespaced():
    first = python_ast_sha256(FORMATTED)
    assert first == python_ast_sha256(FORMATTED)
    assert len(first) == 64
    assert CANONICALIZER_ID.startswith("python-ast-dump.v1:")
    assert f"{sys.version_info[0]}.{sys.version_info[1]}" in CANONICALIZER_ID


@pytest.mark.parametrize("source", ["def broken(:\n", "x = 1\x00\n", "(" * 200_000])
def test_unparsable_source_has_no_canonical_form(source):
    assert canonical_python_source(source) is None
    assert python_ast_sha256(source) is None


def test_canonicalizer_never_executes_candidate_code(tmp_path):
    sentinel = tmp_path / "executed.txt"
    source = (
        "import pathlib\n"
        f"pathlib.Path({str(sentinel)!r}).write_text('ran')\n"
        "raise SystemExit(3)\n"
    )
    assert canonical_python_source(source) is not None
    workspace_fingerprint(_workspace(source))
    assert not sentinel.exists()


def test_workspace_fingerprint_normalizes_python_and_keeps_other_files_exact():
    base = workspace_fingerprint(_workspace(FORMATTED, **{"data.txt": "a  b\n"}))
    reformatted = workspace_fingerprint(_workspace(REFORMATTED, **{"data.txt": "a  b\n"}))
    other_text = workspace_fingerprint(_workspace(FORMATTED, **{"data.txt": "a b\n"}))

    assert base.exact_sha256 == workspace_sha256(_workspace(FORMATTED, **{"data.txt": "a  b\n"}))
    assert base.exact_sha256 != reformatted.exact_sha256
    assert base.ast_sha256 == reformatted.ast_sha256
    assert base.ast_sha256 != other_text.ast_sha256
    assert base.normalized_python_files == ("main.py",)
    assert base.exact_files == ("data.txt",)


def test_unparsable_python_file_falls_back_to_exact_bytes():
    left = workspace_fingerprint(_workspace("def broken(:\n"))
    right = workspace_fingerprint(_workspace("def broken( :\n"))
    assert left.exact_files == ("main.py",)
    assert left.ast_sha256 != right.ast_sha256


def test_workspace_fingerprint_depends_on_primary_file():
    files = {"a.py": "x = 1\n", "b.py": "y = 2\n"}
    first = workspace_fingerprint(CandidateWorkspace(files, "a.py"))
    second = workspace_fingerprint(CandidateWorkspace(files, "b.py"))
    assert first.ast_sha256 != second.ast_sha256


# -- storage and replay ----------------------------------------------------


def test_cache_hit_replays_deterministic_metrics_across_instances(tmp_path):
    path = tmp_path / "cache" / "dedup.jsonl"
    assert _store(DuplicateWorkCache(path), FORMATTED)

    later_run = DuplicateWorkCache(path)
    hit = later_run.lookup(workspace_fingerprint(_workspace(FORMATTED)), CONTRACT)
    assert hit is not None and hit.match == "exact"
    replayed = hit.replay_result()
    assert replayed.fitness == 0.5
    assert replayed.metrics == {"score": 0.5, "bins": 3}
    assert replayed.is_valid is True
    assert [(s.name, s.passed, s.score) for s in replayed.stages] == [("validate", True, 0.5)]
    assert replayed.elapsed_sec == 0.0
    assert replayed.stdout == "" and replayed.stages[0].stdout == ""
    assert hit.source_program_id == "p1"
    assert later_run.stats["hits"] == 1


def test_evaluator_contract_change_invalidates_entries(tmp_path):
    cache = DuplicateWorkCache(tmp_path / "dedup.jsonl", replay_match="ast")
    _store(cache, FORMATTED)
    fingerprint = workspace_fingerprint(_workspace(FORMATTED))
    assert cache.lookup(fingerprint, OTHER_CONTRACT) is None
    assert cache.observe(fingerprint, OTHER_CONTRACT).seen_in_cache is None
    assert cache.lookup(fingerprint, CONTRACT) is not None


def test_ast_duplicates_replay_only_when_opted_in(tmp_path):
    path = tmp_path / "dedup.jsonl"
    _store(DuplicateWorkCache(path), FORMATTED)
    reformatted = workspace_fingerprint(_workspace(REFORMATTED))

    assert DuplicateWorkCache(path).lookup(reformatted, CONTRACT) is None
    hit = DuplicateWorkCache(path, replay_match="ast").lookup(reformatted, CONTRACT)
    assert hit is not None and hit.match == "ast"
    assert hit.replay_result().metrics["score"] == 0.5


def test_invalid_results_and_repeats_are_not_stored(tmp_path):
    path = tmp_path / "dedup.jsonl"
    cache = DuplicateWorkCache(path)
    fingerprint = workspace_fingerprint(_workspace("x = 1\n"))
    assert not cache.store(fingerprint, CONTRACT, _result(-1.0, is_valid=False), run_id="r", program_id="p", generation=1, candidate_type="generated")
    assert not path.exists()
    assert _store(cache, "x = 2\n")
    assert not _store(cache, "x = 2\n")
    assert not _store(DuplicateWorkCache(path), "x = 2\n")
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1


def test_cache_records_are_strict_and_omit_evaluator_output(tmp_path):
    path = tmp_path / "dedup.jsonl"
    _store(DuplicateWorkCache(path), FORMATTED)
    raw = path.read_bytes()
    # One complete record, terminated by the platform newline that the shared
    # strict JSONL storage writes (LF on POSIX, CRLF on Windows).
    newline = os.linesep.encode("ascii")
    assert raw.endswith(newline)
    lines = raw.splitlines()
    assert len(lines) == 1
    assert raw == lines[0] + newline
    record = json.loads(lines[0])
    assert record["schema"] == DEDUP_CACHE_RECORD_SCHEMA
    assert record["evaluator_contract_sha256"] == CONTRACT
    assert record["canonicalizer"] == CANONICALIZER_ID
    assert "evaluator output" not in raw.decode("utf-8")
    assert "noise" not in raw.decode("utf-8")


def test_cache_is_bounded_and_compacts_to_newest_entries(tmp_path):
    path = tmp_path / "dedup.jsonl"
    cache = DuplicateWorkCache(path, max_entries=3)
    for index in range(7):
        assert _store(cache, f"x = {index}\n", program_id=f"p{index}", score=index / 10)

    lines = path.read_text(encoding="utf-8").splitlines()
    assert cache.stats["compactions"] == 1
    assert len(lines) == 3
    assert [json.loads(line)["source"]["program_id"] for line in lines] == ["p4", "p5", "p6"]
    fresh = DuplicateWorkCache(path, max_entries=3)
    assert len(fresh) == 3
    assert fresh.lookup(workspace_fingerprint(_workspace("x = 0\n")), CONTRACT) is None
    assert fresh.lookup(workspace_fingerprint(_workspace("x = 6\n")), CONTRACT) is not None


def test_reader_indexes_only_newest_entries_without_rewriting(tmp_path):
    path = tmp_path / "dedup.jsonl"
    writer = DuplicateWorkCache(path, max_entries=10)
    for index in range(4):
        _store(writer, f"x = {index}\n", program_id=f"p{index}")
    reader = DuplicateWorkCache(path, max_entries=2)
    assert len(reader) == 2
    assert len(path.read_text(encoding="utf-8").splitlines()) == 4


def test_refresh_sees_entries_written_by_another_instance(tmp_path):
    path = tmp_path / "dedup.jsonl"
    reader = DuplicateWorkCache(path)
    fingerprint = workspace_fingerprint(_workspace("x = 9\n"))
    assert reader.lookup(fingerprint, CONTRACT) is None
    _store(DuplicateWorkCache(path), "x = 9\n")
    assert reader.lookup(fingerprint, CONTRACT) is not None


def test_torn_final_record_is_repaired_and_malformed_records_fail(tmp_path):
    path = tmp_path / "dedup.jsonl"
    _store(DuplicateWorkCache(path), "x = 1\n")
    with path.open("ab") as handle:
        handle.write(b'{"schema": "torn')
    assert len(DuplicateWorkCache(path)) == 1
    assert path.read_bytes().endswith(b"\n")
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1
    quarantine = path.with_name("dedup_invalid.jsonl")
    assert "jsonl_torn_final_record_repaired" in quarantine.read_text(encoding="utf-8")

    record = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    record["cache_key_sha256"] = "c" * 64
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    with pytest.raises(DuplicateWorkCacheError, match="cache_key_sha256 does not match"):
        len(DuplicateWorkCache(path))


def test_concurrent_processes_append_whole_records(tmp_path):
    path = tmp_path / "dedup.jsonl"
    script = textwrap.dedent(
        """
        import sys
        from libreevolve.core.candidate import CandidateWorkspace
        from libreevolve.core.evaluator import EvaluationResult
        from libreevolve.population.dedup_cache import DuplicateWorkCache, workspace_fingerprint
        path, worker = sys.argv[1], int(sys.argv[2])
        cache = DuplicateWorkCache(path, max_entries=1000)
        for index in range(15):
            workspace = CandidateWorkspace({"main.py": f"x = {worker * 100 + index}\\n"}, "main.py")
            result = EvaluationResult(fitness=0.1, metrics={"score": 0.1}, is_valid=True)
            cache.store(workspace_fingerprint(workspace), "a" * 64, result,
                        run_id=f"run-{worker}", program_id=f"p{worker}-{index}",
                        generation=1, candidate_type="generated")
        """
    )
    env_path = str(REPO_ROOT)
    workers = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(path), str(worker)],
            cwd=tmp_path,
            env={**_inherited_env(), "PYTHONPATH": env_path},
        )
        for worker in range(3)
    ]
    assert [worker.wait(timeout=120) for worker in workers] == [0, 0, 0]
    cache = DuplicateWorkCache(path, max_entries=1000)
    assert len(cache) == 45


def _inherited_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}


# -- duplicate observations and lazy penalties -----------------------------


def test_repeated_generation_triggers_lazy_duplicate_penalty(tmp_path):
    cache = DuplicateWorkCache(tmp_path / "dedup.jsonl", lazy_duplicate_penalty=0.25)
    first = cache.observe(workspace_fingerprint(_workspace(FORMATTED)), CONTRACT)
    exact = cache.observe(workspace_fingerprint(_workspace(FORMATTED)), CONTRACT)
    ast_only = cache.observe(workspace_fingerprint(_workspace(REFORMATTED)), CONTRACT)
    novel = cache.observe(workspace_fingerprint(_workspace("x = 1\n")), CONTRACT)

    assert (first.match, first.applied_penalty, first.penalize(0.75)) == (None, 0.0, 0.75)
    assert (exact.match, exact.prior_exact_in_run, exact.penalize(0.75)) == ("exact", 1, 0.5)
    assert (ast_only.match, ast_only.prior_ast_in_run, ast_only.prior_exact_in_run) == ("ast", 2, 0)
    assert ast_only.penalize(0.1, floor=0.0) == 0.0
    assert not novel.is_duplicate
    record = exact.to_record()
    assert record["is_duplicate"] is True and record["applied_penalty"] == 0.25


def test_duplicates_from_earlier_runs_count_as_repeats(tmp_path):
    path = tmp_path / "dedup.jsonl"
    _store(DuplicateWorkCache(path), FORMATTED)
    later = DuplicateWorkCache(path, lazy_duplicate_penalty=0.1)
    exact = later.observe(workspace_fingerprint(_workspace(FORMATTED)), CONTRACT)
    ast_only = DuplicateWorkCache(path, lazy_duplicate_penalty=0.1).observe(
        workspace_fingerprint(_workspace(REFORMATTED)), CONTRACT
    )
    assert exact.seen_in_cache == "exact" and exact.prior_exact_in_run == 0
    assert ast_only.seen_in_cache == "ast" and ast_only.applied_penalty == 0.1


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_entries": 0},
        {"max_entries": True},
        {"replay_match": "fuzzy"},
        {"lazy_duplicate_penalty": -0.1},
        {"lazy_duplicate_penalty": float("nan")},
    ],
)
def test_cache_rejects_invalid_configuration(tmp_path, kwargs):
    with pytest.raises(DuplicateWorkCacheError):
        DuplicateWorkCache(tmp_path / "dedup.jsonl", **kwargs)


def test_lookup_rejects_malformed_contract_hash(tmp_path):
    cache = DuplicateWorkCache(tmp_path / "dedup.jsonl")
    with pytest.raises(DuplicateWorkCacheError):
        cache.lookup(workspace_fingerprint(_workspace("x = 1\n")), "not-a-digest")


# -- evolve() integration --------------------------------------------------


DIFF = "<<<SEARCH\nx=1\n===\nx=2\n>>>REPLACE"


class _FakeLLM:
    def __init__(self):
        self.call_history: list[dict] = []
        self.last_call = None
        self._sink = None
        self.namespace = "fake"
        self.rewards: list[float] = []

    @property
    def call_history_retention(self):
        return {"total_records": len(self.call_history), "dropped_records": 0}

    def set_call_record_sink(self, sink):
        self._sink = sink

    def set_call_id_namespace(self, namespace):
        self.namespace = namespace

    def generate(self, prompt, role="mutation"):
        sequence = len(self.call_history) + 1
        call = {
            "id": f"{self.namespace}:call:{sequence}",
            "sequence_id": sequence,
            "role": role,
            "backend_idx": 0,
            "status": "ok",
            "prompt_chars": len(prompt),
            "output_chars": len(DIFF),
        }
        self.call_history.append(call)
        self.last_call = call
        if self._sink is not None:
            self._sink(call)
        return DIFF, 0

    def record_reward(self, idx, reward, call_id=None):
        self.rewards.append(reward)
        return {"record_type": "reward", "call_id": call_id, "backend_idx": idx,
                "reward": reward, "reward_raw": reward, "rewarded": True}


def _problem(tmp_path: Path, validator_suffix: str = "") -> Problem:
    problem_dir = tmp_path / "problem"
    problem_dir.mkdir(parents=True, exist_ok=True)
    (problem_dir / "validate.py").write_text(
        "def evaluate(code):\n"
        "    score = 1.0 if 'x=2' in code else 0.25\n"
        "    return {'score': score, 'is_valid': True}\n" + validator_suffix,
        encoding="utf-8",
    )
    return Problem(
        name="dedup",
        task_description="Improve x.",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=problem_dir / "validate.py",
        initial_programs=["x=1\n"],
        problem_dir=problem_dir,
    )


def _run(tmp_path: Path, problem: Problem, name: str, cache: DuplicateWorkCache):
    config = Config(
        max_generations=1,
        mutation_mode="diff",
        log_dir=str(tmp_path / "runs"),
        problem_name=name,
    )
    llm = _FakeLLM()
    real_evaluate = loop_module.CascadeEvaluator.evaluate
    evaluated: list[str] = []

    def counting_evaluate(self, workspace, *args, **kwargs):
        evaluated.append(workspace.code)
        return real_evaluate(self, workspace, *args, **kwargs)

    with (
        patch.object(loop_module, "build_llm", return_value=llm),
        patch.object(loop_module.CascadeEvaluator, "evaluate", counting_evaluate),
    ):
        evolve(problem, config, duplicate_cache=cache)
    run_dir = tmp_path / "runs" / name
    history = [
        json.loads(line)
        for line in (run_dir / "history.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    return run_dir, history, evaluated, llm


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_evolve_replays_cross_run_duplicates_and_penalizes_rewards(tmp_path):
    problem = _problem(tmp_path)
    cache_path = tmp_path / "shared" / "dedup.jsonl"

    _, first_history, first_evaluated, first_llm = _run(
        tmp_path, problem, "first", DuplicateWorkCache(cache_path, lazy_duplicate_penalty=0.25)
    )
    assert first_evaluated == ["x=1\n", "x=2\n"]
    assert first_history[1]["metadata"]["duplicate_work"]["is_duplicate"] is False
    assert first_llm.rewards == [0.75]
    assert len(_rows(cache_path)) == 2

    run_dir, history, evaluated, llm = _run(
        tmp_path, problem, "second", DuplicateWorkCache(cache_path, lazy_duplicate_penalty=0.25)
    )
    candidate = history[1]
    cache_meta = candidate["metadata"]["evaluation_cache"]
    duplicate = candidate["metadata"]["duplicate_work"]

    assert evaluated == ["x=1\n"]
    assert candidate["fitness"] == 1.0
    assert cache_meta["cache_hit"] is True
    assert cache_meta["cache_scope"] == "durable_duplicate_work"
    assert cache_meta["source_candidate_type"] == "generated"
    assert isinstance(cache_meta["source_run_id"], str) and cache_meta["source_run_id"]
    assert cache_meta["source_program_id"] == first_history[1]["id"]
    assert duplicate["seen_in_cache"] == "exact" and duplicate["applied_penalty"] == 0.25
    assert candidate["metadata"]["backend_reward"]["reward_before_duplicate_penalty"] == 0.75
    assert llm.rewards == [0.5]

    prompt_scores = [row for row in _rows(run_dir / "prompt_history.jsonl") if row["event"] == "score"]
    assert prompt_scores[-1]["program"]["metadata"]["last_duplicate_penalty"] == 0.25
    runtime = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))["runtime"]
    assert runtime["status"] == "completed"
    assert runtime["consumed"]["candidate_evaluations"] == 0
    kinds = [row["kind"] for row in _rows(run_dir / "controller_budget_events.jsonl")]
    assert "candidate_evaluation_cache_hit" in kinds
    assert runtime["run_artifact_bundle_report"]["validation"]["ok"] is True


def test_evolve_reevaluates_when_evaluator_contract_changes(tmp_path):
    cache_path = tmp_path / "shared" / "dedup.jsonl"
    _run(tmp_path, _problem(tmp_path), "first", DuplicateWorkCache(cache_path))
    changed = _problem(tmp_path, validator_suffix="# evaluator revised\n")

    _, history, evaluated, _ = _run(tmp_path, changed, "second", DuplicateWorkCache(cache_path))

    assert evaluated == ["x=1\n", "x=2\n"]
    assert history[1]["metadata"]["evaluation_cache"]["cache_hit"] is False
    assert history[1]["metadata"]["duplicate_work"]["seen_in_cache"] is None
    assert len(_rows(cache_path)) == 4


def test_evolve_reevaluates_when_stored_validator_boundary_differs(tmp_path):
    problem = _problem(tmp_path)
    cache_path = tmp_path / "shared" / "dedup.jsonl"
    _run(tmp_path, problem, "first", DuplicateWorkCache(cache_path))
    rows = _rows(cache_path)
    for row in rows:
        assert isinstance(row["result"]["validator_boundary"], dict)
        row["result"]["validator_boundary"] = {"policy": "some_other_boundary"}
    cache_path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    _, history, evaluated, _ = _run(tmp_path, problem, "second", DuplicateWorkCache(cache_path))

    assert evaluated == ["x=1\n", "x=2\n"]
    assert history[1]["metadata"]["evaluation_cache"]["cache_hit"] is False
    assert history[1]["metadata"]["duplicate_work"]["seen_in_cache"] == "exact"


def test_evolve_rejects_wrong_duplicate_cache_type(tmp_path):
    config = Config(max_generations=0, log_dir=str(tmp_path / "runs"), problem_name="bad")
    with pytest.raises(TypeError, match="duplicate_cache"):
        evolve(_problem(tmp_path), config, duplicate_cache=object())
