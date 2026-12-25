"""Offline tests for momentum stagnation detection and backtracking (#355).

Every scorer and proposer here is a deterministic in-process function over
fictional programs: no network, model or subprocess calls.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import random
import re

import pytest

from libreevolve.core.backtracking import (
    ACTION_RAISE_EXPLORATION,
    ACTION_RESTORE_ELITE_POOL,
    EVENT_BACKTRACK_COMPLETED,
    EVENT_BACKTRACK_SKIPPED,
    EVENT_BACKTRACK_STARTED,
    MOMENTUM_BACKTRACKING_EVENT_SCHEMA,
    MOMENTUM_BACKTRACKING_STATE_SCHEMA,
    REASON_COOLDOWN_ELAPSED,
    REASON_NO_ALTERNATE_ANCESTOR,
    REASON_STAGNATION_DETECTED,
    MomentumBacktracker,
    MomentumBacktrackingError,
    MomentumBacktrackingPolicy,
)
from libreevolve.core.budget import RunBudget
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.config import Config
from libreevolve.core.controller_checkpoint import (
    CheckpointedGenerationController,
    ControllerCheckpointMismatchError,
    controller_checkpoint_path,
    load_controller_checkpoint,
    serialize_rng_state,
)
from libreevolve.core.database import ProgramDatabase
from libreevolve.core.evaluator import EvaluationResult, EvaluationStageResult


OBJECTIVE_SCHEMA = {
    "metrics": [
        {"name": "score", "primary": True, "direction": "maximize", "bounds": [0.0, 1.0]}
    ],
    "primary_metric": "score",
    "primary_bounds": [0.0, 1.0],
    "metric_count": 1,
}


def _policy(**overrides) -> MomentumBacktrackingPolicy:
    values = {"enabled": True, "window": 3, "patience": 2, "min_momentum": 1e-3}
    values.update(overrides)
    return MomentumBacktrackingPolicy(**values)


def _observe(tracker, step, program_id, score, *, parent=None, eligible=True, island=None):
    return tracker.observe(
        step=step,
        program_id=program_id,
        score=score,
        valid=score is not None,
        sampling_eligible=eligible,
        island_id=island,
        parent_id=parent,
    )


# ---------------------------------------------------------------- detector


def test_synthetic_plateau_triggers_detection_at_the_declared_threshold():
    tracker = MomentumBacktracker(_policy(window=4, patience=3, min_momentum=1e-3))
    scores = [0.1, 0.2, 0.3, 0.4] + [0.4] * 20
    started = []
    for step, score in enumerate(scores):
        # Float noise far below tolerance is not an improvement.
        noisy = score + (1e-15 if step % 2 else 0.0)
        event = _observe(tracker, step, f"p{step}", noisy)
        if event is not None:
            started.append(event)
            break
    # alpha = 2 / (4 + 1); momentum after the climb is 0.0784 and decays by
    # (1 - alpha) per plateau attempt; 0.0784 * 0.6**9 is the first value
    # at or below 1e-3, nine plateau attempts after step 3.
    assert len(started) == 1
    event = started[0]
    assert event["step"] == 12
    assert event["schema"] == MOMENTUM_BACKTRACKING_EVENT_SCHEMA
    assert event["kind"] == EVENT_BACKTRACK_STARTED
    assert event["reason"] == REASON_STAGNATION_DETECTED
    assert event["best_program_id"] == "p3"
    assert event["non_improving"] == 9
    assert event["momentum"] == pytest.approx(0.0784 * 0.6**9, rel=1e-9)
    assert event["momentum"] <= 1e-3
    assert tracker.active


def test_steady_improvement_never_triggers_detection():
    tracker = MomentumBacktracker(_policy(window=4, patience=2, min_momentum=1e-4))
    for step in range(200):
        assert _observe(tracker, step, f"p{step}", 0.001 * step) is None
    state = tracker.scope_state()
    assert state.non_improving == 0
    assert tracker.events == []
    assert tracker.next_directive(200) is None


def test_isolated_non_improvements_below_patience_do_not_trigger():
    tracker = MomentumBacktracker(_policy(window=2, patience=3, min_momentum=1.0))
    step = 0
    for round_index in range(30):
        for _ in range(2):  # two misses, one short of patience
            assert _observe(tracker, step, f"miss{step}", 0.0, eligible=False) is None
            step += 1
        assert _observe(tracker, step, f"hit{step}", 0.01 * (round_index + 1)) is None
        step += 1
    assert tracker.events == []


def _lineage_tracker(**overrides) -> MomentumBacktracker:
    """A0 > B0 seeds; A climbs to A2 then plateaus with ineligible children."""

    tracker = MomentumBacktracker(_policy(min_momentum=1.0, cooldown_proposals=4, **overrides))
    _observe(tracker, -1, "A0", 0.5)
    _observe(tracker, -1, "B0", 0.3)
    _observe(tracker, 0, "A1", 0.6, parent="A0")
    _observe(tracker, 1, "A2", 0.7, parent="A1")
    return tracker


def test_backtrack_restores_the_expected_earlier_parent_pool():
    tracker = _lineage_tracker()
    assert _observe(tracker, 2, "A3a", 0.7, parent="A2", eligible=False) is None
    event = _observe(tracker, 3, "A3b", 0.65, parent="A2", eligible=False)

    assert event is not None and event["kind"] == EVENT_BACKTRACK_STARTED
    assert event["stalled_program_id"] == "A2"
    # The elite checkpoint one improvement back is [A1, A0, B0]. The stalled
    # best is excluded; the alternate lineage comes before A2's ancestors.
    assert event["checkpoint_offset"] == 1
    assert event["parent_pool"] == ["B0", "A1", "A0"]

    directives = [tracker.next_directive(step) for step in range(4, 8)]
    assert [d.program_id for d in directives] == ["B0", "A1", "A0", "B0"]
    assert {d.action for d in directives} == {ACTION_RESTORE_ELITE_POOL}
    assert {d.backtrack_index for d in directives} == {0}
    assert tracker.next_directive(8) is None
    completed = tracker.events[-1]
    assert completed["kind"] == EVENT_BACKTRACK_COMPLETED
    assert completed["reason"] == REASON_COOLDOWN_ELAPSED
    assert completed["proposals_used"] == 4
    # Fresh patience is required before the next backtrack.
    assert tracker.scope_state().non_improving == 0


def test_backtrack_depth_reaches_further_back_and_is_clamped():
    tracker = _lineage_tracker(backtrack_depth=2, max_checkpoints=4)
    _observe(tracker, 2, "x", None, eligible=False)
    event = _observe(tracker, 3, "y", None, eligible=False)
    assert event["checkpoint_offset"] == 2
    assert event["parent_pool"] == ["A0"]  # the elite pool when A0 was best

    deep = _lineage_tracker(backtrack_depth=5, max_checkpoints=6)
    _observe(deep, 2, "x", None, eligible=False)
    event = _observe(deep, 3, "y", None, eligible=False)
    assert event["checkpoint_offset"] == 2  # only three checkpoints exist


def test_backtrack_without_alternate_ancestor_is_recorded_as_skipped():
    tracker = MomentumBacktracker(_policy(min_momentum=1.0))
    _observe(tracker, -1, "only", 0.5)
    _observe(tracker, 0, "x", 0.1, eligible=False)
    event = _observe(tracker, 1, "y", 0.1, eligible=False)
    assert event["kind"] == EVENT_BACKTRACK_SKIPPED
    assert event["reason"] == REASON_NO_ALTERNATE_ANCESTOR
    assert event["parent_pool"] == []
    assert not tracker.active
    assert tracker.next_directive(2) is None


def test_raise_exploration_action_yields_exploration_directives():
    tracker = _lineage_tracker(action=ACTION_RAISE_EXPLORATION, exploration_ratio=0.75)
    _observe(tracker, 2, "x", None, eligible=False)
    event = _observe(tracker, 3, "y", None, eligible=False)
    assert event["parent_pool"] == [] and event["exploration_ratio"] == 0.75
    directives = [tracker.next_directive(step) for step in range(4, 8)]
    assert all(d.program_id is None and d.exploration_ratio == 0.75 for d in directives)
    assert tracker.next_directive(8) is None


def test_island_scope_tracks_each_island_separately():
    tracker = MomentumBacktracker(_policy(scope="island", min_momentum=1.0))
    _observe(tracker, -1, "i0", 0.5, island=0)
    _observe(tracker, -1, "i1", 0.5, island=1)
    _observe(tracker, 0, "i1b", 0.4, island=1)
    _observe(tracker, 1, "i0b", 0.6, parent="i0", island=0)
    assert tracker.scope_state("island:0").best_program_id == "i0b"
    assert tracker.scope_state("island:1").non_improving == 1
    assert tracker.events == []
    event = _observe(tracker, 2, "i1c", 0.1, island=1, eligible=False)
    # Island 1 now has three observations and two misses; island 0 is fine.
    assert event["scope_key"] == "island:1"
    assert event["stalled_program_id"] == "i1"
    assert event["parent_pool"] == ["i1b"]  # current elite fallback
    assert tracker.scope_state("island:0").non_improving == 0


def test_disabled_policy_is_inert():
    tracker = MomentumBacktracker()
    assert not tracker.enabled
    for step in range(50):
        assert _observe(tracker, step, f"p{step}", 0.5) is None
        assert tracker.next_directive(step) is None
    assert tracker.events == []
    assert tracker.snapshot()["scopes"] == {}


def _script(tracker: MomentumBacktracker, ops) -> None:
    for op in ops:
        if op[0] == "observe":
            _, step, pid, score, parent, eligible = op
            _observe(tracker, step, pid, score, parent=parent, eligible=eligible)
        else:
            tracker.next_directive(op[1])


def _long_script():
    rng = random.Random(355)
    ops = []
    best = 0.0
    parent = None
    for step in range(120):
        ops.append(("directive", step))
        if rng.random() < 0.15:
            best += rng.choice([0.01, 0.02, 0.05])
            score, eligible = best, True
        else:
            score, eligible = best - rng.choice([0.0, 0.01, 0.1]), rng.random() < 0.3
        pid = f"p{step}"
        ops.append(("observe", step, pid, max(score, 0.0), parent, eligible))
        if eligible and score >= best:
            parent = pid
    return ops


@pytest.mark.parametrize("action", [ACTION_RESTORE_ELITE_POOL, ACTION_RAISE_EXPLORATION])
def test_snapshot_restore_round_trip_resumes_identically(action):
    policy = _policy(window=4, patience=3, min_momentum=5e-3, action=action)
    ops = _long_script()
    full = MomentumBacktracker(policy)
    _script(full, ops)
    assert any(e["kind"] == EVENT_BACKTRACK_STARTED for e in full.events)
    expected = full.snapshot()
    assert expected["schema"] == MOMENTUM_BACKTRACKING_STATE_SCHEMA
    for cut in range(0, len(ops) + 1, 7):
        first = MomentumBacktracker(policy)
        _script(first, ops[:cut])
        text = json.dumps(first.snapshot(), sort_keys=True)
        resumed = MomentumBacktracker.restore(json.loads(text), policy)
        assert resumed.snapshot() == first.snapshot()
        _script(resumed, ops[cut:])
        assert resumed.snapshot() == expected
        assert resumed.events == full.events


def test_restore_refuses_another_policy_schema_or_malformed_state():
    policy = _policy()
    tracker = _lineage_tracker()
    snapshot = tracker.snapshot()
    with pytest.raises(MomentumBacktrackingError, match="different policy"):
        MomentumBacktracker.restore(snapshot, _policy(patience=3))
    with pytest.raises(MomentumBacktrackingError, match="schema"):
        MomentumBacktracker.restore({**snapshot, "schema": "other.v9"}, policy)
    with pytest.raises(MomentumBacktrackingError):
        MomentumBacktracker.restore({**snapshot, "extra": 1}, policy)
    bad_scope = json.loads(json.dumps(snapshot))
    bad_scope["scopes"]["global"]["momentum"] = float("nan")
    with pytest.raises(MomentumBacktrackingError):
        MomentumBacktracker.restore(bad_scope, policy)


def test_policy_validation_and_config_mapping():
    assert MomentumBacktrackingPolicy.from_mapping(None) == MomentumBacktrackingPolicy()
    assert MomentumBacktrackingPolicy.from_mapping({}).enabled is False
    policy = MomentumBacktrackingPolicy.from_mapping(
        {"enabled": True, "window": 5, "action": "raise_exploration"}
    )
    assert policy.window == 5 and policy.alpha == pytest.approx(2.0 / 6.0)
    assert MomentumBacktrackingPolicy.from_mapping(policy.to_record()) == policy
    for bad in (
        {"unknown": 1},
        {"schema": "other.v1"},
        {"window": 0},
        {"patience": True},
        {"scope": "lineage"},
        {"action": "restart"},
        {"min_momentum": float("inf")},
        {"exploration_ratio": 1.5},
        {"backtrack_depth": 8, "max_checkpoints": 8},
        {"enabled": "yes"},
    ):
        with pytest.raises(MomentumBacktrackingError):
            MomentumBacktrackingPolicy.from_mapping(bad)


def test_observe_rejects_inconsistent_attempts():
    tracker = MomentumBacktracker(_policy())
    with pytest.raises(MomentumBacktrackingError):
        _observe(tracker, 0, "p", None, eligible=True)
    with pytest.raises(MomentumBacktrackingError):
        tracker.observe(step=0, program_id="", score=0.1, valid=True, sampling_eligible=True)
    with pytest.raises(MomentumBacktrackingError):
        tracker.observe(
            step=0, program_id="p", score=0.1, valid=1, sampling_eligible=False
        )


# -------------------------------------------------------------- controller

GOLDEN_SEED = 20261224


def _golden_propose(parent, step: int) -> CandidateWorkspace:
    value = (sum(map(ord, parent.code)) * 31 + step * 17) % 997
    return CandidateWorkspace.from_code(f"x = {value}\n# step {step}\n")


def _golden_evaluate(workspace: CandidateWorkspace, diff_error: object) -> EvaluationResult:
    value = int(workspace.code.split("=")[1].split()[0])
    score = (value % 100) / 100.0
    return _result(score)


def _result(score: float) -> EvaluationResult:
    return EvaluationResult(
        fitness=score,
        metrics={"score": score},
        is_valid=True,
        stages=[EvaluationStageResult(name="stage1", passed=True, score=score)],
        elapsed_sec=0.0,
    )


def _journal_sha(path: Path) -> tuple[str, str, list[str], dict]:
    payload = json.loads(path.read_text(encoding="utf-8"))["payload"]
    journal = payload["journal"]
    digest = hashlib.sha256(
        json.dumps(journal, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    parents = [event["parent_id"] for event in journal if event["kind"] == "proposal"]
    return digest, payload["rng"]["sha256"], parents, payload["budget"]["counters"]


# Floats in the archive snapshot are quantized to this many decimals before
# hashing. MAP-Elites diversity descriptors are TF-IDF distances computed with
# NumPy/scikit-learn BLAS, whose last bits differ across platforms (macOS
# Accelerate, arm64), so a digest of the raw snapshot is only comparable within
# one process; the cross-platform pin uses this canonical form instead.
ARCHIVE_FLOAT_DECIMALS = 9


def _quantized(value: object) -> object:
    if isinstance(value, float):
        return round(value, ARCHIVE_FLOAT_DECIMALS) + 0.0  # also folds -0.0
    if isinstance(value, dict):
        return {str(key): _quantized(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_quantized(item) for item in value]
    return value


def _canonical_archive_sha(snapshot: dict) -> str:
    text = json.dumps(_quantized(snapshot), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


# Pinned from origin/main 82c6fdb3 (before this hook existed) with the same
# fictional proposer and scorer. Wall-clock fields are not part of the pin.
GOLDEN_JOURNAL_SHA256 = "e8e1d68048e66ca0254cb75d962ac78ca268c61fb80999bd88c8d35e76fe3d2c"  # pragma: allowlist secret
GOLDEN_CANONICAL_ARCHIVE_SHA256 = "21c6ba05dda6a9cd2dc8952c779afae0650f55b94247844f1acd3cdfbf789989"  # pragma: allowlist secret
GOLDEN_RNG_SHA256 = "92b50e6dc632b5d7dd859c748c802aa1cecf6a128609fca2357f58c1b6c76404"  # pragma: allowlist secret
GOLDEN_PARENTS = [
    "candidate-seed-1-762660b8d7feb848",
    "candidate-seed-1-762660b8d7feb848",
    "candidate-seed-1-762660b8d7feb848",
    "candidate-seed-1-762660b8d7feb848",
    "candidate-gen-1-0-p2-f8ff1407ca338c1e",
    "candidate-seed-1-762660b8d7feb848",
    "candidate-gen-2-1-p2-c76605b7da26bdb9",
    "candidate-gen-2-1-p2-c76605b7da26bdb9",
    "candidate-gen-2-1-p2-c76605b7da26bdb9",
    "candidate-gen-2-1-p1-77e902a043d6c836",
    "candidate-gen-2-1-p2-c76605b7da26bdb9",
    "candidate-gen-2-1-p2-c76605b7da26bdb9",
]


def _golden_run(tmp_path: Path, name: str, *, run: bool = True, **kwargs):
    config = Config(
        log_dir=str(tmp_path / name),
        problem_name="golden",
        n_islands=2,
        migration_interval=2,
        seed=GOLDEN_SEED,
        max_generations=4,
        max_evaluations=100,
        max_llm_calls=100,
        max_llm_provider_attempts=100,
    )
    rng = random.Random(GOLDEN_SEED)
    db = ProgramDatabase(config, objective_schema=OBJECTIVE_SCHEMA, rng=rng)
    budget = RunBudget.from_config(config)
    path = controller_checkpoint_path(Path(config.log_dir) / config.problem_name)
    controller = CheckpointedGenerationController(
        database=db,
        rng=rng,
        budget=budget,
        propose=_golden_propose,
        evaluate=_golden_evaluate,
        seeds=[CandidateWorkspace.from_code(f"x = {value}\n") for value in (11, 42)],
        checkpoint_path=path,
        max_generations=4,
        proposals_per_generation=3,
        worker_count=2,
        run_identity={"problem": "fictional-momentum-golden"},
        **kwargs,
    )
    report = controller.run() if run else None
    return controller, report, path, budget, db


@pytest.fixture(scope="module")
def golden_baseline(tmp_path_factory):
    """A live default run in this process: the exact (raw-float) reference."""

    controller, report, _, _, db = _golden_run(
        tmp_path_factory.mktemp("golden-baseline"), "baseline"
    )
    return {
        "fingerprint": controller.run_fingerprint,
        "archive_state_sha256": report.archive_state_sha256,
        "archive_state": db.archive_state_snapshot(),
    }


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"momentum_backtracking": None}, {"momentum_backtracking": MomentumBacktrackingPolicy()}],
    ids=["omitted", "none", "disabled"],
)
def test_default_off_controller_matches_golden_sequence_from_main(
    tmp_path, kwargs, golden_baseline
):
    controller, report, path, budget, db = _golden_run(tmp_path, "subject", **kwargs)
    journal_sha, rng_sha, parents, counters = _journal_sha(path)
    assert parents == GOLDEN_PARENTS
    assert journal_sha == GOLDEN_JOURNAL_SHA256
    assert rng_sha == GOLDEN_RNG_SHA256
    assert counters == budget.consumed_counters()
    assert controller.run_fingerprint == golden_baseline["fingerprint"]
    # Exact, raw-float equality with a default run on this platform ...
    assert report.archive_state_sha256 == golden_baseline["archive_state_sha256"]
    assert db.archive_state_snapshot() == golden_baseline["archive_state"]
    # ... and the quantized archive pinned from main, comparable everywhere.
    assert _canonical_archive_sha(db.archive_state_snapshot()) == (
        GOLDEN_CANONICAL_ARCHIVE_SHA256
    )
    assert controller.momentum_backtracking_events == []


# A planted local-optimum trap. Lineage A starts best but plateaus at 0.8;
# lineage B starts worse, and its first child jumps above the plateau.


def _lineage(code: str) -> tuple[str, int]:
    match = re.search(r"lineage = '(\w)'\nlevel = (\d+)", code.replace("\r\n", "\n"))
    assert match is not None
    return match.group(1), int(match.group(2))


def _trap_score(code: str) -> float:
    lineage, level = _lineage(code)
    if lineage == "A":
        return round(0.5 + 0.1 * min(level, 3), 6)
    return 0.3 if level == 0 else round(min(1.0, 0.85 + 0.05 * level), 6)


class TrapLLM:
    def __init__(self, crash_at_step: int | None = None) -> None:
        self.crash_at_step = crash_at_step
        self.calls: list[int] = []

    def __call__(self, parent, step: int) -> CandidateWorkspace:
        self.calls.append(step)
        if step == self.crash_at_step:
            raise SimulatedCrash(f"interrupted at step {step}")
        lineage, level = _lineage(parent.code)
        return CandidateWorkspace.from_code(
            f"lineage = '{lineage}'\nlevel = {level + 1}\n# step {step}\n"
        )


class SimulatedCrash(BaseException):
    """Stands in for a process interruption."""


def _trap_evaluate(workspace: CandidateWorkspace, diff_error: object) -> EvaluationResult:
    return _result(_trap_score(workspace.code))


TRAP_SEEDS = [
    CandidateWorkspace.from_code("lineage = 'A'\nlevel = 0\n"),
    CandidateWorkspace.from_code("lineage = 'B'\nlevel = 0\n"),
]
TRAP_POLICY = MomentumBacktrackingPolicy(
    enabled=True,
    window=3,
    patience=2,
    min_momentum=1e-3,
    cooldown_proposals=2,
    elite_pool_size=8,
)
TRAP_GENERATIONS = 8


def _trap_controller(tmp_path, name, *, policy=None, llm=None, resume_from=None):
    config = Config(
        log_dir=str(tmp_path / name),
        problem_name="trap",
        n_islands=1,
        seed=7,
        max_generations=TRAP_GENERATIONS,
        max_evaluations=100,
        max_llm_calls=100,
        max_llm_provider_attempts=100,
    )
    rng = random.Random(7)
    db = ProgramDatabase(config, objective_schema=OBJECTIVE_SCHEMA, rng=rng)
    budget = RunBudget.from_config(config)
    controller = CheckpointedGenerationController(
        database=db,
        rng=rng,
        budget=budget,
        propose=llm or TrapLLM(),
        evaluate=_trap_evaluate,
        seeds=TRAP_SEEDS,
        checkpoint_path=controller_checkpoint_path(Path(config.log_dir) / config.problem_name),
        max_generations=TRAP_GENERATIONS,
        proposals_per_generation=2,
        parent_strategy="exploit",
        worker_count=1,
        run_identity={"problem": "fictional-momentum-trap"},
        resume_from=resume_from,
        momentum_backtracking=policy,
    )
    return controller, db, budget, rng


def _archive_view(db: ProgramDatabase) -> dict:
    return {
        "state": db.archive_state_snapshot(),
        "programs": [(p.id, p.code, p.fitness, p.parent_id) for p in db.all_programs()],
    }


def test_planted_trap_backtracks_to_alternate_lineage_and_improves(tmp_path):
    stuck, stuck_db, stuck_budget, _ = _trap_controller(tmp_path, "off")
    stuck.run()
    escaped, db, budget, _ = _trap_controller(tmp_path, "on", policy=TRAP_POLICY)
    escaped.run()

    assert stuck_db.best().fitness == pytest.approx(0.8)
    assert stuck.momentum_backtracking_events == []
    assert db.best().fitness > stuck_db.best().fitness + 0.1
    assert _lineage(db.best().code)[0] == "B"

    started = [
        e for e in escaped.momentum_backtracking_events if e["kind"] == EVENT_BACKTRACK_STARTED
    ]
    assert started and started[0]["reason"] == REASON_STAGNATION_DETECTED
    assert started[0]["stalled_program_id"].startswith("candidate-gen-")
    first_pool_code = db.logged_program(started[0]["parent_pool"][0])
    seeds_in_pool = [pid for pid in started[0]["parent_pool"] if pid.startswith("candidate-seed-1")]
    assert seeds_in_pool, "the alternate lineage's seed must be a backtrack ancestor"
    assert first_pool_code is not None
    # A B child exists whose parent is the B seed: sampling was redirected.
    b_children = [
        p for p in db.all_programs() if _lineage(p.code) == ("B", 1)
    ]
    assert b_children and b_children[0].parent_id == seeds_in_pool[0]

    # Backtracking changes parents only: every budget counter is unchanged.
    assert budget.consumed_counters() == stuck_budget.consumed_counters()
    assert escaped.run_fingerprint != stuck.run_fingerprint


def _plus_lost_llm_call(counters: dict) -> dict:
    expected = dict(counters)
    expected["llm_calls"] += 1
    expected["llm_provider_attempts"] += 1
    by_role = dict(expected["llm_provider_attempts_by_role"])
    by_role["mutation"] = by_role.get("mutation", 0) + 1
    expected["llm_provider_attempts_by_role"] = by_role
    return expected


@pytest.fixture
def trap_baseline(tmp_path):
    controller, db, budget, rng = _trap_controller(tmp_path, "baseline", policy=TRAP_POLICY)
    controller.run()
    return {
        "archive": _archive_view(db),
        "events": controller.momentum_backtracking_events,
        "snapshot": controller.momentum_backtracking_snapshot(),
        "counters": budget.consumed_counters(),
        "rng": serialize_rng_state(rng),
    }


@pytest.mark.parametrize("crash_step", [2, 7, 9, 11, 14])
def test_controller_resume_rebuilds_backtracking_state_exactly(
    tmp_path, trap_baseline, crash_step
):
    crashed, _db, _budget, _rng = _trap_controller(
        tmp_path, "crashed", policy=TRAP_POLICY, llm=TrapLLM(crash_at_step=crash_step)
    )
    with pytest.raises(SimulatedCrash):
        crashed.run()
    checkpoint = load_controller_checkpoint(
        crashed.checkpoint_path, run_fingerprint=crashed.run_fingerprint
    )
    resumed, db, budget, rng = _trap_controller(
        tmp_path, "resumed", policy=TRAP_POLICY, resume_from=checkpoint
    )
    resumed.run()

    assert _archive_view(db) == trap_baseline["archive"]
    assert resumed.momentum_backtracking_events == trap_baseline["events"]
    assert resumed.momentum_backtracking_snapshot() == trap_baseline["snapshot"]
    assert serialize_rng_state(rng) == trap_baseline["rng"]
    assert budget.consumed_counters() == _plus_lost_llm_call(trap_baseline["counters"])


def test_resume_under_a_different_backtracking_policy_is_refused(tmp_path):
    crashed, *_ = _trap_controller(
        tmp_path, "crashed", policy=TRAP_POLICY, llm=TrapLLM(crash_at_step=9)
    )
    with pytest.raises(SimulatedCrash):
        crashed.run()
    checkpoint = load_controller_checkpoint(crashed.checkpoint_path)
    for index, policy in enumerate(
        (None, MomentumBacktrackingPolicy(), _policy(cooldown_proposals=3))
    ):
        resumed, *_ = _trap_controller(
            tmp_path, f"resumed-{index}", policy=policy, resume_from=checkpoint
        )
        with pytest.raises(ControllerCheckpointMismatchError) as excinfo:
            resumed.run()
        assert excinfo.value.code == "run_fingerprint_mismatch"


def test_controller_rejects_a_non_policy_value(tmp_path):
    with pytest.raises(ValueError, match="momentum_backtracking"):
        _trap_controller(tmp_path, "bad", policy={"enabled": True})
