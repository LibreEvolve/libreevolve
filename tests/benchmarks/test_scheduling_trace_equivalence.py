"""Differential checks using small, entirely synthetic scheduling traces."""
from random import Random

import pytest

from libreevolve.problems.examples.scheduling_vector_bp import validate as sim


def interpret(case, last):
    """Rebuild each snapshot from accepted, still-live tasks, without a heap."""
    accepted = []
    calls = []
    placed = unplaced = lost_cpu = lost_mem = 0
    for task in case.tasks:
        free = []
        for machine, (cpu, mem) in enumerate(case.machines):
            live = [old for index, old in accepted
                    if index == machine and old.arrival + old.duration > task.arrival]
            free.append((cpu - sum(old.cpu for old in live),
                         mem - sum(old.mem for old in live)))
        feasible = [i for i, (cpu, mem) in enumerate(free)
                    if task.cpu <= cpu and task.mem <= mem]
        if feasible:
            choice = feasible[-1] if last else feasible[0]
            calls.append(((task.cpu, task.mem), tuple(free), case.machines, choice))
            accepted.append((choice, task))
            cpu, mem = free[choice]
            free[choice] = (cpu - task.cpu, mem - task.mem)
            placed += 1
        else:
            unplaced += 1
        for cpu, mem in free:
            if cpu < case.probe[0] or mem < case.probe[1]:
                lost_cpu += cpu
                lost_mem += mem
    count = len(case.tasks)
    return sim.SimResult(placed, unplaced, lost_cpu, lost_mem,
                         count * sum(cpu for cpu, _ in case.machines),
                         count * sum(mem for _, mem in case.machines), count, None), calls


def run_simulator(case, last):
    calls = []

    def choose(demand, free, capacity):
        feasible = [i for i, (cpu, mem) in enumerate(free)
                    if demand[0] <= cpu and demand[1] <= mem]
        choice = feasible[-1] if last else feasible[0]
        calls.append((demand, tuple(free), tuple(capacity), choice))
        return choice

    return sim.simulate(choose, case), calls


def swap(case):
    return sim.Case(tuple((m, c) for c, m in case.machines),
                    tuple(sim.Task(t.arrival, t.duration, t.mem, t.cpu) for t in case.tasks),
                    (case.probe[1], case.probe[0]))


def swap_call(call):
    demand, free, capacity, choice = call
    reverse = lambda vector: (vector[1], vector[0])
    return (reverse(demand), tuple(map(reverse, free)),
            tuple(map(reverse, capacity)), choice)


def assert_equivalent(case, last, label):
    expected, expected_calls = interpret(case, last)
    actual, actual_calls = run_simulator(case, last)
    assert actual == expected, label
    assert actual_calls == expected_calls, label
    swapped_expected, swapped_expected_calls = interpret(swap(case), last)
    swapped_actual, swapped_calls = run_simulator(swap(case), last)
    assert swapped_actual == swapped_expected, label
    assert swapped_calls == swapped_expected_calls, label
    assert swapped_actual == sim.SimResult(
        actual.placed, actual.unplaced, actual.stranded_mem, actual.stranded_cpu,
        actual.capacity_mem, actual.capacity_cpu, actual.snapshots, actual.error), label
    assert swapped_calls == [swap_call(call) for call in actual_calls], label


@pytest.mark.parametrize("last", [False, True], ids=["first-fit", "last-fit"])
def test_coincident_releases_saturation_and_recovery(last):
    case = sim.Case(((4, 6), (4, 6)), (
        sim.Task(0, 3, 2, 3), sim.Task(0, 3, 2, 3),
        sim.Task(0, 3, 2, 3), sim.Task(0, 3, 2, 3),
        sim.Task(1, 1, 1, 1), sim.Task(2, 2, 1, 2),
        sim.Task(3, 2, 4, 6), sim.Task(3, 1, 4, 6),
        sim.Task(3, 1, 1, 1), sim.Task(5, 1, 4, 6),
    ), (2, 2))
    result, calls = interpret(case, last)
    assert (result.placed, result.unplaced, result.snapshots) == (7, 3, 10)
    assert len(calls) == 7
    assert calls[4][1] == case.machines  # all four initial tasks left at t=3
    assert calls[-1][1] == case.machines  # final recovery
    assert_equivalent(case, last, "handcrafted trace")


@pytest.mark.parametrize("seed", range(40))
@pytest.mark.parametrize("last", [False, True], ids=["first-fit", "last-fit"])
def test_seeded_tiny_traces(seed, last):
    rng = Random(seed)
    machines = tuple((rng.randint(2, 8), rng.randint(2, 8))
                     for _ in range(rng.randint(1, 4)))
    clock = 0
    tasks = []
    for _ in range(rng.randint(0, 35)):
        clock += rng.randint(0, 2)
        cpu, mem = rng.choice(machines)
        tasks.append(sim.Task(clock, rng.randint(1, 6),
                              rng.randint(1, cpu), rng.randint(1, mem)))
    probe = (rng.randint(1, min(c for c, _ in machines)),
             rng.randint(1, min(m for _, m in machines)))
    case = sim.Case(machines, tuple(tasks), probe)
    assert_equivalent(case, last, f"seed={seed}, last={last}, case={case!r}")
