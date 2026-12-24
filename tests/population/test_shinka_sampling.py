"""ShinkaEvolve-style visit-balanced parents and novelty rejection (offline, seeded)."""

from __future__ import annotations

from collections import Counter
from fractions import Fraction
import json
from pathlib import Path
import random
from unittest.mock import patch

import pytest

from libreevolve.core import loop as loop_module
from libreevolve.core.config import Config, ConfigError
from libreevolve.core.database import (
    SHINKA_SAMPLING_STATISTICS_SCHEMA,
    ArchiveStateRestoreError,
    ProgramDatabase,
    replay_sampling_decision,
    validate_archive_state_snapshot,
)
from libreevolve.core.loop import evolve
from libreevolve.population.program import Program
from libreevolve.population.sampling import (
    NOVELTY_CHECK_SCHEMA,
    NOVELTY_DIFF_ERROR,
    VISIT_BALANCED_PLAN_SCHEMA,
    VISIT_BALANCED_PROBABILITY_MODEL,
    VISIT_BALANCED_STRATEGY,
    NoveltyPolicy,
    VisitBalancedPolicy,
    check_candidate_novelty,
    competition_ranks,
    plan_visit_balanced_parent,
    replay_visit_balanced_plan,
    visit_balanced_weight,
)
from libreevolve.problems.loader import Problem


def _objective_schema() -> dict:
    return {
        "metrics": [
            {"name": "score", "direction": "maximize", "primary": True, "bounds": [0.0, 1.0]}
        ],
        "primary_metric": "score",
        "primary_bounds": [0.0, 1.0],
        "metric_count": 1,
    }


def _db(tmp_path, seed: int = 11, name: str = "t", **config) -> ProgramDatabase:
    config.setdefault("n_islands", 2)
    return ProgramDatabase(
        Config(log_dir=str(tmp_path / f"runs-{seed}-{name}"), problem_name=name, **config),
        objective_schema=_objective_schema(),
        rng=random.Random(seed),
    )


def _program(index: int, fitness: float, code: str | None = None, parent_id=None) -> Program:
    return Program(
        id=f"cand-{index}",
        code=code if code is not None else "x=" + "1" * (index * 40 + 1),
        fitness=fitness,
        evaluation={"is_valid": True},
        parent_id=parent_id,
        lineage=[parent_id] if parent_id else [],
    )


def _populate(db: ProgramDatabase, count: int = 4) -> list[Program]:
    programs = [_program(i, 0.1 + 0.2 * i) for i in range(count)]
    for program in programs:
        db.admit(program)
    return programs


def _rng_copy(db: ProgramDatabase) -> random.Random:
    clone = random.Random()
    clone.setstate(db._islands._rng.getstate())
    return clone


# -- visit-balanced weights and plans --------------------------------------


def test_weight_combines_power_law_rank_and_offspring_penalty():
    policy = VisitBalancedPolicy(offspring_alpha=1.0, rank_exponent=1.0)
    assert visit_balanced_weight(0, 0, policy) == Fraction(1)
    assert visit_balanced_weight(1, 0, policy) == Fraction(1, 2)
    assert visit_balanced_weight(0, 3, policy) == Fraction(1, 4)
    assert visit_balanced_weight(3, 1, policy) == Fraction(1, 8)
    flat = VisitBalancedPolicy(offspring_alpha=0.0, rank_exponent=0.0)
    assert visit_balanced_weight(7, 9, flat) == Fraction(1)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"offspring_alpha": -0.1},
        {"rank_exponent": float("nan")},
        {"rank_exponent": 9.0},
        {"offspring_alpha": True},
        {"offspring_alpha": "1"},
    ],
)
def test_policy_rejects_out_of_range_exponents(kwargs):
    with pytest.raises(ValueError):
        VisitBalancedPolicy(**kwargs)


def test_competition_ranks_share_ties():
    programs = [_program(0, 0.9), _program(1, 0.5), _program(2, 0.5), _program(3, 0.1)]
    assert competition_ranks(programs) == [0, 1, 1, 3]


