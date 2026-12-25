"""Corrective regressions for held-out isolation (#275, after #602 and #608).

Three owner findings, each reproduced here first as a failing test:

1. An undeclared held-out-labeled result field (plus a printed label and
   sentinel) failed as ``malformed_metrics`` before the partition guard ran,
   so the label and the sentinel reached later prompts and history.
2. ``AUCHeldOutScore`` slipped past the name guard (acronym-to-title-case
   boundary) and, declared as the primary metric, changed attempts,
   admission, prompts and the winner.
3. Held-out file bytes changed evaluator companion provenance and so the
   evaluation cache identity shown in prompts.

Everything is offline: synthetic fixtures, local subprocesses and a scripted
fake LLM. No model request or remote call is made.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

import libreevolve.core.evaluator as evaluator_module
import libreevolve.core.loop as loop_module
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.config import Config
from libreevolve.core.evaluator import (
    CASCADE_EXIT_INTEGRITY_VIOLATION,
    CascadeEvaluator,
    _evaluator_companion_sources,
)
from libreevolve.core.evidence_partition import (
    HELD_OUT_DIRNAME,
    HeldOutIsolationError,
    count_held_out_labels,
    is_held_out_metric_name,
    require_public_result_payload,
    text_has_held_out_label,
)
from libreevolve.core.loop import evolve
from libreevolve.problems.loader import load_problem
from tests.core.test_heldout_isolation import (
    HELD_OUT_A,
    HELD_OUT_B,
    _FakeLLM,
    _rows,
    _write_problem,
)

LABEL = "held_out_score_case74139"
SENTINEL_A = "0.98765432119"
SENTINEL_B = "0.01234567881"
SENTINELS = (SENTINEL_A, SENTINEL_B)
ACRONYM_LABEL = "AUCHeldOutScore"
EXAMPLE_DIR = (
    Path(evaluator_module.__file__).resolve().parents[1]
    / "problems"
    / "examples"
    / "scheduling_vector_bp"
)


def _leaking_validator(sentinel: str, *, print_label: bool = True, stage_args: bool = False) -> str:
    """A public validator whose improved candidate also reports a held-out field."""
    signature = "code, workspace, stage" if stage_args else "code"
    probe = "str(stage)" if stage_args else "code"
    leak_print = f"        print({LABEL!r}, {sentinel})\n" if print_label else ""
    return (
        f"def evaluate({signature}):\n"
        f"    improved = 'x=2' in code or '42' in {probe}\n"
        "    metrics = {'scheduling_quality': 0.5 if improved else 0.25, 'is_valid': True}\n"
        "    if improved:\n"
        f"{leak_print}"
        f"        metrics[{LABEL!r}] = {sentinel}\n"
        "    return metrics\n"
    )


def _printing_validator(sentinel: str) -> str:
    """Public metrics only, but a held-out label and sentinel in stdout."""
    return (
        "def evaluate(code):\n"
        "    improved = 'x=2' in code\n"
        "    if improved:\n"
        f"        print({LABEL!r}, {sentinel})\n"
        "    print('public diagnostic: scheduled 3 of 4 jobs')\n"
        "    return {'scheduling_quality': 0.5 if improved else 0.25, 'is_valid': True}\n"
    )


def _problem_root(root: Path, validator: str, *, held_out: str | None = HELD_OUT_A,
                  metric: str = "scheduling_quality") -> Path:
    return _write_problem(root, validator=validator, held_out=held_out, metric=metric)


def _workspace(source: str = "x=2\n") -> CandidateWorkspace:
    return CandidateWorkspace(files={"main.py": source}, primary_file="main.py")


def _dump(result) -> str:
    return json.dumps(
        {
            "stdout": result.stdout,
            "stderr": result.stderr,
            "error": result.error,
            "metrics": result.metrics,
            "metadata": result.metadata,
            "stages": [
                {
                    "name": s.name,
                    "stdout": s.stdout,
                    "stderr": s.stderr,
                    "error": s.error,
                    "metrics": s.metrics,
                }
                for s in result.stages
            ],
        },
        default=str,
    )


def _assert_label_free(text: str, where: str = "") -> None:
    assert LABEL not in text, where
    assert "case74139" not in text, where
    for sentinel in SENTINELS:
        assert sentinel not in text, where


# --- finding 2: acronym-to-title-case boundaries --------------------------------


@pytest.mark.parametrize(
    "name",
    [ACRONYM_LABEL, "ROCHoldoutAccuracy", "HTTPHeldOut", "HELDOUTScore", "XHeldOutLoss",
     "auc.HeldOut", "AUC2HeldOut"],
)
def test_acronym_title_case_held_out_labels_are_recognized(name):
    assert is_held_out_metric_name(name) is True


@pytest.mark.parametrize(
    "name",
    ["AUCScore", "HTTPStatus", "AUCThresholdOut", "UPHOLDOut", "SHOUTOut", "household",
     "threshold_out", "thresholdOut", "scheduling_quality", "out_held"],
)
def test_public_acronym_labels_stay_public(name):
    assert is_held_out_metric_name(name) is False


def test_declared_acronym_held_out_metric_is_refused_before_any_call(tmp_path):
    root = _problem_root(tmp_path / "p", _leaking_validator(SENTINEL_A), metric=ACRONYM_LABEL)
    problem = load_problem(root)
    with pytest.raises(HeldOutIsolationError) as info:
        CascadeEvaluator(problem)
    assert info.value.reason == "held_out_metric_declared"
    assert ACRONYM_LABEL not in str(info.value)

    llm = _FakeLLM()
    config = Config(max_generations=2, mutation_mode="diff",
                    log_dir=str(tmp_path / "runs"), problem_name="declared")
    with patch.object(loop_module, "build_llm", return_value=llm):
        with pytest.raises(HeldOutIsolationError):
            evolve(problem, config)
    assert llm.prompts == []
    assert llm.call_history == []


def _hypothesis_stage() -> dict:
    return {
        "name": "lcb",
        "samples": 3,
        "seeds": [1, 2, 3],
        "hypothesis_test": {
            "type": "one_sided_lower_confidence_bound",
            "metric": ACRONYM_LABEL,
            "min": 0.5,
            "confidence": 0.95,
            "min_samples": 2,
        },
    }


def _acronym_validator(value: str) -> str:
    return (
        "def evaluate(code):\n"
        f"    return {{{ACRONYM_LABEL!r}: {value}, 'is_valid': True}}\n"
    )


def test_acronym_metric_without_partition_is_a_sensitive_control(tmp_path):
    """Without a partition the same declaration is allowed, and varying only
    its value changes the sequential-stopping attempt count: the A/B check
    below would notice a leak."""
    counts = []
    for name, value in (("a", SENTINEL_A), ("b", SENTINEL_B)):
        root = _problem_root(tmp_path / name, _acronym_validator(value),
                             held_out=None, metric=ACRONYM_LABEL)
        result = CascadeEvaluator(load_problem(root), stages=[_hypothesis_stage()]).evaluate(
            _workspace(), None
        )
        stages = result.metadata.get("stages") or []
        counts.append((result.is_valid, json.dumps(stages, default=str).count('"sample_index"')))
    assert counts[0] != counts[1]


def test_acronym_metric_with_partition_gives_identical_ab_outcomes(tmp_path):
    """With a partition the declaration is refused before any evaluation, so
    held-out values cannot change attempts, streams, prompts or the winner."""
    outcomes = []
    for name, value in (("a", SENTINEL_A), ("b", SENTINEL_B)):
        root = _problem_root(tmp_path / name, _acronym_validator(value), metric=ACRONYM_LABEL)
        with pytest.raises(HeldOutIsolationError) as info:
            CascadeEvaluator(load_problem(root), stages=[_hypothesis_stage()])
        outcomes.append((info.value.reason, str(info.value)))
    assert outcomes[0] == outcomes[1]


def test_reported_acronym_field_gives_identical_ab_search_outcomes(tmp_path, monkeypatch):
    """An undeclared ``AUCHeldOutScore`` attached to the raw result (varying
    only between runs) never changes early stopping, streams, history,
    admission, prompts or the winner."""
    variant = {"value": SENTINEL_A}
    original = evaluator_module._read_evaluator_result

    def forged(path):
        raw = original(path)
        if isinstance(raw, dict) and raw.get("scheduling_quality") == 0.5:
            raw = {**raw, ACRONYM_LABEL: float(variant["value"])}
        return raw

    monkeypatch.setattr(evaluator_module, "_read_evaluator_result", forged)
    stage = {
        "name": "lcb",
        "samples": 3,
        "seeds": [1, 2, 3],
        "hypothesis_test": {
            "type": "one_sided_lower_confidence_bound",
            "metric": "scheduling_quality",
            "min": 0.1,
            "confidence": 0.95,
            "min_samples": 2,
        },
    }
    root = _problem_root(tmp_path / "problem", _printing_validator("0.5"))
    traces = []
    for name, value in (("a", SENTINEL_A), ("b", SENTINEL_B)):
        variant["value"] = value
        best, run_dir, llm = _run(tmp_path, name, root, eval_stages=[stage])
        assert best is not None
        assert len(llm.prompts) >= 3
        traces.append((_trace(run_dir), (best.fitness, best.code, best.metrics), llm.prompts))
        for prompt in llm.prompts:
            assert ACRONYM_LABEL not in prompt
            assert value not in prompt
    assert traces[0] == traces[1]


# --- finding 1: labeled raw result fields and streams ----------------------------


def test_raw_payload_scan_counts_nested_labels_without_naming_them():
    assert count_held_out_labels({"score": 1.0}) == 0
    assert count_held_out_labels({"score": 1.0, LABEL: 0.9}) == 1
    assert count_held_out_labels({"metrics": {"outputs": [{ACRONYM_LABEL: 1}]}}) == 1
    assert count_held_out_labels({"note": f"{LABEL}={SENTINEL_A}"}) == 1
    deep: dict = {}
    cursor = deep
    for _ in range(40):
        cursor["x"] = {}
        cursor = cursor["x"]
    assert count_held_out_labels(deep) == 1  # too deep: fails closed
    require_public_result_payload(None, {LABEL: 1.0}, label="stage")  # no partition
    with pytest.raises(HeldOutIsolationError) as info:
        require_public_result_payload(object(), {LABEL: 1.0}, label="stage 'validate'")
    assert info.value.reason == "held_out_result_leak"
    _assert_label_free(str(info.value))
    assert text_has_held_out_label(f"{LABEL} {SENTINEL_A}\n") is True
    assert text_has_held_out_label("public diagnostic: scheduled 3 of 4 jobs") is False


def _stage_paths():
    return {
        "classic": dict(stages=None),
        "configured": dict(stages=[{"name": "screen"}]),
        "cascade": dict(stages=[{"name": "screen", "samples": 3, "seeds": [1, 2, 3],
                                 "hypothesis_test": {
                                     "type": "one_sided_lower_confidence_bound",
                                     "metric": "scheduling_quality", "min": 0.3,
                                     "confidence": 0.95, "min_samples": 2}},
                                {"name": "full"}]),
    }


@pytest.mark.parametrize("path_name", ["classic", "configured", "cascade"])
@pytest.mark.parametrize("print_label", [True, False])
def test_labeled_result_field_fails_closed_before_schema_conversion(
    tmp_path, path_name, print_label
):
    root = _problem_root(tmp_path / "p", _leaking_validator(SENTINEL_A, print_label=print_label))
    kwargs = _stage_paths()[path_name]
    result = CascadeEvaluator(load_problem(root), **kwargs).evaluate(_workspace(), None)

    assert result.is_valid is False
    assert result.error == "held_out_isolation_violation"
    # Multi-sample stages keep the typed reason on each sample record.
    assert "held_out_result_leak" in _dump(result)
    assert "malformed_metrics" not in _dump(result)
    assert result.metadata["cascade_exit"]["category"] == CASCADE_EXIT_INTEGRITY_VIOLATION
    _assert_label_free(_dump(result))


def test_labeled_result_field_is_unchanged_without_a_partition(tmp_path):
    root = _problem_root(tmp_path / "p", _leaking_validator(SENTINEL_A), held_out=None)
    result = CascadeEvaluator(load_problem(root)).evaluate(_workspace(), None)
    assert result.error == "malformed_metrics"  # the evaluate_io contract still applies
    assert SENTINEL_A in result.stdout


def test_embedded_evaluate_labeled_field_fails_closed(tmp_path):
    root = _problem_root(tmp_path / "p", _leaking_validator(SENTINEL_A))
    source = (
        "def evaluate(eval_inputs):\n"
        f"    print({LABEL!r}, {SENTINEL_A})\n"
        f"    return {{'scheduling_quality': 0.5, 'is_valid': True, {LABEL!r}: {SENTINEL_A}}}\n"
    )
    stage = {"name": "candidate_eval", "mode": "embedded_evaluate"}
    result = CascadeEvaluator(load_problem(root), stages=[stage]).evaluate(
        _workspace(source), None
    )
    assert result.error == "held_out_isolation_violation"
    assert result.metadata["held_out_isolation"]["reason"] == "held_out_result_leak"
    _assert_label_free(_dump(result))


_EXPR_RUNNER = {
    "language": "expression",
    "file_patterns": ["*.expr"],
    "runner_command": [
        "{python}", "-I", "-c",
        "import pathlib, sys; print(eval(pathlib.Path(sys.argv[1]).read_text("
        "encoding='utf-8'), {'__builtins__': {}}, {}))",
        "{workspace}/build/program.expr",
    ],
    "execution_status": "executable_local_subprocess",
}
_EXPR_BUILD = {
    "name": "expression_copy",
    "build_files": ["solution.expr"],
    "build_command": [
        "{python}", "-I", "-c",
        "import pathlib; pathlib.Path('build').mkdir(exist_ok=True); "
        "pathlib.Path('build/program.expr').write_bytes("
        "pathlib.Path('solution.expr').read_bytes())",
    ],
    "artifact_patterns": ["build/**"],
    "execution_status": "executable_local_subprocess",
}


def test_candidate_runner_labeled_field_fails_closed(tmp_path):
    root = _problem_root(tmp_path / "p", _leaking_validator(SENTINEL_A, stage_args=True))
    evaluator = CascadeEvaluator(
        load_problem(root),
        stages=[{"name": "run_expression", "mode": "candidate_runner",
                 "language_runner": "expression", "build_system": "expression_copy",
                 "timeout_sec": 30}],
        candidate_language_runners=[dict(_EXPR_RUNNER)],
        candidate_build_systems=[dict(_EXPR_BUILD)],
    )
    workspace = CandidateWorkspace(files={"solution.expr": "6 * 7"}, primary_file="solution.expr")
    result = evaluator.evaluate(workspace, None)
    assert result.error == "held_out_isolation_violation", result.error
    assert result.metadata["held_out_isolation"]["reason"] == "held_out_result_leak"
    _assert_label_free(_dump(result))


def test_labeled_field_discards_collected_artifacts(tmp_path):
    root = _problem_root(tmp_path / "p", _leaking_validator(SENTINEL_A))
    artifact_dir = tmp_path / "artifacts"
    evaluator = CascadeEvaluator(
        load_problem(root),
        artifact_dir=artifact_dir,
        artifact_include=["*.py"],
    )
    result = evaluator.evaluate(_workspace(), None)
    assert result.error == "held_out_isolation_violation"
    stored = [p for p in artifact_dir.rglob("*") if p.is_file()] if artifact_dir.exists() else []
    assert stored == []


def test_labeled_stream_is_discarded_but_public_score_kept(tmp_path):
    root = _problem_root(tmp_path / "p", _printing_validator(SENTINEL_A))
    result = CascadeEvaluator(load_problem(root)).evaluate(_workspace(), None)
    assert result.is_valid is True
    assert result.metrics["scheduling_quality"] == 0.5
    assert result.metadata["held_out_redaction"]["reason"] == "held_out_label_in_output"
    assert "stdout" in result.metadata["held_out_redaction"]["discarded"]
    _assert_label_free(_dump(result))

    # A clean public stream keeps its diagnostics.
    clean = CascadeEvaluator(load_problem(root)).evaluate(_workspace("x=1\n"), None)
    assert "public diagnostic" in clean.stdout
    assert "held_out_redaction" not in clean.metadata


def test_labeled_stream_is_kept_without_a_partition(tmp_path):
    root = _problem_root(tmp_path / "p", _printing_validator(SENTINEL_A), held_out=None)
    result = CascadeEvaluator(load_problem(root)).evaluate(_workspace(), None)
    assert SENTINEL_A in result.stdout
    assert "held_out_redaction" not in result.metadata


class _DiffLLM(_FakeLLM):
    """The scripted fake LLM, answering with a fixed diff of the caller's choice."""

    def __init__(self, diff: str | None):
        super().__init__()
        self._diff = diff

    def generate(self, prompt, role="mutation"):
        text, idx = super().generate(prompt, role)
        return (text if self._diff is None else self._diff), idx


