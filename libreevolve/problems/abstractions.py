"""Artifact identity, constructor roles and candidate abstraction schemas.

An :class:`ArtifactIdentity` names one artifact (for example a candidate
workspace) by a lowercase SHA-256 digest. Identities can be built from bytes,
from a :class:`~libreevolve.core.candidate.CandidateWorkspace`, from a
:class:`~libreevolve.population.program.Program` or from a loaded
:class:`~libreevolve.problems.loader.Problem` seed, and checked against those
sources again. A matching digest says that content is unchanged; it does not
say the content is correct, safe or was produced by any particular search.

A :class:`CandidateAbstractionSpec` declares which of four candidate
abstractions a problem uses (direct solution, constructor function, search
algorithm or co-evolution of an intermediate solution with its search
algorithm). :func:`bind_candidate` checks a workspace against that schema
statically, without importing or running candidate code.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from enum import Enum
import hashlib
import json
import keyword
import math
import re
from typing import TYPE_CHECKING

from libreevolve.core.candidate import CandidateWorkspace, normalize_candidate_path

if TYPE_CHECKING:  # pragma: no cover - import only for type checkers
    from libreevolve.population.program import Program
    from libreevolve.problems.loader import Problem

_NAME_RE = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


class ConstructorRole(str, Enum):
    RAW = "raw"
    CONSTRUCTOR = "constructor"
    SEARCH = "search"
    COEVOLUTION = "coevolution"


def bytes_sha256(data: bytes | bytearray) -> str:
    """Return the lowercase SHA-256 hex digest of ``data``."""
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError("artifact content must be bytes")
    return hashlib.sha256(bytes(data)).hexdigest()


def workspace_sha256(workspace: CandidateWorkspace) -> str:
    """Return the canonical SHA-256 of a candidate workspace.

    The encoding matches the digest the optimization loop records as
    ``workspace_sha256``: primary file, files sorted by path and static-file
    records, as compact sorted-key JSON.
    """
    if not isinstance(workspace, CandidateWorkspace):
        raise ValueError("workspace must be a CandidateWorkspace")
    payload = {
        "primary_file": workspace.primary_file,
        "files": [[path, workspace.files[path]] for path in sorted(workspace.files)],
        "static_files": [dict(item) for item in workspace.static_files],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def problem_seed_workspace(problem: Problem, index: int) -> CandidateWorkspace:
    """Return seed ``index`` of a loaded problem as a candidate workspace."""
    if type(index) is not int or index < 0:
        raise ValueError("seed index must be a nonnegative integer")
    if problem.initial_workspaces:
        seeds = list(problem.initial_workspaces)
        if index >= len(seeds):
            raise ValueError(f"problem has no seed workspace {index}")
        return seeds[index]
    if index >= len(problem.initial_programs):
        raise ValueError(f"problem has no seed program {index}")
    return CandidateWorkspace({"main.py": problem.initial_programs[index]}, "main.py")


@dataclass(frozen=True)
class ArtifactIdentity:
    """Identity of an artifact, with a lowercase SHA-256 digest."""

    name: str
    sha256: str
    role: ConstructorRole

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _NAME_RE.fullmatch(self.name):
            raise ValueError("invalid artifact name")
        if not isinstance(self.sha256, str) or not _SHA256_RE.fullmatch(self.sha256):
            raise ValueError("invalid SHA-256 digest")
        if not isinstance(self.role, ConstructorRole):
            raise ValueError("invalid constructor role")

    # -- construction from content -------------------------------------
    @classmethod
    def from_bytes(cls, name: str, data: bytes | bytearray, role: ConstructorRole) -> ArtifactIdentity:
        return cls(name, bytes_sha256(data), role)

    @classmethod
    def from_workspace(
        cls, name: str, workspace: CandidateWorkspace, role: ConstructorRole
    ) -> ArtifactIdentity:
        return cls(name, workspace_sha256(workspace), role)

    @classmethod
    def from_program(
        cls, program: Program, role: ConstructorRole, name: str | None = None
    ) -> ArtifactIdentity:
        """Identify a program's workspace; the default name is ``p-<program.id>``."""
        from libreevolve.population.program import Program

        if not isinstance(program, Program):
            raise ValueError("program must be a Program")
        if name is None:
            name = f"p-{program.id}"
        return cls.from_workspace(name, program.workspace(), role)

    @classmethod
    def from_problem_seed(
        cls, problem: Problem, index: int, role: ConstructorRole, name: str
    ) -> ArtifactIdentity:
        return cls.from_workspace(name, problem_seed_workspace(problem, index), role)

    # -- verification ----------------------------------------------------
    def verify_bytes(self, data: bytes | bytearray) -> None:
        if bytes_sha256(data) != self.sha256:
            raise ValueError(f"artifact {self.name!r} digest does not match content")

    def verify_workspace(self, workspace: CandidateWorkspace) -> None:
        if workspace_sha256(workspace) != self.sha256:
            raise ValueError(f"artifact {self.name!r} digest does not match workspace")

    def verify_program(self, program: Program) -> None:
        from libreevolve.population.program import Program

        if not isinstance(program, Program):
            raise ValueError("program must be a Program")
        self.verify_workspace(program.workspace())

    # -- records ---------------------------------------------------------
    def to_record(self) -> dict[str, str]:
        return {"name": self.name, "sha256": self.sha256, "role": self.role.value}

    @classmethod
    def from_record(cls, record: object) -> ArtifactIdentity:
        if not isinstance(record, dict) or set(record) != {"name", "sha256", "role"}:
            raise ValueError("artifact identity record must have exactly name, sha256 and role")
        try:
            role = ConstructorRole(record["role"])
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid constructor role") from exc
        return cls(record["name"], record["sha256"], role)


