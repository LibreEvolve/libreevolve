"""Offline tests for momentum backtracking wired into evolve() (#355 part 2).

A fictional problem, a scripted fake LLM and the real local validator
subprocess, as in ``test_evolve_resume``. No model requests are made.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest

import libreevolve.core.loop as loop_module
from libreevolve.core.backtracking import (
    ACTION_RAISE_EXPLORATION,
    MOMENTUM_BACKTRACKING_PARENT_STRATEGY,
    MOMENTUM_BACKTRACKING_RUNTIME_SCHEMA,
    MomentumBacktracker,
    MomentumBacktrackingError,
    MomentumBacktrackingPolicy,
    momentum_backtracking_run_fingerprint,
)
from libreevolve.core.controller_checkpoint import (
    controller_checkpoint_path,
    load_controller_checkpoint,
)
from libreevolve.core.evolve_resume import EvolveResumeError, load_evolve_resume_bundle
from libreevolve.core.loop import evolve
from tests.core.test_loop import _async, _config as _base_config, _FakeLLM, _problem, _rows, _runtime

SEED_ID = "candidate-seed-0-ecb580af43eddd1c"

# window 2 and a high momentum floor: two non-improving attempts after the
# best stalls start a backtrack, which lasts two proposals.
POLICY = MomentumBacktrackingPolicy(
    enabled=True,
    window=2,
    patience=2,
    min_momentum=0.05,
    cooldown_proposals=2,
    elite_pool_size=4,
    max_checkpoints=4,
)

# Pinned from origin/main 6dd91be0 before this change (see
# _default_trace_digest): a default run's generated trace and archive
# admissions, scores rounded to 9 decimals.
GOLDEN_DEFAULT_TRACE_SHA256 = "08f40c7fdb75f1afdec4b219044dbcee38e59c96caec9ee3ddb5d6929d550dad"  # pragma: allowlist secret


def _config(tmp_path, name, **overrides):
    overrides.setdefault("max_generations", 4)
    overrides.setdefault("max_evaluations", 100)
    overrides.setdefault("max_llm_calls", 100)
    overrides.setdefault("max_llm_provider_attempts", 100)
    return _base_config(tmp_path, name, **overrides)


class _Interrupt(BaseException):
    """Stands in for a cancellation that reaches evolve() mid-generation."""


class _PlateauLLM(_FakeLLM):
    """Call 0 improves the seed to 0.6; every later call is non-improving.

    Later answers rewrite ``x=1`` to a unique ``x=4`` workspace (0.5 from the
    seed, a diff miss from any other parent), so no evaluation is a cache hit
    and every attempt is charged the same way with or without backtracking.
    """

    def __init__(self, *, offset=0, interrupt_at=None):
        super().__init__(["unused"])
        self.offset = offset
        self.interrupt_at = interrupt_at

    def generate(self, prompt, role="mutation"):
        index = self.offset + len(self.prompts)
        if self.interrupt_at is not None and index == self.interrupt_at:
            raise _Interrupt(f"interrupted at call {index}")
        if index == 0:
            self.responses = ["<<<SEARCH\nx=1\n===\nx=3\n>>>REPLACE"]
        else:
            self.responses = [f"<<<SEARCH\nx=1\n===\nx=4\n# attempt {index}\n>>>REPLACE"]
        return super().generate(prompt, role)


def _run(tmp_path, config, *, offset=0, interrupt_at=None, **kwargs):
    llm = _PlateauLLM(offset=offset, interrupt_at=interrupt_at)
    with patch.object(loop_module, "build_llm", return_value=llm):
        best = evolve(_problem(tmp_path), config, **kwargs)
    return best, Path(config.log_dir) / config.problem_name


def _history(run_dir: Path) -> list[dict]:
    return _rows(run_dir, "history.jsonl")


def _trace(run_dir: Path) -> list[tuple]:
    return [
        (
            row["id"],
            row["parent_id"],
            row["generation"],
            round(row["fitness"], 9),
            (row["metadata"].get("parent_selection") or {}).get("strategy"),
        )
        for row in _history(run_dir)
    ]


def _default_trace_digest(run_dir: Path) -> str:
    admissions = [
        (row["program_id"], row["admitted"], row["reason"])
        for row in _rows(run_dir, "archive_events.jsonl")
        if "program_id" in row
    ]
    payload = json.dumps(
        {"trace": _trace(run_dir), "admissions": admissions},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# Charged once per attempt whatever its parent. Not compared:
# evaluator_subprocess_attempts (a diff miss is rejected before the validator
# subprocess starts, so it follows which parents were proposed from) and the
# wall-clock seconds.
_STABLE_CONSUMED = (
    "evaluations",
    "seed_evaluations",
    "candidate_evaluations",
    "llm_calls",
    "llm_provider_attempts",
    "llm_tokens",
    "llm_cost_microusd",
    "generations_started",
    "generations_completed",
)


# ------------------------------------------------------------- default off


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"momentum_backtracking": None}, {"momentum_backtracking": MomentumBacktrackingPolicy()}],
    ids=["omitted", "none", "disabled"],
)
def test_default_off_run_matches_golden_trace_from_main(tmp_path, kwargs):
    _best, run_dir = _run(tmp_path, _config(tmp_path, "default"), **kwargs)

    assert _default_trace_digest(run_dir) == GOLDEN_DEFAULT_TRACE_SHA256
    runtime = _runtime(run_dir)
    assert "momentum_backtracking" not in runtime
    assert all(
        (row["metadata"].get("parent_selection") or {}).get("strategy")
        != MOMENTUM_BACKTRACKING_PARENT_STRATEGY
        for row in _history(run_dir)
    )


def test_disabled_policy_leaves_the_resume_fingerprint_unchanged():
    base = "a" * 64
    assert momentum_backtracking_run_fingerprint(base, None) == base
    assert momentum_backtracking_run_fingerprint(base, MomentumBacktrackingPolicy()) == base
    enabled = momentum_backtracking_run_fingerprint(base, POLICY)
    assert enabled != base
    other = MomentumBacktrackingPolicy(enabled=True, window=3)
    assert momentum_backtracking_run_fingerprint(base, other) != enabled


# ------------------------------------------------------------------ enabled


def test_plateau_backtracks_parent_sampling_to_the_earlier_elite_pool(tmp_path):
    _best, run_dir = _run(tmp_path, _config(tmp_path, "trap"), momentum_backtracking=POLICY)

    history = {row["id"]: row for row in _history(run_dir)}
    stalled = next(row["id"] for row in history.values() if row["fitness"] == pytest.approx(0.6))
    record = _runtime(run_dir)["momentum_backtracking"]
    assert record["schema"] == MOMENTUM_BACKTRACKING_RUNTIME_SCHEMA
    assert record["policy"] == POLICY.to_record()
    events = record["state"]["events"]
    started = [event for event in events if event["kind"] == "backtrack_started"]
    completed = [event for event in events if event["kind"] == "backtrack_completed"]
    assert [event["step"] for event in started] == [2, 5]
    assert [event["step"] for event in completed] == [4, 7]
    for event in started:
        assert event["reason"] == "stagnation_detected"
        assert event["stalled_program_id"] == stalled
        # The pool recorded one best improvement earlier, without the
        # stalled best: only the seed.
        assert event["parent_pool"] == [SEED_ID]
    assert record["backtracks_started"] == 2
    assert record["parent_overrides"] == 4
    assert record["parent_override_fallbacks"] == 0

    redirected = [
        row
        for row in _history(run_dir)
        if (row["metadata"].get("parent_selection") or {}).get("strategy")
        == MOMENTUM_BACKTRACKING_PARENT_STRATEGY
    ]
    steps = sorted(
        row["metadata"]["proposal_batch"]["loop_proposal_index"] for row in redirected
    )
    # Each backtrack redirects the cooldown's two proposals after its start.
    assert steps == [3, 4, 6, 7]
    for row in redirected:
        assert row["parent_id"] == SEED_ID
        selection = row["metadata"]["parent_selection"]
        assert selection["momentum_backtracking"]["action"] == "restore_elite_pool"
        assert selection["sampled_strategy"] in {"explore", "exploit"}

    # The state in the manifest restores under the same policy.
    restored = MomentumBacktracker.restore(record["state"], POLICY)
    assert restored.snapshot() == record["state"]


def test_backtracking_leaves_budget_accounting_unchanged(tmp_path):
    _best, off_dir = _run(tmp_path, _config(tmp_path, "off"))
    _best, on_dir = _run(tmp_path, _config(tmp_path, "on"), momentum_backtracking=POLICY)

    assert _trace(off_dir) != _trace(on_dir)
    off, on = _runtime(off_dir)["consumed"], _runtime(on_dir)["consumed"]
    for field in _STABLE_CONSUMED:
        assert on[field] == off[field], field
    assert on["llm_provider_attempts_by_role"] == off["llm_provider_attempts_by_role"]


def test_raise_exploration_samples_explore_parents_during_cooldown(tmp_path):
    policy = MomentumBacktrackingPolicy(
        enabled=True,
        window=2,
        patience=2,
        min_momentum=0.05,
        cooldown_proposals=2,
        action=ACTION_RAISE_EXPLORATION,
        exploration_ratio=1.0,
    )
    _best, run_dir = _run(tmp_path, _config(tmp_path, "explore"), momentum_backtracking=policy)

    record = _runtime(run_dir)["momentum_backtracking"]
    assert record["exploration_overrides"] == 4
    assert record["parent_overrides"] == 0
    by_step = {
        row["metadata"]["proposal_batch"]["loop_proposal_index"]: row
        for row in _history(run_dir)
        if row["generation"] > 0
    }
    for step in (3, 4, 6, 7):
        assert by_step[step]["metadata"]["parent_selection"]["strategy"] == "explore"


def test_async_evaluation_and_bad_policy_types_are_refused(tmp_path):
    with pytest.raises(MomentumBacktrackingError, match="serial evaluation path"):
        _run(
            tmp_path,
            _config(tmp_path, "async", **_async()),
            momentum_backtracking=POLICY,
        )
    with pytest.raises(TypeError, match="MomentumBacktrackingPolicy"):
        _run(tmp_path, _config(tmp_path, "typed"), momentum_backtracking={"enabled": True})
    assert not (Path(tmp_path / "runs") / "async").exists()


# ------------------------------------------------------------------- resume


@pytest.mark.parametrize("interrupt_at", [3, 5, 7])
def test_resume_replays_the_identical_backtracking_state(tmp_path, interrupt_at):
    reference_config = _config(tmp_path, "reference")
    _best, reference_dir = _run(
        tmp_path, reference_config, momentum_backtracking=POLICY, controller_checkpoint=True
    )
    source_config = _config(tmp_path, "interrupted")
    with pytest.raises(_Interrupt):
        _run(
            tmp_path,
            source_config,
            interrupt_at=interrupt_at,
            momentum_backtracking=POLICY,
            controller_checkpoint=True,
        )
    bundle = load_evolve_resume_bundle(Path(source_config.log_dir) / "interrupted")

    resumed_config = _config(tmp_path, "resumed")
    _best, resumed_dir = _run(
        tmp_path,
        resumed_config,
        offset=bundle.start_step,
        resume_from=bundle,
        momentum_backtracking=POLICY,
        controller_checkpoint=True,
    )

    assert _trace(resumed_dir) == _trace(reference_dir)
    reference_record = _runtime(reference_dir)["momentum_backtracking"]
    resumed_record = _runtime(resumed_dir)["momentum_backtracking"]
    assert resumed_record["state"] == reference_record["state"]
    assert resumed_record["backtracks_started"] == reference_record["backtracks_started"]
    chained = load_controller_checkpoint(controller_checkpoint_path(resumed_dir))
    assert chained.run_fingerprint == bundle.run_fingerprint


@pytest.mark.parametrize(
    "resume_policy",
    [None, MomentumBacktrackingPolicy(enabled=True, window=2, patience=3, min_momentum=0.05)],
    ids=["turned_off", "changed"],
)
def test_resume_under_a_different_policy_is_refused(tmp_path, resume_policy):
    source_config = _config(tmp_path, "source")
    with pytest.raises(_Interrupt):
        _run(
            tmp_path,
            source_config,
            interrupt_at=5,
            momentum_backtracking=POLICY,
            controller_checkpoint=True,
        )
    bundle = load_evolve_resume_bundle(Path(source_config.log_dir) / "source")

    with pytest.raises(EvolveResumeError) as refused:
        _run(
            tmp_path,
            _config(tmp_path, "resumed"),
            offset=bundle.start_step,
            resume_from=bundle,
            momentum_backtracking=resume_policy,
            controller_checkpoint=True,
        )
    assert refused.value.code == "fingerprint_mismatch"


# ------------------------------------------------------------------- config


def test_config_mapping_is_validated_at_load(tmp_path):
    config = _config(tmp_path, "valid", momentum_backtracking={"enabled": True, "window": 3})
    assert config.momentum_backtracking_policy() == MomentumBacktrackingPolicy(
        enabled=True, window=3
    )
    assert _config(tmp_path, "unset").momentum_backtracking_policy() == (
        MomentumBacktrackingPolicy()
    )
    assert _config(tmp_path, "empty", momentum_backtracking={}).momentum_backtracking_policy() == (
        MomentumBacktrackingPolicy()
    )
    with pytest.raises(ValueError, match="momentum_backtracking: unknown"):
        _config(tmp_path, "unknown", momentum_backtracking={"enabled": True, "windw": 3})
    with pytest.raises(ValueError, match="momentum_backtracking"):
        _config(tmp_path, "bad", momentum_backtracking={"enabled": True, "patience": 0})
    with pytest.raises(ValueError, match="momentum_backtracking"):
        _config(tmp_path, "typed", momentum_backtracking=["enabled"])


def test_config_mapping_runs_like_the_keyword(tmp_path):
    record = {
        key: value
        for key, value in POLICY.to_record().items()
        if key != "schema"
    }
    _best, keyword_dir = _run(tmp_path, _config(tmp_path, "keyword"), momentum_backtracking=POLICY)
    _best, config_dir = _run(tmp_path, _config(tmp_path, "configured", momentum_backtracking=record))
    _best, both_dir = _run(
        tmp_path,
        _config(tmp_path, "both", momentum_backtracking=record),
        momentum_backtracking=POLICY,
    )

    expected = _runtime(keyword_dir)["momentum_backtracking"]["state"]
    for run_dir in (config_dir, both_dir):
        assert _runtime(run_dir)["momentum_backtracking"]["state"] == expected
        assert [row[1:] for row in _trace(run_dir)] == [row[1:] for row in _trace(keyword_dir)]

    other = MomentumBacktrackingPolicy(enabled=True, window=3)
    with pytest.raises(MomentumBacktrackingError, match="conflicts"):
        _run(
            tmp_path,
            _config(tmp_path, "conflict", momentum_backtracking=record),
            momentum_backtracking=other,
        )
