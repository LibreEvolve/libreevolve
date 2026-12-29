"""Offline tests for evolve() orchestration: async evaluation and plugins (#252).

Every run uses a fictional problem, a scripted fake LLM and the real local
validator subprocess. Concurrency is controlled with events and barriers
wrapped around ``CascadeEvaluator.evaluate``; there are no sleeps and no model
requests.
"""

from __future__ import annotations

import json
import math
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

import libreevolve.core.loop as loop_module
from libreevolve.core.archive_event_replay import ArchiveEventReplayEngine
from libreevolve.core.config import Config
from libreevolve.core.evaluation_window import (
    ASYNC_EVALUATION_WINDOW_SCHEMA,
    validate_async_evaluation_window_snapshot,
)
from libreevolve.core.loop import evolve
from libreevolve.plugins.anchor_monitor import AnchorMonitorPlugin
from libreevolve.plugins.base import PluginBase
from libreevolve.plugins.ttt_rl import TTTRLPlugin
from libreevolve.problems.loader import Problem

WAIT = 60.0
TO_2 = "<<<SEARCH\nx=1\n===\nx=2\n>>>REPLACE"
TO_3 = "<<<SEARCH\nx=1\n===\nx=3\n>>>REPLACE"
TO_4 = "<<<SEARCH\nx=1\n===\nx=4\n>>>REPLACE"
TO_INVALID = "<<<SEARCH\nx=1\n===\nINVALID=1\n>>>REPLACE"
MISS = "<<<SEARCH\nabsent\n===\nx=9\n>>>REPLACE"


def _problem(tmp_path: Path) -> Problem:
    problem_dir = tmp_path / "problem"
    problem_dir.mkdir(parents=True, exist_ok=True)
    (problem_dir / "validate.py").write_text(
        "def evaluate(code):\n"
        "    valid = 'INVALID' not in code\n"
        "    score = (1.0 if 'x=2' in code else 0.6 if 'x=3' in code\n"
        "             else 0.5 if 'x=4' in code else 0.25)\n"
        "    return {'score': score, 'is_valid': valid}\n",
        encoding="utf-8",
    )
    return Problem(
        name="orchestration",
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
        "proposals_per_generation": 2,
        "mutation_mode": "diff",
        "log_dir": str(tmp_path / "runs"),
        "problem_name": name,
        "seed": 11,
        "n_islands": 1,
    }
    values.update(overrides)
    return Config(**values)


def _async(**overrides) -> dict:
    values = {
        "async_candidate_evaluation": True,
        "async_evaluator_workers": 2,
        "async_evaluation_queue_capacity": 4,
    }
    values.update(overrides)
    return values


class _FakeLLM:
    def __init__(self, responses):
        self.responses = list(responses)
        self.prompts: list[str] = []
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
        with self._lock:
            response = self.responses[len(self.prompts) % len(self.responses)]
            self.prompts.append(prompt)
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


class _GatedEvaluate:
    """Wrap the real evaluator; ``before``/``after`` see generated candidates."""

    def __init__(self, before=None, after=None):
        self.original = loop_module.CascadeEvaluator.evaluate
        self.before = before
        self.after = after
        self.codes: list[str] = []
        self.threads: set[str] = set()
        self._lock = threading.Lock()

    def __call__(self, evaluator, workspace, diff_error=None, **kwargs):
        code = workspace.code
        generated = code != "x=1\n"
        if generated:
            with self._lock:
                self.codes.append(code)
                self.threads.add(threading.current_thread().name)
            if self.before is not None:
                self.before(code)
        result = self.original(evaluator, workspace, diff_error, **kwargs)
        if generated and self.after is not None:
            self.after(code)
        return result


def _run(tmp_path, config, responses, *, gate=None, plugins=None):
    gate = gate or _GatedEvaluate()
    llm = _FakeLLM(responses)

    def evaluate(evaluator, workspace, diff_error=None, **kwargs):
        return gate(evaluator, workspace, diff_error, **kwargs)

    with (
        patch.object(loop_module, "build_llm", return_value=llm),
        patch.object(loop_module.CascadeEvaluator, "evaluate", evaluate),
    ):
        best = evolve(_problem(tmp_path), config, plugins=plugins)
    run_dir = Path(config.log_dir) / config.problem_name
    return best, run_dir, llm, gate


