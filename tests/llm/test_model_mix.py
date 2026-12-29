from copy import deepcopy

import pytest

from libreevolve.llm import model_mix
from libreevolve.llm.bandit_policies import FAST_LANE, STRONG_LANE
from libreevolve.llm.model_mix import Budget, Schedule, allocate_calls, compare_schedules


def test_allocation_is_exact_and_ties_are_deterministic():
    assert allocate_calls(5, {FAST_LANE: 0.5, STRONG_LANE: 0.5}) == {
        FAST_LANE: 3, STRONG_LANE: 2
    }
    assert allocate_calls(7, {FAST_LANE: 0.7, STRONG_LANE: 0.3}) == {
        FAST_LANE: 5, STRONG_LANE: 2
    }
    with pytest.raises(ValueError):
        allocate_calls(2, {FAST_LANE: 0.2, STRONG_LANE: 0.2})


@pytest.mark.parametrize("allowance,shares,expected", [
    (50, (0.29, 0.71), (15, 35)),
    (50, (0.71, 0.29), (36, 14)),
    (50, (0.290000000029, 0.710000000071), (15, 35)),
    (10**20 + 1, (0.5, 0.5), (50000000000000000001, 50000000000000000000)),
])
def test_allocation_uses_exact_normalized_decimal_remainders(allowance, shares, expected):
    assert allocate_calls(allowance, dict(zip((FAST_LANE, STRONG_LANE), shares))) == dict(
        zip((FAST_LANE, STRONG_LANE), expected)
    )


def test_comparison_tracks_failures_quality_and_partial_coverage():
    budget = Budget(seeds=(1, 2, 3, 4, 5), compute_limits={"steps": 10})
    fixtures = {
        seed: {
            FAST_LANE: {"status": "ok", "latency_sec": 1, "reward": 0.5,
                        "usage": {"total_tokens": 0}, "cost_estimate": {"cost_microusd": 0}},
            STRONG_LANE: {"status": "error" if seed == 1 else "ok", "latency_sec": 2,
                          "reward": None if seed == 1 else 1.0},
        }
        for seed in budget.seeds
    }
    # One observed zero and one unknown must not become a known total.
    del fixtures[2][FAST_LANE]["usage"]
    schedules = [
        Schedule("fast", budget, {FAST_LANE: 1, STRONG_LANE: 0}),
        Schedule("strong", budget, {FAST_LANE: 0, STRONG_LANE: 1}),
        Schedule("mixed", budget, {FAST_LANE: 0.6, STRONG_LANE: 0.4}),
    ]
    results = compare_schedules(schedules, fixtures)
    for report in results.values():
        assert set(report["lanes"]) == {FAST_LANE, STRONG_LANE}
        for lane in report["lanes"].values():
            assert lane["target_calls"] == lane["calls"]
            assert lane["latency_coverage"]["calls"] == lane["calls"]
            if lane["calls"] == 0:
                assert lane["wall_clock_seconds"] is None
                assert lane["latency_coverage"]["total"] is None
                for field in ("input_tokens", "output_tokens", "total_tokens", "cost_microusd"):
                    assert lane[field] is lane["coverage"][field]["total"] is None
    fast = results["fast"]["lanes"][FAST_LANE]
    assert fast["calls"] == fast["successes"] == 5
    assert fast["mean_reward"] == 0.5
    assert fast["wall_clock_seconds"] == 5
    assert fast["coverage"]["total_tokens"] == {"reported": 4, "calls": 5, "total": None, "observed_total": 0}
    assert fast["coverage"]["cost_microusd"]["total"] == 0
    strong = results["strong"]["lanes"][STRONG_LANE]
    assert strong["failures"] == 1 and strong["successes"] == 4
    assert strong["rewarded_calls"] == 4 and strong["mean_reward"] == 1
    assert strong["coverage"]["total_tokens"]["total"] is None
    mixed = results["mixed"]["lanes"]
    assert mixed[FAST_LANE]["calls"] == mixed[FAST_LANE]["target_calls"] == 3
    assert mixed[STRONG_LANE]["calls"] == mixed[STRONG_LANE]["target_calls"] == 2