def test_plan_probabilities_are_exact_and_penalize_visited_parents():
    pool = [_program(i, 0.2 * (i + 1)) for i in range(3)]  # cand-2 is best
    policy = VisitBalancedPolicy(offspring_alpha=1.0, rank_exponent=1.0)
    plan = plan_visit_balanced_parent(pool, {}, policy, random.Random(0))
    assert plan.ordered_ids == ("cand-2", "cand-1", "cand-0")
    # weights 1, 1/2 and the binary float nearest 1/3, all exact Fractions
    weights = [Fraction(1), Fraction(1, 2), Fraction(1 / 3)]
    total = sum(weights)
    assert plan.probabilities == {
        "cand-2": weights[0] / total,
        "cand-1": weights[1] / total,
        "cand-0": weights[2] / total,
    }
    assert abs(float(plan.probabilities["cand-2"]) - 6 / 11) < 1e-12
    visited = plan_visit_balanced_parent(pool, {"cand-2": 5}, policy, random.Random(0))
    # best now weighs 1/6, equal-best is cand-1 at 1/2
    visited_weights = [Fraction(1 / 6), Fraction(1, 2), Fraction(1 / 3)]
    assert visited.probabilities["cand-2"] == visited_weights[0] / sum(visited_weights)
    assert visited.probabilities["cand-2"] < plan.probabilities["cand-2"]
    assert sum(visited.probabilities.values()) == 1


def test_plan_draws_once_and_empty_pool_draws_nothing():
    rng = random.Random(3)
    state = rng.getstate()
    empty = plan_visit_balanced_parent([], {}, VisitBalancedPolicy(), rng)
    assert empty.selected is None and empty.draws == [] and rng.getstate() == state
    pool = [_program(0, 0.5)]
    single = plan_visit_balanced_parent(pool, {}, VisitBalancedPolicy(), rng)
    assert single.selected.id == "cand-0"
    assert single.selected_probability == 1
    expected = random.Random(3)
    expected.random()
    assert rng.getstate() == expected.getstate()


def test_empirical_frequencies_follow_exact_probabilities():
    pool = [_program(i, 0.2 * (i + 1)) for i in range(3)]
    counts = {"cand-2": 3, "cand-1": 1}
    policy = VisitBalancedPolicy(offspring_alpha=1.0, rank_exponent=1.0)
    rng = random.Random(2026)
    tally: Counter[str] = Counter()
    trials = 6000
    for _ in range(trials):
        plan = plan_visit_balanced_parent(pool, counts, policy, rng)
        tally[plan.selected.id] += 1
    for program_id, probability in plan.probabilities.items():
        assert abs(tally[program_id] / trials - float(probability)) < 0.03


def test_replay_plan_rejects_tampered_weights():
    pool = [_program(i, 0.3 * (i + 1)) for i in range(3)]
    rng = random.Random(5)
    before = rng.getstate()
    plan = plan_visit_balanced_parent(pool, {"cand-0": 2}, VisitBalancedPolicy(), rng)
    record = plan.plan_record()
    assert record["schema"] == VISIT_BALANCED_PLAN_SCHEMA
    replay_rng = random.Random()
    replay_rng.setstate(before)
    assert replay_visit_balanced_plan(record, replay_rng) == [plan.selected.id]
    tampered = dict(record, offspring_counts=[0, 0, 0])
    replay_rng.setstate(before)
    with pytest.raises(ValueError, match="weights"):
        replay_visit_balanced_plan(tampered, replay_rng)
    with pytest.raises(ValueError):
        replay_visit_balanced_plan({"schema": "other"}, replay_rng)


# -- ProgramDatabase integration -------------------------------------------


def test_database_visit_balanced_decision_records_pool_odds_and_replays(tmp_path):
    db = _db(tmp_path, parent_selection_strategy=VISIT_BALANCED_STRATEGY)
    _populate(db)
    for _ in range(3):
        db.admit(_program(90 + _, 0.05, parent_id="cand-3"))  # cand-3 visited
    replay_rng = _rng_copy(db)
    parent = db.sample(VISIT_BALANCED_STRATEGY)
    decision = db.last_sampling_decision()
    assert decision["probability_model"] == VISIT_BALANCED_PROBABILITY_MODEL
    assert decision["strategy"] == decision["effective_strategy"] == VISIT_BALANCED_STRATEGY
    assert decision["selected_program_ids"] == [parent.id]
    assert decision["rng"]["consumed"] is True
    plan = decision["visit_balanced_plan"]
    index = plan["ordered_program_ids"].index("cand-3")
    assert plan["offspring_counts"][index] == 3
    exact = {
        entry["program_id"]: Fraction(entry["selection_probability_exact"])
        for entry in decision["candidates"]
    }
    assert sum(exact.values()) == 1
    assert set(exact) == set(decision["candidate_pool_ids"])
    assert decision["policy_metadata"]["visit_balanced_policy"] == {
        "offspring_alpha": 1.0,
        "rank_exponent": 1.0,
    }
    assert replay_sampling_decision(decision, replay_rng) == [parent.id]
    assert replay_rng.getstate() == db._islands._rng.getstate()


