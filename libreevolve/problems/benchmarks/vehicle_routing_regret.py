"""Deterministic regret insertion and nearest-neighbor routing baselines.

Both baselines work on supplied maps only. Every partial construction is
checked by :func:`vehicle_routing.check_tours` against the customers assigned
so far, so capacity, waiting, service, and time-window rules stay identical to
the independent tour verifier.
"""
from __future__ import annotations

from dataclasses import dataclass
import math

from .vehicle_routing import Route, RoutingMap, TourResult, _distance, check_tours


@dataclass(frozen=True)
class Comparison:
    """Verified outcomes and independent Pareto relations for two baselines."""

    regret: TourResult
    nearest_neighbor: TourResult
    distance_relation: str
    fleet_relation: str
    relation: str


@dataclass(frozen=True)
class _Insertion:
    customer_index: int
    vehicle_index: int
    position: int
    routes: tuple[Route, ...]
    delta: float


def _partial_result(case: RoutingMap, routes: tuple[Route, ...]) -> TourResult:
    """Verify a partial construction by presenting only its assigned customers."""
    assigned = {stop for route in routes for stop in route.stops}
    customers = tuple(customer for customer in case.customers if customer.id in assigned)
    partial = RoutingMap(case.depots, customers, case.vehicles)
    return check_tours(partial, routes)


def _ordered(routes: tuple[Route, ...], case: RoutingMap) -> tuple[Route, ...]:
    vehicle_order = {vehicle.id: index for index, vehicle in enumerate(case.vehicles)}
    return tuple(sorted((route for route in routes if route.stops),
                        key=lambda route: vehicle_order[route.vehicle_id]))


def _insertions(case: RoutingMap, routes: tuple[Route, ...],
                customer_index: int) -> list[_Insertion]:
    customer = case.customers[customer_index]
    before = _partial_result(case, routes).total_distance
    assert before is not None
    used = {route.vehicle_id for route in routes}
    options: list[_Insertion] = []
    for vehicle_index, vehicle in enumerate(case.vehicles):
        if vehicle.id in used:
            route_index = next(i for i, route in enumerate(routes)
                               if route.vehicle_id == vehicle.id)
            current = routes[route_index]
            for position in range(len(current.stops) + 1):
                stops = current.stops[:position] + (customer.id,) + current.stops[position:]
                candidate = list(routes)
                candidate[route_index] = Route(current.vehicle_id, current.depot_id, stops)
                proposed = _ordered(tuple(candidate), case)
                result = _partial_result(case, proposed)
                if result.valid:
                    assert result.total_distance is not None
                    options.append(_Insertion(customer_index, vehicle_index, position,
                                              proposed, result.total_distance - before))
        else:
            candidate = _ordered(routes + (Route(vehicle.id, vehicle.depot_id,
                                                   (customer.id,)),), case)
            result = _partial_result(case, candidate)
            if result.valid:
                assert result.total_distance is not None
                options.append(_Insertion(customer_index, vehicle_index, 0,
                                          candidate, result.total_distance - before))
    return options


def _full_result(case: RoutingMap, routes: tuple[Route, ...], label: str) -> TourResult:
    result = check_tours(case, routes)
    if not result.valid:
        raise ValueError(f"{label} could not build a complete feasible tour: {result.issue}")
    return result


