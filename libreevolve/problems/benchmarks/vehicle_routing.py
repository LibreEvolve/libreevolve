"""Deterministic verification of supplied multi-depot CVRPTW tours.

Coordinates use Euclidean distance; travel speed is one distance unit per time
unit. Vehicles depart their assigned depot at time zero and return to it after
service. A time window bounds the start of service, inclusively; early arrivals
wait. Each Euclidean leg is rounded to a float, then summed exactly for route and
fleet distances. Elapsed time uses the same legs and exact service and ready
times. Reported distances and times are rounded to floats. Demands are
non-negative deliveries accumulated over the whole route.
Routes list customer IDs only, and each vehicle can have at most one route.
Invalid maps raise ValueError; invalid tours return a verdict without partial
metrics. Empty routes are allowed and do not count as used vehicles.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
import math
import sys


@dataclass(frozen=True)
class Depot:
    id: str
    x: float
    y: float


@dataclass(frozen=True)
class Customer:
    id: str
    x: float
    y: float
    demand: float
    ready: float
    due: float
    service: float


@dataclass(frozen=True)
class Vehicle:
    id: str
    depot_id: str
    capacity: float


@dataclass(frozen=True)
class RoutingMap:
    depots: tuple[Depot, ...]
    customers: tuple[Customer, ...]
    vehicles: tuple[Vehicle, ...]


@dataclass(frozen=True)
class Route:
    vehicle_id: str
    depot_id: str
    stops: tuple[str, ...]


@dataclass(frozen=True)
class StopResult:
    customer_id: str
    arrival: float
    waiting: float
    service_start: float
    departure: float


@dataclass(frozen=True)
class RouteResult:
    vehicle_id: str
    distance: float
    return_time: float
    load: float
    stops: tuple[StopResult, ...]


@dataclass(frozen=True)
class TourResult:
    valid: bool
    issue: str | None
    total_distance: float | None
    used_vehicles: int | None
    routes: tuple[RouteResult, ...]


def _number(value: object, *, nonnegative: bool = False) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value) and (not nonnegative or value >= 0)
    except OverflowError:
        return False


def _index(items: tuple, kind: type) -> dict:
    result = {}
    for item in items:
        if not isinstance(item, kind) or type(item.id) is not str or not item.id:
            raise ValueError(f"invalid {kind.__name__}")
        if item.id in result:
            raise ValueError(f"duplicate {kind.__name__} id")
        result[item.id] = item
    return result


def _validate_map(case: RoutingMap) -> tuple[dict, dict, dict]:
    if not isinstance(case, RoutingMap):
        raise ValueError("invalid map")
    if any(type(items) is not tuple for items in (case.depots, case.customers, case.vehicles)):
        raise ValueError("invalid map collections")
    depots = _index(case.depots, Depot)
    customers = _index(case.customers, Customer)
    vehicles = _index(case.vehicles, Vehicle)
    for depot in depots.values():
        if not all(_number(v) for v in (depot.x, depot.y)):
            raise ValueError("invalid depot coordinates")
    for customer in customers.values():
        if (not all(_number(v) for v in (customer.x, customer.y))
                or not all(_number(v, nonnegative=True) for v in
                           (customer.demand, customer.ready, customer.due, customer.service))
                or customer.ready > customer.due):
            raise ValueError("invalid customer")
    for vehicle in vehicles.values():
        if (type(vehicle.depot_id) is not str or vehicle.depot_id not in depots
                or not _number(vehicle.capacity, nonnegative=True)):
            raise ValueError("invalid vehicle")
    return depots, customers, vehicles


def _distance(x1: float, y1: float, x2: float, y2: float) -> Fraction:
    """Round the exact Euclidean length once, breaking ties to even."""
    dx = Fraction(x1) - Fraction(x2)
    dy = Fraction(y1) - Fraction(y2)
    squared = dx * dx + dy * dy
    if not squared:
        return Fraction(0)

    # The denominator is a power of two, so bit lengths give floor(log2(length)).
    exponent = (squared.numerator.bit_length() - squared.denominator.bit_length()) // 2
    # Subnormals share the spacing of the smallest normal float.
    exponent = max(exponent, sys.float_info.min_exp - 1)
    spacing = Fraction(2) ** (exponent + 1 - sys.float_info.mant_dig)
    scaled = squared / (spacing * spacing)
    lower = math.isqrt(scaled.numerator // scaled.denominator)
    # Compare against the squared midpoint in units of the local float spacing.
    delta = 4 * scaled.numerator - (2 * lower + 1) ** 2 * scaled.denominator
    if delta > 0 or (delta == 0 and lower % 2):
        lower += 1
    return Fraction(float(lower * spacing))  # Raise OverflowError for an unrepresentable leg.


def _snapshot(values: list | tuple) -> list | tuple:
    """Bypass subclass slicing and iteration to preserve single-pass iterators."""
    if isinstance(values, list):
        return list.copy(values)
    return tuple.__getitem__(values, slice(None))


def check_tours(case: RoutingMap, tours: Sequence[Route]) -> TourResult:
    """Recompute and verify tours against a map, without modifying either input."""
    depots, customers, vehicles = _validate_map(case)

    def invalid(issue: str) -> TourResult:
        return TourResult(False, issue, None, None, ())

    if not isinstance(tours, (list, tuple)):
        return invalid("invalid_tours")
    snapshot = []
    seen_vehicles: set[str] = set()
    seen_customers: set[str] = set()
    for route in _snapshot(tours):
        if not isinstance(route, Route):
            return invalid("invalid_route")
        vehicle_id, depot_id, stops = route.vehicle_id, route.depot_id, route.stops
        if (type(vehicle_id) is not str or type(depot_id) is not str
                or not isinstance(stops, (list, tuple))):
            return invalid("invalid_route")
        route = Route(vehicle_id, depot_id, tuple(_snapshot(stops)))
        snapshot.append(route)
        if route.depot_id not in depots:
            return invalid("unknown_depot")
        if route.vehicle_id not in vehicles:
            return invalid("unknown_vehicle")
        if route.vehicle_id in seen_vehicles:
            return invalid("duplicate_vehicle")
        seen_vehicles.add(route.vehicle_id)
        if vehicles[route.vehicle_id].depot_id != route.depot_id:
            return invalid("wrong_depot")
        for stop in route.stops:
            if type(stop) is not str or stop not in customers:
                return invalid("unknown_customer")
            if stop in seen_customers:
                return invalid("duplicate_customer")
            seen_customers.add(stop)
    if seen_customers != customers.keys():
        return invalid("missing_customer")

    try:
        results = []
        total = Fraction(0)
        for route in snapshot:
            depot = depots[route.depot_id]
            vehicle = vehicles[route.vehicle_id]
            x, y = depot.x, depot.y
            distance = Fraction(0)
            time = Fraction(0)
            load = Fraction(0)
            integer_load = True
            stops = []
            for stop in route.stops:
                customer = customers[stop]
                leg = _distance(customer.x, customer.y, x, y)
                distance += leg
                arrival = time + leg
                start = max(arrival, Fraction(customer.ready))
                waiting = start - arrival
                time = start + Fraction(customer.service)
                load += Fraction(customer.demand)
                integer_load = integer_load and type(customer.demand) is int
                if not all(math.isfinite(v) for v in (arrival, start, waiting, time)):
                    return invalid("non_finite_simulation")
                if load > vehicle.capacity:
                    return invalid("capacity")
                if start > customer.due:
                    return invalid("time_window")
                stops.append(StopResult(stop, float(arrival), float(waiting),
                                        float(start), float(time)))
                x, y = customer.x, customer.y
            leg = _distance(depot.x, depot.y, x, y)
            distance += leg
            time += leg
            total += distance
            reported_load = int(load) if integer_load else float(load)
            if not math.isfinite(reported_load):
                return invalid("non_finite_simulation")
            results.append(RouteResult(route.vehicle_id, float(distance), float(time),
                                       reported_load, tuple(stops)))
        total_distance = float(total)
    except OverflowError:
        return invalid("non_finite_simulation")
    return TourResult(True, None, total_distance, sum(bool(route.stops) for route in snapshot), tuple(results))