def test_database_visit_balanced_is_seed_deterministic(tmp_path):
    picks = []
    for name in ("a", "b"):
        db = _db(tmp_path, seed=99, name=name)
        _populate(db, 5)
        picks.append([db.sample(VISIT_BALANCED_STRATEGY).id for _ in range(8)])
    assert picks[0] == picks[1]


def test_llm_failure_without_admission_counts_as_offspring(tmp_path):
    db = _db(tmp_path)
    parent, *_ = _populate(db, 2)
    child = Program(
        id="cand-fail",
        code="x=0",
        fitness=0.0,
        parent_id=parent.id,
        lineage=[parent.id],
        evaluation={"is_valid": False, "error": "llm_mutation_failed"},
    )
    db.log_failure(child, parent, "", "llm_mutation_failed", None)
    assert db._islands.offspring_counts() == {parent.id: 1}


def test_default_sampling_and_snapshot_are_unchanged_by_offspring_tracking(tmp_path):
    reference = _db(tmp_path, seed=4, name="ref")
    tracked = _db(tmp_path, seed=4, name="tracked")
    for db in (reference, tracked):
        _populate(db)
    tracked.admit(_program(50, 0.05, parent_id="cand-1"))
    reference.admit(_program(50, 0.05, parent_id="cand-1"))
    for strategy in ("explore", "exploit", "explore", "novelty"):
        assert reference.sample(strategy).id == tracked.sample(strategy).id
    snapshot = tracked.archive_state_snapshot()
    assert "offspring_count_by_program_id" not in snapshot
    assert tracked.shinka_sampling_enabled is False


def test_offspring_counts_round_trip_through_state_snapshot(tmp_path):
    db = _db(tmp_path, parent_selection_strategy=VISIT_BALANCED_STRATEGY)
    _populate(db)
    db.admit(_program(60, 0.05, parent_id="cand-2"))
    db.admit(_program(61, 0.05, parent_id="cand-2"))
    snapshot = db.archive_state_snapshot()
    assert snapshot["offspring_count_by_program_id"] == {"cand-2": 2}
    validated = validate_archive_state_snapshot(json.loads(json.dumps(snapshot)))
    assert validated["offspring_count_by_program_id"] == {"cand-2": 2}
    restored = _db(tmp_path, name="restored")
    restored._islands.restore_cursor_state(snapshot)
    assert restored._islands.offspring_counts() == {"cand-2": 2}
    bad = dict(snapshot, offspring_count_by_program_id={"cand-2": 0})
    with pytest.raises(ArchiveStateRestoreError):
        validate_archive_state_snapshot(bad)


def test_config_accepts_visit_balanced_and_validates_shinka_fields(tmp_path):
    Config(parent_selection_strategy="visit_balanced").validate()
    for kwargs in (
        {"visit_balanced_offspring_alpha": -1.0},
        {"novelty_rejection_mode": "drop"},
        {"novelty_similarity_threshold": 0.0},
        {"novelty_max_comparisons": 0},
    ):
        with pytest.raises(ConfigError):
            Config(**kwargs).validate()


# -- novelty rejection -----------------------------------------------------


def test_novelty_exact_canonical_duplicate_is_rejected_with_typed_reason():
    archive = [_program(0, 0.5, code="def f(a):\n    return a + 1\n")]
    policy = NoveltyPolicy(mode="reject", similarity_threshold=0.9)
    verdict = check_candidate_novelty(
        {"main.py": "def f(a):   # reformatted\n    return (a + 1)\n"}, archive, policy
    )
    assert verdict.rejected and verdict.reason == "exact_canonical_duplicate"
    record = verdict.to_record()
    assert record["schema"] == NOVELTY_CHECK_SCHEMA
    assert record["max_similarity_exact"] == "1/1"
    assert record["nearest_program_id"] == "cand-0"


