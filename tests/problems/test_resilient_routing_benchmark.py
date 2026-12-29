import math
import random
from fractions import Fraction

import pytest

from libreevolve.cli_benchmarks import problem_source, scaffold_problem
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.benchmarks.resilient_routing import (
    Allocation, Demand, Link, Network, equal_cost, evaluate, evaluate_state,
    failure_scenarios,
)
from libreevolve.problems.examples.resilient_routing_opt import validate
from libreevolve.problems.examples.resilient_routing_opt.initial_programs.seed import route
from libreevolve.problems.loader import load_problem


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


@pytest.fixture
def seed_code():
    return (problem_source('resilient_routing_opt') / 'initial_programs' / 'seed.py').read_text(
        encoding='utf-8'
    )


def _shortest(network, failed):
    links = tuple((x.name, x.u, x.v, x.capacity) for x in network.links)
    demands = tuple((d.name, d.source, d.target, d.amount) for d in network.demands)
    return tuple(Allocation(*row) for row in route(links, demands, failed))


def test_ecmp_splits_and_recomputes_after_failure():
    assert equal_cost(diamond(), frozenset()) == (
        Allocation('d', ('sa', 'at'), 4), Allocation('d', ('sb', 'bt'), 4),
    )
    assert equal_cost(diamond(), frozenset({'sa'})) == (Allocation('d', ('sb', 'bt'), 8),)


def test_disconnect_aware_split_beats_shortest_on_customer_cut():
    case = validate.training_cases()[0]
    cut = frozenset({'bf'})  # f is isolated; the other two commodities can still flow.

    def backup(network, failed):
        if failed != cut:
            return _shortest(network, failed)
        return (
            Allocation('d0', ('ac', 'ce'), 8), Allocation('d0', ('ac', 'cd', 'de'), 2),
            Allocation('d1', ('bd', 'ab'), 8),
        )

    shortest = dict(evaluate(case, _shortest).scenarios)[cut]
    split = dict(evaluate(case, backup).scenarios)[cut]
    assert shortest.disconnected == split.disconnected == ('d2',)
    assert shortest.delivered_throughput == 17
    assert split.delivered_throughput == 18


@pytest.mark.parametrize('cases,score', [
    (validate.training_cases, validate.evaluate),
    (validate.holdout_cases, validate.evaluate_holdout),
])
def test_seed_metrics_match_all_singles_and_sampled_doubles(seed_code, cases, score):
    networks = cases()
    assert len(networks) == 2
    peaks, delivered = [], []
    for index, network in enumerate(networks):
        assert sum(d.amount for d in network.demands) == 24
        normal = evaluate_state(network, _shortest(network, frozenset()))
        peaks.append(normal.max_utilization)
        scenarios = failure_scenarios(network, double_samples=8, seed=683 + index)
        assert {f for f in scenarios if len(f) == 1} == {frozenset([x.name]) for x in network.links}
        assert len({f for f in scenarios if len(f) == 2}) == 8
        for failed in scenarios:
            state = evaluate_state(network, _shortest(network, failed), failed)
            delivered.append(state.delivered_throughput)
    result = score(seed_code)
    assert result == score(seed_code)
    assert result['is_valid'] is True
    assert result['max_utilization'] == max(peaks)
    assert result['worst_throughput'] == min(delivered)
    assert result['quality'] == pytest.approx((1 / (1 + max(peaks)) + min(delivered) / 24) / 2)
    assert 0 < result['quality'] < 1


def test_valid_split_can_improve_seed_without_changing_failover(seed_code):
    split_code = seed_code + '''
original = route
def route(links, demands, failed):
    rows = original(links, demands, failed)
    if not failed and rows[0] == ('d0', ('ab', 'bd'), 9):
        rows[:1] = [('d0', ('ab', 'bd'), 5), ('d0', ('ag', 'gd'), 4)]
    return rows
'''
    seed = validate.evaluate(seed_code)
    split = validate.evaluate(split_code)
    assert split['is_valid']
    assert split['max_utilization'] < seed['max_utilization']
    assert split['worst_throughput'] == seed['worst_throughput']
    assert split['quality'] > seed['quality']


@pytest.mark.parametrize('failure_count', [0, 1, 2])
def test_missing_flow_in_any_state_invalidates_entire_policy(seed_code, failure_count):
    broken = seed_code + f'''
original = route
def route(links, demands, failed):
    rows = original(links, demands, failed)
    if len(failed) == {failure_count} and rows:
        name, path, amount = rows[0]
        rows[0] = name, path, amount - 1
    return rows
'''
    verdict = validate.evaluate(broken)
    assert verdict['is_valid'] is False
    assert verdict['quality'] == verdict['worst_throughput'] == verdict['max_utilization'] == 0
    assert verdict['outputs']['reason'] == 'invalid_routing'


@pytest.mark.parametrize('code,reason', [
    ('def route(', 'candidate_load_failed'),
    ('pass', 'missing_route'),
    ('def route(*args): raise SystemExit', 'invalid_routing'),
    ('def route(*args): return {"quality": 1.0}', 'invalid_routing'),
    ('def route(*args): return [("d0", ["ac", "ce"], 10)]', 'invalid_routing'),
])
def test_candidate_errors_are_ineligible(code, reason):
    result = validate.evaluate(code)
    assert not result['is_valid'] and result['quality'] == 0
    assert result['outputs']['reason'] == reason


def test_holdout_is_separate_from_training_and_scaffold(tmp_path, monkeypatch, seed_code):
    def sites(cases):
        return {site for net in cases for link in net.links for site in (link.u, link.v)}

    assert sites(validate.training_cases()).isdisjoint(sites(validate.holdout_cases()))

    def unexpected():
        pytest.fail('the other partition must not be requested')

    with monkeypatch.context() as patch:
        patch.setattr(validate, 'training_cases', unexpected)
        assert validate.evaluate_holdout(seed_code)['is_valid']
    monkeypatch.setattr(validate, 'holdout_cases', unexpected)
    training = validate.evaluate(seed_code)
    dest = tmp_path / 'routing'
    report = scaffold_problem('resilient_routing_opt', dest)
    assert report.seed_count == report.evaluator_contracts == 1
    assert not (dest / 'held_out').exists()
    problem = load_problem(dest)
    assert 'holdout' not in problem.task_description.lower()
    assert not problem.context_files
    assert problem.initial_programs == [seed_code]
    result = CascadeEvaluator(problem).evaluate(seed_code, None)
    assert result.is_valid, (result.error, result.stderr)
    for key in ('quality', 'max_utilization', 'worst_throughput'):
        assert result.metrics[key] == training[key]
    assert not any('holdout' in key for key in result.metrics)
