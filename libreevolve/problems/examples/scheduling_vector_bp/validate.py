"""Deterministic two-resource cluster scheduling simulator (synthetic only).

Workloads are generated from fixed seeds with local ``random.Random``
instances; no real or proprietary cluster trace is used or approximated.
All arithmetic is integer or ``fractions.Fraction`` until the final metric
conversion, so scores are exact and reproducible across platforms.

Direct calls execute candidate code in the caller, and the engine's local
subprocess is not a hostile-code security sandbox. ``evaluate_holdout`` is an
explicit reporting-only API and is never used for search fitness.
"""

from __future__ import annotations

from fractions import Fraction
import heapq
from random import Random
from typing import Callable, NamedTuple

Vector = tuple[int, int]
Chooser = Callable[[Vector, list[Vector], list[Vector]], object]


class Task(NamedTuple):
    """One synthetic task: integer arrival time, duration and demand."""

    arrival: int
    duration: int
    cpu: int
    mem: int


class Case(NamedTuple):
    """Immutable machine fleet, time-ordered task trace and probe shape."""

    machines: tuple[Vector, ...]
    tasks: tuple[Task, ...]
    probe: Vector


class SimResult(NamedTuple):
    """Exact per-case totals; ``error`` is set for an infeasible placement."""

    placed: int
    unplaced: int
    stranded_cpu: int
    stranded_mem: int
    capacity_cpu: int
    capacity_mem: int
    snapshots: int
    error: str | None


def _is_int(value: object) -> bool:
    return type(value) is int


def probe_shape(tasks: tuple[Task, ...]) -> Vector:
    """Lower-median CPU and lower-median memory demand of a trace."""
    if not tasks:
        return (1, 1)
    cpus = sorted(task.cpu for task in tasks)
    mems = sorted(task.mem for task in tasks)
    middle = (len(tasks) - 1) // 2
    return (cpus[middle], mems[middle])


def check_case(case: Case) -> None:
    """Reject malformed simulator inputs before any candidate code runs."""
    if not case.machines:
        raise ValueError("case needs at least one machine")
    for cpu, mem in case.machines:
        if not (_is_int(cpu) and _is_int(mem)) or cpu <= 0 or mem <= 0:
            raise ValueError("machine capacities must be positive ints")
    min_cpu = min(cpu for cpu, _ in case.machines)
    min_mem = min(mem for _, mem in case.machines)
    probe_cpu, probe_mem = case.probe
    if not (_is_int(probe_cpu) and _is_int(probe_mem)):
        raise ValueError("probe must be an int vector")
    if not (0 < probe_cpu <= min_cpu and 0 < probe_mem <= min_mem):
        raise ValueError("probe must fit every machine's capacity")
    previous = None
    for task in case.tasks:
        if not all(_is_int(field) for field in task):
            raise ValueError("task fields must be ints")
        if task.arrival < 0 or task.duration <= 0 or task.cpu <= 0 or task.mem <= 0:
            raise ValueError("task fields must be positive (arrival non-negative)")
        if not any(task.cpu <= cpu and task.mem <= mem for cpu, mem in case.machines):
            raise ValueError("every task must fit at least one empty machine")
        if previous is not None and task.arrival < previous:
            raise ValueError("tasks must be sorted by arrival time")
        previous = task.arrival


def _stranded(free: list[list[int]], probe: Vector) -> Vector:
    probe_cpu, probe_mem = probe
    cpu_total = mem_total = 0
    for free_cpu, free_mem in free:
        if free_cpu < probe_cpu or free_mem < probe_mem:
            cpu_total += free_cpu
            mem_total += free_mem
    return cpu_total, mem_total


