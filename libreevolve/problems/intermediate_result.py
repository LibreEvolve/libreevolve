"""Joint (paired) search elements, stage budgets, lineage and intermediate results.

A joint search advances two elements side by side, for example a constructor
and the search heuristic that drives it. Each element has its own
:class:`~libreevolve.problems.abstractions.ArtifactIdentity`, a total budget
and optional per-stage budgets. :class:`JointSearch` is the runtime ledger:
every step must extend the current head of one element, stay within its
budgets, keep the element's role, and introduce an identity never seen before
in either lineage. The ledger serializes to a JSON-safe record and is rebuilt
from that record by replaying and re-validating every step.

This module enforces bookkeeping only. It does not run a search, evaluate a
candidate or schedule model calls, and a valid ledger is not evidence that a
search improved anything. Digests are checked only when callers pass the
content (bytes, workspaces or programs) to a ``verify_*`` method.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import re
from typing import TYPE_CHECKING, Literal

from libreevolve.core.candidate import CandidateWorkspace

from .abstractions import ArtifactIdentity

if TYPE_CHECKING:  # pragma: no cover - import only for type checkers
    from libreevolve.population.program import Program

Slot = Literal["first", "second"]
SLOTS: tuple[Slot, Slot] = ("first", "second")
JOINT_SEARCH_SCHEMA = "libreevolve.joint_search"
JOINT_SEARCH_VERSION = 1
_STAGE_RE = re.compile(r"[a-z][a-z0-9_-]{0,63}")


def _nonnegative_int(value: object, label: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{label} must be a nonnegative integer")
    return value


def _exact_keys(record: object, keys: set[str], label: str) -> dict:
    if not isinstance(record, dict) or set(record) != keys:
        raise ValueError(f"{label} record must have exactly {sorted(keys)}")
    return record


@dataclass(frozen=True)
class StageBudget:
    """A named stage with an integer allowance and the amount already used."""

    stage: str
    limit: int
    used: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.stage, str) or not _STAGE_RE.fullmatch(self.stage):
            raise ValueError("invalid stage name")
        _nonnegative_int(self.limit, "stage limit")
        _nonnegative_int(self.used, "stage used")
        if self.used > self.limit:
            raise ValueError(f"stage {self.stage!r} used exceeds its limit")

    @property
    def remaining(self) -> int:
        return self.limit - self.used

    def to_record(self) -> dict[str, object]:
        return {"stage": self.stage, "limit": self.limit, "used": self.used}

    @classmethod
    def from_record(cls, record: object) -> StageBudget:
        data = _exact_keys(record, {"stage", "limit", "used"}, "stage budget")
        return cls(data["stage"], data["limit"], data["used"])


@dataclass(frozen=True)
class ElementDeclaration:
    """One element of a joint search: identity, budgets and direct parent.

    ``budget`` is the element's total allowance and ``spent`` what it has
    consumed. When ``stages`` are declared their limits must fit inside
    ``budget`` and ``spent`` must equal the sum of their ``used`` amounts.
    """

    identity: ArtifactIdentity
    budget: int
    parent: ArtifactIdentity | None
    stages: tuple[StageBudget, ...] = ()
    spent: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.identity, ArtifactIdentity):
            raise ValueError("identity must be an ArtifactIdentity")
        _nonnegative_int(self.budget, "budget")
        if self.parent is not None and not isinstance(self.parent, ArtifactIdentity):
            raise ValueError("parent must be an ArtifactIdentity or None")
        if self.parent is not None and self.parent.role != self.identity.role:
            raise ValueError("parent role must match element role")
        if self.parent is not None and self.parent == self.identity:
            raise ValueError("element must not be its own parent")
        if not isinstance(self.stages, tuple) or not all(
            isinstance(stage, StageBudget) for stage in self.stages
        ):
            raise ValueError("stages must be a tuple of StageBudget values")
        names = [stage.stage for stage in self.stages]
        if len(set(names)) != len(names):
            raise ValueError("stage names must be unique")
        _nonnegative_int(self.spent, "spent")
        if self.spent > self.budget:
            raise ValueError("spent exceeds budget")
        if self.stages:
            if sum(stage.limit for stage in self.stages) > self.budget:
                raise ValueError("stage limits exceed the element budget")
            if self.spent != sum(stage.used for stage in self.stages):
                raise ValueError("spent must equal the sum of stage usage")

    @property
    def remaining(self) -> int:
        return self.budget - self.spent

    def stage(self, name: str) -> StageBudget:
        for stage in self.stages:
            if stage.stage == name:
                return stage
        raise ValueError(f"unknown stage {name!r}")

    def charge(self, cost: int, stage: str | None = None) -> ElementDeclaration:
        """Return this declaration with ``cost`` consumed, or raise."""
        if type(cost) is not int or cost < 1:
            raise ValueError("step cost must be a positive integer")
        if self.stages:
            if stage is None:
                raise ValueError("a stage is required when stage budgets are declared")
            current = self.stage(stage)
            if cost > current.remaining:
                raise ValueError(f"stage {stage!r} budget exhausted")
            stages = tuple(
                replace(item, used=item.used + cost) if item.stage == stage else item
                for item in self.stages
            )
        else:
            if stage is not None:
                raise ValueError("no stage budgets are declared for this element")
            stages = ()
        if cost > self.remaining:
            raise ValueError("element budget exhausted")
        return replace(self, stages=stages, spent=self.spent + cost)

    def to_record(self) -> dict[str, object]:
        return {
            "identity": self.identity.to_record(),
            "budget": self.budget,
            "parent": None if self.parent is None else self.parent.to_record(),
            "stages": [stage.to_record() for stage in self.stages],
            "spent": self.spent,
        }

    @classmethod
    def from_record(cls, record: object) -> ElementDeclaration:
        data = _exact_keys(
            record, {"identity", "budget", "parent", "stages", "spent"}, "element"
        )
        if not isinstance(data["stages"], list):
            raise ValueError("element stages must be a list")
        return cls(
            ArtifactIdentity.from_record(data["identity"]),
            data["budget"],
            None if data["parent"] is None else ArtifactIdentity.from_record(data["parent"]),
            tuple(StageBudget.from_record(stage) for stage in data["stages"]),
            data["spent"],
        )


@dataclass(frozen=True)
class IntermediateResult:
    """A snapshot of both elements of a joint search."""

    first: ElementDeclaration
    second: ElementDeclaration

    def __post_init__(self) -> None:
        if not isinstance(self.first, ElementDeclaration) or not isinstance(self.second, ElementDeclaration):
            raise ValueError("both elements must be declared")
        if self.first.identity == self.second.identity:
            raise ValueError("element identities must differ")

    def element(self, slot: Slot) -> ElementDeclaration:
        if slot == "first":
            return self.first
        if slot == "second":
            return self.second
        raise ValueError(f"unknown slot {slot!r}")

    def verify_workspaces(self, first: CandidateWorkspace, second: CandidateWorkspace) -> None:
        """Check both identities against the supplied workspace content."""
        self.first.identity.verify_workspace(first)
        self.second.identity.verify_workspace(second)

    def to_record(self) -> dict[str, object]:
        return {"first": self.first.to_record(), "second": self.second.to_record()}

    @classmethod
    def from_record(cls, record: object) -> IntermediateResult:
        data = _exact_keys(record, {"first", "second"}, "intermediate result")
        return cls(
            ElementDeclaration.from_record(data["first"]),
            ElementDeclaration.from_record(data["second"]),
        )


def validate_result(result: IntermediateResult, expected: IntermediateResult) -> None:
    """Reject any difference from an independently supplied trusted declaration.

    This compares metadata only. Use :meth:`IntermediateResult.verify_workspaces`
    or the ``verify_*`` methods of the identities to check digests against
    content. The caller supplies trusted expectations.
    """
    if not isinstance(result, IntermediateResult) or not isinstance(expected, IntermediateResult):
        raise ValueError("result and expectation must be IntermediateResult values")
    if result != expected:
        raise ValueError("intermediate result does not match expectation")


@dataclass(frozen=True)
class SearchStep:
    """One recorded lineage step of a joint search."""

    slot: Slot
    parent: ArtifactIdentity
    child: ArtifactIdentity
    stage: str | None
    cost: int
    program_id: str | None = None

    def __post_init__(self) -> None:
        if self.slot not in SLOTS:
            raise ValueError(f"unknown slot {self.slot!r}")
        if not isinstance(self.parent, ArtifactIdentity) or not isinstance(self.child, ArtifactIdentity):
            raise ValueError("step parent and child must be ArtifactIdentity values")
        if self.stage is not None and (
            not isinstance(self.stage, str) or not _STAGE_RE.fullmatch(self.stage)
        ):
            raise ValueError("invalid stage name")
        if type(self.cost) is not int or self.cost < 1:
            raise ValueError("step cost must be a positive integer")
        if self.program_id is not None and not isinstance(self.program_id, str):
            raise ValueError("program_id must be a string or None")

    def to_record(self) -> dict[str, object]:
        return {
            "slot": self.slot,
            "parent": self.parent.to_record(),
            "child": self.child.to_record(),
            "stage": self.stage,
            "cost": self.cost,
            "program_id": self.program_id,
        }

    @classmethod
    def from_record(cls, record: object) -> SearchStep:
        data = _exact_keys(
            record, {"slot", "parent", "child", "stage", "cost", "program_id"}, "search step"
        )
        return cls(
            data["slot"],
            ArtifactIdentity.from_record(data["parent"]),
            ArtifactIdentity.from_record(data["child"]),
            data["stage"],
            data["cost"],
            data["program_id"],
        )


class JointSearch:
    """Runtime ledger for a paired search with budgets and lineage.

    Both roots must be declared without a parent. Each :meth:`advance` call
    charges the element's budget (and stage budget, when declared), appends a
    :class:`SearchStep` and makes the child the element's new head.
    """

    def __init__(self, first: ElementDeclaration, second: ElementDeclaration) -> None:
        roots = IntermediateResult(first, second)
        for slot in SLOTS:
            if roots.element(slot).parent is not None:
                raise ValueError(f"{slot} root must not declare a parent")
        self._roots = roots
        self._heads: dict[str, ElementDeclaration] = {"first": first, "second": second}
        self._lineage: dict[str, list[ArtifactIdentity]] = {
            "first": [first.identity],
            "second": [second.identity],
        }
        self._seen: set[ArtifactIdentity] = {first.identity, second.identity}
        self._program_ids: dict[ArtifactIdentity, str] = {}
        self._steps: list[SearchStep] = []

    # -- inspection --------------------------------------------------------
    @property
    def roots(self) -> IntermediateResult:
        return self._roots

    @property
    def steps(self) -> tuple[SearchStep, ...]:
        return tuple(self._steps)

    def head(self, slot: Slot) -> ElementDeclaration:
        return self._heads[self._slot(slot)]

    def lineage(self, slot: Slot) -> tuple[ArtifactIdentity, ...]:
        """Identities of ``slot`` from root to current head."""
        return tuple(self._lineage[self._slot(slot)])

    def remaining(self, slot: Slot, stage: str | None = None) -> int:
        head = self.head(slot)
        return head.remaining if stage is None else min(head.remaining, head.stage(stage).remaining)

    def exhausted(self, slot: Slot) -> bool:
        head = self.head(slot)
        if head.stages:
            return all(min(head.remaining, stage.remaining) == 0 for stage in head.stages)
        return head.remaining == 0

    def snapshot(self) -> IntermediateResult:
        return IntermediateResult(self._heads["first"], self._heads["second"])

    def program_id(self, identity: ArtifactIdentity) -> str | None:
        return self._program_ids.get(identity)

    # -- mutation ----------------------------------------------------------
    def bind_root_program(self, slot: Slot, program: Program) -> None:
        """Associate a root with a program after checking its workspace digest."""
        root = self._roots.element(self._slot(slot)).identity
        if self._steps:
            raise ValueError("root programs must be bound before any step")
        root.verify_program(program)
        self._program_ids[root] = program.id

    def advance(
        self,
        slot: Slot,
        child: ArtifactIdentity,
        *,
        stage: str | None = None,
        cost: int = 1,
        program_id: str | None = None,
    ) -> ElementDeclaration:
        """Record ``child`` as the next step of ``slot`` and return its declaration."""
        key = self._slot(slot)
        if not isinstance(child, ArtifactIdentity):
            raise ValueError("child must be an ArtifactIdentity")
        if child in self._seen:
            raise ValueError(f"artifact {child.name!r} already appears in the joint search")
        if any(seen.name == child.name for seen in self._seen):
            raise ValueError(f"artifact name {child.name!r} is already used")
        head = self._heads[key]
        if child.role != head.identity.role:
            raise ValueError("child role must match element role")
        charged = head.charge(cost, stage)
        declaration = replace(charged, identity=child, parent=head.identity)
        step = SearchStep(key, head.identity, child, stage, cost, program_id)
        self._heads[key] = declaration
        self._lineage[key].append(child)
        self._seen.add(child)
        if program_id is not None:
            self._program_ids[child] = program_id
        self._steps.append(step)
        return declaration

    def advance_program(
        self,
        slot: Slot,
        program: Program,
        *,
        stage: str | None = None,
        cost: int = 1,
        name: str | None = None,
    ) -> ElementDeclaration:
        """Record a :class:`Program` child, checking its ``parent_id`` lineage.

        When the current head is bound to a program, ``program.parent_id`` must
        name that program.
        """
        from libreevolve.population.program import Program

        if not isinstance(program, Program):
            raise ValueError("program must be a Program")
        key = self._slot(slot)
        head = self._heads[key]
        head_program = self._program_ids.get(head.identity)
        if head_program is not None and program.parent_id != head_program:
            raise ValueError("program parent_id does not match the element head")
        child = ArtifactIdentity.from_program(program, head.identity.role, name)
        return self.advance(key, child, stage=stage, cost=cost, program_id=program.id)

    # -- records -----------------------------------------------------------
    def to_record(self) -> dict[str, object]:
        root_programs = {
            slot: self._program_ids.get(self._roots.element(slot).identity) for slot in SLOTS
        }
        return {
            "schema": JOINT_SEARCH_SCHEMA,
            "version": JOINT_SEARCH_VERSION,
            "roots": self._roots.to_record(),
            "root_programs": root_programs,
            "steps": [step.to_record() for step in self._steps],
        }

    @classmethod
    def from_record(cls, record: object) -> JointSearch:
        """Rebuild a ledger by replaying and re-validating every step."""
        data = _exact_keys(
            record, {"schema", "version", "roots", "root_programs", "steps"}, "joint search"
        )
        if data["schema"] != JOINT_SEARCH_SCHEMA or data["version"] != JOINT_SEARCH_VERSION:
            raise ValueError("unsupported joint search schema or version")
        roots = IntermediateResult.from_record(data["roots"])
        search = cls(roots.first, roots.second)
        root_programs = _exact_keys(data["root_programs"], set(SLOTS), "root programs")
        for slot in SLOTS:
            program_id = root_programs[slot]
            if program_id is not None:
                if not isinstance(program_id, str):
                    raise ValueError("root program id must be a string or None")
                search._program_ids[roots.element(slot).identity] = program_id
        if not isinstance(data["steps"], list):
            raise ValueError("joint search steps must be a list")
        for index, raw in enumerate(data["steps"]):
            step = SearchStep.from_record(raw)
            if step.parent != search.head(step.slot).identity:
                raise ValueError(f"step {index} parent is not the current {step.slot} head")
            search.advance(
                step.slot,
                step.child,
                stage=step.stage,
                cost=step.cost,
                program_id=step.program_id,
            )
        return search

    @staticmethod
    def _slot(slot: object) -> Slot:
        if slot not in SLOTS:
            raise ValueError(f"unknown slot {slot!r}")
        return slot  # type: ignore[return-value]
