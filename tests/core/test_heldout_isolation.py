"""Held-out cases stay out of workspaces, prompts, stopping and selection (#275).

Everything here is offline: synthetic local fixtures, local subprocesses and a
scripted fake LLM. No model request is made.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

import libreevolve.core.loop as loop_module
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.config import Config
from libreevolve.core.evaluator import (
    CASCADE_EXIT_INTEGRITY_VIOLATION,
    CascadeEvaluator,
    cascade_exit_category,
)
from libreevolve.core.evidence_partition import (
    HELD_OUT_DIRNAME,
    HeldOutIsolationError,
    discover_held_out_partition,
    held_out_metric_names,
    is_held_out_metric_name,
    require_public_metric_schema,
    require_public_metrics,
)
from libreevolve.core.loop import evolve
from libreevolve.core.prompt import PromptSampler
from libreevolve.core.prompt_guards import HoldoutLeakGuard, PromptLeakError
from libreevolve.core.reference_verifier import pin_reference_bundle
from libreevolve.population.program import Program
from libreevolve.problems.loader import Problem, load_problem

HELD_OUT_A = '{"case": "synthetic-held-out-a", "expected": [1, 4, 9, 49]}\n'
HELD_OUT_B = '{"case": "synthetic-held-out-b", "expected": [2, 4, 6, 14]}\n'
DIFF = "<<<SEARCH\nx=1\n===\nx=2\n>>>REPLACE"

# Public-only validator: the score depends on the code and nothing else.
PUBLIC_VALIDATOR = (
    "def evaluate(code):\n"
    "    return {'score': 1.0 if 'x=2' in code else 0.25, 'is_valid': True}\n"
)
# A validator that tries to hand a held-out result to the search loop. The
# evaluate_io contract already rejects the undeclared key.
LEAKING_VALIDATOR = (
    "def evaluate(code):\n"
    "    improved = 'x=2' in code\n"
    "    metrics = {'score': 0.5 if improved else 0.25, 'is_valid': True}\n"
    "    if improved:\n"
    "        metrics['held_out_score'] = 1.0\n"
    "    return metrics\n"
)

VERIFIER_SRC = '''\
import json, os

def _fixture(root):
    with open(os.path.join(root, "fixtures", "cases.json"), encoding="utf-8") as handle:
        return json.load(handle)

def reference_cases(root):
    return [1, 2, 3, 7]

def reference_score(root, cases, outputs):
    expected = _fixture(root)["expected"]
    correct = sum(1 for out, exp in zip(outputs, expected) if out == exp)
    return {"is_valid": correct == len(expected), "score": correct / len(expected)}
'''


def _write_problem(
    root: Path,
    *,
    validator: str = PUBLIC_VALIDATOR,
    held_out: str | None = HELD_OUT_A,
    metric: str = "score",
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "task_description.txt").write_text("A fictional scalar task", encoding="utf-8")
    (root / "metrics.yaml").write_text(
        yaml.safe_dump(
            {"metrics": [{"name": metric, "direction": "maximize", "bounds": [0.0, 1.0]}]}
        ),
        encoding="utf-8",
    )
    (root / "validate.py").write_text(validator, encoding="utf-8")
    (root / "initial_programs").mkdir(exist_ok=True)
    (root / "initial_programs" / "seed.py").write_text("x=1\n", encoding="utf-8")
    if held_out is not None:
        (root / HELD_OUT_DIRNAME).mkdir(exist_ok=True)
        (root / HELD_OUT_DIRNAME / "cases.json").write_bytes(held_out.encode("utf-8"))
    return root


def _workspace(source: str = "x=2\n") -> CandidateWorkspace:
    return CandidateWorkspace(files={"main.py": source}, primary_file="main.py")


# --- metric labels ------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    ["held_out_score", "HoldOut-Accuracy", "test.heldout", "holdoutScore", "HELDOUT", "heldOutLoss"],
)
def test_held_out_metric_labels_are_recognized(name):
    assert is_held_out_metric_name(name) is True


@pytest.mark.parametrize(
    "name", ["score", "threshold_out", "thresholdOut", "household", "hold", "out_held", 3, None]
)
def test_public_metric_names_are_not_held_out(name):
    assert is_held_out_metric_name(name) is False


def test_metric_guards_are_no_ops_without_a_partition():
    metrics = {"score": 1.0, "held_out_score": 0.9}
    require_public_metrics(None, metrics, label="stage")
    require_public_metric_schema(None, ["held_out_score"])
    assert held_out_metric_names(metrics) == ("held_out_score",)
    assert held_out_metric_names(None) == ()


def test_metric_leak_error_names_a_count_not_the_metric(tmp_path):
    partition = discover_held_out_partition(_write_problem(tmp_path / "p"))
    with pytest.raises(HeldOutIsolationError) as info:
        require_public_metrics(
            partition, {"score": 1.0, "holdout_synthetic_secret_41": 1.0}, label="stage 'v'"
        )
    assert info.value.reason == "held_out_metric_leak"
    assert "synthetic_secret" not in str(info.value)
    assert "1 held-out-labeled metric" in str(info.value)


# --- evaluator: held-out results never reach stopping or admission -------------


def test_declared_held_out_metric_fails_closed_at_evaluator_construction(tmp_path):
    problem = load_problem(_write_problem(tmp_path / "p", metric="holdout_accuracy"))
    with pytest.raises(HeldOutIsolationError) as info:
        CascadeEvaluator(problem)
    assert info.value.reason == "held_out_metric_declared"


def test_declared_held_out_metric_is_unchanged_without_a_partition(tmp_path):
    problem = load_problem(
        _write_problem(tmp_path / "p", metric="holdout_accuracy", held_out=None)
    )
    CascadeEvaluator(problem)  # defaults stay as they were


def _forge_held_out_metric(monkeypatch):
    """Make every attempt for the improved candidate report a held-out metric.

    The forgery sits beneath the evaluator's attempt guard and after the
    evaluate_io contract, standing in for any path that could attach one. The
    held-out value would make the child look best and clear every threshold.
    """
    original = CascadeEvaluator._run_subprocess

    def forged(self, workspace, *args, **kwargs):
        result = original(self, workspace, *args, **kwargs)
        if "x=2" in workspace.files.get(workspace.primary_file, ""):
            result.metrics = {**result.metrics, "held_out_score": 1.0}
            for stage in result.stages:
                stage.metrics = {**stage.metrics, "held_out_score": 1.0}
            result.stdout = "synthetic-held-out-a"
            result.metadata = {**result.metadata, "leaked": "synthetic-held-out-a"}
        return result

    monkeypatch.setattr(CascadeEvaluator, "_run_subprocess", forged)


def test_validator_reported_held_out_metric_is_rejected(tmp_path):
    problem = load_problem(_write_problem(tmp_path / "p", validator=LEAKING_VALIDATOR))
    result = CascadeEvaluator(problem).evaluate(_workspace(), None)
    assert result.is_valid is False
    assert "held_out_score" not in result.metrics


def test_reported_held_out_metric_fails_closed_and_drops_the_result(tmp_path, monkeypatch):
    _forge_held_out_metric(monkeypatch)
    problem = load_problem(_write_problem(tmp_path / "p"))
    result = CascadeEvaluator(problem).evaluate(_workspace(), None)

    assert result.is_valid is False
    assert result.error == "held_out_isolation_violation"
    assert result.metadata["held_out_isolation"]["reason"] == "held_out_metric_leak"
    assert "held_out_score" not in result.metrics
    assert result.fitness == -0.2
    assert all("held_out_score" not in stage.metrics for stage in result.stages)
    # Nothing from the offending attempt is retained.
    serialized = json.dumps(
        {"stdout": result.stdout, "stderr": result.stderr, "metadata": result.metadata},
        default=str,
    )
    assert "synthetic-held-out-a" not in serialized
    assert "held_out_score" not in serialized
    assert cascade_exit_category(result.error, is_valid=False) == CASCADE_EXIT_INTEGRITY_VIOLATION


def test_public_result_still_passes_with_a_partition(tmp_path, monkeypatch):
    _forge_held_out_metric(monkeypatch)
    problem = load_problem(_write_problem(tmp_path / "p"))
    result = CascadeEvaluator(problem).evaluate(_workspace("x=1\n"), None)
    assert result.is_valid is True
    assert result.metrics["score"] == 0.25


def test_reported_held_out_metric_is_unchanged_without_a_partition(tmp_path, monkeypatch):
    _forge_held_out_metric(monkeypatch)
    problem = load_problem(_write_problem(tmp_path / "p", held_out=None))
    result = CascadeEvaluator(problem).evaluate(_workspace(), None)
    assert result.is_valid is True
    assert result.metrics["held_out_score"] == 1.0


@pytest.mark.parametrize(
    "stage",
    [
        # The held-out value would clear this threshold; the public score does not.
        {"name": "screen", "min_score": 0.9},
        {"name": "screen", "metric_thresholds": {"score": {"min": 0.4}}},
        {"name": "screen", "samples": 3, "seeds": [1, 2, 3]},
        {"name": "screen", "samples": 2, "sample_workers": 2, "retries": 1},
    ],
)
def test_held_out_metric_never_reaches_stage_thresholds_or_sampling(
    tmp_path, monkeypatch, stage
):
    _forge_held_out_metric(monkeypatch)
    problem = load_problem(_write_problem(tmp_path / "p"))
    result = CascadeEvaluator(problem, stages=[stage]).evaluate(_workspace(), None)

    assert result.is_valid is False
    assert "held_out_score" not in result.metrics
    assert "held_out_score" not in json.dumps(result.metadata, default=str)
    assert "synthetic-held-out-a" not in json.dumps(result.metadata, default=str)
    assert result.metadata["cascade_exit"]["category"] == CASCADE_EXIT_INTEGRITY_VIOLATION


def test_embedded_evaluate_held_out_metric_fails_closed(tmp_path, monkeypatch):
    original = CascadeEvaluator._run_embedded_evaluate_subprocess

    def forged(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        result.metrics = {**result.metrics, "HoldOutScore": 1.0}
        return result

    monkeypatch.setattr(CascadeEvaluator, "_run_embedded_evaluate_subprocess", forged)
    problem = load_problem(_write_problem(tmp_path / "p"))
    source = "def evaluate(eval_inputs):\n    return {'score': 0.5, 'is_valid': True}\n"
    stage = {"name": "candidate_eval", "mode": "embedded_evaluate"}
    result = CascadeEvaluator(problem, stages=[stage]).evaluate(_workspace(source), None)
    assert result.is_valid is False
    assert result.error == "held_out_isolation_violation"
    assert "HoldOutScore" not in result.metrics


def test_held_out_bytes_do_not_change_search_time_evaluation(tmp_path):
    """Different held-out contents give the same search signal; only the
    independent reference verifier, run outside the cascade, sees them."""
    outcomes = []
    for name, held in (("a", HELD_OUT_A), ("b", HELD_OUT_B)):
        problem = load_problem(_write_problem(tmp_path / name, held_out=held))
        result = CascadeEvaluator(problem).evaluate(_workspace("x=2\n"), None)
        outcomes.append(
            (result.fitness, result.metrics, result.is_valid, result.error,
             [(s.name, s.passed, s.score) for s in result.stages])
        )
    assert outcomes[0] == outcomes[1]


# --- prompts -------------------------------------------------------------------


def _program(metrics: dict) -> Program:
    return Program(
        id="p-1",
        code="x=1\n",
        fitness=0.5,
        metrics=metrics,
        generation=0,
        parent_id=None,
    )


def test_prompt_with_held_out_program_metric_fails_closed(tmp_path):
    root = _write_problem(tmp_path / "p")
    problem = load_problem(root)
    guard = HoldoutLeakGuard.from_partition(problem.held_out)
    sampler = PromptSampler(holdout_guard=guard)
    parent = _program({"score": 0.5, "is_valid": True, "heldout_case_7_target_41": 1.0})

    with pytest.raises(PromptLeakError) as info:
        sampler.build(parent, [], problem, "")
    record = info.value.to_record()
    assert record["reasons"] == ["holdout_label_leak"]
    assert record["findings"][0]["location"] == "program_metrics"
    assert "case_7" not in json.dumps(record) + str(info.value)
    assert sampler.last_metadata == {} or "prompt_sha256" not in sampler.last_metadata


def test_prompt_with_held_out_inspiration_metric_fails_closed(tmp_path):
    problem = load_problem(_write_problem(tmp_path / "p"))
    sampler = PromptSampler(holdout_guard=HoldoutLeakGuard.from_partition(problem.held_out))
    parent = _program({"score": 0.5, "is_valid": True})
    inspiration = _program({"score": 0.7, "is_valid": True, "holdout_score": 0.9})
    inspiration.id = "p-2"
    with pytest.raises(PromptLeakError):
        sampler.build(parent, [inspiration], problem, "")


def test_prompt_without_guard_is_unchanged(tmp_path):
    problem = load_problem(_write_problem(tmp_path / "p", held_out=None))
    parent = _program({"score": 0.5, "is_valid": True, "holdout_score": 0.9})
    rendered = PromptSampler().build(parent, [], problem, "")
    assert "holdout_score" in rendered or "score" in rendered


def test_public_prompt_passes_the_guard(tmp_path):
    problem = load_problem(_write_problem(tmp_path / "p"))
    sampler = PromptSampler(holdout_guard=HoldoutLeakGuard.from_partition(problem.held_out))
    rendered = sampler.build(_program({"score": 0.5, "is_valid": True}), [], problem, "")
    assert "synthetic-held-out" not in rendered
    assert sampler.last_metadata["prompt_guard"]["action"] == "allowed"


# --- the search loop: stopping, selection and archive admission ----------------


class _FakeLLM:
    def __init__(self):
        self.call_history: list[dict] = []
        self.last_call = None
        self._sink = None
        self._lock = threading.Lock()
        self.namespace = "fake"
        self.prompts: list[str] = []

    @property
    def call_history_retention(self):
        return {"total_records": len(self.call_history), "dropped_records": 0}

    def set_call_record_sink(self, sink):
        self._sink = sink

    def set_call_id_namespace(self, namespace):
        self.namespace = namespace

    def generate(self, prompt, role="mutation"):
        self.prompts.append(prompt)
        with self._lock:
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
        return {
            "record_type": "reward",
            "call_id": call_id,
            "backend_idx": idx,
            "reward": reward,
            "reward_raw": reward,
            "rewarded": True,
        }


def _rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _run(tmp_path: Path, name: str, problem_root: Path, generations: int = 2):
    problem = load_problem(problem_root)
    config = Config(
        max_generations=generations,
        mutation_mode="diff",
        log_dir=str(tmp_path / "runs"),
        problem_name=name,
    )
    llm = _FakeLLM()
    with patch.object(loop_module, "build_llm", return_value=llm):
        best = evolve(problem, config)
    run_dir = tmp_path / "runs" / name
    return best, run_dir, llm


def _search_trace(run_dir: Path) -> dict:
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    runtime = manifest["runtime"]
    return {
        "history": [
            (row.get("generation"), row.get("fitness"), row.get("metrics"))
            for row in _rows(run_dir / "history.jsonl")
        ],
        "archive": [
            (row.get("event"), row.get("decision"), row.get("reason"))
            for row in _rows(run_dir / "archive_events.jsonl")
        ],
        "stop": runtime.get("stop_reason"),
        # Timings vary from run to run; every count must match.
        "consumed": {
            key: value
            for key, value in (runtime.get("consumed") or {}).items()
            if "seconds" not in key
        },
    }


def test_held_out_contents_never_change_stopping_selection_or_admission(tmp_path):
    """Two runs that differ only in held-out bytes make identical decisions;
    the held-out verdict, computed afterwards by the independent reference
    verifier, differs."""
    traces, bests, prompts = [], [], []
    # One problem directory, so path-derived provenance hashes match; only the
    # held-out bytes change between the runs.
    root = tmp_path / "problem"
    for name, held in (("a", HELD_OUT_A), ("b", HELD_OUT_B)):
        _write_problem(root, held_out=held)
        best, run_dir, llm = _run(tmp_path, name, root)
        traces.append(_search_trace(run_dir))
        bests.append((best.fitness, best.code, best.metrics))
        prompts.append(llm.prompts)
        assert all("synthetic-held-out" not in prompt for prompt in llm.prompts)
    assert traces[0] == traces[1]
    assert bests[0] == bests[1]
    assert prompts[0] == prompts[1]

    # The held-out evaluation happens outside the search, through the
    # hash-pinned reference bundle (a trusted copy kept outside the problem).
    verdicts = []
    for name, held in (("a", HELD_OUT_A), ("b", HELD_OUT_B)):
        bundle = tmp_path / f"reference-{name}"
        (bundle / "fixtures").mkdir(parents=True)
        (bundle / "verify.py").write_text(VERIFIER_SRC, encoding="utf-8")
        (bundle / "fixtures" / "cases.json").write_bytes(held.encode("utf-8"))
        problem = load_problem(_write_problem(root, held_out=held))
        honest = CandidateWorkspace(
            files={"main.py": "def solve(x):\n    return x * x\n"}, primary_file="main.py"
        )
        verdicts.append(
            CascadeEvaluator(problem).verify_with_reference(honest, pin_reference_bundle(bundle))
        )
    assert [v.score for v in verdicts] == [1.0, 0.25]


def test_reported_held_out_metric_never_wins_selection_or_admission(tmp_path, monkeypatch):
    _forge_held_out_metric(monkeypatch)
    root = _write_problem(tmp_path / "problem")
    best, run_dir, llm = _run(tmp_path, "leak", root, generations=1)

    assert "held_out_score" not in best.metrics
    assert best.code.strip() == "x=1"  # the improved child was never admitted
    for path in run_dir.rglob("*.jsonl"):
        text = path.read_text(encoding="utf-8")
        assert "held_out_score" not in text, path.name
        assert "synthetic-held-out" not in text, path.name
    assert all("held_out_score" not in prompt for prompt in llm.prompts)


def test_reported_metric_without_partition_keeps_default_behaviour(tmp_path, monkeypatch):
    _forge_held_out_metric(monkeypatch)
    root = _write_problem(tmp_path / "problem", held_out=None)
    best, _, _ = _run(tmp_path, "default", root, generations=1)
    assert best.metrics.get("held_out_score") == 1.0


def test_empty_held_out_partition_still_fails_closed(tmp_path, monkeypatch):
    """An empty ``held_out/`` directory is a declared partition with zero
    cases: it keeps every guard on and never counts as passing evidence."""
    _forge_held_out_metric(monkeypatch)
    root = _write_problem(tmp_path / "p")
    (root / HELD_OUT_DIRNAME / "cases.json").unlink()
    problem = load_problem(root)

    assert problem.held_out is not None
    assert problem.held_out.records == ()
    with pytest.raises(HeldOutIsolationError):
        require_public_metrics(problem.held_out, {"holdout_score": 1.0}, label="stage")
    result = CascadeEvaluator(problem).evaluate(_workspace(), None)
    assert result.is_valid is False
    assert result.error == "held_out_isolation_violation"
    assert "held_out_score" not in result.metrics
    with pytest.raises(PromptLeakError):
        PromptSampler(holdout_guard=HoldoutLeakGuard.from_partition(problem.held_out)).build(
            _program({"score": 0.5, "is_valid": True, "holdout_score": 1.0}), [], problem, ""
        )
