"""Pure fictional scheduling metadata; no workers or evaluation are performed.

Capacity counts waiting and claimed entries. Claims are FIFO and carry a
monotonic receipt; a release requeues at the tail with a fresh future receipt.
The caller must persist and serialize transitions itself.
"""
from dataclasses import dataclass


def _identifier(value: str) -> None:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("identifier must be a nonempty trimmed string")


@dataclass(frozen=True)
class Claim:
    item: str
    receipt: int


@dataclass(frozen=True)
class QueueState:
    capacity: int
    waiting: tuple[str, ...] = ()
    claimed: tuple[Claim, ...] = ()
    next_receipt: int = 1

    def __post_init__(self) -> None:
        if type(self.capacity) is not int or self.capacity < 1:
            raise ValueError("capacity must be a positive integer")
        if type(self.next_receipt) is not int or self.next_receipt < 1:
            raise ValueError("next receipt must be a positive integer")
        if not isinstance(self.waiting, tuple) or not isinstance(self.claimed, tuple):
            raise ValueError("entries must be tuples")
        for item in self.waiting:
            _identifier(item)
        receipts = []
        for claim in self.claimed:
            if not isinstance(claim, Claim):
                raise ValueError("invalid claim")
            _identifier(claim.item)
            if type(claim.receipt) is not int or not 0 < claim.receipt < self.next_receipt:
                raise ValueError("invalid receipt")
            receipts.append(claim.receipt)
        items = self.waiting + tuple(c.item for c in self.claimed)
        if len(items) > self.capacity or len(set(items)) != len(items) or len(set(receipts)) != len(receipts):
            raise ValueError("duplicate or over-capacity state")

    def enqueue(self, item: str) -> "QueueState":
        _identifier(item)
        if item in self.waiting or any(c.item == item for c in self.claimed):
            raise ValueError("duplicate item")
        if len(self.waiting) + len(self.claimed) >= self.capacity:
            raise ValueError("queue full")
        return QueueState(self.capacity, self.waiting + (item,), self.claimed, self.next_receipt)

    def claim(self) -> tuple["QueueState", Claim]:
        if not self.waiting:
            raise ValueError("queue empty")
        claim = Claim(self.waiting[0], self.next_receipt)
        return (QueueState(self.capacity, self.waiting[1:], self.claimed + (claim,), self.next_receipt + 1), claim)

    def finish(self, claim: Claim, *, requeue: bool = False) -> "QueueState":
        if (type(requeue) is not bool or not isinstance(claim, Claim)
                or type(claim.receipt) is not int or claim not in self.claimed):
            raise ValueError("invalid or stale receipt")
        waiting = self.waiting + (claim.item,) if requeue else self.waiting
        return QueueState(self.capacity, waiting, tuple(c for c in self.claimed if c != claim), self.next_receipt)
