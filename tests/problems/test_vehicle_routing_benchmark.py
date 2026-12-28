import copy
import sys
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


def test_large_integer_load_is_exact():
    case = RoutingMap((Depot("d", 0, 0),),
                      (Customer("c", 0, 0, 2**53 + 1, 0, 1, 0),),
                      (Vehicle("v", "d", 2**53),))
    tours = [Route("v", "d", ("c",))]
    assert check_tours(case, tours).issue == "capacity"
    allowed = replace(case, vehicles=(Vehicle("v", "d", 2**53 + 1),))
    assert check_tours(allowed, tours).routes[0].load == 2**53 + 1


def test_mixed_demands_do_not_hide_overload():
    case = RoutingMap((Depot("d", 0, 0),),
                      (Customer("a", 0, 0, 2**53, 0, 1, 0),
                       Customer("b", 0, 0, 0.5, 0, 1, 0)),
                      (Vehicle("v", "d", 2**53),))
    assert check_tours(case, [Route("v", "d", ("a", "b"))]).issue == "capacity"


@pytest.mark.parametrize("depot,customer", [
    (Depot("d", -(10**308), 0), Customer("c", 10**308, 0, 1, 0, 10**308, 0)),
    (Depot("d", 0, 0), Customer("c", 0, 0, 1, 10**308, 10**308, 10**308)),
])
def test_integer_simulation_overflow_rejected(depot, customer):
    case = RoutingMap((depot,), (customer,), (Vehicle("v", "d", 1),))
    result = check_tours(case, [Route("v", "d", ("c",))])
    assert result.issue == "non_finite_simulation"
    assert not result.valid and result.total_distance is None
    assert result.used_vehicles is None and result.routes == ()


@pytest.mark.parametrize("base", [list, tuple])
def test_tours_and_stops_are_snapshotted(case, tours, base):
    class SinglePass(base):
        def __iter__(self):
            if not hasattr(self, "iterator"):
                self.iterator = super().__iter__()
            return self.iterator

        def __getitem__(self, key):
            if key == slice(None):
                return self
            return super().__getitem__(key)

    wrapped = [replace(route, stops=SinglePass(route.stops)) for route in tours]
    routes = SinglePass(wrapped)
    result = check_tours(case, routes)
    assert result.valid
    assert result.total_distance == 18 and result.used_vehicles == 2
    assert [len(route.stops) for route in result.routes] == [2, 1]
    assert check_tours(case, routes) == result
    assert list(routes) == wrapped
    for route, original in zip(wrapped, tours, strict=True):
        assert tuple(iter(route.stops)) == original.stops


def test_large_service_and_fractional_travel_preserve_deadline():
    case = RoutingMap((Depot("d", 0, 0),),
                      (Customer("a", 0, 0, 0, 0, 1, 2**53 + 1),
                       Customer("b", 0, 0, 0, 0, 2**53, 0)),
                      (Vehicle("v", "d", 1),))
    tours = [Route("v", "d", ("a", "b"))]
    result = check_tours(case, tours)
    assert result.issue == "time_window" and not result.valid
    assert result.total_distance is None and result.used_vehicles is None and result.routes == ()

    # Even when service is representable, a small travel leg must not vanish.
    case = replace(case, customers=(replace(case.customers[0], service=2**53),
                                    replace(case.customers[1], x=0.5)))
    result = check_tours(case, tours)
    assert result.issue == "time_window" and result.routes == ()


def test_mixed_coordinate_difference_on_both_legs():
    case = RoutingMap((Depot("d", float(2**53), 0),),
                      (Customer("c", 2**53 + 1, 0, 0, 0, 0, 0),),
                      (Vehicle("v", "d", 1),))
    tours = [Route("v", "d", ("c",))]
    result = check_tours(case, tours)
    assert result.issue == "time_window" and not result.valid
    assert result.total_distance is None and result.used_vehicles is None and result.routes == ()
    case = replace(case, customers=(replace(case.customers[0], due=1),))
    result = check_tours(case, tours)
    assert result.valid and result.total_distance == 2
    assert result.routes[0].distance == 2 and result.routes[0].return_time == 2


@pytest.mark.parametrize("route_count,unit_steps", [(1, 4), (3, 2)])
def test_short_legs_survive_distance_accumulation(route_count, unit_steps):
    vehicles = tuple(Vehicle(str(i), "d", 0) for i in range(route_count))
    routes = [Route(v.id, "d", tuple(f"{v.id}-{j}" for j in range(unit_steps + 1)))
              for v in vehicles]
    customers = tuple(Customer(stop, 2**53, j % 2, 0, 0, 2**55, 0)
                      for route in routes for j, stop in enumerate(route.stops))
    result = check_tours(RoutingMap((Depot("d", 0, 0),), customers, vehicles), routes)

    assert result.valid
    expected = 2**54 + unit_steps
    for route in result.routes:
        assert route.distance == route.return_time == float(expected)
    # Two extra units round away per route but six round to eight across three routes.
    assert result.total_distance == float(route_count * expected)


@pytest.mark.parametrize("longest_first", [True, False])
def test_fleet_overflow_is_independent_of_route_order(longest_first):
    limit = sys.float_info.max
    customers = tuple(Customer(str(i), x, 0, 0, 0, limit, 0)
                      for i, x in enumerate((limit / 2, 2**968, 2**968)))
    vehicles = tuple(Vehicle(c.id, "d", 0) for c in customers)
    case = RoutingMap((Depot("d", 0, 0),), customers, vehicles)
    routes = [Route(c.id, "d", (c.id,)) for c in customers]
    result = check_tours(case, routes if longest_first else routes[::-1])

    assert not result.valid and result.issue == "non_finite_simulation"
    assert result.total_distance is None and result.used_vehicles is None
    assert result.routes == ()


@pytest.mark.parametrize("field", ["depots", "customers", "vehicles"])
def test_map_collections_must_be_tuples_before_iteration(case, field):
    records = getattr(case, field)
    iterator = iter(records)
    for value in (iterator, "", list(records)):
        invalid = replace(case, **{field: value})
        with pytest.raises(ValueError, match="invalid map collections"):
            check_tours(invalid, [])
    assert tuple(iterator) == records


def test_round_diagonal_once_before_checking_deadline(case):
    n = 2**53
    customer = Customer("a", n + 1, 2**26, 0, 0, n, 0)
    case = replace(case, customers=(customer,))
    tours = [Route("v1", "west", ("a",))]
    rejected = check_tours(case, tours)
    assert rejected.issue == "time_window" and rejected.total_distance is None

    # The diagonal is just above the midpoint between n and n + 2.
    allowed = replace(case, customers=(replace(customer, due=n + 2),))
    result = check_tours(allowed, tours)
    assert result.valid and result.routes[0].stops[0].arrival == n + 2
    assert result.total_distance == result.routes[0].return_time == 2 * (n + 2)


@pytest.mark.parametrize("x,y,expected", [
    (2**53 + 1, 0, 2**53),
    (2**53 + 3, 0, 2**53 + 4),
    (5e-324, 5e-324, 5e-324),
])
def test_midpoint_and_subnormal_leg_rounding(case, x, y, expected):
    customer = Customer("a", x, y, 0, 0, expected, 0)
    result = check_tours(replace(case, customers=(customer,)), [Route("v1", "west", ("a",))])
    assert result.valid and result.routes[0].stops[0].arrival == expected
    assert result.total_distance == 2 * expected