def _rows(run_dir: Path, name: str) -> list[dict]:
    path = run_dir / name
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _runtime(run_dir: Path) -> dict:
    return json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))["runtime"]


def _find_key(value: object, key: str) -> object:
    if isinstance(value, dict):
        if key in value:
            return value[key]
        for nested in value.values():
            found = _find_key(nested, key)
            if found is not None:
                return found
    return None


def _generated(run_dir: Path) -> list[dict]:
    return [row for row in _rows(run_dir, "history.jsonl") if row["generation"] > 0]


# --------------------------------------------------------------------- async


def test_async_evaluations_overlap_on_worker_threads(tmp_path):
    barrier = threading.Barrier(2, timeout=WAIT)
    gate = _GatedEvaluate(before=lambda code: barrier.wait())
    best, run_dir, _llm, gate = _run(
        tmp_path, _config(tmp_path, "overlap", **_async()), [TO_2, TO_3], gate=gate
    )

    # The barrier only opens when both evaluations run at the same time.
    assert len(gate.threads) == 2
    assert all(name.startswith("libreevolve-eval-worker-") for name in gate.threads)
    runtime = _runtime(run_dir)
    window = runtime["async_evaluation_window"]
    assert window["schema"] == ASYNC_EVALUATION_WINDOW_SCHEMA
    assert window["max_in_flight_submissions"] == 2
    assert window["coordinator"]["max_running_observed"] == 2
    assert validate_async_evaluation_window_snapshot(window)["ok"] is True
    assert runtime["status"] == "completed"
    assert runtime["run_artifact_bundle_report"]["validation"]["ok"] is True
    assert runtime["history"]["controller_state"]["validation"]["ok"] is True
    assert best.metrics["score"] == 1.0


def test_async_admission_keeps_submission_order_when_completion_is_reversed(tmp_path):
    second_done = threading.Event()
    gate = _GatedEvaluate(
        before=lambda code: "x=2" in code and second_done.wait(WAIT),
        after=lambda code: "x=3" in code and second_done.set(),
    )
    _best, run_dir, _llm, _gate = _run(
        tmp_path, _config(tmp_path, "reversed", **_async()), [TO_2, TO_3], gate=gate
    )

    window = _runtime(run_dir)["async_evaluation_window"]
    assert window["coordinator"]["completion_order"] == [1, 0]
    assert window["coordinator"]["admission_order"] == [0, 1]
    generated = _generated(run_dir)
    assert [row["metadata"]["proposal_batch"]["proposal_index"] for row in generated] == [0, 1]
    assert ["x=2" in row["code"] for row in generated] == [True, False]
    assert {row["metadata"]["proposal_batch"]["policy"] for row in generated} == {
        "async_evaluation_window"
    }
    admitted = [
        row["program_id"]
        for row in _rows(run_dir, "archive_events.jsonl")
        if row.get("event_type") == "admission"
    ]
    assert admitted[1:] == [row["id"] for row in generated]


def test_async_run_dir_replay_verifies(tmp_path):
    config = _config(
        tmp_path, "replay", max_generations=3, proposals_per_generation=3, **_async()
    )
    _best, run_dir, _llm, _gate = _run(
        tmp_path, config, [TO_2, TO_3, TO_INVALID, TO_4, MISS, TO_3]
    )

    replay = ArchiveEventReplayEngine(config, metric_order=["score"]).replay_run_dir(run_dir)
    assert replay["status"] == "verified"
    assert replay["archive_state_match"] is True
    assert replay["admission_stream_committed"] is True


def test_async_rejected_and_invalid_candidates_stay_ineligible(tmp_path):
    _best, run_dir, _llm, _gate = _run(
        tmp_path,
        _config(tmp_path, "ineligible", proposals_per_generation=3, **_async()),
        [TO_INVALID, MISS, TO_3],
    )

    generated = {row["code"]: row for row in _generated(run_dir)}
    invalid_ids = {
        row["id"]
        for code, row in generated.items()
        if "INVALID" in code or code == "x=1\n"
    }
    assert len(invalid_ids) == 2
    failures = {row["program_id"] for row in _rows(run_dir, "failure_history.jsonl")}
    assert invalid_ids <= failures
    for event in _rows(run_dir, "archive_events.jsonl"):
        if event.get("program_id") in invalid_ids:
            assert event.get("sampling_eligible") is not True
            assert event.get("admitted") is not True
    valid_events = [
        event
        for event in _rows(run_dir, "archive_events.jsonl")
        if event.get("program_id") == generated["x=3\n"]["id"]
    ]
    assert valid_events and valid_events[0]["sampling_eligible"] is True


