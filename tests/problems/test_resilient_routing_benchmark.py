import math
import random
from fractions import Fraction

import pytest

from libreevolve.problems.benchmarks.resilient_routing import (
    Allocation, Demand, Link, Network, equal_cost, evaluate, evaluate_state,
    failure_scenarios,
)


def diamond():
    return Network((Link('sa', 's', 'a', 4), Link('at', 'a', 't', 4),
                    Link('sb', 's', 'b', 4), Link('bt', 'b', 't', 4)),
                   (Demand('d', 's', 't', 8),))


def test_diamond_metrics_and_disconnected_cut():
    net = diamond()
    result = evaluate_state(net, equal_cost(net, frozenset()), frozenset())
    assert result.max_utilization == 1
    assert result.delivered_throughput == 8
    one = frozenset({'sa'})
    result = evaluate_state(net, equal_cost(net, one), one)
    assert result.max_utilization == 2
    assert result.delivered_throughput == 4
    cut = frozenset({'sa', 'sb'})
    result = evaluate_state(net, equal_cost(net, cut), cut)
    assert result.delivered_throughput == 0
    assert result.disconnected == ('d',)
    with pytest.raises(ValueError):
        evaluate_state(net, (Allocation('d', ('sa', 'at'), 8),), cut)


@pytest.mark.parametrize('allocation', [
    Allocation('d', ('sa', 'at'), 7),
    Allocation('d', ('sa', 'at'), 9),
    Allocation('d', ('sa', 'bt'), 8),
    Allocation('d', ('sa',), 8),
    Allocation('d', ('sa', 'at'), -1),
    Allocation('d', ('sa', 'at'), float('nan')),
    Allocation('other', ('sa', 'at'), 8),
    Allocation('d', ('sa', 'missing'), 8),
])
def test_reject_invalid_allocations(allocation):
    with pytest.raises(ValueError):
        evaluate_state(diamond(), (allocation,), frozenset())


def test_failed_link_and_missing_connected_allocation_rejected():
    with pytest.raises(ValueError):
        evaluate_state(diamond(), (Allocation('d', ('sa', 'at'), 8),), frozenset({'sa'}))
    with pytest.raises(ValueError):
        evaluate_state(diamond(), (), frozenset())
    with pytest.raises(ValueError):
        evaluate_state(diamond(), (), frozenset({'unknown'}))


def test_failure_sampling_is_local_distinct_and_bounded():
    net = diamond()
    random.seed(31)
    expected = random.random()
    random.seed(31)
    scenarios = failure_scenarios(net, double_samples=3, seed=7)
    assert random.random() == expected
    assert scenarios == failure_scenarios(net, double_samples=3, seed=7)
    assert len(scenarios) == 7 and len(set(scenarios)) == 7
    assert sum(len(s) == 1 for s in scenarios) == 4
    assert len(failure_scenarios(net, double_samples=100, seed=7)) == 10
    with pytest.raises(ValueError):
        failure_scenarios(net, double_samples=-1)


def test_backup_policy_improves_single_failure_worst_throughput():
    net = Network((Link('direct', 's', 't', 2), Link('sa', 's', 'a', 8),
                   Link('at', 'a', 't', 8), Link('sb', 's', 'b', 8),
                   Link('bt', 'b', 't', 8)), (Demand('d', 's', 't', 8),))

    def backup(network, failed):
        if 'sa' not in failed and 'at' not in failed:
            return (Allocation('d', ('sa', 'at'), 8),)
        if 'sb' not in failed and 'bt' not in failed:
            return (Allocation('d', ('sb', 'bt'), 8),)
        return equal_cost(network, failed)

    baseline = evaluate(net, equal_cost, double_samples=0)
    improved = evaluate(net, backup, double_samples=0)
    assert baseline.normal.max_utilization == 4
    assert baseline.worst_throughput == 2
    assert improved.worst_throughput == 8


def test_topology_validation():
    with pytest.raises(ValueError):
        Network((Link('x', 's', 't', 0),), ())
    with pytest.raises(ValueError):
        Network((Link('x', 's', 't', 1), Link('x', 'a', 'b', 1)), ())
    with pytest.raises(ValueError):
        Network((), (Demand('d', 's', 's', 1),))


def test_shared_link_bottleneck_and_extreme_small_utilization():
    net = Network((Link('x', 's', 't', 10),),
                  (Demand('a', 's', 't', 8), Demand('b', 't', 's', 12)))
    result = evaluate_state(net, equal_cost(net, frozenset()))
    assert result.max_utilization == 2
    assert result.delivered_throughput == 10
    tiny = Network((Link('x', 's', 't', 1e300),), (Demand('a', 's', 't', 1e-300),))
    assert evaluate_state(tiny, equal_cost(tiny, frozenset())).delivered_throughput == 1e-300


def test_subnormal_delivery_is_accumulated_before_rounding():
    unit = float.fromhex('0x0.0000000000001p-1022')
    net = Network((Link('x', 's', 't', unit),),
                  (Demand('d', 's', 't', 2 * unit),))
    unsplit = (Allocation('d', ('x',), 2 * unit),)
    split = (Allocation('d', ('x',), unit),) * 2
    assert evaluate_state(net, unsplit).delivered_throughput == unit
    assert evaluate_state(net, split).delivered_throughput == unit


