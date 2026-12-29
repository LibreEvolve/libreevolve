import asyncio
import json
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import pytest

from libreevolve.core.jsonl import StrictJsonlError, strict_json_loads_object
from libreevolve.core.meta_prompt import PromptDatabase, PromptProgram


async def _run_eight_workers(worker):
    loop = asyncio.get_running_loop()
    with ThreadPoolExecutor(max_workers=8) as pool:
        return await asyncio.gather(
            *(loop.run_in_executor(pool, worker, index) for index in range(8))
        )


def test_concurrent_selection_scores_and_replay(tmp_path, monkeypatch):
    db = PromptDatabase(tmp_path, templates=['first {task}', 'second {task}'])
    original_write = db._write

    def slow_write(event, program):
        time.sleep(0.0001)
        original_write(event, program)

    monkeypatch.setattr(db, '_write', slow_write)
    barrier = threading.Barrier(8)

    def worker(index):
        barrier.wait()
        results = []
        for _ in range(40):
            selected = db.select()
            reward = 0.25 if index % 2 else 0.75
            db.record_result(selected.id, reward)
            results.append((selected.id, reward))
        return results

    groups = asyncio.run(_run_eight_workers(worker))
    results = [item for group in groups for item in group]

    counts = Counter(prompt_id for prompt_id, _ in results)
    totals = {prompt_id: sum(reward for arm, reward in results if arm == prompt_id)
              for prompt_id in counts}
    assert len(results) == 320
    for program in db.all():
        assert program.uses == counts[program.id]
        assert program.reward_sum == totals.get(program.id, 0)
    records = [json.loads(line) for line in (tmp_path / 'prompt_history.jsonl').read_text().splitlines()]
    assert len(records) == 322
    assert [p.to_dict() for p in PromptDatabase(tmp_path).all()] == [p.to_dict() for p in db.all()]


@pytest.mark.parametrize('reverse', [False, True], ids=['forward', 'reverse'])
def test_fixed_rewards_across_concurrent_schedules(tmp_path, reverse):
    db = PromptDatabase(tmp_path, templates=['first {task}', 'second {task}'])
    first, second = db.all()
    # Eight workers repeat this block eight times. Binary fractions keep sums exact.
    schedule = [
        (first.id, 0.25), (second.id, 0.75), (second.id, 0.125),
        (first.id, 0.5), (second.id, 1.0),
    ] * 8
    if reverse:
        schedule.reverse()
    expected = {first.id: (128, 48.0), second.id: (192, 120.0)}
    wave = threading.Barrier(8, timeout=10)

    def worker(_):
        for prompt_id, reward in schedule:
            # Finish each wave before changing the pair. Selection is adaptive;
            # the reward belongs to an already dispatched prompt, not this read.
            wave.wait()
            assert db.select().id in expected
            db.record_result(prompt_id, reward)

    asyncio.run(_run_eight_workers(worker))
    assert {p.id: (p.uses, p.reward_sum) for p in db.all()} == expected

    history = (tmp_path / 'prompt_history.jsonl').read_text(encoding='utf-8')
    records = [strict_json_loads_object(line) for line in history.splitlines()]
    assert [r['event'] for r in records] == ['add', 'add'] + ['score'] * 320
    scores = [r['program'] for r in records[2:]]
    assert [
        (p['id'], p['metadata']['last_prompt_reward']['raw']) for p in scores
    ] == [pair for pair in schedule for _ in range(8)]
    assert [p.to_dict() for p in PromptDatabase(tmp_path).all()] == [p.to_dict() for p in db.all()]


def test_concurrent_mutations_and_rejections(tmp_path):
    db = PromptDatabase(tmp_path, templates=['parent {task}'])
    parent = db.select()
    barrier = threading.Barrier(8)

    def worker(index):
        barrier.wait()
        if index % 2:
            return db.mutate(parent.id, 'invalid {unknown}', 1)
        return db.mutate(parent.id, 'child {task}', 1)

    with ThreadPoolExecutor(max_workers=8) as pool:
        children = list(pool.map(worker, range(8)))
    ids = [child.id for child in children if child is not None]
    assert len(ids) == len(set(ids)) == 4
    assert db.all()[0].uses == 4
    assert len(db.all()[0].metadata['rejected_prompt_mutations']) == 4
    assert [p.to_dict() for p in PromptDatabase(tmp_path).all()] == [p.to_dict() for p in db.all()]
    for name in ('prompt_history.jsonl', 'prompt_history_invalid.jsonl'):
        for line in (tmp_path / name).read_text().splitlines():
            json.loads(line)