# ---------------------------------------------------------------------------
# Candidate abstractions
# ---------------------------------------------------------------------------
#
# A problem chooses what a candidate *is*. AlphaEvolve describes four
# options: search for the solution directly, evolve a constructor function
# that builds it, evolve a search algorithm that improves it, or co-evolve an
# intermediate solution together with the search algorithm that improves it.
# The schemas below describe those four options as data. The loader hooks
# (:func:`bind_candidate`, :func:`bind_problem_seeds` and
# :meth:`CandidateBinding.call_plan`) check a candidate workspace against the
# declared schema statically: they read files and parse Python with ``ast``,
# but they never import or execute candidate code. Running a bound entry
# point stays with the evaluator subprocess, which is not a security sandbox.

CANDIDATE_ABSTRACTION_SCHEMA = "libreevolve.candidate_abstraction"
CANDIDATE_ABSTRACTION_VERSION = 1
_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_SOLUTION_FORMATS: frozenset[str] = frozenset({"json", "text"})
_INITIAL_SOLUTION_SOURCES: frozenset[str] = frozenset({"none", "problem_seed"})
_COEVOLUTION_SCHEDULES: frozenset[str] = frozenset({"alternate", "joint"})


class CandidateAbstraction(str, Enum):
    """The four candidate abstractions a problem can declare."""

    DIRECT_SOLUTION = "direct_solution"
    CONSTRUCTOR_FUNCTION = "constructor_function"
    SEARCH_ALGORITHM = "search_algorithm"
    COEVOLUTION = "coevolution"

    @property
    def role(self) -> ConstructorRole:
        """The :class:`ConstructorRole` recorded for this abstraction's artifacts."""
        return _ABSTRACTION_ROLES[self]


_ABSTRACTION_ROLES: dict[CandidateAbstraction, ConstructorRole] = {
    CandidateAbstraction.DIRECT_SOLUTION: ConstructorRole.RAW,
    CandidateAbstraction.CONSTRUCTOR_FUNCTION: ConstructorRole.CONSTRUCTOR,
    CandidateAbstraction.SEARCH_ALGORITHM: ConstructorRole.SEARCH,
    CandidateAbstraction.COEVOLUTION: ConstructorRole.COEVOLUTION,
}