def test_novelty_near_duplicate_warns_or_rejects_and_novel_code_passes():
    base = "\n".join(f"v{i} = compute({i}, scale=2)" for i in range(40)) + "\n"
    near = base.replace("v39 = compute(39, scale=2)", "v39 = compute(39, scale=3)")
    novel = "import math\n\ndef area(r):\n    return math.pi * r * r\n"
    archive = [_program(0, 0.5, code=base)]
    warn = check_candidate_novelty(
        {"main.py": near}, archive, NoveltyPolicy(mode="warn", similarity_threshold=0.9)
    )
    assert warn.action == "warn" and warn.reason == "near_duplicate"
    assert Fraction(0.9) <= warn.max_similarity < 1
    reject = check_candidate_novelty(
        {"main.py": near}, archive, NoveltyPolicy(mode="reject", similarity_threshold=0.9)
    )
    assert reject.rejected and reject.reason == "near_duplicate"
    passed = check_candidate_novelty(
        {"main.py": novel}, archive, NoveltyPolicy(mode="reject", similarity_threshold=0.9)
    )
    assert passed.action == "accept" and passed.reason == "novel"


def test_novelty_is_bounded_and_deterministic():
    archive = [_program(i, 0.01 * i, code=f"value = {i} * {i} + {i}\n") for i in range(30)]
    policy = NoveltyPolicy(mode="reject", similarity_threshold=0.99, max_comparisons=5)
    candidate = {"main.py": "def other():\n    return 'different'\n"}
    first = check_candidate_novelty(candidate, archive, policy)
    second = check_candidate_novelty(candidate, list(reversed(archive)), policy)
    assert first.to_record() == second.to_record()
    assert first.comparisons == 5 and first.reference_pool_size == 30
    assert first.to_record()["comparisons_truncated"] is True
    # A duplicate of a program outside the best-5 window is not found.
    hidden = check_candidate_novelty({"main.py": archive[0].code}, archive, policy)
    assert hidden.reason == "novel"
    found = check_candidate_novelty({"main.py": archive[-1].code}, archive, policy)
    assert found.reason == "exact_canonical_duplicate" and found.comparisons == 1


def test_novelty_off_and_empty_archive_reasons():
    off = check_candidate_novelty({"main.py": "x=1"}, [_program(0, 0.5)], NoveltyPolicy())
    assert off.reason == "novelty_check_disabled" and off.comparisons == 0
    empty = check_candidate_novelty({"main.py": "x=1"}, [], NoveltyPolicy(mode="warn"))
    assert empty.reason == "empty_archive" and empty.action == "accept"
    with pytest.raises(ValueError):
        NoveltyPolicy(mode="reject", similarity_threshold=1.5)


def test_novelty_compares_non_python_files_as_text_and_scopes_by_path():
    archive = [
        Program(
            id="cand-0",
            files={"main.py": "x = 1\n", "notes.txt": "alpha beta gamma delta"},
            fitness=0.5,
            evaluation={"is_valid": True},
        )
    ]
    # Threshold 1.0: only identical path-scoped shingle sets count.
    policy = NoveltyPolicy(mode="reject", similarity_threshold=1.0)
    same = check_candidate_novelty(
        {"main.py": "x=1", "notes.txt": "alpha  beta\ngamma delta"}, archive, policy
    )
    assert same.reason == "exact_canonical_duplicate"
    moved = check_candidate_novelty(
        {"main.py": "x=1", "other.txt": "alpha beta gamma delta"}, archive, policy
    )
    assert moved.reason == "novel"


