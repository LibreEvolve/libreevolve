"""Offline single-task evolution episodes, with a trusted local verifier.

The injected callable is trusted to assess programs and protect any held-out
material it owns. This interface does not execute code or sandbox the verifier.
Only explicitly supplied training material is returned in prompts. Records are
immutable. Shared text, example tuples and scores must be plain built-ins
because subclasses can carry writable state. Admission requires the exact
result issued by this gym instance.
"""
from __future__ import annotations

import math
import random
import threading
from collections import namedtuple
from collections.abc import Callable
from typing import NamedTuple, Never


class Task(namedtuple("TaskBase", "identity instructions examples")):
    __slots__ = ()
    identity: str
    instructions: str
    examples: tuple[str, ...]

    def __new__(cls, identity: str, instructions: str, examples: tuple[str, ...]):
        if (type(identity) is not str or not identity
                or type(instructions) is not str
                or type(examples) is not tuple
                or any(type(item) is not str for item in examples)):
            raise ValueError("task requires an identity and immutable training text")
        return super().__new__(cls, identity, instructions, examples)

    @classmethod
    def _make(cls, iterable):
        return cls(*iterable)

    def _replace(self, **kwargs):
        values = self._asdict()
        if kwargs.keys() - values.keys():
            raise ValueError("unexpected field names")
        values.update(kwargs)
        return type(self)(**values)


class Evaluation(namedtuple("EvaluationBase", "valid score")):
    __slots__ = ()
    valid: bool
    score: float

    def __new__(cls, valid: bool, score: float):
        if (type(valid) is not bool
                or (type(score) is not int and type(score) is not float)
                or not math.isfinite(score)):
            raise ValueError("evaluation requires a boolean and a finite score")
        return super().__new__(cls, valid, score)

    @classmethod
    def _make(cls, iterable):
        return cls(*iterable)

    def _replace(self, **kwargs):
        values = self._asdict()
        if kwargs.keys() - values.keys():
            raise ValueError("unexpected field names")
        values.update(kwargs)
        return type(self)(**values)


class Program(NamedTuple):
    episode: int
    index: int
    code: str
    evaluation: Evaluation
    parent_index: int | None


class Prompt(NamedTuple):
    instructions: str
    examples: tuple[str, ...]
    parent: Program


class Proposal(NamedTuple):
    episode: int
    index: int
    parent: Program
    code: str


class Verification(NamedTuple):
    proposal: Proposal
    verifier_identity: str
    evaluation: Evaluation


Verifier = Callable[[Task, str], Evaluation]


class Gym:
    """One active episode. The verifier is fixed for the lifetime of the gym.

    Verifier calls run outside the state lock. Use reset to start a new episode.
    Reset immediately invalidates all previous work, even when verification of
    the new initial program fails. Failed or duplicate verification attempts
    consume their proposal. Concurrent admissions are serialized.
    """

    def __init__(self, verifier_identity: str, verifier: Verifier) -> None:
        # In-flight calls rely on the same lock and a monotonic episode counter.
        if hasattr(self, "_lock"):
            raise TypeError("Gym cannot be reinitialized")
        if type(verifier_identity) is not str or not verifier_identity or not callable(verifier):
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

    def __copy__(self) -> Never:
        """A shallow copy would share the archive but fork the index counter."""
        raise TypeError("Gym cannot be shallow-copied")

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
        if (type(task) is not Task or type(seed) is not int
                or type(initial_program) is not str or not initial_program):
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
        if type(code) is not str or not code:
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
