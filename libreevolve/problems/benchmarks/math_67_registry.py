"""Typed, offline lookup over the validated follow-on mathematical audit.

Values are source reports, not locally reproduced results. Local verifier
coverage can be narrower than a problem's source contract; consult its scope
and the verifier's own interface before using it. No source path is imported.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal

from . import combinatorial_geometry, followon_67_suite, geometry_validators

Direction = Literal["minimize", "maximize", "other"]
BoundSide = Literal["upper_bound", "lower_bound", "both", "not_a_bound"]
Scoring = Literal["exact", "floating_point", "mixed", "unspecified"]
ValueState = Literal["sourced", "not_applicable", "unsourced"]
LocalStatus = Literal["bundled_verified", "verifier_only", "contract_only", "not_attempted"]


@dataclass(frozen=True)
class Objective:
    summary: str
    quantity: str | None
    direction: Direction
    bound_side: BoundSide
    parameters: str | None


@dataclass(frozen=True)
class Contract:
    candidate_output: str
    constraints: str
    scoring: Scoring
    scoring_note: str


@dataclass(frozen=True)
class SourcedValue:
    state: ValueState
    value: str | None
    citation: str | None


@dataclass(frozen=True)
class Reported:
    outcome: str
    repository_status: str | None
    best: SourcedValue
    previous_best: SourcedValue
    later_best: SourcedValue


@dataclass(frozen=True)
class LocalVerification:
    status: LocalStatus
    problem_dir: str | None
    benchmark: str | None
    verifiers: tuple[str, ...]
    tests: tuple[str, ...]
    scope: str


@dataclass(frozen=True)
class Problem:
    id: str
    page: int
    title: str
    paper_problem: str
    paper_section: str
    page_url: str
    notebook_url: str | None
    notebook_repository_path: str | None
    notebook_present_at_commit: bool | None
    objective: Objective
    contract: Contract
    reported: Reported
    local: LocalVerification
    notes: str | None


# These are deliberately explicit: audit-provided strings are never imported.
# Matching the audited reference as well as the ID prevents accidental reuse
# if the source record changes. The callable's native signature is unchanged.
_LOCAL_VERIFIERS: dict[str, tuple[str, Callable[..., Any]]] = {
    "ae-math-08": ("libreevolve/problems/benchmarks/geometry_validators.py::verify_kissing_benchmark", geometry_validators.verify_kissing_benchmark),
    "ae-math-34": ("libreevolve/problems/benchmarks/combinatorial_geometry.py::verify_spherical_code", combinatorial_geometry.verify_spherical_code),
    "ae-math-36": ("libreevolve/problems/benchmarks/geometry_validators.py::verify_circle_packing_benchmark", geometry_validators.verify_circle_packing_benchmark),
    "ae-math-48": ("libreevolve/problems/benchmarks/combinatorial_geometry.py::verify_heilbronn", combinatorial_geometry.verify_heilbronn),
    "ae-math-49": ("libreevolve/problems/benchmarks/combinatorial_geometry.py::verify_heilbronn", combinatorial_geometry.verify_heilbronn),
}


@dataclass(frozen=True)
class Registry:
    problems: tuple[Problem, ...]

    def lookup(self, problem_id: str) -> Problem:
        """Return a problem by stable ID; raise KeyError for unknown IDs."""
        for problem in self.problems:
            if problem.id == problem_id:
                return problem
        raise KeyError(problem_id)

    def verifier(self, problem_id: str) -> Callable[..., Any] | None:
        """Return an explicitly mapped local verifier, or None if unsupported.

        The verifier checks only its own documented subset of the contract.
        This lookup neither executes it nor certifies a reported result.
        """
        problem = self.lookup(problem_id)
        entry = _LOCAL_VERIFIERS.get(problem_id)
        if entry is None or entry[0] not in problem.local.verifiers:
            return None
        return entry[1]


def _problem(raw: dict[str, Any]) -> Problem:
    notebook = raw["sources"]["notebook"]
    reported = raw["reported"]
    local = raw["libreevolve"]
    return Problem(
        id=raw["id"], page=raw["page"], title=raw["title"],
        paper_problem=raw["paper"]["problem"], paper_section=raw["paper"]["section"],
        page_url=raw["sources"]["page_url"], notebook_url=notebook["url"] if notebook is not None else None,
        notebook_repository_path=notebook["repository_path"] if notebook is not None else None,
        notebook_present_at_commit=notebook["present_at_commit"] if notebook is not None else None,
        objective=Objective(**raw["objective"]), contract=Contract(**raw["contract"]),
        reported=Reported(
            outcome=reported["outcome"], repository_status=reported["repository_status"],
            best=SourcedValue(**reported["best"]), previous_best=SourcedValue(**reported["previous_best"]),
            later_best=SourcedValue(**reported["later_best"]),
        ),
        local=LocalVerification(
            status=local["status"], problem_dir=local["problem_dir"], benchmark=local["benchmark"],
            verifiers=tuple(local["verifiers"]), tests=tuple(local["tests"]), scope=local["scope"],
        ),
        notes=raw.get("notes"),
    )


def load_registry(path: Path = followon_67_suite.AUDIT_PATH, *, repo_root: Path = followon_67_suite.DEFAULT_REPO_ROOT) -> Registry:
    """Load and validate the audit before constructing any lookup entries.

    Validation checks linked files in the source checkout. Invalid audits raise
    ValueError with the audit's diagnostics; unreadable or malformed JSON raises
    the corresponding parsing or I/O exception.
    """
    data = followon_67_suite.load_audit(Path(path))
    report = followon_67_suite.check_audit(data, repo_root)
    if not report.valid:
        raise ValueError(f"invalid follow-on audit: {'; '.join(report.issues)}")
    return Registry(tuple(_problem(row) for row in data["problems"]))
