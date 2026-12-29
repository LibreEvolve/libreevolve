"""Opt-in deterministic batches for the local TTT gym contract.

All parents are selected from one frozen archive view before proposal or
verification work starts. Verification may finish in any order; admission is
always attempted in response-slot order.
"""
from __future__ import annotations

import random
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Callable

from libreevolve.ttt.gym_contract import Gym, Program, Prompt, Proposal, Verification

DEFAULT_BATCH_SIZE = 32
DEFAULT_RESPONSES_PER_PARENT = 16
MAX_BATCH_SIZE = 32
MAX_RESPONSES_PER_PARENT = 16


@dataclass(frozen=True, slots=True)
class ParentIdentity:
    episode: int
    program_index: int


@dataclass(frozen=True, slots=True)
class SlotIdentity:
    episode: int
    batch_index: int
    parent_index: int
    response_index: int
    slot_index: int


@dataclass(frozen=True, slots=True)
class SlotOutcome:
    identity: SlotIdentity
    parent_identity: ParentIdentity
    proposal: Proposal
    verification: Verification | None
    admitted: Program | None
    error: Exception | None


@dataclass(frozen=True, slots=True)
class BatchResult:
    episode: int
    seed: int
    archive_before: tuple[Program, ...]
    parents: tuple[Program, ...]
    outcomes: tuple[SlotOutcome, ...]


Proposer = Callable[[Prompt, SlotIdentity], str]


def run_batch(
    gym: Gym,
    proposer: Proposer,
    *,
    seed: int,
    batch_size: int = DEFAULT_BATCH_SIZE,
    responses_per_parent: int = DEFAULT_RESPONSES_PER_PARENT,
    max_concurrency: int = 8,
) -> BatchResult:
    """Generate and admit one deterministic batch.

    The proposer receives the gym's prompt and a stable response-slot identity.
    Proposals are generated in slot order and verification is the only
    concurrent phase. Ordinary proposer and verifier errors are retained on
    their slots; cancellation and other process-control exceptions propagate.
    """
    _validate_dimension("batch_size", batch_size, MAX_BATCH_SIZE)
    _validate_dimension("responses_per_parent", responses_per_parent,
                        MAX_RESPONSES_PER_PARENT)
    _validate_dimension("max_concurrency", max_concurrency, MAX_BATCH_SIZE)
    if type(seed) is not int:
        raise ValueError("seed must be an integer")
    if not callable(proposer):
        raise ValueError("proposer must be callable")

    archive_before = gym.archive
    if not archive_before:
        raise RuntimeError("episode has no verified initial program")
    episode = archive_before[-1].episode
    rng = random.Random(seed)
    parents = tuple(rng.choice(archive_before) for _ in range(batch_size))

    planned: list[tuple[SlotIdentity, Program, str]] = []
    batch_index = seed
    slot_index = 0
    for parent_index, parent in enumerate(parents):
        prompt = gym.prepare_prompt(parent)
        for response_index in range(responses_per_parent):
            identity = SlotIdentity(episode, batch_index, parent_index,
                                    response_index, slot_index)
            code = proposer(prompt, identity)
            planned.append((identity, parent, code))
            slot_index += 1

    entries = [(identity, parent, gym.propose(parent, code))
               for identity, parent, code in planned]

    verified: dict[int, Verification] = {}
    failures: dict[int, Exception] = {}
    executor = ThreadPoolExecutor(max_workers=max_concurrency,
                                  thread_name_prefix="ttt-batch-verify")
    futures: dict[Future[Verification], int] = {}
    try:
        for index, (_, _, proposal) in enumerate(entries):
            futures[executor.submit(gym.verify, proposal)] = index
        for future in as_completed(futures):
            index = futures[future]
            try:
                verified[index] = future.result()
            except Exception as error:
                failures[index] = error
    except BaseException:
        for future in futures:
            future.cancel()
        # Running verifier calls must finish before this batch relinquishes its
        # worker pool; no outcomes are admitted on the cancellation path.
        executor.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        executor.shutdown(wait=True)

    outcomes: list[SlotOutcome] = []
    for index, (identity, parent, proposal) in enumerate(entries):
        result = verified.get(index)
        admitted = None
        error = failures.get(index)
        if result is not None:
            try:
                admitted = gym.insert(result)
            except Exception as caught:
                error = caught
        outcomes.append(SlotOutcome(
            identity=identity,
            parent_identity=ParentIdentity(parent.episode, parent.index),
            proposal=proposal,
            verification=result,
            admitted=admitted,
            error=error,
        ))

    return BatchResult(episode, seed, archive_before, parents, tuple(outcomes))


def _validate_dimension(name: str, value: int, maximum: int) -> None:
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"{name} must be an integer from 1 through {maximum}")