def test_database_counts_novelty_verdicts_for_the_manifest(tmp_path):
    db = _db(tmp_path, novelty_rejection_mode="reject", novelty_similarity_threshold=0.9)
    _populate(db, 2)
    assert db.shinka_sampling_enabled is True
    duplicate = db.check_candidate_novelty({"main.py": "x=" + "1" * 41})
    novel = db.check_candidate_novelty({"main.py": "print('hello world')\n"})
    assert duplicate.rejected and not novel.rejected
    stats = db.shinka_sampling_statistics()
    assert stats["schema"] == SHINKA_SAMPLING_STATISTICS_SCHEMA
    assert stats["novelty"]["checked"] == 2
    assert stats["novelty"]["rejected"] == stats["novelty"]["rejected_near_duplicates"] == 1
    assert stats["novelty"]["by_reason"]["exact_canonical_duplicate"] == 1
    assert stats["novelty"]["by_reason"]["novel"] == 1
    off = _db(tmp_path, name="off")
    off.check_candidate_novelty({"main.py": "x=1"})
    assert off.shinka_sampling_statistics()["novelty"]["checked"] == 0


# -- evolve() integration (offline fake LLM) --------------------------------


class _FakeLLM:
    def __init__(self, diff: str):
        self.diff = diff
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
            "output_chars": len(self.diff),
        }
        self.call_history.append(call)
        self.last_call = call
        if self._sink is not None:
            self._sink(call)
        return self.diff, 0

    def record_reward(self, idx, reward, call_id=None):
        self.rewards.append(reward)
        return {"record_type": "reward", "call_id": call_id, "backend_idx": idx,
                "reward": reward, "reward_raw": reward, "rewarded": True}


def _problem(tmp_path: Path) -> Problem:
    problem_dir = tmp_path / "problem"
    problem_dir.mkdir(parents=True, exist_ok=True)
    (problem_dir / "validate.py").write_text(
        "def evaluate(code):\n"
        "    score = 1.0 if 'x=2' in code else 0.25\n"
        "    return {'score': score, 'is_valid': True}\n",
        encoding="utf-8",
    )
    return Problem(
        name="shinka",
        task_description="Improve x.",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=problem_dir / "validate.py",
        initial_programs=["x=1\n"],
        problem_dir=problem_dir,
    )


def _evolve(tmp_path: Path, name: str, diff: str, **config_kwargs):
    config = Config(
        max_generations=1,
        mutation_mode="diff",
        log_dir=str(tmp_path / "runs"),
        problem_name=name,
        **config_kwargs,
    )
    real_evaluate = loop_module.CascadeEvaluator.evaluate
    evaluated: list[str] = []

    def counting_evaluate(self, workspace, *args, **kwargs):
        if kwargs.get("diff_error") is None:
            evaluated.append(workspace.code)
        return real_evaluate(self, workspace, *args, **kwargs)

    with (
        patch.object(loop_module, "build_llm", return_value=_FakeLLM(diff)),
        patch.object(loop_module.CascadeEvaluator, "evaluate", counting_evaluate),
    ):
        evolve(_problem(tmp_path), config)
    run_dir = tmp_path / "runs" / name
    history = [
        json.loads(line)
        for line in (run_dir / "history.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    return history, evaluated, manifest


REFORMAT_DIFF = "<<<SEARCH\nx=1\n===\nx =  1\n>>>REPLACE"


def test_evolve_rejects_near_duplicate_before_evaluation_and_records_manifest(tmp_path):
    history, evaluated, manifest = _evolve(
        tmp_path,
        "reject",
        REFORMAT_DIFF,
        novelty_rejection_mode="reject",
        parent_selection_strategy=VISIT_BALANCED_STRATEGY,
    )
    assert evaluated == ["x=1\n"]  # only the seed ran
    candidate = history[-1]
    assert candidate["metadata"]["novelty_check"]["reason"] == "exact_canonical_duplicate"
    assert candidate["metadata"]["novelty_check"]["action"] == "reject"
    assert candidate["evaluation"]["error"] == NOVELTY_DIFF_ERROR
    assert candidate["metadata"]["parent_selection"]["strategy"] == VISIT_BALANCED_STRATEGY
    stats = manifest["runtime"]["shinka_sampling"]
    assert stats["novelty"]["rejected_near_duplicates"] == 1
    assert stats["visit_balanced"]["decisions"] == 1
    assert stats["visit_balanced"]["total_offspring"] == 1


def test_evolve_default_config_has_no_shinka_runtime_section(tmp_path):
    history, evaluated, manifest = _evolve(tmp_path, "default", REFORMAT_DIFF)
    assert evaluated == ["x=1\n", "x =  1\n"]
    assert "novelty_check" not in history[-1]["metadata"]
    assert "shinka_sampling" not in manifest["runtime"]