def test_async_in_flight_duplicate_is_resolved_from_the_cache(tmp_path):
    _best, run_dir, _llm, gate = _run(
        tmp_path, _config(tmp_path, "duplicate", **_async()), [TO_2, TO_2]
    )

    assert gate.codes == ["x=2\n"]
    first, second = _generated(run_dir)
    assert first["metadata"]["evaluation_cache"]["status"] == "stored"
    assert second["metadata"]["evaluation_cache"]["status"] == "hit"
    assert second["metadata"]["evaluation_cache"]["source_program_id"] == first["id"]
    window = _runtime(run_dir)["async_evaluation_window"]
    assert window["item_counts"]["deferred"] == 1
    assert window["coordinator"]["submitted_count"] == 1


def test_async_evaluator_exception_aborts_with_the_original_object(tmp_path):
    failure = RuntimeError("fictional evaluator crash")

    def crash(code):
        if "x=3" in code:
            raise failure

    with pytest.raises(RuntimeError) as raised:
        _run(
            tmp_path,
            _config(tmp_path, "crash", **_async()),
            [TO_2, TO_3],
            gate=_GatedEvaluate(before=crash),
        )

    assert raised.value is failure
    runtime = _runtime(tmp_path / "runs" / "crash")
    assert runtime["status"] == "aborted"
    assert runtime["abort"]["phase"] == "generation:0:candidate_evaluation"
    assert runtime["async_evaluation_window"]["schema"] == ASYNC_EVALUATION_WINDOW_SCHEMA


def test_async_window_never_overshoots_max_evaluations(tmp_path):
    config = _config(
        tmp_path,
        "eval_limit",
        max_generations=2,
        proposals_per_generation=4,
        max_evaluations=3,
        **_async(),
    )
    _best, run_dir, _llm, _gate = _run(tmp_path, config, [TO_2, TO_3, TO_4])

    runtime = _runtime(run_dir)
    assert runtime["consumed"]["evaluations"] == 3
    assert runtime["stop_reason"] == "max_evaluations"
    assert len(_generated(run_dir)) == 2


def test_async_single_proposal_generations_match_the_serial_run(tmp_path):
    responses = [TO_3, TO_2, MISS, TO_4]

    def summary(name, **overrides):
        config = _config(
            tmp_path / name,
            name,
            max_generations=4,
            proposals_per_generation=1,
            **overrides,
        )
        _best, run_dir, _llm, _gate = _run(tmp_path / name, config, responses)
        rows = _rows(run_dir, "history.jsonl")
        return [(row["id"], row["fitness"], row.get("parent_id")) for row in rows]

    assert summary("serial") == summary("windowed", **_async(async_evaluator_workers=1))


def test_default_serial_run_records_no_orchestration_blocks(tmp_path):
    _best, run_dir, _llm, _gate = _run(tmp_path, _config(tmp_path, "serial"), [TO_2, TO_3])

    runtime = _runtime(run_dir)
    assert "async_evaluation_window" not in runtime
    assert "plugins" not in runtime
    for row in _generated(run_dir):
        assert row["metadata"]["proposal_batch"]["policy"] == "sequential"
        assert "plugin_scores" not in row["metadata"]
        assert "plugin_context" not in row["metadata"]


# ------------------------------------------------------------------- plugins


class _RecordingPlugin(PluginBase):
    def __init__(self, *, hint="", bonus=0.0, score_override=None):
        self.events: list[tuple] = []
        self.hint = hint
        self.bonus = bonus
        self.score_override = score_override

    def on_run_start(self, run_dir):
        self.events.append(("run_start", Path(run_dir).name))

    def on_generation_start(self, gen, db):
        self.events.append(("generation_start", gen, db is not None))

    def build_extra_context(self, parent, inspirations):
        self.events.append(("prompt_build", parent.id))
        return self.hint

    def on_evaluated(self, program, score):
        self.events.append(("evaluated", program.id, score))
        if self.score_override is not None:
            return self.score_override
        return score + self.bonus

    def on_generation_end(self, gen, best):
        self.events.append(("generation_end", gen, best is not None))

    def on_run_end(self, best):
        self.events.append(("run_end", best is not None))

    def run_artifacts_metadata(self):
        return {"plugin": "recording", "events": len(self.events)}


