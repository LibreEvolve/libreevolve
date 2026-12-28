"""Offline integer-tick job-shop dispatch simulation.

A route is a nonempty sequence of (machine, positive duration) pairs; machines
may be revisited. Jobs are available at tick zero. Higher priority wins;
priority ties use the operation's ready tick and then job index. Free machines
are considered in ascending index order. All completions at a tick are applied
before any dispatch at that tick.

The five priority inputs are duration, remaining job work (including this
operation), machine load (sum of full durations of unfinished operations on
that machine, including running operations), zero-based operation index, and
the job's integer due time. Due times affect dispatch only through the rule.
Callbacks run in-process and are intended for trusted local code.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from fractions import Fraction
import math
from numbers import Rational, Real
import random

Priority = Callable[[int, int, int, int, int], float | Rational]


@dataclass(frozen=True)
class Instance:
    routes: tuple[tuple[tuple[int, int], ...], ...]
    due_times: tuple[int, ...]
    machine_count: int

    def __post_init__(self) -> None:
        if type(self.machine_count) is not int or self.machine_count <= 0:
            raise ValueError("machine_count must be a positive integer")
        try:
            routes = tuple(tuple(tuple(op) for op in route) for route in self.routes)
            due_times = tuple(self.due_times)
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid routes or due times") from exc
        if not routes or len(routes) != len(due_times):
            raise ValueError("one due time is required per job")
        if any(type(due) is not int or due < 0 for due in due_times):
            raise ValueError("due times must be nonnegative integer ticks")
        for route in routes:
            if not route:
                raise ValueError("routes must not be empty")
            for op in route:
                if len(op) != 2:
                    raise ValueError("each operation needs a machine and duration")
                machine, duration = op
                if type(machine) is not int or not 0 <= machine < self.machine_count:
                    raise ValueError("invalid machine")
                if type(duration) is not int or duration <= 0:
                    raise ValueError("duration must be a positive integer")
        object.__setattr__(self, "routes", routes)
        object.__setattr__(self, "due_times", due_times)


@dataclass(frozen=True)
class ScheduledOperation:
    job: int
    op_index: int
    machine: int
    start: int
    end: int


@dataclass(frozen=True)
class ScheduleResult:
    schedule: tuple[ScheduledOperation, ...]
    makespan: int


@dataclass(frozen=True)
class Evaluation:
    makespans: tuple[int, ...]
    fifo_ratios: tuple[float, ...]
    spt_ratios: tuple[float, ...]
    mean_fifo_ratio: float
    mean_spt_ratio: float


def fifo(duration: int, remaining: int, load: int, index: int, due: int) -> float:
    """Use the simulator's ready-time tie ordering for FIFO."""
    return 0.0


def shortest_processing_time(duration: int, remaining: int, load: int, index: int, due: int) -> float:
    return -duration


def most_work_remaining(duration: int, remaining: int, load: int, index: int, due: int) -> float:
    return remaining


def simulate(instance: Instance, priority: Priority) -> ScheduleResult:
    """Return every operation and its integer start/end ticks, or reject a bad priority."""
    if not isinstance(instance, Instance) or not callable(priority):
        raise ValueError("an Instance and callable priority are required")
    next_op = [0] * len(instance.routes)
    ready = [0] * len(instance.routes)
    active: dict[int, ScheduledOperation] = {}
    schedule: list[ScheduledOperation] = []
    tick = 0
    completed = 0
    total = sum(map(len, instance.routes))
    while completed < total:
        for machine, op in list(active.items()):
            if op.end == tick:
                del active[machine]
                next_op[op.job] += 1
                ready[op.job] = tick
                completed += 1
        if completed == total:
            break
        loads = [0] * instance.machine_count
        for job, route in enumerate(instance.routes):
            for machine, duration in route[next_op[job]:]:
                loads[machine] += duration
        running_jobs = {op.job for op in active.values()}
        for machine in range(instance.machine_count):
            if machine in active:
                continue
            choices = []
            for job, route in enumerate(instance.routes):
                index = next_op[job]
                if job in running_jobs or index == len(route) or route[index][0] != machine:
                    continue
                duration = route[index][1]
                remaining = sum(item[1] for item in route[index:])
                value = priority(duration, remaining, loads[machine], index, instance.due_times[job])
                try:
                    valid = (not isinstance(value, bool) and
                             (isinstance(value, Rational) or
                              (isinstance(value, Real) and math.isfinite(value))))
                except (TypeError, OverflowError):
                    valid = False
                if not valid:
                    raise ValueError("priority must be a finite real number")
                if isinstance(value, Rational):
                    key = Fraction(int(value.numerator), int(value.denominator))
                else:
                    # NumPy scalars can compare inaccurately with large integers.
                    # Use their own ratio to preserve their represented value.
                    ratio = getattr(value, "as_integer_ratio", None)
                    numerator, denominator = (ratio() if ratio else float(value).as_integer_ratio())
                    key = Fraction(int(numerator), int(denominator))
                choices.append((key, -ready[job], -job))
            if choices:
                _, _, negative_job = max(choices)
                job = -negative_job
                index = next_op[job]
                op = ScheduledOperation(job, index, machine, tick, tick + instance.routes[job][index][1])
                active[machine] = op
                running_jobs.add(job)
                schedule.append(op)
        if not active:
            raise RuntimeError("no operation can be dispatched")
        tick = min(op.end for op in active.values())
    return ScheduleResult(tuple(schedule), tick)


def generate_instance(jobs: int, machines: int, *, seed: int) -> Instance:
    """Generate a local seeded square or rectangular permutation-route fixture."""
    if any(type(x) is not int or x <= 0 for x in (jobs, machines)) or type(seed) is not int:
        raise ValueError("jobs and machines must be positive integers and seed an integer")
    rng = random.Random(seed)
    routes = []
    due_times = []
    for _ in range(jobs):
        order = list(range(machines))
        rng.shuffle(order)
        route = tuple((machine, rng.randint(1, 20)) for machine in order)
        routes.append(route)
        due_times.append(sum(duration for _, duration in route) * 2)
    return Instance(tuple(routes), tuple(due_times), machines)


def evaluate(instances: Sequence[Instance], priority: Priority) -> Evaluation:
    """Return per-instance baseline/candidate ratios and their arithmetic means."""
    cases = tuple(instances)
    if not cases:
        raise ValueError("at least one instance is required")
    makespans = tuple(simulate(case, priority).makespan for case in cases)
    fifo_ratios = tuple(simulate(case, fifo).makespan / score for case, score in zip(cases, makespans))
    spt_ratios = tuple(simulate(case, shortest_processing_time).makespan / score for case, score in zip(cases, makespans))
    return Evaluation(makespans, fifo_ratios, spt_ratios,
                      sum(fifo_ratios) / len(cases), sum(spt_ratios) / len(cases))
