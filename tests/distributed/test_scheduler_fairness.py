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
