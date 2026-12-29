import random
from concurrent.futures import ThreadPoolExecutor

import pytest

from libreevolve.distributed.fair_scheduler import FairScheduler


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


def test_ties_capacity_duplicates_and_metrics():
    clock = Clock()
    queue = FairScheduler(1, 3, min_priority=0, max_priority=2, aging_interval=1, clock=clock)
    queue.submit('a', 'first', 1)
    queue.submit('b', 'second', 1)
    queue.submit('c', 'third', 0)
    with pytest.raises(ValueError):
        queue.submit('a', None, 1)
    with pytest.raises(OverflowError):
        queue.submit('d', None, 1)
    assert queue.dispatch().id == 'a'
    assert queue.dispatch() is None
    assert not queue.complete('b')
    assert queue.complete('a')
    assert not queue.complete('a')
    with pytest.raises(ValueError):
        queue.submit('a', None, 1)
    clock.now = 2
    assert queue.dispatch().id == 'b'
    assert queue.complete('b')
    assert queue.dispatch().id == 'c'
    assert queue.complete('c')
    stats = queue.stats()
    assert stats[1].completed == 2
    assert stats[1].total_wait == 2
    assert stats[1].max_wait == 2
    assert stats[0].completed == 1
    assert queue.pending_ids == frozenset()
    assert queue.active_ids == frozenset()


def test_seeded_heterogeneous_stream_with_continuous_arrivals():
    clock = Clock()
    q = FairScheduler(2, 50, min_priority=0, max_priority=3, aging_interval=1, clock=clock)
    rng = random.Random(400)
    durations = {'long0': 7, 'long1': 7, 'low': 2}
    for i in range(2):
        q.submit(f'long{i}', None, 1)
        assert q.dispatch() is not None
    q.submit('low', None, 0)
    active = {'long0': 7, 'long1': 7}
    started = {}
    for now in range(100):
        clock.now = now
        if now < 30:
            name = f'high{now}'
            durations[name] = rng.choice([1, 2])
            q.submit(name, None, 3)
        for name, end in list(active.items()):
            if end == now:
                assert q.complete(name)
                del active[name]
        while (job := q.dispatch()) is not None:
            started[job.id] = now
            active[job.id] = now + durations[job.id]
        assert len(q.active_ids) <= 2
    assert started['low'] <= 3 + (50 + 1) * 7
    assert started['low'] <= 10  # Two long jobs, then short jobs and the aged low job.
    assert len(started) == 31
    assert not q.pending_ids and not q.active_ids
    assert sum(s.completed for s in q.stats().values()) == 33


