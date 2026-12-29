import pytest

from libreevolve.tools.fictional_queue import FictionalQueue


def test_fifo_capacity_and_recovery():
    queue = FictionalQueue(2)
    assert queue.claim(now=0, expires_at=5) is None
    queue.enqueue("fictional-a")
    queue.enqueue("fictional-b")
    with pytest.raises(ValueError):
        queue.enqueue("fictional-c")
    first = queue.claim(now=0, expires_at=5)
    assert first.work_id == "fictional-a"
    with pytest.raises(ValueError):
        queue.enqueue("fictional-c")
    assert queue.claim(now=0, expires_at=5).work_id == "fictional-b"
    assert queue.claim(now=0, expires_at=5) is None
    queue.complete(work_id="fictional-a", generation=0, receipt_id="receipt-a", now=1)
    queue.enqueue("fictional-c")
    assert queue.claim(now=1, expires_at=5).work_id == "fictional-c"


def test_completion_before_claim_leaves_claim_and_capacity_unchanged():
    queue = FictionalQueue(1)
    queue.enqueue("fictional-a")
    claim = queue.claim(now=5, expires_at=9)
    assert claim is not None

    with pytest.raises(ValueError):
        queue.complete(work_id=claim.work_id, generation=claim.generation, receipt_id="r", now=4)
    assert queue.claimed == (claim,)
    assert queue.pending == ()
    with pytest.raises(ValueError, match="queue is full"):
        queue.enqueue("fictional-b")

    completed = queue.complete(
        work_id=claim.work_id, generation=claim.generation, receipt_id="r", now=5,
    )
    assert completed.receipt_id == "r"
    assert queue.complete(
        work_id=claim.work_id, generation=claim.generation, receipt_id="r", now=4,
    ) == completed
    queue.enqueue("fictional-b")
    assert queue.pending == ("fictional-b",)


def test_expiry_order_and_stale_receipts():
    queue = FictionalQueue(3)
    for name in ("fictional-a", "fictional-b", "fictional-c"):
        queue.enqueue(name)
    old = queue.claim(now=0, expires_at=5)
    queue.claim(now=0, expires_at=6)
    assert queue.expire(now=4) == ()
    assert queue.expire(now=5) == (old,)
    assert queue.claim(now=5, expires_at=9).work_id == "fictional-c"
    retry = queue.claim(now=5, expires_at=9)
    assert (retry.work_id, retry.generation) == ("fictional-a", 1)
    with pytest.raises(ValueError):
        queue.complete(work_id="fictional-a", generation=0, receipt_id="stale", now=5)
    assert retry in queue.claimed
    queue.complete(work_id="fictional-a", generation=1, receipt_id="new", now=8)
    queue.complete(work_id="fictional-a", generation=1, receipt_id="new", now=20)
    with pytest.raises(ValueError):
        queue.complete(work_id="fictional-a", generation=1, receipt_id="other", now=20)


def test_reclaimed_generation_uses_its_own_issuing_tick():
    queue = FictionalQueue(1)
    queue.enqueue("fictional-a")
    first = queue.claim(now=5, expires_at=9)
    assert queue.expire(now=9) == (first,)
    retry = queue.claim(now=10, expires_at=14)
    assert retry is not None
    assert retry.generation == 1

    with pytest.raises(ValueError):
        queue.complete(work_id=retry.work_id, generation=retry.generation, receipt_id="r", now=9)
    assert queue.claimed == (retry,)

    completed = queue.complete(
        work_id=retry.work_id, generation=retry.generation, receipt_id="r", now=10,
    )
    assert completed.receipt_id == "r"
    assert queue.claimed == ()


def test_invalid_transitions_leave_state_unchanged():
    for capacity in (0, -1, True, 1.5):
        with pytest.raises(ValueError):
            FictionalQueue(capacity)
    queue = FictionalQueue(1)
    for name in ("", " spaced ", None):
        with pytest.raises(ValueError):
            queue.enqueue(name)
    queue.enqueue("fictional-a")
    with pytest.raises(ValueError):
        queue.enqueue("fictional-a")
    for now, expiry in ((True, 5), (0, 0), (-1, 5)):
        with pytest.raises(ValueError):
            queue.claim(now=now, expires_at=expiry)
    lease = queue.claim(now=1, expires_at=5)
    with pytest.raises(ValueError):
        queue.enqueue("fictional-a")
    for work, generation, receipt, now in (("wrong", 0, "r", 2),
                                            ("fictional-a", True, "r", 2),
                                            ("fictional-a", 0, "", 2),
                                            ("fictional-a", 0, "r", 5)):
        with pytest.raises(ValueError):
            queue.complete(work_id=work, generation=generation, receipt_id=receipt, now=now)
        assert queue.claimed == (lease,)
    with pytest.raises(ValueError):
        queue.expire(now=True)
    assert queue.claimed == (lease,)


def test_reuse_identifier_fences_old_completions():
    queue = FictionalQueue(1)
    queue.enqueue("fictional-a")
    queue.claim(now=0, expires_at=5)
    queue.complete(work_id="fictional-a", generation=0, receipt_id="old", now=1)
    queue.enqueue("fictional-a")
    with pytest.raises(ValueError):
        queue.complete(work_id="fictional-a", generation=0, receipt_id="old", now=2)
    retry = queue.claim(now=2, expires_at=7)
    assert retry.generation == 1
    with pytest.raises(ValueError):
        queue.complete(work_id="fictional-a", generation=0, receipt_id="old", now=3)
    assert queue.claimed == (retry,)


def test_expired_pending_cannot_be_completed_and_claim_failure_is_atomic():
    queue = FictionalQueue(2)
    queue.enqueue("fictional-a")
    queue.enqueue("fictional-b")
    first = queue.claim(now=0, expires_at=5)
    second = queue.claim(now=0, expires_at=5)
    assert queue.expire(now=5) == (first, second)
    assert queue.pending == ("fictional-a", "fictional-b")
    with pytest.raises(ValueError):
        queue.complete(work_id="fictional-a", generation=0, receipt_id="r", now=5)
    with pytest.raises(ValueError):
        queue.claim(now=4, expires_at=9)
    assert queue.pending == ("fictional-a", "fictional-b")
    assert queue.claimed == ()
    assert queue.claim(now=5, expires_at=9).generation == 1
