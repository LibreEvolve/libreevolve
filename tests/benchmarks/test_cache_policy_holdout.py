"""Offline workload, score and metadata checks for the cache-policy evaluator."""
from collections import Counter

import pytest

from libreevolve.problems.benchmarks.cache_policy.holdout_eval import (
    PolicyFactory, SuiteScore, evaluate_development, evaluate_holdout,
)
from libreevolve.problems.benchmarks.cache_policy.simulator import (
    Access, Decision, LRU, Policy, Way,
)


@pytest.mark.parametrize("evaluate", [evaluate_development, evaluate_holdout])
def test_lru_baseline_is_one_and_repeatable(evaluate):
    result = evaluate(LRU)
    assert result == evaluate(LRU)
    assert result.score == 1.0
    assert all(row.policy == row.lru for row in result.traces)


def test_holdout_has_distinct_streaming_thrashing_and_zipfian_workloads():
    def capture(evaluate):
        instances = []

        def factory() -> Policy:
            lines: list[int] = []
            instances.append(lines)
            lru = LRU()

            def policy(access: Access, ways: tuple[Way, ...]) -> Decision:
                if not lines:
                    assert all(not way.valid for way in ways)
                lines.append(access.line)
                return lru(access, ways)

            return policy

        result: SuiteScore = evaluate(factory)
        assert len(instances) == 3
        return instances, result

    development, _ = capture(evaluate_development)
    holdout, result = capture(evaluate_holdout)
    assert set().union(*development).isdisjoint(set().union(*holdout))
    assert [row.workload for row in result.traces] == ["streaming", "thrashing", "zipfian"]
    assert [len(trace) for trace in holdout] == [96, 96, 256]

    streaming, thrashing, zipfian = holdout
    assert streaming == list(range(streaming[0], streaming[0] + 96))
    assert thrashing[:6] * 16 == thrashing
    assert len(set(thrashing)) == 6
    assert len({line % 4 for line in thrashing}) == 1
    counts = Counter(zipfian)
    first = min(counts)
    assert counts[first] > counts[first + 1] > counts[first + 15]
    assert 0 < result.traces[2].policy.hit_rate < 1


def _first_victim(state: int) -> PolicyFactory:
    def factory() -> Policy:
        def policy(access: Access, ways: tuple[Way, ...]) -> Decision:
            selected = access.hit_way
            if selected is None:
                selected = next((i for i, way in enumerate(ways) if not way.valid), 0)
            return Decision(selected, (state,) * len(ways))

        return policy

    return factory


def test_policy_score_uses_total_misses_and_reports_per_workload_hit_rates():
    result = evaluate_holdout(_first_victim(255))
    streaming, thrashing, _ = result.traces
    assert streaming.policy.hits == streaming.lru.hits == 0
    assert thrashing.lru.misses == 96
    assert thrashing.policy.misses == 51
    assert thrashing.policy.hit_rate == 45 / 96
    assert result.score > 1.0
    assert result.score == (
        sum(row.lru.misses for row in result.traces) / sum(row.policy.misses for row in result.traces)
    )


def test_holdout_rejects_state_above_eight_bit_budget():
    with pytest.raises(ValueError, match="state bit budget exceeded"):
        evaluate_holdout(_first_victim(256))