def test_plugin_hooks_run_in_lifecycle_order_on_the_serial_path(tmp_path):
    plugin = _RecordingPlugin()
    _run(
        tmp_path,
        _config(tmp_path, "hooks", max_generations=2, proposals_per_generation=1),
        [TO_3, TO_2],
        plugins=[plugin],
    )

    kinds = [event[0] for event in plugin.events]
    assert kinds == [
        "run_start",
        "generation_start",
        "prompt_build",
        "evaluated",
        "generation_end",
        "generation_start",
        "prompt_build",
        "evaluated",
        "generation_end",
        "run_end",
    ]
    assert plugin.events[0] == ("run_start", "hooks")
    assert [event[1] for event in plugin.events if event[0] == "generation_start"] == [0, 1]
    runtime = _runtime(tmp_path / "runs" / "hooks")
    plugins = runtime["plugins"]
    assert plugins["schema"] == "libreevolve.plugin_runtime.v1"
    assert plugins["provenance"][0]["plugin"] == "_RecordingPlugin"
    assert plugins["run_artifacts"] == [{"plugin": "recording", "events": 10}]
    assert runtime["run_artifact_bundle_report"]["validation"]["ok"] is True


def test_plugin_hooks_with_async_window_prepare_before_ordered_evaluation(tmp_path):
    plugin = _RecordingPlugin()
    _run(
        tmp_path,
        _config(tmp_path, "async_hooks", proposals_per_generation=3, **_async()),
        [TO_2, TO_3, TO_4],
        plugins=[plugin],
    )

    kinds = [event[0] for event in plugin.events]
    assert kinds == [
        "run_start",
        "generation_start",
        "prompt_build",
        "prompt_build",
        "prompt_build",
        "evaluated",
        "evaluated",
        "evaluated",
        "generation_end",
        "run_end",
    ]
    history_ids = [row["id"] for row in _generated(tmp_path / "runs" / "async_hooks")]
    assert [event[1] for event in plugin.events if event[0] == "evaluated"] == history_ids


def test_plugin_context_reaches_the_prompt_and_is_recorded(tmp_path):
    plugin = _RecordingPlugin(hint="Fictional plugin hint: prefer x=2.")
    _best, run_dir, llm, _gate = _run(
        tmp_path, _config(tmp_path, "context", proposals_per_generation=1), [TO_2],
        plugins=[plugin],
    )

    assert "Fictional plugin hint: prefer x=2." in llm.prompts[0]
    (row,) = _generated(run_dir)
    (record,) = row["metadata"]["plugin_context"]
    assert record["schema"] == "libreevolve.plugin_prompt_context.v1"
    assert record["included"] is True
    assert record["chars"] == len("Fictional plugin hint: prefer x=2.")


def test_anchor_guidance_reaches_next_mutation_prompt(tmp_path: Path) -> None:
    add_static_call = '<<<SEARCH\nx=1\n===\nx=2\neval("1")\n>>>REPLACE'
    _best, run_dir, llm, _gate = _run(
        tmp_path,
        _config(tmp_path, "anchor", max_generations=2, proposals_per_generation=1),
        [add_static_call, MISS],
        plugins=[AnchorMonitorPlugin()],
    )

    first_prompt, second_prompt = llm.prompts
    assert "[ANCHOR GUIDANCE]" not in first_prompt
    assert "[ANCHOR GUIDANCE]" in second_prompt
    first_child, second_child = _generated(run_dir)
    assert first_child["fitness"] == pytest.approx(1.0)
    assert first_child["metadata"]["plugin_scores"]["final_score"] == pytest.approx(1.0)
    assert not first_child["metadata"]["plugin_context"][0]["included"]
    assert second_child["metadata"]["plugin_context"][0]["included"]


def test_plugin_score_feeds_prompt_reward_but_never_fitness(tmp_path):
    plugin = _RecordingPlugin(bonus=0.25)
    _best, run_dir, _llm, _gate = _run(
        tmp_path, _config(tmp_path, "score", proposals_per_generation=1), [TO_3],
        plugins=[plugin],
    )

    (row,) = _generated(run_dir)
    assert row["fitness"] == pytest.approx(0.6)
    composition = row["metadata"]["plugin_scores"]
    assert composition["schema"] == "libreevolve.plugin_score_composition.v1"
    assert composition["evaluator_fitness"] == pytest.approx(0.6)
    assert composition["final_score"] == pytest.approx(0.85)
    scores = [
        event
        for event in _rows(run_dir, "prompt_history.jsonl")
        if event.get("event") == "score"
    ]
    assert _find_key(scores[-1], "last_candidate_score") == pytest.approx(0.6)
    assert _find_key(scores[-1], "last_plugin_adjusted_score") == pytest.approx(0.85)