def test_rejects_incomparable_or_missing_fixtures_before_observation():
    budget = Budget((1, 2), {"steps": 4})
    schedules = [Schedule("a", budget, {FAST_LANE: 1, STRONG_LANE: 0}),
                 Schedule("b", Budget((1, 2), {"steps": 5}), {FAST_LANE: 1, STRONG_LANE: 0})]
    with pytest.raises(ValueError, match="budget"):
        compare_schedules(schedules, {})
    with pytest.raises(ValueError, match="fixture"):
        compare_schedules(schedules[:1], {1: {FAST_LANE: {"status": "ok"}}})
    with pytest.raises(ValueError, match="lane"):
        compare_schedules([Schedule("a", budget, {FAST_LANE: 0, STRONG_LANE: 1})],
                          {1: {FAST_LANE: {}}, 2: {FAST_LANE: {}}})


def test_budget_snapshots_mutable_inputs():
    seeds = [1, 2]
    limits = {"steps": 4}
    first = Budget(seeds, limits)
    limits["steps"] = 5
    seeds.append(3)
    second = Budget((1, 2), limits)

    assert first.compute_limits == {"steps": 4}
    assert first.seeds == (1, 2)
    with pytest.raises(TypeError):
        first.compute_limits["steps"] = 5
    shares = {FAST_LANE: 1, STRONG_LANE: 0}
    with pytest.raises(ValueError, match="incomparable budgets"):
        compare_schedules([Schedule("a", first, shares), Schedule("b", second, shares)], {})


@pytest.mark.parametrize("shares", [
    {FAST_LANE: -1, STRONG_LANE: 2}, {FAST_LANE: float('nan'), STRONG_LANE: 0},
    {FAST_LANE: 1}, {FAST_LANE: True, STRONG_LANE: 0},
])
def test_invalid_shares_rejected(shares):
    with pytest.raises(ValueError):
        allocate_calls(3, shares)


def test_missing_latency_and_invalid_usage_are_unknown():
    budget = Budget((1, 2), {"steps": 1})
    schedule = Schedule("fast", budget, {FAST_LANE: 1, STRONG_LANE: 0})
    fixtures = {1: {FAST_LANE: {"status": "ok", "latency_sec": 0,
                                "usage": {"total_tokens": 0}}},
                2: {FAST_LANE: {"status": "error", "usage": {"total_tokens": -1}}}}
    lane = compare_schedules([schedule], fixtures)["fast"]["lanes"][FAST_LANE]
    assert lane["wall_clock_seconds"] is None
    assert lane["latency_coverage"]["observed_total"] == 0
    assert lane["throughput_successes_per_second"] is None
    assert lane["total_tokens"] is None and lane["tokens_per_success"] is None


def test_invalid_inputs_and_equal_budgets():
    with pytest.raises(ValueError, match="seeds"):
        Budget((1, 1), {"steps": 1})
    with pytest.raises(ValueError, match="limits"):
        Budget((1,), {"steps": float("inf")})
    budget = Budget((1,), {"steps": 1})
    s = Schedule("a", budget, {FAST_LANE: 1, STRONG_LANE: 0})
    with pytest.raises(ValueError, match="unique"):
        compare_schedules([s, s], {})
    with pytest.raises(ValueError, match="status"):
        compare_schedules([s], {1: {FAST_LANE: {}}})
    with pytest.raises(ValueError, match="reward"):
        compare_schedules([s], {1: {FAST_LANE: {"status": "ok", "reward": float("nan")}}})


@pytest.mark.parametrize("status,reward", [
    ("ok", -0.1), ("ok", 2), ("error", 0.1), ("error", 1),
])
def test_rejects_invalid_fixture_rewards_before_replay(status, reward, mocker):
    budget = Budget((1, 2), {"steps": 1})
    schedule = Schedule("fast", budget, {FAST_LANE: 1, STRONG_LANE: 0})
    fixtures = {
        1: {FAST_LANE: {"status": "ok", "reward": 1}},
        2: {FAST_LANE: {"status": status, "reward": reward}},
    }
    observe = mocker.spy(model_mix.LaneTelemetry, "observe_call_record")
    with pytest.raises(ValueError, match="reward"):
        compare_schedules([schedule], fixtures)
    observe.assert_not_called()