def test_wait_bound_through_repeated_full_queue_waves():
    clock = Clock()
    q = FairScheduler(2, 4, min_priority=0, max_priority=2,
                      aging_interval=2, clock=clock)
    rng = random.Random(20261229)
    priorities = {}
    service = {}
    accepted_at = {}
    dispatched_at = {}
    completed_at = {}
    attempts = {}
    active_until = {}

    def submit(job_id, priority):
        attempts[job_id] = attempts.get(job_id, 0) + 1
        try:
            q.submit(job_id, None, priority)
        except OverflowError:
            assert job_id not in accepted_at
            return False
        accepted_at[job_id] = clock.now
        priorities[job_id] = priority
        service[job_id] = rng.randint(1, 3)
        return True

    def dispatch_until_full():
        while (job := q.dispatch()) is not None:
            assert job.id not in dispatched_at
            dispatched_at[job.id] = clock.now
            active_until[job.id] = clock.now + service[job.id]
        assert len(q.active_ids) <= 2
        assert len(q.pending_ids) <= 4

    # Occupy both workers, fill all pending slots, and force one overflow.
    for job_id, priority in (("initial-0", 0), ("initial-1", 1)):
        assert submit(job_id, priority)
    dispatch_until_full()
    for job_id, priority in (("backlog-0", 0), ("backlog-1", 1),
                             ("backlog-2", 0), ("backlog-3", 2)):
        assert submit(job_id, priority)
    assert not submit("retry-after-overflow", 0)
    assert len(q.pending_ids) == 4

    # Continue with low arrivals and periodic high-priority bursts. Each tick
    # completes due work, promptly fills worker vacancies, then admits arrivals.
    for tick in range(1, 80):
        clock.now = tick
        for job_id, end in list(active_until.items()):
            if end == tick:
                assert q.complete(job_id)
                completed_at[job_id] = tick
                del active_until[job_id]
        dispatch_until_full()
        if "retry-after-overflow" not in accepted_at and len(q.pending_ids) < 4:
            assert submit("retry-after-overflow", 0)

        arrivals = [(f"low-{tick}", 0)]
        if tick % 3 == 0:
            arrivals.extend(((f"burst-{tick}-a", 2), (f"burst-{tick}-b", 2)))
        for job_id, priority in arrivals:
            submit(job_id, priority)
            assert len(q.pending_ids) <= 4
            assert len(q.active_ids) <= 2
        dispatch_until_full()

        if not q.pending_ids and not q.active_ids and tick > 30:
            break

    # Drain all accepted jobs, keeping the same deterministic tick clock.
    while q.pending_ids or q.active_ids:
        clock.now += 1
        for job_id, end in list(active_until.items()):
            if end <= clock.now:
                assert q.complete(job_id)
                completed_at[job_id] = clock.now
                del active_until[job_id]
        dispatch_until_full()

    assert q.pending_ids == frozenset()
    assert q.active_ids == frozenset()
    assert set(accepted_at) == set(dispatched_at) == set(completed_at)
    assert len(dispatched_at) == len(set(dispatched_at))
    assert len(completed_at) == len(set(completed_at))
    assert all(0 <= dispatched_at[job_id] - accepted_at[job_id] <= 19
               for job_id in accepted_at)
    assert all(completed_at[job_id] > dispatched_at[job_id]
               for job_id in accepted_at)
    assert attempts["retry-after-overflow"] == 2

    stats = q.stats()
    for priority in range(3):
        ids = [job_id for job_id, value in priorities.items() if value == priority]
        waits = [dispatched_at[job_id] - accepted_at[job_id] for job_id in ids]
        observed = stats.get(priority)
        assert observed is not None
        assert observed.dispatched == len(ids)
        assert observed.completed == len(ids)
        assert observed.total_wait == sum(waits)
        assert observed.max_wait == max(waits, default=0)


def test_concurrent_dispatch_and_completion_are_atomic():
    q = FairScheduler(4, 100, min_priority=0, max_priority=1, aging_interval=1)
    for i in range(100):
        q.submit(str(i), i, 0)
    with ThreadPoolExecutor(max_workers=20) as pool:
        jobs = list(pool.map(lambda _: q.dispatch(), range(20)))
        ids = [j.id for j in jobs if j is not None]
        assert len(ids) == len(set(ids)) == 4
        results = list(pool.map(q.complete, [ids[0]] * 20))
    assert sum(results) == 1
    assert len(q.active_ids) == 3
    assert q.stats()[0].completed == 1


def test_bad_input_and_clock_fail_without_mutation():
    clock = Clock()
    with pytest.raises(ValueError):
        FairScheduler(0, 1, min_priority=0, max_priority=1, aging_interval=1)
    q = FairScheduler(1, 1, min_priority=0, max_priority=1, aging_interval=1, clock=clock)
    for priority in (-1, 2, True, 0.5):
        with pytest.raises(ValueError):
            q.submit('x', None, priority)
    clock.now = float('nan')
    with pytest.raises(ValueError):
        q.submit('x', None, 0)
    assert not q.pending_ids
    clock.now = 2
    q.submit('x', None, 0)
    clock.now = 1
    with pytest.raises(ValueError):
        q.dispatch()
    assert q.pending_ids == frozenset({'x'})
    clock.now = 2
    assert q.dispatch().id == 'x'


def test_aging_ties_follow_submission_order_and_priority_matters():
    clock = Clock()
    q = FairScheduler(1, 5, min_priority=0, max_priority=2, aging_interval=2, clock=clock)
    q.submit('old', None, 0)
    clock.now = 2
    q.submit('tie', None, 1)
    q.submit('higher', None, 2)
    assert q.dispatch().id == 'higher'
    assert q.complete('higher')
    assert q.dispatch().id == 'old'
    assert q.complete('old')
    assert q.dispatch().id == 'tie'


def test_clock_exception_does_not_consume_pending_job():
    clock = Clock()
    q = FairScheduler(1, 1, min_priority=0, max_priority=0, aging_interval=1, clock=clock)
    q.submit('a', None, 0)
    clock.now = float('inf')
    with pytest.raises(ValueError):
        q.dispatch()
    assert q.pending_ids == frozenset({'a'})
    assert not q.active_ids
    clock.now = 1
    assert q.dispatch().id == 'a'