def simulate(choose: Chooser, case: Case) -> SimResult:
    """Run one trace; the first infeasible placement stops with ``error``.

    Departures at time ``t`` are applied before arrivals at ``t``. A task that
    fits no machine is unplaced and the candidate is not called. Stranded
    capacity is measured after every arrival, placed or not.
    """
    check_case(case)
    capacity = list(case.machines)
    free = [[cpu, mem] for cpu, mem in capacity]
    cap_cpu = sum(cpu for cpu, _ in capacity)
    cap_mem = sum(mem for _, mem in capacity)
    running: list[tuple[int, int, int, int, int]] = []
    placed = unplaced = stranded_cpu = stranded_mem = snapshots = 0
    for sequence, task in enumerate(case.tasks):
        while running and running[0][0] <= task.arrival:
            _, _, machine, cpu, mem = heapq.heappop(running)
            free[machine][0] += cpu
            free[machine][1] += mem
        if any(task.cpu <= f_cpu and task.mem <= f_mem for f_cpu, f_mem in free):
            # Fresh immutable views: candidate mutation cannot alter state.
            choice = choose((task.cpu, task.mem),
                            [(f_cpu, f_mem) for f_cpu, f_mem in free],
                            list(capacity))
            if not _is_int(choice):
                return _failed(f"task {sequence}: index must be int, got "
                               f"{type(choice).__name__}")
            if not 0 <= choice < len(free):
                return _failed(f"task {sequence}: index {choice} out of range")
            if task.cpu > free[choice][0] or task.mem > free[choice][1]:
                return _failed(f"task {sequence}: machine {choice} lacks room")
            free[choice][0] -= task.cpu
            free[choice][1] -= task.mem
            heapq.heappush(running, (task.arrival + task.duration, sequence,
                                     choice, task.cpu, task.mem))
            placed += 1
        else:
            unplaced += 1
        lost_cpu, lost_mem = _stranded(free, case.probe)
        stranded_cpu += lost_cpu
        stranded_mem += lost_mem
        snapshots += 1
    return SimResult(placed, unplaced, stranded_cpu, stranded_mem,
                     cap_cpu * snapshots, cap_mem * snapshots, snapshots, None)


def _failed(reason: str) -> SimResult:
    return SimResult(0, 0, 0, 0, 0, 0, 0, reason)


# ------------------------------------------------------------ workloads

# Synthetic task classes: (weight, cpu range, mem range). Units are abstract.
_TRAIN_CLASSES = (
    (4, (1, 8), (4, 32)),     # balanced
    (2, (6, 16), (2, 12)),    # CPU-heavy
    (2, (1, 4), (24, 64)),    # memory-heavy
    (2, (1, 2), (1, 6)),      # tiny
)
_HOLDOUT_CLASSES = (
    (3, (2, 10), (6, 40)),
    (3, (8, 20), (4, 16)),
    (2, (1, 6), (32, 80)),
    (1, (1, 3), (2, 10)),
)


def generate_case(seed: int, fleet: tuple[Vector, ...], task_count: int,
                  classes: tuple = _TRAIN_CLASSES, max_gap: int = 2,
                  durations: Vector = (20, 140)) -> Case:
    """Seeded synthetic trace; uses only a local ``Random`` instance."""
    rng = Random(seed)
    weights = [weight for weight, _, _ in classes]
    min_cpu = min(cpu for cpu, _ in fleet)
    min_mem = min(mem for _, mem in fleet)
    tasks = []
    clock = 0
    for _ in range(task_count):
        clock += rng.randint(0, max_gap)
        _, (cpu_lo, cpu_hi), (mem_lo, mem_hi) = rng.choices(classes, weights)[0]
        cpu = min(rng.randint(cpu_lo, cpu_hi), min_cpu)
        mem = min(rng.randint(mem_lo, mem_hi), min_mem)
        tasks.append(Task(clock, rng.randint(*durations), cpu, mem))
    tasks_tuple = tuple(tasks)
    return Case(tuple(fleet), tasks_tuple, probe_shape(tasks_tuple))