def test_snapshots_and_failed_updates_do_not_change_storage(tmp_path, monkeypatch):
    db = PromptDatabase(tmp_path, templates=['parent {task}'])
    added = db.add(PromptProgram(template='other {task}', metadata={'nested': {'value': 1}}))
    added.metadata['nested']['value'] = 2
    snapshots = db.all()
    snapshots[1].metadata['nested']['value'] = 3
    selected = db.select()
    selected.metadata['source'] = 'changed'
    assert db.all()[1].metadata['nested']['value'] == 1
    assert db.all()[0].metadata['source'] == 'seed'
    before = [p.to_dict() for p in db.all()]
    history = (tmp_path / 'prompt_history.jsonl').read_bytes()
    with pytest.raises(StrictJsonlError):
        db.record_result(selected.id, float('nan'))
    assert [p.to_dict() for p in db.all()] == before
    assert (tmp_path / 'prompt_history.jsonl').read_bytes() == history

    def fail_write(event, program):
        raise OSError('write failed')

    monkeypatch.setattr(db, '_write', fail_write)
    with pytest.raises(OSError, match='write failed'):
        db.record_result(selected.id, 0.5)
    assert [p.to_dict() for p in db.all()] == before
    assert (tmp_path / 'prompt_history.jsonl').read_bytes() == history


def test_readers_see_committed_snapshot_during_write(tmp_path, monkeypatch):
    db = PromptDatabase(tmp_path, templates=['parent {task}'])
    prompt_id = db.select().id
    started = threading.Event()
    release = threading.Event()
    original_write = db._write

    def paused_write(event, program):
        started.set()
        assert release.wait(timeout=10)
        original_write(event, program)

    monkeypatch.setattr(db, '_write', paused_write)
    with ThreadPoolExecutor(max_workers=2) as pool:
        write = pool.submit(db.record_result, prompt_id, 0.5)
        try:
            assert started.wait(timeout=10)
            read = pool.submit(lambda: (db.select(), db.all()))
            selected, all_programs = read.result(timeout=5)
            assert selected.uses == all_programs[0].uses == 0
        finally:
            release.set()
        write.result(timeout=10)
    assert db.select().uses == 1


def test_invalid_rejection_does_not_poison_later_updates(tmp_path):
    db = PromptDatabase(tmp_path, templates=['first {task}', 'second {task}'])
    first, second = db.all()
    history = tmp_path / 'prompt_history.jsonl'
    before = history.read_bytes()

    with pytest.raises(ValueError, match='display-safe'):
        db.reject_mutation(first.id, 'bad', 1, 'bad\u200bfield')

    assert history.read_bytes() == before
    assert [p.to_dict() for p in db.all()] == [first.to_dict(), second.to_dict()]
    db.record_result(second.id, 0.5)
    records = [json.loads(line) for line in history.read_text().splitlines()]
    assert [record['event'] for record in records] == ['add', 'add', 'score']
    assert db.all()[1].uses == 1
    assert db.all()[1].reward_sum == 0.5
    assert [p.to_dict() for p in PromptDatabase(tmp_path).all()] == [p.to_dict() for p in db.all()]


def test_rejection_write_failure_keeps_parent_and_snapshot(tmp_path, monkeypatch):
    db = PromptDatabase(tmp_path, templates=['parent {task}'])
    parent = db.select()
    history = tmp_path / 'prompt_history.jsonl'
    before = history.read_bytes()
    original_write = db._write

    def fail_write(event, program):
        assert event == 'penalty'
        assert program.uses == 1
        assert db._programs[parent.id].uses == 0
        raise OSError('write failed')

    monkeypatch.setattr(db, '_write', fail_write)
    with pytest.raises(OSError, match='write failed'):
        db.reject_mutation(parent.id, 'bad', 1, 'invalid')
    assert db.all()[0].to_dict() == parent.to_dict()
    assert history.read_bytes() == before
    monkeypatch.setattr(db, '_write', original_write)
    db.reject_mutation(parent.id, 'bad', 1, 'invalid')
    assert db.all()[0].uses == 1
    assert PromptDatabase(tmp_path).all()[0].to_dict() == db.all()[0].to_dict()
