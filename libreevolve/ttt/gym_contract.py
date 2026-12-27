"""Offline single-task evolution episodes, with a trusted local verifier.

The injected callable is trusted to assess programs and protect any held-out
material it owns. This interface does not execute code or sandbox the verifier.
Only explicitly supplied training material is returned in prompts. Records are
immutable; admission requires the exact result issued by this gym instance.
"""
from __future__ import annotations

import math
import random
import threading
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Task:
    identity: str
    instructions: str
    examples: tuple[str, ...]

    def __post_init__(self) -> None:
        if (not isinstance(self.identity, str) or not self.identity
                or not isinstance(self.instructions, str)
                or not isinstance(self.examples, tuple)
                or any(not isinstance(item, str) for item in self.examples)):
            raise ValueError("task requires an identity and immutable training text")


@dataclass(frozen=True, slots=True)
class Evaluation:
    valid: bool
    score: float

    def __post_init__(self) -> None:
        if (type(self.valid) is not bool or isinstance(self.score, bool)
                or not isinstance(self.score, (int, float))
                or not math.isfinite(self.score)):
            raise ValueError("evaluation requires a boolean and a finite score")


@dataclass(frozen=True, slots=True)
class Program:
    episode: int
    index: int
    code: str
    evaluation: Evaluation
    parent_index: int | None


@dataclass(frozen=True, slots=True)
class Prompt:
    instructions: str
    examples: tuple[str, ...]
    parent: Program


@dataclass(frozen=True, slots=True)
class Proposal:
    episode: int
    index: int
    parent: Program
    code: str


@dataclass(frozen=True, slots=True)
class Verification:
    proposal: Proposal
    verifier_identity: str
    evaluation: Evaluation


Verifier = Callable[[Task, str], Evaluation]


class Gym:
    """One active episode. Verifier calls run outside the state lock.

    Reset immediately invalidates all previous work, even when verification of
    the new initial program fails. Failed or duplicate verification attempts
    consume their proposal. Concurrent admissions are serialized.
    """

    def __init__(self, verifier_identity: str, verifier: Verifier) -> None:
        if not isinstance(verifier_identity, str) or not verifier_identity or not callable(verifier):
            raise ValueError("a verifier identity and callable are required")
        self.__identity = verifier_identity
        self.__verifier = verifier
        self._lock = threading.Lock()
        self._episode = 0
        self._task: Task | None = None
        self._rng = random.Random()
        self._archive: list[Program] = []
        self._proposals: dict[int, Proposal] = {}
        self._results: dict[int, Verification] = {}
        self._next = 0

    @property
    def verifier_identity(self) -> str:
        return self.__identity

    @property
    def archive(self) -> tuple[Program, ...]:
        with self._lock:
            return tuple(self._archive)

    def _evaluate(self, task: Task, code: str) -> Evaluation:
        result = self.__verifier(task, code)
        if type(result) is not Evaluation:
            raise ValueError("verifier must return an Evaluation")
        return result

    def reset(self, task: Task, seed: int, initial_program: str) -> Program:
        if type(task) is not Task or type(seed) is not int or not isinstance(initial_program, str) or not initial_program:
            raise ValueError("invalid episode inputs")
        with self._lock:
            self._episode += 1
            episode = self._episode
            self._task = None
            self._archive = []
            self._proposals = {}
            self._results = {}
            self._next = 0
            self._rng = random.Random(seed)
        evaluation = self._evaluate(task, initial_program)
        with self._lock:
            if self._episode != episode:
                raise ValueError("episode was reset during verification")
            if not evaluation.valid:
                raise ValueError("initial program did not verify")
            program = Program(episode, 0, initial_program, evaluation, None)
            self._task = task
            self._archive.append(program)
            return program

    def _parent(self, parent: Program) -> None:
        if not any(parent is entry for entry in self._archive):
            raise ValueError("parent is not in the active archive")

    def sample_parent(self) -> Program:
        with self._lock:
            if not self._archive:
                raise RuntimeError("episode has no verified initial program")
            return self._rng.choice(self._archive)

    def prepare_prompt(self, parent: Program) -> Prompt:
        with self._lock:
            self._parent(parent)
            assert self._task is not None
            return Prompt(self._task.instructions, self._task.examples, parent)

    def propose(self, parent: Program, code: str) -> Proposal:
        if not isinstance(code, str) or not code:
            raise ValueError("program must be nonempty text")
        with self._lock:
            self._parent(parent)
            self._next += 1
            proposal = Proposal(self._episode, self._next, parent, code)
            self._proposals[proposal.index] = proposal
            return proposal

    def verify(self, proposal: Proposal) -> Verification:
        with self._lock:
            if (type(proposal) is not Proposal
                    or self._proposals.get(proposal.index) is not proposal):
                raise ValueError("unknown or already verified proposal")
            del self._proposals[proposal.index]
            task = self._task
            episode = self._episode
            assert task is not None
        evaluation = self._evaluate(task, proposal.code)
        with self._lock:
            if self._episode != episode:
                raise ValueError("episode was reset during verification")
            result = Verification(proposal, self.__identity, evaluation)
            self._results[proposal.index] = result
            return result

    def insert(self, result: Verification) -> Program:
        with self._lock:
            if (type(result) is not Verification
                    or self._results.get(result.proposal.index) is not result):
                raise ValueError("unknown or already used result")
            del self._results[result.proposal.index]
            if not result.evaluation.valid:
                raise ValueError("invalid program cannot be inserted")
            proposal = result.proposal
            program = Program(self._episode, proposal.index, proposal.code,
                              result.evaluation, proposal.parent.index)
            self._archive.append(program)
            return program
