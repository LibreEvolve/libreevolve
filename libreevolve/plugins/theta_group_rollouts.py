"""Offline grouped rollout sampling helper.

This helper calls a caller supplied synchronous callback in parent-major,
rollout-minor order. It does not integrate with a runtime or trainer.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Generic, TypeVar

ResultT = TypeVar("ResultT")


@dataclass(frozen=True)
class ParentPrompt:
    """A caller-provided parent identity and its prompt text."""

    parent_id: str
    prompt: str


@dataclass(frozen=True)
class RolloutRecord(Generic[ResultT]):
    """One sampled rollout, with stable zero-based slot coordinates."""

    parent_id: str
    prompt: str
    parent_index: int
    rollout_index: int
    result: ResultT


class RolloutCallbackError(RuntimeError):
    """A callback failed for a specific parent and rollout slot."""

    def __init__(self, parent_id: str, parent_index: int, rollout_index: int) -> None:
        self.parent_id = parent_id
        self.parent_index = parent_index
        self.rollout_index = rollout_index
        super().__init__(
            f"rollout callback failed at parent index {parent_index} "
            f"(parent_id={parent_id!r}), rollout index {rollout_index}"
        )


def generate_grouped_rollouts(
    parents: Iterable[tuple[str, str] | ParentPrompt],
    group_size: int,
    rollout: Callable[[str, str, int, int], ResultT],
) -> list[RolloutRecord[ResultT]]:
    """Sample exactly ``group_size`` rollouts for each ordered parent.

    Each parent is a ``(parent_id, prompt)`` pair (or ``ParentPrompt``). The
    callback receives ``(parent_id, prompt, parent_index, rollout_index)``.
    Both indexes are zero-based. All inputs are validated before the first
    callback is invoked. A callback exception is re-raised as
    :class:`RolloutCallbackError` with the failed slot and original cause.
    """
    if isinstance(group_size, bool) or not isinstance(group_size, int) or group_size <= 0:
        raise ValueError("group_size must be a positive integer")
    if not callable(rollout):
        raise ValueError("rollout must be callable")
    try:
        materialized = tuple(parents)
    except TypeError as exc:
        raise ValueError("parents must be an iterable of parent/prompt pairs") from exc
    seen: set[str] = set()
    normalized: list[ParentPrompt] = []
    for parent in materialized:
        if isinstance(parent, ParentPrompt):
            parent_id, prompt = parent.parent_id, parent.prompt
        elif isinstance(parent, tuple) and len(parent) == 2:
            parent_id, prompt = parent
        else:
            raise ValueError("each parent must be a (parent_id, prompt) pair")
        if not isinstance(parent_id, str) or not parent_id:
            raise ValueError("parent IDs must be nonempty strings")
        if parent_id in seen:
            raise ValueError("parent IDs must be unique")
        seen.add(parent_id)
        if not isinstance(prompt, str):
            raise ValueError("prompts must be strings")
        normalized.append(ParentPrompt(parent_id, prompt))

    records: list[RolloutRecord[ResultT]] = []
    for parent_index, parent in enumerate(normalized):
        for rollout_index in range(group_size):
            try:
                result = rollout(parent.parent_id, parent.prompt, parent_index, rollout_index)
            except Exception as exc:
                raise RolloutCallbackError(
                    parent.parent_id, parent_index, rollout_index
                ) from exc
            records.append(
                RolloutRecord(
                    parent.parent_id,
                    parent.prompt,
                    parent_index,
                    rollout_index,
                    result,
                )
            )
    return records


# ``sample_grouped_rollouts`` and ``RolloutCallbackError`` name the same
# implementation for callers that prefer sampling terminology.
sample_grouped_rollouts = generate_grouped_rollouts
GroupedRolloutError = RolloutCallbackError
