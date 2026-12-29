import pytest

from libreevolve.problems.benchmarks.vehicle_routing import (
    Customer, Depot, Route, RoutingMap, Vehicle, check_tours,
)
from libreevolve.problems.benchmarks.vehicle_routing_regret import (
    compare_tours, nearest_neighbor, regret_insertion,
)


def comparison_case():
    # Two depot clusters and limited route capacity make an early nearest
    # neighbor choice strand the central customers on the farther east route.
    return RoutingMap(
        depots=(Depot("west", 0, 0), Depot("east", 20, 0)),
        customers=(
            Customer("a", 7, -6, 1, 0, 100, 0),
            Customer("b", 19, -6, 1, 0, 100, 0),
            Customer("c", 20, 6, 1, 0, 100, 0),
            Customer("d", 17, 1, 1, 0, 100, 0),
            Customer("e", 7, 3, 1, 0, 100, 0),
        ),
        vehicles=(Vehicle("w1", "west", 2), Vehicle("w2", "west", 3),
                  Vehicle("e1", "east", 3)),
    )


def test_regret_insertion_returns_complete_feasible_shorter_tour():
    case = comparison_case()
    regret = regret_insertion(case)
    neighbor = nearest_neighbor(case)
    regret_result = check_tours(case, regret)
    neighbor_result = check_tours(case, neighbor)

    assert regret_result.valid
    assert neighbor_result.valid
    assert regret_result.total_distance < neighbor_result.total_distance
    comparison = compare_tours(case)
    assert comparison.regret == regret_result
    assert comparison.nearest_neighbor == neighbor_result
    assert comparison.distance_relation == "better"
    assert comparison.fleet_relation in {"better", "equal"}


def test_ties_are_deterministic_and_follow_input_order():
    case = RoutingMap(
        (Depot("d", 0, 0),),
        (Customer("first", 1, 0, 1, 0, 10, 0),
         Customer("second", -1, 0, 1, 0, 10, 0)),
        (Vehicle("v", "d", 2),),
    )
    expected = regret_insertion(case)
    assert expected == regret_insertion(case)
    assert nearest_neighbor(case) == nearest_neighbor(case)
    assert check_tours(case, expected).valid
    assert expected[0].stops[0] == "first"


def test_impossible_insertions_raise_value_error():
    case = RoutingMap(
        (Depot("d", 0, 0),),
        (Customer("too-heavy", 1, 0, 2, 0, 10, 0),),
        (Vehicle("v", "d", 1),),
    )
    with pytest.raises(ValueError, match="feasible|insertion|complete"):
        regret_insertion(case)
    with pytest.raises(ValueError, match="feasible|insertion|complete"):
        nearest_neighbor(case)
    with pytest.raises(ValueError, match="feasible|insertion|complete"):
        compare_tours(case)


def test_insertions_use_checker_waiting_and_time_windows():
    case = RoutingMap(
        (Depot("d", 0, 0),),
        (Customer("wait", 3, 0, 1, 5, 6, 1),),
        (Vehicle("v", "d", 1),),
    )
    result = check_tours(case, regret_insertion(case))
    assert result.valid
    assert result.routes[0].stops[0].waiting == 2
    assert result.routes[0].stops[0].service_start == 5

    too_late = RoutingMap(
        case.depots,
        (Customer("late", 3, 0, 1, 0, 2, 0),),
        case.vehicles,
    )
    with pytest.raises(ValueError, match="feasible|insertion|complete"):
        regret_insertion(too_late)
    with pytest.raises(ValueError, match="feasible|insertion|complete"):
        nearest_neighbor(too_late)


def test_nearest_neighbor_uses_next_leg_not_round_trip_increase():
    case = RoutingMap(
        (Depot("d", 0, 0),),
        (Customer("a", 5, 0, 1, 0, 100, 0),
         Customer("b", 8, 0, 1, 0, 8, 0),
         Customer("c", 4, 4, 1, 0, 100, 0)),
        (Vehicle("v", "d", 3),),
    )
    routes = nearest_neighbor(case)
    assert routes == (Route("v", "d", ("a", "b", "c")),)
    result = check_tours(case, routes)
    assert result.valid
    assert result.routes[0].stops[1].service_start == 8