def regret_insertion(case: RoutingMap) -> tuple[Route, ...]:
    """Build a complete feasible tour by deterministic two-choice regret.

    At each step, each unassigned customer is considered at every position of
    every compatible used route and as the first stop on every unused vehicle.
    The customer with the largest gap between its best and second-best added
    distance is inserted first. A sole option has infinite regret. Ties follow
    customer and vehicle order from the supplied map; equal-cost placements
    preserve the order of customers already on a route.
    """
    # This also validates map structure before any algorithmic work.
    check_tours(case, [])
    routes: tuple[Route, ...] = ()
    pending = list(range(len(case.customers)))
    while pending:
        choices: list[tuple[float, int, _Insertion]] = []
        for customer_index in pending:
            options = _insertions(case, routes, customer_index)
            if not options:
                continue
            options.sort(key=lambda option: (option.delta, option.vehicle_index,
                                             -option.position))
            regret = (math.inf if len(options) == 1
                      else options[1].delta - options[0].delta)
            choices.append((regret, customer_index, options[0]))
        if not choices:
            raise ValueError("regret insertion has no feasible complete insertion")
        # Maximize regret; map order resolves equal regret values.
        _, chosen_index, insertion = min(choices,
                                         key=lambda choice: (-choice[0], choice[1]))
        routes = insertion.routes
        pending.remove(chosen_index)
    routes = _ordered(routes, case)
    _full_result(case, routes, "regret insertion")
    return routes


def nearest_neighbor(case: RoutingMap) -> tuple[Route, ...]:
    """Build a complete feasible tour by repeatedly taking the nearest next stop.

    Candidate moves append a customer to a used route or start it on an unused
    vehicle. The smallest feasible next-leg distance wins, with customer and
    vehicle tuple order breaking ties.
    """
    check_tours(case, [])
    routes: tuple[Route, ...] = ()
    pending = list(range(len(case.customers)))
    while pending:
        options: list[_Insertion] = []
        for customer_index in pending:
            customer_options = _insertions(case, routes, customer_index)
            for option in customer_options:
                route_for_vehicle = next((route for route in option.routes
                                          if route.vehicle_id == case.vehicles[
                                              option.vehicle_index].id), None)
                if route_for_vehicle is None:
                    continue
                # Used routes can only be extended at their tail. A new route
                # has one stop, so it is already an append move.
                if (len(route_for_vehicle.stops) == 1
                        or route_for_vehicle.stops[-1] == case.customers[customer_index].id):
                    options.append(option)
        if not options:
            raise ValueError("nearest neighbor has no feasible complete insertion")
        customers = {customer.id: customer for customer in case.customers}
        depots = {depot.id: depot for depot in case.depots}
        current_routes = {route.vehicle_id: route for route in routes}

        def next_leg(option: _Insertion):
            vehicle = case.vehicles[option.vehicle_index]
            route = current_routes.get(vehicle.id)
            origin = customers[route.stops[-1]] if route else depots[vehicle.depot_id]
            destination = case.customers[option.customer_index]
            return (_distance(origin.x, origin.y, destination.x, destination.y),
                    option.customer_index, option.vehicle_index, option.position)

        chosen = min(options, key=next_leg)
        routes = chosen.routes
        pending.remove(chosen.customer_index)
    routes = _ordered(routes, case)
    _full_result(case, routes, "nearest neighbor")
    return routes


def _relation(regret_value: float | int, nearest_value: float | int) -> str:
    if regret_value < nearest_value:
        return "better"
    if regret_value > nearest_value:
        return "worse"
    return "equal"


def compare_tours(case: RoutingMap) -> Comparison:
    """Compare complete feasible baselines by distance and fleet count separately."""
    regret_result = _full_result(case, regret_insertion(case), "regret insertion")
    nearest_result = _full_result(case, nearest_neighbor(case), "nearest neighbor")
    assert regret_result.total_distance is not None
    assert nearest_result.total_distance is not None
    assert regret_result.used_vehicles is not None
    assert nearest_result.used_vehicles is not None
    distance_relation = _relation(regret_result.total_distance, nearest_result.total_distance)
    fleet_relation = _relation(regret_result.used_vehicles, nearest_result.used_vehicles)
    if distance_relation == fleet_relation:
        relation = distance_relation
    elif distance_relation == "equal":
        relation = fleet_relation
    elif fleet_relation == "equal":
        relation = distance_relation
    else:
        relation = "incomparable"
    return Comparison(regret_result, nearest_result,
                      distance_relation, fleet_relation, relation)
