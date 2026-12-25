"""TTTRLPlugin trajectory collection and training-artifact formatting (offline).

No GPU, no model training and no model requests: the optional trainer is a
local recording stub.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from libreevolve.core.prompt_guards import HoldoutLeakGuard
from libreevolve.plugins.base import PluginBase
from libreevolve.plugins.ttt_rl import (
    EXPORT_SCHEMA,
    REWARD_POLICY,
    TRAINING_EXAMPLE_SCHEMA,
    TRAJECTORY_SCHEMA,
    TTTRLPlugin,
    format_training_examples,
    is_trajectory_record,
    sanitize_payload_pair,
)
from libreevolve.population.program import Program

DIFF = "<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n>>>>>>> REPLACE\n"


def _program(
    *,
    prompt: str = "Improve the packing heuristic.",
    diff: str = DIFF,
    pid: str = "child",
    **metadata,
) -> Program:
    return Program(
        id=pid,
        code="x = 2",
        fitness=0.5,
        parent_id="parent",
        generation=3,
        metadata={"prompt": prompt, "diff": diff, **metadata},
    )


def _fake_secret() -> str:
    # Built at runtime so no key-shaped literal lives in the repository.
    return "api_key" + "=" + "fixture" + "value" * 3


def _lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# ---------------------------------------------------------------------------
# Opt-in boundary
# ---------------------------------------------------------------------------


def test_default_plugin_collects_and_writes_nothing(tmp_path):
    plugin = TTTRLPlugin()
    assert isinstance(plugin, PluginBase)
    plugin.on_run_start(tmp_path)
    assert plugin.on_evaluated(_program(), 0.7) == 0.7
    plugin.on_generation_end(50, None)
    plugin.on_run_end(None)
    assert plugin.get_trajectories() == []
    assert plugin.run_artifacts_metadata() == {
        "plugin": "TTTRLPlugin",
        "schema": EXPORT_SCHEMA,
        "opted_in": False,
        "artifacts_written": False,
    }
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("kwargs", [{"export": True}, {"trainer": lambda batch: None}])
def test_export_and_trainer_require_explicit_opt_in(kwargs):
    with pytest.raises(ValueError, match="opt_in=True"):
        TTTRLPlugin(**kwargs)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"opt_in": 1},
        {"train_every": 0},
        {"max_trajectories": True},
        {"max_field_chars": -1},
        {"clip_min": math.nan},
        {"clip_min": 1.0, "clip_max": 0.5},
        {"holdout_guard": object()},
        {"opt_in": True, "trainer": "not callable"},
    ],
)
def test_invalid_configuration_is_rejected(kwargs):
    with pytest.raises(ValueError):
        TTTRLPlugin(**kwargs)


def test_opt_in_without_export_writes_no_files(tmp_path):
    plugin = TTTRLPlugin(opt_in=True)
    plugin.on_run_start(tmp_path)
    plugin.on_evaluated(_program(), 0.4)
    plugin.on_run_end(None)
    meta = plugin.run_artifacts_metadata()
    assert meta["opted_in"] is True
    assert meta["artifacts_written"] is False
    assert meta["training_performed_by_plugin"] is False
    assert "path" not in meta
    assert list(tmp_path.iterdir()) == []
    assert len(plugin.get_trajectories()) == 1


# ---------------------------------------------------------------------------
# Trajectory content and rewards
# ---------------------------------------------------------------------------


def test_trajectory_record_shape_and_score_unchanged():
    plugin = TTTRLPlugin(opt_in=True)
    assert plugin.on_evaluated(_program(backend_idx=2), 0.75) == 0.75
    (record,) = plugin.get_trajectories()
    assert record["schema"] == TRAJECTORY_SCHEMA
    assert record["sequence"] == 1
    assert record["program_id"] == "child"
    assert record["parent_id"] == "parent"
    assert record["generation"] == 3
    assert record["backend_idx"] == 2
    assert record["evidence_partition"] == "public"
    assert record["response"] == DIFF
    assert record["raw_score"] == 0.75
    assert record["duplicate_penalty"] == 0.0
    assert record["reward"] == 0.75
    assert record["reward_policy"] == REWARD_POLICY
    assert is_trajectory_record(record)


def test_negative_scores_clip_to_clip_min_and_clip_max_caps():
    plugin = TTTRLPlugin(opt_in=True, clip_min=0.0, clip_max=1.0)
    plugin.on_evaluated(_program(pid="a"), -3.0)
    plugin.on_evaluated(_program(pid="b"), 5.0)
    rewards = [record["reward"] for record in plugin.get_trajectories()]
    raw = [record["raw_score"] for record in plugin.get_trajectories()]
    assert rewards == [0.0, 1.0]
    assert raw == [-3.0, 5.0]


def test_duplicate_work_penalty_lowers_reward():
    plugin = TTTRLPlugin(opt_in=True)
    plugin.on_evaluated(_program(duplicate_work={"applied_penalty": 0.25}), 0.75)
    plugin.on_evaluated(
        _program(pid="b", duplicate_work={"applied_penalty": -1.0}), 0.75
    )
    first, second = plugin.get_trajectories()
    assert first["duplicate_penalty"] == 0.25
    assert first["reward"] == 0.5
    assert second["duplicate_penalty"] == 0.0
    assert plugin.run_artifacts_metadata()["duplicate_penalized_trajectories"] == 1


@pytest.mark.parametrize(
    ("program", "score", "reason"),
    [
        (_program(prompt=""), 0.5, "missing_prompt_or_response"),
        (_program(diff=None), 0.5, "missing_prompt_or_response"),
        (_program(), math.nan, "invalid_score"),
        (_program(), True, "invalid_score"),
        (_program(evidence_partition="held_out"), 0.5, "held_out_evidence"),
        (
            _program(prompt_guard={"action": "blocked", "reasons": ["holdout_text_leak"]}),
            0.5,
            "prompt_guard_blocked",
        ),
        (
            _program(prompt_guard={"action": "allowed", "reasons": ["holdout_label_leak"]}),
            0.5,
            "prompt_guard_blocked",
        ),
    ],
)
def test_ineligible_candidates_are_skipped_and_counted(program, score, reason):
    plugin = TTTRLPlugin(opt_in=True)
    assert plugin.on_evaluated(program, score) is score
    assert plugin.get_trajectories() == []
    meta = plugin.run_artifacts_metadata()
    assert meta["skipped_reasons"] == {reason: 1}
    assert meta["collected_trajectories"] == 0


def test_held_out_labeled_evaluation_is_never_rewarded():
    program = _program()
    program.evaluation = {"evidence_partition": "held_out"}
    plugin = TTTRLPlugin(opt_in=True)
    plugin.on_evaluated(program, 0.9)
    assert plugin.get_trajectories() == []
    assert plugin.run_artifacts_metadata()["skipped_reasons"] == {"held_out_evidence": 1}


def test_holdout_leak_guard_drops_leaking_prompt_or_response():
    guard = HoldoutLeakGuard.from_partition(None, labels=["CASE-HIDDEN-7"])
    plugin = TTTRLPlugin(opt_in=True, holdout_guard=guard)
    plugin.on_evaluated(_program(prompt="Solve CASE-HIDDEN-7 quickly"), 0.9)
    plugin.on_evaluated(_program(pid="b", diff="# CASE-HIDDEN-7\n" + DIFF), 0.9)
    plugin.on_evaluated(_program(pid="c"), 0.9)
    assert [record["program_id"] for record in plugin.get_trajectories()] == ["c"]
    meta = plugin.run_artifacts_metadata()
    assert meta["skipped_reasons"] == {"holdout_leak": 2}
    assert meta["holdout_guard_active"] is True


# ---------------------------------------------------------------------------
# Redaction and bounds
# ---------------------------------------------------------------------------


def test_secrets_are_redacted_before_storage(tmp_path):
    # Program metadata validation already redacts; a duck-typed candidate
    # checks the plugin's own redaction does not depend on that.
    secret = _fake_secret()
    candidate = SimpleNamespace(
        id="raw",
        parent_id=None,
        generation=0,
        evaluation={},
        metadata={"prompt": f"context {secret}", "diff": f"{secret}\n{DIFF}"},
    )
    plugin = TTTRLPlugin(opt_in=True, export=True, log_dir=tmp_path)
    plugin.on_evaluated(candidate, 0.5)
    plugin.on_run_end(None)
    (record,) = plugin.get_trajectories()
    assert "fixturevalue" not in record["prompt"]
    assert "fixturevalue" not in record["response"]
    assert "[REDACTED]" in record["prompt"]
    assert record["payload"]["redacted"] is True
    text = (tmp_path / "trajectories.jsonl").read_text(encoding="utf-8")
    assert "fixturevalue" not in text
    assert plugin.run_artifacts_metadata()["redacted_trajectories"] == 1


def test_edit_format_fences_survive_sanitization():
    payload = sanitize_payload_pair("prompt", DIFF, max_field_chars=1000, max_total_chars=2000)
    assert payload["response"] == DIFF
    assert payload["redacted"] is False


def test_payload_field_and_total_bounds():
    payload = sanitize_payload_pair("p" * 50, "r" * 50, max_field_chars=40, max_total_chars=60)
    assert len(payload["prompt"]) == 40
    assert len(payload["prompt"]) + len(payload["response"]) <= 60
    assert payload["truncated"] is True
    assert payload["original_chars"] == 100
    assert payload["stored_chars"] == len(payload["prompt"]) + len(payload["response"])


def test_retained_and_unexported_trajectories_are_bounded():
    plugin = TTTRLPlugin(opt_in=True, max_trajectories=3)
    for index in range(10):
        plugin.on_evaluated(_program(pid=f"p{index}"), float(index))
    retained = plugin.get_trajectories()
    assert [record["program_id"] for record in retained] == ["p7", "p8", "p9"]
    meta = plugin.run_artifacts_metadata()
    assert meta["collected_trajectories"] == 10
    assert meta["dropped_unexported_trajectories"] == 7
    assert meta["pending_trajectories"] == 0


def test_get_trajectories_returns_copies():
    plugin = TTTRLPlugin(opt_in=True)
    plugin.on_evaluated(_program(), 0.5)
    plugin.get_trajectories()[0]["reward"] = 99.0
    assert plugin.get_trajectories()[0]["reward"] == 0.5


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


def test_export_uses_run_dir_and_train_every(tmp_path):
    plugin = TTTRLPlugin(opt_in=True, export=True, train_every=2)
    plugin.on_run_start(tmp_path)
    out = tmp_path / "ttt_rl" / "trajectories.jsonl"
    plugin.on_evaluated(_program(pid="a"), 0.1)
    plugin.on_generation_end(1, None)
    assert not out.exists()
    plugin.on_generation_end(2, None)
    assert [row["program_id"] for row in _lines(out)] == ["a"]
    plugin.on_evaluated(_program(pid="b"), 0.2)
    meta = plugin.run_artifacts_metadata()
    assert [row["program_id"] for row in _lines(out)] == ["a", "b"]
    assert meta["exported_trajectories"] == 2
    assert meta["artifacts_written"] is True
    assert meta["path"] == "ttt_rl/trajectories.jsonl"
    assert len(meta["sha256"]) == 64
    assert meta["bytes"] == out.stat().st_size
    assert all(is_trajectory_record(row) for row in _lines(out))


def test_overflow_flushes_to_disk_when_exporting(tmp_path):
    plugin = TTTRLPlugin(opt_in=True, export=True, log_dir=tmp_path, max_trajectories=2)
    for index in range(5):
        plugin.on_evaluated(_program(pid=f"p{index}"), 0.5)
    meta = plugin.run_artifacts_metadata()
    assert meta["dropped_unexported_trajectories"] == 0
    assert meta["exported_trajectories"] == 5
    assert len(_lines(tmp_path / "trajectories.jsonl")) == 5


def test_restart_restores_counts_and_continues_sequence(tmp_path):
    first = TTTRLPlugin(opt_in=True, export=True, log_dir=tmp_path)
    first.on_evaluated(_program(pid="a"), 0.5)
    first.on_evaluated(_program(pid="b"), 0.5)
    first.on_run_end(None)
    with (tmp_path / "trajectories.jsonl").open("a", encoding="utf-8", newline="\n") as fh:
        fh.write('{"schema": "other"}\n')

    second = TTTRLPlugin(opt_in=True, export=True, log_dir=tmp_path)
    second.on_evaluated(_program(pid="c"), 0.5)
    meta = second.run_artifacts_metadata()
    assert meta["restored_trajectories"] == 2
    assert meta["restore_invalid_lines"] == 1
    assert meta["exported_trajectories"] == 3
    sequences = [
        row["sequence"] for row in _lines(tmp_path / "trajectories.jsonl") if is_trajectory_record(row)
    ]
    assert sequences == [1, 2, 3]


# ---------------------------------------------------------------------------
# Training artifacts and the mock trainer
# ---------------------------------------------------------------------------


def test_format_training_examples_group_relative_advantages():
    plugin = TTTRLPlugin(opt_in=True)
    plugin.on_evaluated(_program(prompt="same", pid="a"), 1.0)
    plugin.on_evaluated(_program(prompt="same", pid="b"), 3.0)
    plugin.on_evaluated(_program(prompt="alone", pid="c"), 2.0)
    examples = plugin.training_examples()
    assert [example["schema"] for example in examples] == [TRAINING_EXAMPLE_SCHEMA] * 3
    assert [example["advantage"] for example in examples] == [-1.0, 1.0, 0.0]
    assert [example["group_size"] for example in examples] == [2, 2, 1]
    assert set(examples[0]) >= {"prompt", "response", "reward", "advantage"}


def test_format_training_examples_ignores_invalid_and_does_not_mutate():
    plugin = TTTRLPlugin(opt_in=True)
    plugin.on_evaluated(_program(), 0.5)
    records = plugin.get_trajectories() + [{"schema": TRAJECTORY_SCHEMA, "reward": "x"}]
    snapshot = json.dumps(records, sort_keys=True)
    assert len(format_training_examples(records)) == 1
    assert json.dumps(records, sort_keys=True) == snapshot


def test_mock_trainer_receives_redacted_examples_after_export(tmp_path):
    calls: list[list[dict]] = []

    def trainer(batch):
        calls.append(batch)
        return {"loss": 0.125, "steps": 1, "note": _fake_secret(), "nested": {"x": 1}}

    plugin = TTTRLPlugin(
        opt_in=True, export=True, log_dir=tmp_path, train_every=1, trainer=trainer
    )
    plugin.on_evaluated(_program(prompt=f"use {_fake_secret()}"), 0.5)
    plugin.on_generation_end(1, None)
    plugin.on_generation_end(2, None)  # nothing pending: no extra call
    assert len(calls) == 1
    (example,) = calls[0]
    assert example["schema"] == TRAINING_EXAMPLE_SCHEMA
    assert "fixturevalue" not in example["prompt"]
    meta = plugin.run_artifacts_metadata()
    assert meta["trainer_calls"] == 1
    assert meta["trainer_examples"] == 1
    assert meta["training_performed_by_plugin"] is False
    summary = meta["last_trainer_summary"]
    assert summary["loss"] == 0.125
    assert summary["steps"] == 1
    assert "nested" not in summary
    assert "fixturevalue" not in summary["note"]
    json.dumps(meta)  # manifest-safe


def test_metadata_is_json_serializable_and_flushes_pending(tmp_path):
    plugin = TTTRLPlugin(opt_in=True, export=True, log_dir=tmp_path)
    plugin.on_evaluated(_program(), 0.5)
    meta = plugin.run_artifacts_metadata()
    assert meta["pending_trajectories"] == 0
    assert meta["schema"] == EXPORT_SCHEMA
    assert meta["reward_source"] == "public_score_minus_duplicate_penalty"
    json.dumps(meta)


# --- Builtin registry ---------------------------------------------------------


def test_ttt_rl_is_a_registered_builtin_that_stays_off_by_default():
    from libreevolve.plugins.registry import builtin_plugin_registry, load_plugins

    definition = builtin_plugin_registry()["ttt_rl"]
    assert definition.plugin_class is TTTRLPlugin
    assert definition.paper_inspiration == "ThetaEvolve"
    (plugin,) = load_plugins(["ttt_rl"])
    assert isinstance(plugin, TTTRLPlugin)
    assert plugin._opt_in is False and plugin._export is False
    (configured,) = load_plugins(
        [
            {
                "name": "ttt_rl",
                "options": {
                    "opt_in": True,
                    "max_trajectories": 8,
                    "clip_min": -1,
                    "clip_max": 1.5,
                },
            }
        ]
    )
    assert configured._opt_in is True
    assert configured._clip_max == 1.5


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"opt_in": 1}, "must be a boolean"),
        ({"clip_min": True}, "must be a finite number"),
        ({"clip_max": math.inf}, "must be a finite number"),
        ({"train_every": 0}, "must be a positive integer"),
        ({"trainer": "x"}, "unknown option"),
    ],
)
def test_ttt_rl_registry_options_are_validated(options, message):
    from libreevolve.plugins.registry import PluginRegistryError, load_plugins

    with pytest.raises(PluginRegistryError, match=message):
        load_plugins([{"name": "ttt_rl", "options": options}])


def test_ttt_rl_registry_export_still_requires_opt_in():
    from libreevolve.plugins.registry import load_plugins

    with pytest.raises(ValueError, match="require opt_in"):
        load_plugins([{"name": "ttt_rl", "options": {"export": True}}])