def training_cases() -> tuple[Case, ...]:
    """Fixed training corpus: handcrafted edges plus seeded synthetic traces."""
    cases = [
        Case(((4, 4),), (), (1, 1)),
        Case(((4, 4),), (Task(0, 1, 4, 4), Task(0, 1, 1, 1), Task(1, 1, 4, 4)),
             (1, 1)),
        Case(((8, 8), (8, 8)),
             (Task(0, 9, 6, 2), Task(0, 9, 2, 6), Task(1, 9, 2, 6), Task(1, 9, 6, 2)),
             (2, 2)),
    ]
    fleets = (
        ((32, 128),) * 12,
        ((32, 128),) * 6 + ((48, 96),) * 6,
        ((64, 256),) * 4 + ((32, 64),) * 8,
    )
    for index, fleet in enumerate(fleets):
        for offset in range(2):
            cases.append(generate_case(20241 + 10 * index + offset, fleet, 360))
    return tuple(cases)


def holdout_cases() -> tuple[Case, ...]:
    """Distinct seeds, fleets and class mixes; never called by ``evaluate``."""
    fleets = (
        ((40, 160),) * 10,
        ((24, 96),) * 8 + ((56, 112),) * 5,
    )
    return tuple(
        generate_case(77301 + 7 * index + offset, fleet, 260,
                      classes=_HOLDOUT_CLASSES, max_gap=3, durations=(10, 90))
        for index, fleet in enumerate(fleets) for offset in range(2)
    )


# ------------------------------------------------------------ scoring

def _invalid() -> dict:
    """Zero placeholders for every declared metric (strict metric schema)."""
    return {"quality": 0.0, "stranded_cpu_fraction": 0.0,
            "stranded_mem_fraction": 0.0, "unplaced_fraction": 0.0,
            "placed_tasks": 0, "case_count": 0, "is_valid": False}


def score(results: list[SimResult]) -> dict[str, Fraction | int]:
    """Exact corpus totals for valid per-case results."""
    placed = sum(r.placed for r in results)
    unplaced = sum(r.unplaced for r in results)
    cap_cpu = sum(r.capacity_cpu for r in results)
    cap_mem = sum(r.capacity_mem for r in results)
    stranded_cpu = Fraction(sum(r.stranded_cpu for r in results), cap_cpu) if cap_cpu else Fraction(0)
    stranded_mem = Fraction(sum(r.stranded_mem for r in results), cap_mem) if cap_mem else Fraction(0)
    total = placed + unplaced
    unplaced_fraction = Fraction(unplaced, total) if total else Fraction(0)
    quality = (1 - unplaced_fraction) * (1 - (stranded_cpu + stranded_mem) / 2)
    return {"quality": quality, "stranded_cpu_fraction": stranded_cpu,
            "stranded_mem_fraction": stranded_mem,
            "unplaced_fraction": unplaced_fraction, "placed_tasks": placed,
            "case_count": len(results)}


def _evaluate(code: str, cases: tuple[Case, ...]) -> dict:
    namespace: dict = {}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
        choose = namespace.get("choose_machine")
        if not callable(choose):
            return _invalid()
        results = []
        for case in cases:
            result = simulate(choose, case)
            if result.error is not None:
                return _invalid()
            results.append(result)
    except BaseException:
        # Includes candidate SystemExit; the external engine timeout bounds hangs.
        return _invalid()
    exact = score(results)
    return {"quality": float(exact["quality"]),
            "stranded_cpu_fraction": float(exact["stranded_cpu_fraction"]),
            "stranded_mem_fraction": float(exact["stranded_mem_fraction"]),
            "unplaced_fraction": float(exact["unplaced_fraction"]),
            "placed_tasks": exact["placed_tasks"],
            "case_count": exact["case_count"], "is_valid": True}


def evaluate(code: str) -> dict:
    """Search entry point: training corpus only, with no holdout metrics."""
    return _evaluate(code, training_cases())


def evaluate_holdout(code: str) -> dict:
    """Explicit post-search reporting on a frozen candidate; never search fitness."""
    return _evaluate(code, holdout_cases())