# Applies to the scheduling example seed, so every child is evaluated and its
# evaluator metadata reaches the next prompt.
SCHEDULING_DIFF = "<<<SEARCH\n    return 0\n===\n    return 0 if free else 0\n>>>REPLACE"


def _run(tmp_path: Path, name: str, problem_root: Path, generations: int = 3,
         diff: str | None = None, **config_kwargs):
    problem = load_problem(problem_root)
    config = Config(
        max_generations=generations,
        mutation_mode="diff",
        log_dir=str(tmp_path / "runs"),
        problem_name=name,
        **config_kwargs,
    )
    llm = _DiffLLM(diff)
    with patch.object(loop_module, "build_llm", return_value=llm):
        best = evolve(problem, config)
    return best, tmp_path / "runs" / name, llm


def _trace(run_dir: Path) -> dict:
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    runtime = manifest["runtime"]
    return {
        "history": [
            (row.get("generation"), row.get("fitness"), row.get("metrics"), row.get("error"))
            for row in _rows(run_dir / "history.jsonl")
        ],
        "archive": [
            (row.get("event"), row.get("decision"), row.get("reason"))
            for row in _rows(run_dir / "archive_events.jsonl")
        ],
        "stop": runtime.get("stop_reason"),
        "consumed": {
            key: value
            for key, value in (runtime.get("consumed") or {}).items()
            if "seconds" not in key
        },
    }