@pytest.mark.parametrize("status", ["ok", "error"])
def test_zero_reward_is_counted_and_missing_reward_is_skipped(status):
    budget = Budget((1, 2), {"steps": 1})
    schedule = Schedule("strong", budget, {FAST_LANE: 0, STRONG_LANE: 1})
    fixtures = {
        1: {STRONG_LANE: {"status": status}},
        2: {STRONG_LANE: {"status": status, "reward": 0}},
    }
    lane = compare_schedules([schedule], fixtures)["strong"]["lanes"][STRONG_LANE]
    assert lane["rewarded_calls"] == 1
    assert lane["mean_reward"] == lane["admissions"] == lane["breakthroughs"] == 0


def test_summarize_schedules_aggregates_whole_mix_without_averaging_rates():
    budget = Budget((11, 12, 13, 14), {"steps": 10})
    schedule = Schedule(
        "three-fast-one-strong", budget, {FAST_LANE: 0.75, STRONG_LANE: 0.25}
    )
    fixtures = {
        11: {FAST_LANE: {"status": "ok", "latency_sec": 1, "reward": 1,
                         "usage": {"total_tokens": 10}}},
        12: {FAST_LANE: {"status": "ok", "latency_sec": 1, "reward": 0,
                         "usage": {"total_tokens": 20}}},
        13: {STRONG_LANE: {"status": "ok", "latency_sec": 5, "reward": 0.5}},
        14: {FAST_LANE: {"status": "error", "latency_sec": 1, "reward": 0,
                         "usage": {"total_tokens": 30}}},
    }
    original = deepcopy(fixtures)

    reports = compare_schedules([schedule], fixtures)
    totals = model_mix._summarize_schedules(reports)[schedule.name]

    assert totals["calls"] == 4
    assert totals["successes"] == 3
    assert totals["failures"] == 1
    assert totals["rewarded_calls"] == 4
    assert totals["mean_reward"] == 0.375
    assert totals["wall_clock_seconds"] == 8
    assert totals["throughput_successes_per_second"] == 0.375
    assert totals["total_tokens"] is None
    assert fixtures == original


def test_summarize_schedules_distinguishes_missing_and_zero_rewards_and_ignores_idle_lane():
    budget = Budget((1, 2), {"steps": 1})
    schedule = Schedule("fast-only", budget, {FAST_LANE: 1, STRONG_LANE: 0})
    fixtures = {
        1: {FAST_LANE: {"status": "ok", "latency_sec": 2, "reward": 0,
                        "usage": {"total_tokens": 0}}},
        2: {FAST_LANE: {"status": "ok", "latency_sec": 0,
                        "usage": {"total_tokens": 7}}},
    }

    totals = model_mix._summarize_schedules(
        compare_schedules([schedule], fixtures)
    )[schedule.name]

    assert totals["calls"] == 2 and totals["successes"] == 2 and totals["failures"] == 0
    assert totals["rewarded_calls"] == 1
    assert totals["mean_reward"] == 0
    assert totals["wall_clock_seconds"] == 2
    assert totals["throughput_successes_per_second"] == 1
    assert totals["total_tokens"] == 7


def test_summarize_schedules_leaves_zero_second_throughput_unknown():
    budget = Budget((1,), {"steps": 1})
    schedule = Schedule("instant", budget, {FAST_LANE: 1, STRONG_LANE: 0})
    fixtures = {1: {FAST_LANE: {"status": "ok", "latency_sec": 0}}}

    totals = model_mix._summarize_schedules(
        compare_schedules([schedule], fixtures)
    )[schedule.name]

    assert totals["wall_clock_seconds"] == 0
    assert totals["throughput_successes_per_second"] is None
