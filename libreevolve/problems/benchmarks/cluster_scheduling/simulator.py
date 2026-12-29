"""Deterministic synthetic cluster placement, independent of benchmark packaging.

Resources are abstract integer CPU, memory and GPU units. Departures precede
arrivals at the same time; arrivals then run by descending priority and input
order. Machines are scored in ID order, and equal scores select the smallest
ID. There is no preemption or retry. Affinity means required machine labels.

After each arrival, all free units on machines unable to fit the probe vector
are stranded. The percentage is their sum divided by total capacity across
those snapshots (zero for an empty trace). The p95 is the nearest-rank
percentile of per-arrival scheduling durations, in microseconds, measured with
an injectable nanosecond clock. Timing is diagnostic and never affects the
placement or stranded-capacity calculation. Callbacks must be pure: this API
provides immutable views, but does not sandbox Python code.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import heapq
import math
from random import Random
from time import perf_counter_ns
from typing import Callable, cast

Vector = tuple[int, int, int]


@dataclass(frozen=True)
class Machine:
    id: str
    capacity: Vector
    labels: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Task:
    id: str
    arrival: int
    duration: int
    demand: Vector
    affinity: frozenset[str] = frozenset()
    priority: int = 0


@dataclass(frozen=True)
class Case:
    machines: tuple[Machine, ...]
    tasks: tuple[Task, ...]
    probe: Vector


@dataclass(frozen=True)
class Placement:
    machine: Machine
    free: Vector


@dataclass(frozen=True)
class SimResult:
    placements: tuple[tuple[str, str], ...]
    failed_placements: int
    stranded_capacity_pct: Fraction
    p95_scheduling_latency_us: float


def _vector(value: object, *, probe: bool = False) -> bool:
    return (isinstance(value, tuple) and len(value) == 3
            and all(type(v) is int and v >= 0 for v in value)
            and (not probe or any(value)))


def check_case(case: Case) -> None:
    """Validate the complete trace before invoking a scoring callback."""
    if not isinstance(case, Case) or not isinstance(case.machines, tuple) or not case.machines:
        raise ValueError("case needs a tuple of machines")
    if not isinstance(case.tasks, tuple) or not _vector(case.probe, probe=True):
        raise ValueError("invalid tasks or probe")
    machine_ids: set[str] = set()
    for machine in case.machines:
        if (not isinstance(machine, Machine) or not isinstance(machine.id, str)
                or not machine.id or machine.id in machine_ids
                or not _vector(machine.capacity, probe=True)
                or not isinstance(machine.labels, frozenset)
                or not all(isinstance(label, str) for label in machine.labels)):
            raise ValueError("invalid machine")
        machine_ids.add(machine.id)
    task_ids: set[str] = set()
    for task in case.tasks:
        if (not isinstance(task, Task) or not isinstance(task.id, str)
                or not task.id or task.id in task_ids
                or type(task.arrival) is not int or task.arrival < 0
                or type(task.duration) is not int or task.duration <= 0
                or type(task.priority) is not int
                or not _vector(task.demand, probe=True)
                or not isinstance(task.affinity, frozenset)
                or not all(isinstance(label, str) for label in task.affinity)):
            raise ValueError("invalid task")
        task_ids.add(task.id)


def simulate(case: Case, score: Callable[[Task, Placement], int | float], *,
             clock: Callable[[], int] = perf_counter_ns) -> SimResult:
    """Place tasks on feasible machines using the largest integer or finite float score.

    Every feasible machine is scored once. Subclasses are compared using their
    underlying integer or float values. Boolean, nonnumeric and nonfinite scores
    raise ValueError. Callback exceptions propagate. Unplaceable tasks do not
    invoke the callback. The immutable views contain pre-placement free resources
    and immutable machine metadata.
    """
    check_case(case)
    machines = sorted(case.machines, key=lambda machine: machine.id)
    free = [list(machine.capacity) for machine in machines]
    tasks = sorted(enumerate(case.tasks), key=lambda item: (item[1].arrival, -item[1].priority, item[0]))
    running: list[tuple[int, int, int, Vector]] = []
    placements: list[tuple[str, str]] = []
    durations: list[int] = []
    stranded = failures = 0
    for sequence, task in tasks:
        while running and running[0][0] <= task.arrival:
            _, _, index, demand = heapq.heappop(running)
            for dimension in range(3):
                free[index][dimension] += demand[dimension]
        started = clock()
        best_index = None
        best_score: int | float | None = None
        for index, machine in enumerate(machines):
            if not task.affinity <= machine.labels or any(
                demand > available for demand, available in zip(task.demand, free[index])
            ):
                continue
            value = score(task, Placement(machine, tuple(free[index])))
            score_type = type(value)
            # Use the base conversions to bypass subclass conversion and comparison hooks.
            if score_type is not bool and issubclass(score_type, int):
                value = int.__int__(cast(int, value))
            elif issubclass(score_type, float):
                value = float.__float__(cast(float, value))
                if not math.isfinite(value):
                    raise ValueError("score must be a finite number")
            else:
                raise ValueError("score must be a finite number")
            if best_score is None or value > best_score:
                best_index, best_score = index, value
        elapsed = clock() - started
        if elapsed < 0:
            raise ValueError("clock must be monotonic")
        durations.append(elapsed)
        if best_index is None:
            failures += 1
        else:
            for dimension in range(3):
                free[best_index][dimension] -= task.demand[dimension]
            placements.append((task.id, machines[best_index].id))
            heapq.heappush(running, (task.arrival + task.duration, sequence, best_index, task.demand))
        stranded += sum(sum(available) for available in free
                        if any(a < p for a, p in zip(available, case.probe)))
    total_capacity = sum(sum(machine.capacity) for machine in machines) * len(tasks)
    percentage = Fraction(100 * stranded, total_capacity) if total_capacity else Fraction(0)
    p95 = sorted(durations)[(95 * len(durations) + 99) // 100 - 1] / 1000 if durations else 0.0
    return SimResult(tuple(placements), failures, percentage, p95)


def generate_case(seed: int, machines: tuple[Machine, ...], task_count: int) -> Case:
    """Generate an offline synthetic trace using a run-local random generator."""
    check_case(Case(machines, (), (1, 1, 0)))
    if type(seed) is not int or type(task_count) is not int or task_count < 0:
        raise ValueError("invalid seed or task count")
    rng = Random(seed)
    max_capacity = tuple(max(machine.capacity[i] for machine in machines) for i in range(3))
    tasks = []
    arrival = 0
    for index in range(task_count):
        arrival += rng.randint(0, 2)
        demand = tuple(rng.randint(0, cap) for cap in max_capacity)
        if not any(demand):
            dimension = next(i for i, cap in enumerate(max_capacity) if cap)
            demand = tuple(1 if i == dimension else 0 for i in range(3))
        tasks.append(Task(str(index), arrival, rng.randint(1, 10), demand,
                          priority=rng.randint(0, 2)))
    return Case(machines, tuple(tasks), tuple(1 if cap else 0 for cap in max_capacity))