def test_no_failures_and_repeated_or_wrong_way_paths():
    net = Network((), (Demand('d', 's', 't', 3),))
    result = evaluate(net, equal_cost)
    assert result.normal.disconnected == ('d',)
    assert result.worst_throughput == 0
    with pytest.raises(ValueError):
        evaluate_state(diamond(), (Allocation('d', ('sa', 'sa', 'sa', 'at'), 8),))


@pytest.mark.parametrize('units', [1, 3])
def test_equal_cost_conserves_subnormal_demand_after_either_failure(units):
    unit = math.ulp(0.0)
    amount = units * unit
    net = Network((Link('a', 's', 't', 1), Link('b', 's', 't', 1)),
                  (Demand('d', 's', 't', amount),))
    result = evaluate(net, equal_cost)
    assert result.normal.delivered_throughput == amount
    assert {failed: state.delivered_throughput for failed, state in result.scenarios} == {
        frozenset({'a'}): amount, frozenset({'b'}): amount,
    }
    expected = (Allocation('d', ('a',), ((units + 1) // 2) * unit),)
    if units == 3:
        expected += (Allocation('d', ('b',), unit),)
    assert equal_cost(net, frozenset()) == expected


def test_equal_cost_distributes_rounding_remainder_for_normal_demand():
    net = Network(tuple(Link(name, 's', 't', 1) for name in 'abc'),
                  (Demand('d', 's', 't', 1.0),))
    shares = [a.amount for a in equal_cost(net, frozenset())]
    assert sum(map(Fraction, shares)) == 1
    assert max(shares) - min(shares) == math.ulp(1 / 3)


def test_zero_shares_still_count_toward_path_limit(monkeypatch):
    from libreevolve.problems.benchmarks import resilient_routing

    monkeypatch.setattr(resilient_routing, 'MAX_PATHS', 3)
    net = Network((Link('a', 's', 't', 1), Link('b', 's', 't', 1)),
                  tuple(Demand(name, 's', 't', math.ulp(0.0)) for name in 'xy'))
    with pytest.raises(ValueError, match='too many shortest paths'):
        equal_cost(net, frozenset())


def test_shared_bottlenecks_round_only_the_final_subnormal_delivery():
    unit = math.ulp(0.0)
    net = Network((Link('ab', 'a', 'b', unit), Link('bc', 'b', 'c', unit)),
                  (Demand('ab', 'a', 'b', 3 * unit), Demand('bc', 'b', 'c', 3 * unit),
                   Demand('ac', 'a', 'c', 3 * unit)))
    result = evaluate_state(net, equal_cost(net, frozenset()))
    assert result.max_utilization == 6
    # Each path delivers half a unit, so the sum rounds to the even neighbor.
    assert result.delivered_throughput == 2 * unit


def test_link_load_preserves_half_ulp_before_division():
    extra = math.ulp(1.0) / 2
    net = Network((Link('ab', 'a', 'b', 0.75),),
                  (Demand('large', 'a', 'b', 1.0), Demand('small', 'a', 'b', extra)))
    result = evaluate_state(net, equal_cost(net, frozenset()))
    assert result.delivered_throughput == 0.75
    assert result.max_utilization == float((1 + Fraction(extra)) / Fraction(0.75))


@pytest.mark.parametrize('amounts', [
    (10**12 + 500,),
    (10**12 - 500,),
    (10**12, math.ulp(0.0)),
    (10**12 - 1, math.nextafter(1.0, 0.0)),
])
def test_conservation_requires_exact_total(amounts):
    net = Network((Link('x', 's', 't', 2 * 10**12),),
                  (Demand('d', 's', 't', 10**12),))
    with pytest.raises(ValueError, match='demand is not conserved'):
        evaluate_state(net, tuple(Allocation('d', ('x',), a) for a in amounts))


@pytest.mark.parametrize('paths', [1, 2, 3])
def test_equal_cost_preserves_large_integer_demands(paths):
    net = Network(tuple(Link(str(i), 's', 't', 2**54) for i in range(paths)),
                  (Demand('large', 's', 't', 2**53 + 1), Demand('small', 's', 't', 1)))
    allocations = equal_cost(net, frozenset())
    shares = [a.amount for a in allocations if a.demand == 'large']
    assert sum(map(Fraction, shares)) == 2**53 + 1
    assert max(shares) - min(shares) <= math.ulp((2**53 + 1) / paths)
    assert evaluate_state(net, allocations).delivered_throughput == 2**53 + 2


def test_total_demand_rounds_only_after_adding_integers():
    largest = float.fromhex('0x1.fffffffffffffp1023')
    net = Network((Link('x', 's', 't', largest),),
                  (Demand('a', 's', 't', largest), Demand('b', 's', 't', 2**970 - 1)))
    assert evaluate_state(net, equal_cost(net, frozenset())).delivered_throughput == largest


def test_utilization_overflow_preserves_delivered_throughput():
    net = Network((Link('x', 's', 't', 1e-300),), (Demand('d', 's', 't', 1e300),))
    result = evaluate_state(net, equal_cost(net, frozenset()))
    assert result.max_utilization == math.inf
    assert result.delivered_throughput == 1e-300
