import copy
from dataclasses import replace

import pytest

from libreevolve.problems.benchmarks.vehicle_routing import (
    Customer, Depot, Route, RoutingMap, Vehicle, check_tours,
)


@pytest.fixture
def case():
    return RoutingMap(
        depots=(Depot("west", 0, 0), Depot("east", 10, 0)),
        customers=(Customer("a", 3, 0, 2, 5, 10, 1),
                   Customer("b", 3, 4, 3, 0, 10, 2),
                   Customer("c", 10, 3, 1, 0, 3, 0)),
        vehicles=(Vehicle("v1", "west", 5), Vehicle("v2", "east", 1),
                  Vehicle("unused", "east", 1)),
    )


@pytest.fixture
def tours():
    return [Route("v1", "west", ("a", "b")), Route("v2", "east", ("c",))]


def test_feasible_tour_and_no_mutation(case, tours):
    original = copy.deepcopy(case)
    result = check_tours(case, tours)
    assert result.valid and result.issue is None
    assert result.total_distance == 18  # 3 + 4 + 5, and 3 + 3
    assert result.used_vehicles == 2
    assert [(s.arrival, s.waiting, s.service_start, s.departure)
            for s in result.routes[0].stops] == [(3, 2, 5, 6), (10, 0, 10, 12)]
    assert result.routes[0].return_time == 17
    assert result.routes[1].return_time == 6
    assert check_tours(case, tours) == result
    assert case == original


@pytest.mark.parametrize("routes,issue", [
    ([Route("v1", "west", ("b", "a")), Route("v2", "east", ("c",))], "time_window"),
    ([Route("v1", "west", ("a", "b", "a")), Route("v2", "east", ("c",))], "duplicate_customer"),
    ([Route("v1", "west", ("a",)), Route("v2", "east", ("c",))], "missing_customer"),
    ([Route("v1", "west", ("a", "unknown")), Route("v2", "east", ("c",))], "unknown_customer"),
    ([Route("v1", "west", ("a", "b", "c"))], "capacity"),
    ([Route("v1", "east", ("a", "b")), Route("v2", "east", ("c",))], "wrong_depot"),
    ([Route("v1", "missing", ("a", "b")), Route("v2", "east", ("c",))], "unknown_depot"),
    ([Route("missing", "west", ("a", "b")), Route("v2", "east", ("c",))], "unknown_vehicle"),
    ([Route("v1", "west", ("a",)), Route("v1", "west", ("b",)), Route("v2", "east", ("c",))], "duplicate_vehicle"),
])
def test_invalid_tours(case, routes, issue):
    original = copy.deepcopy(case)
    result = check_tours(case, routes)
    assert not result.valid and result.issue == issue
    assert result.total_distance is None and result.used_vehicles is None
    assert result.routes == ()
    assert case == original


def test_empty_routes_do_not_count(case, tours):
    result = check_tours(case, tours + [Route("unused", "east", ())])
    assert result.valid and result.used_vehicles == 2 and result.total_distance == 18


@pytest.mark.parametrize("change", [
    {"depots": (Depot("west", 0, 0), Depot("west", 1, 1))},
    {"vehicles": (Vehicle("v1", "unknown", 5),)},
    {"customers": (Customer("a", float('nan'), 0, 1, 0, 1, 0),)},
    {"customers": (Customer("a", 0, 0, -1, 0, 1, 0),)},
    {"customers": (Customer("a", 0, 0, 1, 2, 1, 0),)},
    {"vehicles": (Vehicle("v1", "west", float('inf')),)},
])
def test_invalid_map_rejected(case, tours, change):
    with pytest.raises(ValueError):
        check_tours(replace(case, **change), tours)


def test_arithmetic_overflow_rejected(case):
    huge = RoutingMap((Depot("d", -1e308, 0),),
                      (Customer("c", 1e308, 0, 1, 0, 1e308, 0),),
                      (Vehicle("v", "d", 1),))
    result = check_tours(huge, [Route("v", "d", ("c",))])
    assert not result.valid and result.issue == "non_finite_simulation"
    assert result.total_distance is None
