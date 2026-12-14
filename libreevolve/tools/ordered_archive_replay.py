"""Standalone, in-memory example contract; not a runtime recovery mechanism."""
from dataclasses import dataclass
from math import isfinite
from typing import Mapping, Sequence


@dataclass(frozen=True)
class Snapshot:
    identifier: str
    score: float


@dataclass(frozen=True)
class Event:
    sequence: int
    kind: str  # admission or migration
    snapshot: str
    target: str
    outcome: str  # inserted, replaced, or no_op
    source: str | None = None


class ReplayError(ValueError):
    """The supplied evidence cannot establish the requested restore."""


def replay(events: Sequence[Event], snapshots: Mapping[str, Snapshot],
           expected: Mapping[str, str]) -> dict[str, str]:
    """Replay from an empty archive, returning a fresh mapping only on success.

    Higher score wins; ties are no-ops. Migration copies the current source
    snapshot into the target under the same rule. Sequence starts at one and
    spans both kinds. The expected final mapping is mandatory evidence.
    """
    state: dict[str, str] = {}
    for number, event in enumerate(events, 1):
        def fail(reason: str) -> None:
            raise ReplayError(f"event {number}: {reason}")
        if not isinstance(event, Event):
            fail("invalid event")
        if type(event.sequence) is not int or event.sequence != number:
            fail("missing or reordered sequence")
        if event.kind not in ("admission", "migration"):
            fail("unknown kind")
        if not isinstance(event.target, str) or not event.target:
            fail("invalid target")
        if not isinstance(event.snapshot, str) or not event.snapshot:
            fail("invalid snapshot reference")
        if event.kind == "admission" and event.source is not None:
            fail("admission has a source")
        if event.kind == "migration":
            if not isinstance(event.source, str) or not event.source:
                fail("invalid migration source")
            if state.get(event.source) != event.snapshot:
                fail("migration source mismatch")
        candidate = snapshots.get(event.snapshot)
        if not isinstance(candidate, Snapshot) or candidate.identifier != event.snapshot:
            fail("missing or mismatched snapshot")
        if (isinstance(candidate.score, bool) or not isinstance(candidate.score, (int, float))
                or not isfinite(candidate.score)):
            fail("invalid score")
        previous = state.get(event.target)
        actual = ("inserted" if previous is None else
                  "replaced" if candidate.score > snapshots[previous].score else "no_op")
        if event.outcome != actual:
            fail("outcome mismatch")
        if actual != "no_op":
            state[event.target] = event.snapshot
    if dict(expected) != state:
        raise ReplayError("final archive mismatch")
    return state