def _exact_mapping(record: object, required: set[str], optional: set[str], label: str) -> dict:
    if not isinstance(record, dict):
        raise ValueError(f"{label} must be a mapping")
    if not all(isinstance(key, str) for key in record):
        raise ValueError(f"{label} keys must be strings")
    keys = set(record)
    missing = required - keys
    if missing:
        raise ValueError(f"{label} is missing {sorted(missing)}")
    unknown = keys - required - optional
    if unknown:
        raise ValueError(f"{label} has unknown keys {sorted(unknown)}")
    return record


def _candidate_path(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be a candidate-relative path")
    try:
        return normalize_candidate_path(value)
    except ValueError as exc:
        raise ValueError(f"{label} must be a safe candidate-relative path") from exc


def _identifier(value: object, label: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER_RE.fullmatch(value):
        raise ValueError(f"{label} must be a Python identifier")
    if keyword.iskeyword(value):
        raise ValueError(f"{label} must not be a Python keyword")
    return value


def _positive_finite(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite positive number")
    number = float(value)
    if not math.isfinite(number) or number <= 0.0:
        raise ValueError(f"{label} must be a finite positive number")
    return number


def _positive_int(value: object, label: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{label} must be a positive integer")
    return value


@dataclass(frozen=True)
class EntrypointSpec:
    """A top-level Python function in a candidate file, with its parameters.

    ``parameters`` lists the positional-or-keyword parameter names, in order,
    that the evaluator passes; the function must declare exactly these and
    no other required parameter.
    """

    path: str
    function: str
    parameters: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        path = _candidate_path(self.path, "entrypoint path")
        if not path.endswith(".py"):
            raise ValueError("entrypoint path must name a .py file")
        object.__setattr__(self, "path", path)
        _identifier(self.function, "entrypoint function")
        if not isinstance(self.parameters, tuple):
            raise ValueError("entrypoint parameters must be a tuple")
        for name in self.parameters:
            _identifier(name, "entrypoint parameter")
        if len(set(self.parameters)) != len(self.parameters):
            raise ValueError("entrypoint parameters must be unique")

    def to_record(self) -> dict[str, object]:
        return {"path": self.path, "function": self.function, "parameters": list(self.parameters)}

    @classmethod
    def from_mapping(cls, record: object, label: str = "entrypoint") -> EntrypointSpec:
        data = _exact_mapping(record, {"path", "function"}, {"parameters"}, label)
        parameters = data.get("parameters", [])
        if not isinstance(parameters, (list, tuple)):
            raise ValueError(f"{label}.parameters must be a list")
        return cls(data["path"], data["function"], tuple(parameters))


@dataclass(frozen=True)
class DirectSolutionSpec:
    """The candidate is the solution itself, stored as one data file."""

    path: str
    format: str = "json"

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", _candidate_path(self.path, "solution path"))
        if self.format not in _SOLUTION_FORMATS:
            raise ValueError(f"solution format must be one of {sorted(_SOLUTION_FORMATS)}")

    @property
    def paths(self) -> tuple[str, ...]:
        return (self.path,)

    def to_record(self) -> dict[str, object]:
        return {"path": self.path, "format": self.format}

    @classmethod
    def from_mapping(cls, record: object, label: str = "solution") -> DirectSolutionSpec:
        data = _exact_mapping(record, {"path"}, {"format"}, label)
        return cls(data["path"], data.get("format", "json"))


@dataclass(frozen=True)
class ConstructorFunctionSpec:
    """The candidate is a function that builds a solution from its parameters."""

    entrypoint: EntrypointSpec

    def __post_init__(self) -> None:
        if not isinstance(self.entrypoint, EntrypointSpec):
            raise ValueError("constructor entrypoint must be an EntrypointSpec")

    @property
    def paths(self) -> tuple[str, ...]:
        return (self.entrypoint.path,)

    def to_record(self) -> dict[str, object]:
        return {"entrypoint": self.entrypoint.to_record()}

    @classmethod
    def from_mapping(cls, record: object, label: str = "constructor") -> ConstructorFunctionSpec:
        data = _exact_mapping(record, {"entrypoint"}, set(), label)
        return cls(EntrypointSpec.from_mapping(data["entrypoint"], f"{label}.entrypoint"))


@dataclass(frozen=True)
class SearchAlgorithmSpec:
    """The candidate is a search procedure that runs under a time budget.

    ``budget_parameter`` names the entry-point parameter that receives the
    budget in seconds. With ``initial_solution='problem_seed'`` the search
    also receives a starting solution through ``solution_parameter``.
    """

    entrypoint: EntrypointSpec
    budget_parameter: str
    time_budget_seconds: float
    initial_solution: str = "none"
    solution_parameter: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.entrypoint, EntrypointSpec):
            raise ValueError("search entrypoint must be an EntrypointSpec")
        _identifier(self.budget_parameter, "budget_parameter")
        if self.budget_parameter not in self.entrypoint.parameters:
            raise ValueError("budget_parameter must be an entrypoint parameter")
        object.__setattr__(
            self,
            "time_budget_seconds",
            _positive_finite(self.time_budget_seconds, "time_budget_seconds"),
        )
        if self.initial_solution not in _INITIAL_SOLUTION_SOURCES:
            raise ValueError(
                f"initial_solution must be one of {sorted(_INITIAL_SOLUTION_SOURCES)}"
            )
        if self.initial_solution == "none":
            if self.solution_parameter is not None:
                raise ValueError("solution_parameter requires initial_solution='problem_seed'")
        else:
            self._check_solution_parameter()

    def _check_solution_parameter(self) -> None:
        _identifier(self.solution_parameter, "solution_parameter")
        if self.solution_parameter not in self.entrypoint.parameters:
            raise ValueError("solution_parameter must be an entrypoint parameter")
        if self.solution_parameter == self.budget_parameter:
            raise ValueError("solution_parameter and budget_parameter must differ")

    @property
    def paths(self) -> tuple[str, ...]:
        return (self.entrypoint.path,)

    def to_record(self) -> dict[str, object]:
        return {
            "entrypoint": self.entrypoint.to_record(),
            "budget_parameter": self.budget_parameter,
            "time_budget_seconds": self.time_budget_seconds,
            "initial_solution": self.initial_solution,
            "solution_parameter": self.solution_parameter,
        }

    @classmethod
    def from_mapping(cls, record: object, label: str = "search") -> SearchAlgorithmSpec:
        data = _exact_mapping(
            record,
            {"entrypoint", "budget_parameter", "time_budget_seconds"},
            {"initial_solution", "solution_parameter"},
            label,
        )
        return cls(
            EntrypointSpec.from_mapping(data["entrypoint"], f"{label}.entrypoint"),
            data["budget_parameter"],
            data["time_budget_seconds"],
            data.get("initial_solution", "none"),
            data.get("solution_parameter"),
        )


@dataclass(frozen=True)
class CoevolutionSpec:
    """An intermediate solution and the search algorithm that improves it.

    Both components live in the same candidate workspace and evolve
    together. Each round passes the current solution to the search through
    ``search.solution_parameter``, and the search's result becomes the next
    intermediate solution. ``schedule='alternate'`` mutates one component
    per proposal; ``'joint'`` may mutate both.
    """

    solution: DirectSolutionSpec
    search: SearchAlgorithmSpec
    max_rounds: int
    schedule: str = "alternate"

    def __post_init__(self) -> None:
        if not isinstance(self.solution, DirectSolutionSpec):
            raise ValueError("coevolution solution must be a DirectSolutionSpec")
        if not isinstance(self.search, SearchAlgorithmSpec):
            raise ValueError("coevolution search must be a SearchAlgorithmSpec")
        if self.search.solution_parameter is None:
            raise ValueError("coevolution search must accept the solution parameter")
        if self.solution.path == self.search.entrypoint.path:
            raise ValueError("coevolution solution and search must be different files")
        _positive_int(self.max_rounds, "max_rounds")
        if self.schedule not in _COEVOLUTION_SCHEDULES:
            raise ValueError(f"schedule must be one of {sorted(_COEVOLUTION_SCHEDULES)}")

    @property
    def paths(self) -> tuple[str, ...]:
        return (self.solution.path, self.search.entrypoint.path)

    def to_record(self) -> dict[str, object]:
        return {
            "solution": self.solution.to_record(),
            "search": self.search.to_record(),
            "max_rounds": self.max_rounds,
            "schedule": self.schedule,
        }

    @classmethod
    def from_mapping(cls, record: object, label: str = "coevolution") -> CoevolutionSpec:
        data = _exact_mapping(record, {"solution", "search", "max_rounds"}, {"schedule"}, label)
        search = data["search"]
        if isinstance(search, dict) and "initial_solution" not in search:
            # The intermediate solution is always the search's input.
            search = {**search, "initial_solution": "problem_seed"}
        return cls(
            DirectSolutionSpec.from_mapping(data["solution"], f"{label}.solution"),
            SearchAlgorithmSpec.from_mapping(search, f"{label}.search"),
            data["max_rounds"],
            data.get("schedule", "alternate"),
        )


AbstractionDetail = (
    DirectSolutionSpec | ConstructorFunctionSpec | SearchAlgorithmSpec | CoevolutionSpec
)
_DETAIL_TYPES: dict[CandidateAbstraction, type] = {
    CandidateAbstraction.DIRECT_SOLUTION: DirectSolutionSpec,
    CandidateAbstraction.CONSTRUCTOR_FUNCTION: ConstructorFunctionSpec,
    CandidateAbstraction.SEARCH_ALGORITHM: SearchAlgorithmSpec,
    CandidateAbstraction.COEVOLUTION: CoevolutionSpec,
}


@dataclass(frozen=True)
class CandidateAbstractionSpec:
    """A problem's declared candidate abstraction and its schema details.

    The mapping form (for example under a problem's ``config.yaml``) is::

        candidate_abstraction:
          kind: constructor_function
          constructor_function:
            entrypoint: {path: main.py, function: construct, parameters: [n]}

    with exactly one detail section, named after ``kind``.
    """

    kind: CandidateAbstraction
    detail: AbstractionDetail

    def __post_init__(self) -> None:
        if not isinstance(self.kind, CandidateAbstraction):
            raise ValueError("kind must be a CandidateAbstraction")
        if type(self.detail) is not _DETAIL_TYPES[self.kind]:
            raise ValueError(
                f"{self.kind.value} requires a {_DETAIL_TYPES[self.kind].__name__} detail"
            )

    @property
    def role(self) -> ConstructorRole:
        return self.kind.role

    @property
    def paths(self) -> tuple[str, ...]:
        """Candidate files the abstraction reads, in declaration order."""
        return self.detail.paths

    @classmethod
    def from_mapping(cls, record: object) -> CandidateAbstractionSpec:
        """Parse a problem definition's ``candidate_abstraction`` mapping."""
        if not isinstance(record, dict):
            raise ValueError("candidate_abstraction must be a mapping")
        raw_kind = record.get("kind")
        allowed = sorted(item.value for item in CandidateAbstraction)
        if not isinstance(raw_kind, str) or raw_kind not in allowed:
            raise ValueError(f"candidate_abstraction.kind must be one of {allowed}")
        kind = CandidateAbstraction(raw_kind)
        data = _exact_mapping(record, {"kind", kind.value}, set(), "candidate_abstraction")
        detail_type = _DETAIL_TYPES[kind]
        detail = detail_type.from_mapping(data[kind.value], f"candidate_abstraction.{kind.value}")
        return cls(kind, detail)

    def to_record(self) -> dict[str, object]:
        return {
            "schema": CANDIDATE_ABSTRACTION_SCHEMA,
            "version": CANDIDATE_ABSTRACTION_VERSION,
            "kind": self.kind.value,
            self.kind.value: self.detail.to_record(),
        }

    @classmethod
    def from_record(cls, record: object) -> CandidateAbstractionSpec:
        """Rebuild a spec from :meth:`to_record` output, re-validating it."""
        if not isinstance(record, dict):
            raise ValueError("candidate abstraction record must be a mapping")
        if record.get("schema") != CANDIDATE_ABSTRACTION_SCHEMA:
            raise ValueError("unsupported candidate abstraction schema")
        if record.get("version") != CANDIDATE_ABSTRACTION_VERSION or type(
            record.get("version")
        ) is not int:
            raise ValueError("unsupported candidate abstraction version")
        body = {key: value for key, value in record.items() if key not in {"schema", "version"}}
        spec = cls.from_mapping(body)
        if spec.to_record() != record:
            raise ValueError("candidate abstraction record is not canonical")
        return spec


# -- loader hooks -------------------------------------------------------------


@dataclass(frozen=True)
class CandidateCallPlan:
    """A JSON-safe description of one entry-point call for an evaluator."""

    path: str
    function: str
    arguments: tuple[tuple[str, object], ...]

    def to_record(self) -> dict[str, object]:
        return {
            "path": self.path,
            "function": self.function,
            "arguments": {name: value for name, value in self.arguments},
        }


@dataclass(frozen=True)
class CandidateBinding:
    """A candidate workspace checked against a :class:`CandidateAbstractionSpec`.

    ``components`` gives one :class:`ArtifactIdentity` per abstraction file
    (``solution``, ``constructor`` or ``search``), each a SHA-256 of that
    file's UTF-8 text with the abstraction's role. ``solution`` holds the
    parsed direct or intermediate solution, when the abstraction has one.
    """

    spec: CandidateAbstractionSpec
    workspace_identity: ArtifactIdentity
    components: tuple[ArtifactIdentity, ...]
    solution: object = None

    def component(self, name: str) -> ArtifactIdentity:
        for identity in self.components:
            if identity.name == name:
                return identity
        raise KeyError(f"unknown component {name!r}")

    def call_plan(self, arguments: dict[str, object] | None = None) -> CandidateCallPlan:
        """Return the entry-point call an evaluator should make.

        ``arguments`` supplies every non-budget, non-solution parameter.
        For search and co-evolution the budget is filled from
        ``time_budget_seconds`` and the solution, when declared, from the
        bound solution. Values must be JSON-safe.
        """
        detail = self.spec.detail
        if isinstance(detail, DirectSolutionSpec):
            raise ValueError("a direct_solution candidate has no entry point to call")
        supplied = dict(arguments or {})
        if not all(isinstance(key, str) for key in supplied):
            raise ValueError("call arguments must have string names")
        filled: dict[str, object] = {}
        if isinstance(detail, ConstructorFunctionSpec):
            entrypoint = detail.entrypoint
        else:
            search = detail.search if isinstance(detail, CoevolutionSpec) else detail
            entrypoint = search.entrypoint
            filled[search.budget_parameter] = search.time_budget_seconds
            if search.solution_parameter is not None:
                if isinstance(detail, CoevolutionSpec):
                    filled[search.solution_parameter] = self.solution
                elif search.solution_parameter not in supplied:
                    raise ValueError(
                        f"call is missing the seed solution {search.solution_parameter!r}"
                    )
        overlap = set(filled) & set(supplied)
        if overlap:
            raise ValueError(f"call arguments must not set {sorted(overlap)}")
        filled.update(supplied)
        expected = set(entrypoint.parameters)
        if set(filled) != expected:
            missing = sorted(expected - set(filled))
            extra = sorted(set(filled) - expected)
            raise ValueError(f"call arguments do not match parameters: missing {missing}, extra {extra}")
        ordered = tuple((name, filled[name]) for name in entrypoint.parameters)
        try:
            json.dumps(dict(ordered), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError("call arguments must be JSON-safe") from exc
        return CandidateCallPlan(entrypoint.path, entrypoint.function, ordered)


def _workspace_text(workspace: CandidateWorkspace, path: str) -> str:
    content = workspace.files.get(path)
    if content is None:
        raise ValueError(f"candidate workspace has no text file {path!r}")
    if not isinstance(content, str):
        raise ValueError(f"candidate file {path!r} must be text")
    return content


def _parse_solution(spec: DirectSolutionSpec, workspace: CandidateWorkspace) -> object:
    text = _workspace_text(workspace, spec.path)
    if spec.format == "text":
        return text
    try:
        return json.loads(text, parse_constant=_reject_constant)
    except ValueError as exc:
        raise ValueError(f"solution file {spec.path!r} is not valid JSON") from exc


def _reject_constant(name: str) -> object:
    raise ValueError(f"non-finite JSON constant {name}")


def _check_entrypoint(entrypoint: EntrypointSpec, workspace: CandidateWorkspace) -> None:
    source = _workspace_text(workspace, entrypoint.path)
    try:
        module = ast.parse(source, filename=entrypoint.path)
    except SyntaxError as exc:
        raise ValueError(f"entrypoint file {entrypoint.path!r} is not valid Python") from exc
    matches = [
        node
        for node in module.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == entrypoint.function
    ]
    label = f"{entrypoint.path}:{entrypoint.function}"
    if not matches:
        raise ValueError(f"entrypoint {label} is not a top-level function")
    node = matches[-1]
    if isinstance(node, ast.AsyncFunctionDef):
        raise ValueError(f"entrypoint {label} must not be async")
    args = node.args
    if args.posonlyargs:
        raise ValueError(f"entrypoint {label} must not use positional-only parameters")
    names = tuple(arg.arg for arg in args.args)
    required_count = len(names) - len(args.defaults)
    declared = entrypoint.parameters
    if names[: len(declared)] != declared:
        raise ValueError(f"entrypoint {label} parameters must start with {list(declared)}")
    if required_count > len(declared):
        raise ValueError(f"entrypoint {label} has required parameters beyond {list(declared)}")
    if any(default is None for default in args.kw_defaults):
        raise ValueError(f"entrypoint {label} has required keyword-only parameters")


def bind_candidate(
    spec: CandidateAbstractionSpec, workspace: CandidateWorkspace, name: str = "candidate"
) -> CandidateBinding:
    """Check ``workspace`` against ``spec`` without running candidate code.

    Every declared file must be a text file of the workspace; a declared
    entry point must be a synchronous top-level function whose leading
    parameters are exactly the declared ones, with no further required
    parameter; a JSON solution must parse without non-finite constants.
    """
    if not isinstance(spec, CandidateAbstractionSpec):
        raise ValueError("spec must be a CandidateAbstractionSpec")
    if not isinstance(workspace, CandidateWorkspace):
        raise ValueError("workspace must be a CandidateWorkspace")
    detail = spec.detail
    role = spec.role
    solution: object = None
    named_paths: list[tuple[str, str]] = []
    if isinstance(detail, DirectSolutionSpec):
        solution = _parse_solution(detail, workspace)
        named_paths.append(("solution", detail.path))
    elif isinstance(detail, ConstructorFunctionSpec):
        _check_entrypoint(detail.entrypoint, workspace)
        named_paths.append(("constructor", detail.entrypoint.path))
    elif isinstance(detail, SearchAlgorithmSpec):
        _check_entrypoint(detail.entrypoint, workspace)
        named_paths.append(("search", detail.entrypoint.path))
    else:
        solution = _parse_solution(detail.solution, workspace)
        _check_entrypoint(detail.search.entrypoint, workspace)
        named_paths.append(("solution", detail.solution.path))
        named_paths.append(("search", detail.search.entrypoint.path))
    components = tuple(
        ArtifactIdentity.from_bytes(
            component, _workspace_text(workspace, path).encode("utf-8"), role
        )
        for component, path in named_paths
    )
    return CandidateBinding(
        spec=spec,
        workspace_identity=ArtifactIdentity.from_workspace(name, workspace, role),
        components=components,
        solution=solution,
    )


def bind_problem_seeds(
    spec: CandidateAbstractionSpec, problem: Problem
) -> tuple[CandidateBinding, ...]:
    """Bind every seed of a loaded problem; any non-conforming seed fails closed."""
    count = len(problem.initial_workspaces) or len(problem.initial_programs)
    if count == 0:
        raise ValueError("problem has no seed to bind")
    return tuple(
        bind_candidate(spec, problem_seed_workspace(problem, index), f"seed-{index}")
        for index in range(count)
    )