def test_non_finite_plugin_score_is_recorded_and_ignored(tmp_path):
    plugin = _RecordingPlugin(score_override=math.nan)
    _best, run_dir, _llm, _gate = _run(
        tmp_path, _config(tmp_path, "nan_score", proposals_per_generation=1), [TO_3],
        plugins=[plugin],
    )

    (row,) = _generated(run_dir)
    (record,) = row["metadata"]["plugin_scores"]["plugins"]
    assert record["accepted"] is False
    assert record["error"] == "invalid_plugin_score"
    assert row["metadata"]["plugin_scores"]["final_score"] == pytest.approx(0.6)


class _FitnessTamperingPlugin(PluginBase):
    def on_evaluated(self, program, score):
        program.fitness = 1.0
        return score


def test_plugin_that_changes_evaluator_fitness_aborts_the_run(tmp_path):
    with pytest.raises(RuntimeError, match="changed the evaluator result"):
        _run(
            tmp_path, _config(tmp_path, "tamper", proposals_per_generation=1), [TO_3],
            plugins=[_FitnessTamperingPlugin()],
        )

    runtime = _runtime(tmp_path / "runs" / "tamper")
    assert runtime["status"] == "aborted"
    assert runtime["abort"]["phase"] == "generation:0:plugin_on_candidate_evaluated"


@pytest.mark.parametrize("plugins", [[object()], "plugin", [PluginBase]])
def test_evolve_rejects_non_plugin_values(tmp_path, plugins):
    with pytest.raises(TypeError):
        evolve(_problem(tmp_path), _config(tmp_path, "bad_plugins"), plugins=plugins)


def test_evolve_rejects_a_repeated_plugin_instance(tmp_path):
    plugin = _RecordingPlugin()
    with pytest.raises(ValueError, match="repeat"):
        evolve(_problem(tmp_path), _config(tmp_path, "repeat"), plugins=[plugin, plugin])


def test_ttt_rl_plugin_collects_trajectories_through_evolve(tmp_path):
    plugin = TTTRLPlugin(opt_in=True)
    _best, run_dir, _llm, _gate = _run(
        tmp_path,
        _config(tmp_path, "ttt_rl", proposals_per_generation=2, **_async()),
        [TO_2, TO_3],
        plugins=[plugin],
    )

    assert len(plugin.get_trajectories()) == 2
    runtime = _runtime(run_dir)
    assert runtime["status"] == "completed"
    assert runtime["plugins"]["run_artifacts"][0]["plugin"] == "TTTRLPlugin"


def test_async_window_falls_back_to_serial_for_detailed_evaluator_budgets(tmp_path):
    _best, run_dir, _llm, gate = _run(
        tmp_path,
        _config(tmp_path, "detailed", max_evaluator_seconds=600.0, **_async()),
        [TO_2, TO_3],
    )

    assert gate.threads == {"MainThread"}
    window = _runtime(run_dir)["async_evaluation_window"]
    assert window == {
        "schema": ASYNC_EVALUATION_WINDOW_SCHEMA,
        "enabled": False,
        "fallback_reason": "detailed_evaluator_budget_requires_exact_pre_reservation",
        "detailed_evaluator_budgets": ["max_evaluator_seconds"],
    }
    assert {row["metadata"]["proposal_batch"]["policy"] for row in _generated(run_dir)} == {
        "sequential"
    }


def test_cross_generation_lookahead_takes_precedence_over_the_window(tmp_path):
    config = _config(
        tmp_path,
        "lookahead",
        max_generations=2,
        async_generation_window=2,
        **_async(),
    )
    _best, run_dir, _llm, _gate = _run(tmp_path, config, [TO_2, TO_3, TO_4])

    runtime = _runtime(run_dir)
    assert "async_evaluation_window" not in runtime
    assert "cross_generation_lookahead" in runtime["controller_telemetry"]
    replay = ArchiveEventReplayEngine(config, metric_order=["score"]).replay_run_dir(run_dir)
    assert replay["status"] == "verified"