@pytest.mark.parametrize("print_label", [True, False])
def test_labeled_field_never_reaches_prompts_history_artifacts_or_logs(tmp_path, print_label):
    root = _problem_root(tmp_path / "problem", _leaking_validator(SENTINEL_A, print_label=print_label))
    best, run_dir, llm = _run(tmp_path, "leak", root)

    assert len(llm.prompts) >= 3
    for index, prompt in enumerate(llm.prompts):
        _assert_label_free(prompt, f"prompt {index + 1}")
    for path in run_dir.rglob("*"):
        if path.is_file():
            _assert_label_free(path.read_text(encoding="utf-8", errors="replace"), str(path))
    assert LABEL not in best.metrics
    assert best.code.strip() == "x=1"
    history = _rows(run_dir / "history.jsonl")
    assert any(row.get("error") == "held_out_isolation_violation" for row in history) or any(
        "held_out_isolation_violation" in json.dumps(row) for row in history
    )


# --- finding 3: held-out bytes stay out of prompts and cache identities ----------


def _example_problem(root: Path, held_out: str) -> Path:
    if not root.exists():
        shutil.copytree(EXAMPLE_DIR, root, ignore=shutil.ignore_patterns("__pycache__"))
    (root / HELD_OUT_DIRNAME).mkdir(exist_ok=True)
    (root / HELD_OUT_DIRNAME / "cases.json").write_bytes(held_out.encode("utf-8"))
    return root


def test_held_out_files_are_not_companion_sources(tmp_path):
    assert len(HELD_OUT_A) == len(HELD_OUT_B)
    root = _example_problem(tmp_path / "problem", HELD_OUT_A)
    record = _evaluator_companion_sources(root / "validate.py", root)
    assert not any(HELD_OUT_DIRNAME in json.dumps(item) for item in record["files"])
    assert not any(HELD_OUT_DIRNAME in json.dumps(item) for item in record["skipped"])
    first = json.dumps(record, sort_keys=True)
    _example_problem(root, HELD_OUT_B)
    assert json.dumps(_evaluator_companion_sources(root / "validate.py", root),
                      sort_keys=True) == first


def test_held_out_bytes_aba_leave_prompts_and_cache_identities_unchanged(tmp_path):
    """Changing only ``held_out/cases.json`` A -> B -> A (equal lengths) must
    not change any prompt, evaluation-cache identity or search decision."""
    assert len(HELD_OUT_A) == len(HELD_OUT_B)
    root = tmp_path / "problem"
    runs = []
    for name, held in (("a1", HELD_OUT_A), ("b", HELD_OUT_B), ("a2", HELD_OUT_A)):
        _example_problem(root, held)
        best, run_dir, llm = _run(tmp_path, name, root, diff=SCHEDULING_DIFF)
        cache_keys = [
            ((row.get("metadata") or {}).get("evaluation_cache") or {}).get("cache_key_sha256")
            for row in _rows(run_dir / "history.jsonl")
        ]
        assert cache_keys and all(cache_keys), cache_keys
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        sources = json.dumps(manifest.get("evaluator_sources")
                             or manifest.get("config", {}).get("evaluator_sources"),
                             sort_keys=True, default=str)
        assert HELD_OUT_DIRNAME + "/cases.json" not in sources
        runs.append((llm.prompts, cache_keys, _trace(run_dir), (best.fitness, best.code)))
        assert len(llm.prompts) == 3
    assert runs[0] == runs[1] == runs[2]
