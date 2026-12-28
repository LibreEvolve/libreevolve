"""Audit of the 67 follow-on AlphaEvolve mathematical problems (#343).

``followon_67/followon_67_problems.json`` indexes every problem studied in
Georgiev, Gómez-Serrano, Tao and Wagner, "Mathematical exploration and
discovery at scale" (arXiv:2511.02864v3, Section 6), together with the
matching page of the companion *Repository of Problems* and its notebook. For
each problem it records:

* a stable ID (``ae-math-01`` .. ``ae-math-67``, equal to the repository page
  number) and the paper locator (``Problem 6.1`` .. ``Problem 6.65``, then the
  two bonus subsections ``44.1`` and ``44.2``);
* the objective, its direction and which side of the constant it bounds;
* the declared evaluation contract: what a candidate outputs, its validity
  constraints and whether scoring is exact or floating point;
* the reported best value, the previous best and any later best, each with a
  citation, or ``null`` with a reason (``not_applicable`` or ``unsourced``);
* LibreEvolve's status, one of :data:`STATUSES`:

  ``bundled_verified``
      A bundled example problem whose ``validate.py`` is registered as a
      ``libreevolve benchmark`` and is exercised by named tests.
  ``verifier_only``
      Named tests exercise an offline verifier for an instance of the problem.
      The problem has no CLI registration under ``libreevolve benchmark``.
      A bundled task may still be loaded by path.
  ``contract_only``
      The evaluation contract is recorded here from the source; no LibreEvolve
      code checks candidates.
  ``not_attempted``
      No verifier, and the source declares no scoring rule a verifier could
      implement (strategies, conjecture probes without a numeric record).

The companion repository has 68 HTML pages for 67 problems: page 68 repeats
page 67's title with placeholder links. It is recorded once under
``excluded_pages`` and never counted.

:func:`check_audit` is the lint. It never raises on bad data and fails closed:
it checks the document's structure and enumerations, that exactly the 67
expected IDs appear once each in order with their paper locators, that the
repository status of each page agrees with an independent copy of the
repository's ``status.json`` (:data:`REPOSITORY_STATUS`), that value records
carry citations, that status rules hold, and that every linked problem
directory, verifier symbol and ``file::test`` node exists under the repository
root. :data:`SMOKE_CHECKS` runs each linked verifier once on a simple,
deterministic, valid baseline so a link cannot point at dead code.

Honesty boundary: values are the authors' reported numbers, transcribed with
citations; nothing here reproduces them. ``verifier_only`` means a verifier
for a *related instance* exists, not that any reported value was checked.
This module performs no search and makes no network or model calls.
"""
from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass
import json
from pathlib import Path, PurePosixPath
import re
from typing import Any, Callable, Mapping, Sequence

AUDIT_SCHEMA = "libreevolve.followon_67_problem_audit"
AUDIT_VERSION = 1
AUDIT_DIR = Path(__file__).resolve().parent / "followon_67"
AUDIT_PATH = AUDIT_DIR / "followon_67_problems.json"
#: Repository root when running from a source checkout.
DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[3]

EXPECTED_COUNT = 67
EXPECTED_IDS: tuple[str, ...] = tuple(f"ae-math-{n:02d}" for n in range(1, EXPECTED_COUNT + 1))
#: Paper locator of each page: Problems 6.1-6.65, then bonus subsections 44.1, 44.2.
EXPECTED_PAPER_PROBLEMS: tuple[str, ...] = tuple(f"6.{n}" for n in range(1, 66)) + ("44.1", "44.2")
PAGE_URL = "https://google-deepmind.github.io/alphaevolve_repository_of_problems/problems/{page}.html"
NOTEBOOK_URL_PREFIXES = (
    "https://github.com/google-deepmind/alphaevolve_repository_of_problems/blob/main/",
    "https://colab.research.google.com/github/google-deepmind/alphaevolve_results/",
)
_REPO_NOTEBOOK_PREFIX = NOTEBOOK_URL_PREFIXES[0]

STATUSES = ("bundled_verified", "verifier_only", "contract_only", "not_attempted")
DIRECTIONS = ("minimize", "maximize", "other")
BOUND_SIDES = ("upper_bound", "lower_bound", "both", "not_a_bound")
SCORING = ("exact", "floating_point", "mixed", "unspecified")
OUTCOMES = ("improved", "matched", "worse", "mixed", "qualitative", "unclear")
VALUE_STATES = ("sourced", "not_applicable", "unsourced")
REPOSITORY_STATUSES = ("world_record", "former_record", "matched_optimal", "worse_than_record")

# Independent copy of the companion repository's status.json at the pinned
# commit, so a mistyped or dropped status in the data file is caught.
REPOSITORY_STATUS: Mapping[str, frozenset[int]] = {
    "world_record": frozenset(
        {1, 2, 4, 5, 7, 8, 9, 10, 30, 32, 35, 42, 48, 49, 50, 59, 60, 61, 64}
    ),
    "former_record": frozenset({3, 36, 38, 44}),
    "matched_optimal": frozenset({14, 15, 16, 17, 19, 29, 46, 54, 62, 63, 65, 67}),
    "worse_than_record": frozenset({6, 11, 18, 27, 28, 39, 40, 43}),
}

_TOP_KEYS = frozenset({"schema", "version", "source", "notice", "excluded_pages", "problems"})
_SOURCE_KEYS = frozenset({"citation", "arxiv", "license", "repository", "repository_commit", "repository_license", "transcription"})
_EXCLUDED_KEYS = frozenset({"page", "duplicate_of", "reason"})
_PROBLEM_KEYS = frozenset({"id", "page", "title", "paper", "sources", "objective", "contract", "reported", "libreevolve"})
_OPTIONAL_PROBLEM_KEYS = frozenset({"notes"})
_PAPER_KEYS = frozenset({"problem", "section"})
_SOURCES_KEYS = frozenset({"page_url", "notebook"})
_NOTEBOOK_KEYS = frozenset({"url", "repository_path", "present_at_commit"})
_OBJECTIVE_KEYS = frozenset({"summary", "quantity", "direction", "bound_side", "parameters"})
_CONTRACT_KEYS = frozenset({"candidate_output", "constraints", "scoring", "scoring_note"})
_REPORTED_KEYS = frozenset({"outcome", "repository_status", "best", "previous_best", "later_best"})
_VALUE_KEYS = frozenset({"state", "value", "citation"})
_LE_KEYS = frozenset({"status", "problem_dir", "benchmark", "verifiers", "tests", "scope"})

_COMMIT_RE = re.compile(r"git:[0-9a-f]{40}")
_SECTION_RE = re.compile(r"6\.\d{1,2}")
_REF_RE = re.compile(r"([A-Za-z0-9_./-]+\.py)::([A-Za-z_][A-Za-z0-9_]*)")
_FORBIDDEN_TEXT = (
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "an e-mail address"),
    (re.compile(r"(^|[\s(\"'`])/(home|Users|root|tmp|var|private|etc|mnt|opt)/"), "an absolute POSIX path"),
    (re.compile(r"\b[A-Za-z]:[\\/]"), "an absolute Windows path"),
)


@dataclass(frozen=True)
class AuditReport:
    """Result of :func:`check_audit`."""

    valid: bool
    issues: tuple[str, ...]
    status_counts: Mapping[str, int]
    value_counts: Mapping[str, int]


def load_audit(path: Path = AUDIT_PATH) -> Any:
    """Parse the audit JSON; raises on unreadable or non-JSON input."""

    return json.loads(path.read_text(encoding="utf-8"))


# -- smoke checks -------------------------------------------------------------


def _smoke_kissing() -> bool:
    from libreevolve.problems.benchmarks import geometry_validators as gv

    return gv.verify_kissing_benchmark("kissing_number_d11", gv.root_system_kissing(11)).valid


def _smoke_circle_packing() -> bool:
    from libreevolve.problems.benchmarks import geometry_validators as gv

    circles = gv.grid_circle_packing(26)
    return gv.verify_circle_packing_benchmark("circle_packing_square_n26", circles).valid


def _smoke_hexagon_packing() -> bool:
    from libreevolve.problems.benchmarks.hexagon_packing import Hexagon, verify_hexagon_packing

    grid = [Hexagon((x, y)) for x in (-6, -2, 2, 6) for y in (-4, 0, 4)]
    return verify_hexagon_packing(grid, 20).valid


def _smoke_heilbronn() -> bool:
    from libreevolve.problems.benchmarks import combinatorial_geometry as cg

    return all(
        cg.verify_heilbronn(cg.baseline_heilbronn(11, domain), domain=domain, n=11).valid
        for domain in cg.HEILBRONN_DOMAINS
    )


def _smoke_spherical_code() -> bool:
    from libreevolve.problems.benchmarks import combinatorial_geometry as cg

    return cg.verify_spherical_code(cg.baseline_spherical_code(12, 3), dimension=3, n=12).valid


def _smoke_erdos_overlap() -> bool:
    from fractions import Fraction
    from libreevolve.problems.benchmarks.erdos_overlap.initial_programs.seed import construct
    from libreevolve.problems.benchmarks.erdos_overlap.validate import maximum_overlap

    return maximum_overlap(construct()) == (Fraction(1, 2), Fraction(0))
def _smoke_cohn_elkies() -> bool:
    from libreevolve.problems.benchmarks.cohn_elkies import verify_signs

    return verify_signs([5, 1], 8, 9).status == "valid"


def _smoke_sums_differences() -> bool:
    import math

    from libreevolve.problems.benchmarks.sums_differences import validate

    result = validate.verify([0, 1, 3, 7])
    return (
        result["is_valid"]
        and result["sum_count"] == 10
        and result["difference_count"] == 13
        and result["maximum"] == 7
        and math.isclose(result["theta"], 1 + math.log(13 / 10) / math.log(15))
    )


#: One deterministic valid-baseline run per verifier reference the audit may name.
SMOKE_CHECKS: Mapping[str, Callable[[], bool]] = {
    "libreevolve/problems/benchmarks/erdos_overlap/validate.py::maximum_overlap": _smoke_erdos_overlap,
    "libreevolve/problems/benchmarks/cohn_elkies.py::verify_signs": _smoke_cohn_elkies,
    "libreevolve/problems/benchmarks/sums_differences/validate.py::verify": _smoke_sums_differences,
    "libreevolve/problems/benchmarks/geometry_validators.py::verify_kissing_benchmark": _smoke_kissing,
    "libreevolve/problems/benchmarks/geometry_validators.py::verify_circle_packing_benchmark": _smoke_circle_packing,
    "libreevolve/problems/benchmarks/hexagon_packing.py::verify_hexagon_packing": _smoke_hexagon_packing,
    "libreevolve/problems/benchmarks/combinatorial_geometry.py::verify_heilbronn": _smoke_heilbronn,
    "libreevolve/problems/benchmarks/combinatorial_geometry.py::verify_spherical_code": _smoke_spherical_code,
}


# -- lint ---------------------------------------------------------------------


class _Checker:
    def __init__(self, data: Any, root: Path) -> None:
        self.data = data
        self.root = root
        self.issues: list[str] = []
        self._names: dict[str, frozenset[str] | None] = {}
        self.status_counts: dict[str, int] = {s: 0 for s in STATUSES}
        self.value_counts: dict[str, int] = {s: 0 for s in VALUE_STATES}

    def fail(self, message: str) -> None:
        self.issues.append(message)

    def keys(self, value: Any, required: frozenset[str], where: str, optional: frozenset[str] = frozenset()) -> bool:
        if not isinstance(value, dict):
            self.fail(f"{where}: must be an object")
            return False
        missing = sorted(required - value.keys())
        extra = sorted(value.keys() - required - optional)
        if missing:
            self.fail(f"{where}: missing keys {missing}")
        if extra:
            self.fail(f"{where}: unexpected keys {extra}")
        return not missing

    def text(self, value: Any, where: str, *, nullable: bool = False) -> str | None:
        if value is None and nullable:
            return None
        if not isinstance(value, str) or not value.strip():
            self.fail(f"{where}: must be a non-empty string")
            return None
        for pattern, label in _FORBIDDEN_TEXT:
            if pattern.search(value):
                self.fail(f"{where}: contains {label}")
        return value

    def enum(self, value: Any, allowed: Sequence[str], where: str) -> str | None:
        if value not in allowed:
            self.fail(f"{where}: {value!r} is not one of {list(allowed)}")
            return None
        return value

    # -- repository links -------------------------------------------------

    def path(self, raw: Any, where: str) -> Path | None:
        if not isinstance(raw, str) or not raw:
            self.fail(f"{where}: path must be a non-empty string")
            return None
        posix = PurePosixPath(raw)
        if posix.is_absolute() or "\\" in raw or ".." in posix.parts:
            self.fail(f"{where}: path {raw!r} must be repository-relative")
            return None
        return self.root.joinpath(*posix.parts)

    def defined(self, path: Path) -> frozenset[str] | None:
        key = str(path)
        if key not in self._names:
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=key)
            except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
                self._names[key] = None
            else:
                self._names[key] = frozenset(
                    node.name
                    for node in ast.walk(tree)
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                )
        return self._names[key]

    def ref(self, raw: Any, where: str, *, test: bool) -> str | None:
        if not isinstance(raw, str):
            self.fail(f"{where}: reference must be a string 'path.py::name'")
            return None
        match = _REF_RE.fullmatch(raw)
        if match is None:
            self.fail(f"{where}: reference {raw!r} must look like 'path.py::name'")
            return None
        rel, name = match.groups()
        if test and not (rel.startswith("tests/") and name.startswith("test_")):
            self.fail(f"{where}: {raw!r} is not a tests/...::test_* node")
            return None
        if not test and not rel.startswith("libreevolve/"):
            self.fail(f"{where}: verifier {raw!r} must live under libreevolve/")
            return None
        path = self.path(rel, where)
        if path is None:
            return None
        if not path.is_file():
            self.fail(f"{where}: file {rel!r} does not exist")
            return None
        names = self.defined(path)
        if names is None:
            self.fail(f"{where}: file {rel!r} could not be parsed")
            return None
        if name not in names:
            self.fail(f"{where}: {name!r} is not defined in {rel!r}")
            return None
        return raw

    # -- sections ---------------------------------------------------------

    def check(self) -> None:
        data = self.data
        if not self.keys(data, _TOP_KEYS, "audit"):
            return
        if data.get("schema") != AUDIT_SCHEMA:
            self.fail(f"audit: schema must be {AUDIT_SCHEMA!r}")
        if data.get("version") != AUDIT_VERSION or type(data.get("version")) is not int:
            self.fail(f"audit: version must be {AUDIT_VERSION}")
        self.text(data.get("notice"), "audit.notice")
        self.check_source(data.get("source"))
        self.check_excluded(data.get("excluded_pages"))
        problems = data.get("problems")
        if not isinstance(problems, list):
            self.fail("audit.problems: must be a list")
            return
        ids = [p.get("id") if isinstance(p, dict) else None for p in problems]
        seen: set[Any] = set()
        for pid in ids:
            if pid in seen:
                self.fail(f"audit.problems: duplicate id {pid!r}")
            seen.add(pid)
        if len(problems) != EXPECTED_COUNT:
            self.fail(f"audit.problems: expected {EXPECTED_COUNT} problems, found {len(problems)}")
        if ids != list(EXPECTED_IDS):
            missing = sorted(set(EXPECTED_IDS) - seen)
            unknown = sorted(str(x) for x in seen - set(EXPECTED_IDS))
            self.fail(
                f"audit.problems: ids must be {EXPECTED_IDS[0]}..{EXPECTED_IDS[-1]} in order"
                f" (missing {missing}, unknown {unknown})"
            )
        for index, problem in enumerate(problems):
            self.check_problem(index, problem)

    def check_source(self, source: Any) -> None:
        if not self.keys(source, _SOURCE_KEYS, "audit.source"):
            return
        for key in sorted(_SOURCE_KEYS - {"repository_commit"}):
            self.text(source.get(key), f"audit.source.{key}")
        if source.get("arxiv") != "2511.02864v3":
            self.fail("audit.source.arxiv: must pin 2511.02864v3")
        commit = source.get("repository_commit")
        if not isinstance(commit, str) or not _COMMIT_RE.fullmatch(commit):
            self.fail("audit.source.repository_commit: must be git: followed by a 40-hex commit id")

    def check_excluded(self, excluded: Any) -> None:
        if not isinstance(excluded, list) or len(excluded) != 1:
            self.fail("audit.excluded_pages: must list exactly the one duplicate page")
            return
        entry = excluded[0]
        if not self.keys(entry, _EXCLUDED_KEYS, "audit.excluded_pages[0]"):
            return
        if entry.get("page") != EXPECTED_COUNT + 1 or entry.get("duplicate_of") != EXPECTED_COUNT:
            self.fail("audit.excluded_pages[0]: must record page 68 as a duplicate of page 67")
        self.text(entry.get("reason"), "audit.excluded_pages[0].reason")

    def check_value(self, value: Any, where: str, *, required_state: str | None = None) -> None:
        if not self.keys(value, _VALUE_KEYS, where):
            return
        state = self.enum(value.get("state"), VALUE_STATES, f"{where}.state")
        if state is None:
            return
        self.value_counts[state] += 1
        if state == "sourced":
            self.text(value.get("value"), f"{where}.value")
            self.text(value.get("citation"), f"{where}.citation")
        else:
            if value.get("value") is not None:
                self.fail(f"{where}: a {state} value must have value null")
            self.text(value.get("citation"), f"{where}.citation", nullable=True)
        if required_state is not None and state != required_state:
            self.fail(f"{where}: state must be {required_state!r}")

    def check_problem(self, index: int, problem: Any) -> None:
        where = f"problems[{index}]"
        if not self.keys(problem, _PROBLEM_KEYS, where, _OPTIONAL_PROBLEM_KEYS):
            return
        page = index + 1
        where = f"{where} ({problem.get('id')})"
        if problem.get("page") != page or type(problem.get("page")) is not int:
            self.fail(f"{where}: page must be {page}")
        self.text(problem.get("title"), f"{where}.title")
        if "notes" in problem:
            self.text(problem.get("notes"), f"{where}.notes")

        paper = problem.get("paper")
        if self.keys(paper, _PAPER_KEYS, f"{where}.paper"):
            expected = EXPECTED_PAPER_PROBLEMS[index] if index < EXPECTED_COUNT else None
            if paper.get("problem") != expected:
                self.fail(f"{where}.paper.problem: must be {expected!r}")
            section = paper.get("section")
            if not isinstance(section, str) or not _SECTION_RE.fullmatch(section):
                self.fail(f"{where}.paper.section: must look like '6.N'")

        sources = problem.get("sources")
        if self.keys(sources, _SOURCES_KEYS, f"{where}.sources"):
            if sources.get("page_url") != PAGE_URL.format(page=page):
                self.fail(f"{where}.sources.page_url: must be the page {page} URL")
            notebook = sources.get("notebook")
            if notebook is not None and self.keys(notebook, _NOTEBOOK_KEYS, f"{where}.sources.notebook"):
                url = notebook.get("url")
                if not isinstance(url, str) or not url.startswith(NOTEBOOK_URL_PREFIXES):
                    self.fail(f"{where}.sources.notebook.url: must be a companion notebook URL")
                elif url.startswith(_REPO_NOTEBOOK_PREFIX):
                    rel = url[len(_REPO_NOTEBOOK_PREFIX):]
                    if notebook.get("repository_path") != rel or not rel.endswith(".ipynb"):
                        self.fail(f"{where}.sources.notebook.repository_path: must be {rel!r}")
                    if type(notebook.get("present_at_commit")) is not bool:
                        self.fail(f"{where}.sources.notebook.present_at_commit: must be a boolean")
                elif notebook.get("repository_path") is not None or notebook.get("present_at_commit") is not None:
                    self.fail(f"{where}.sources.notebook: an external notebook has no repository path")

        objective = problem.get("objective")
        if self.keys(objective, _OBJECTIVE_KEYS, f"{where}.objective"):
            self.text(objective.get("summary"), f"{where}.objective.summary")
            self.text(objective.get("quantity"), f"{where}.objective.quantity", nullable=True)
            self.text(objective.get("parameters"), f"{where}.objective.parameters", nullable=True)
            self.enum(objective.get("direction"), DIRECTIONS, f"{where}.objective.direction")
            self.enum(objective.get("bound_side"), BOUND_SIDES, f"{where}.objective.bound_side")

        scoring = None
        contract = problem.get("contract")
        if self.keys(contract, _CONTRACT_KEYS, f"{where}.contract"):
            self.text(contract.get("candidate_output"), f"{where}.contract.candidate_output")
            self.text(contract.get("constraints"), f"{where}.contract.constraints")
            self.text(contract.get("scoring_note"), f"{where}.contract.scoring_note")
            scoring = self.enum(contract.get("scoring"), SCORING, f"{where}.contract.scoring")

        reported = problem.get("reported")
        if self.keys(reported, _REPORTED_KEYS, f"{where}.reported"):
            self.enum(reported.get("outcome"), OUTCOMES, f"{where}.reported.outcome")
            status = reported.get("repository_status")
            expected_status = next((k for k, pages in REPOSITORY_STATUS.items() if page in pages), None)
            if status != expected_status:
                self.fail(f"{where}.reported.repository_status: must be {expected_status!r}")
            for key in ("best", "previous_best", "later_best"):
                self.check_value(reported.get(key), f"{where}.reported.{key}")

        self.check_libreevolve(problem.get("libreevolve"), f"{where}.libreevolve", scoring)

    def check_libreevolve(self, le: Any, where: str, scoring: str | None) -> None:
        if not self.keys(le, _LE_KEYS, where):
            return
        status = self.enum(le.get("status"), STATUSES, f"{where}.status")
        self.text(le.get("scope"), f"{where}.scope")
        verifiers = le.get("verifiers")
        tests = le.get("tests")
        if not isinstance(verifiers, list) or not isinstance(tests, list):
            self.fail(f"{where}: verifiers and tests must be lists")
            return
        for i, raw in enumerate(verifiers):
            if self.ref(raw, f"{where}.verifiers[{i}]", test=False) and raw not in SMOKE_CHECKS:
                self.fail(f"{where}.verifiers[{i}]: {raw!r} has no smoke check")
        for i, raw in enumerate(tests):
            self.ref(raw, f"{where}.tests[{i}]", test=True)
        problem_dir = le.get("problem_dir")
        benchmark = le.get("benchmark")
        if status is None:
            return
        self.status_counts[status] += 1
        if status == "bundled_verified":
            path = self.path(problem_dir, f"{where}.problem_dir")
            if path is not None and not (path / "validate.py").is_file():
                self.fail(f"{where}.problem_dir: {problem_dir!r} has no validate.py")
            from libreevolve.cli_benchmarks import benchmark_names

            if benchmark not in benchmark_names():
                self.fail(f"{where}.benchmark: {benchmark!r} is not a registered benchmark")
            if not tests:
                self.fail(f"{where}: bundled_verified needs at least one test node")
        elif status == "verifier_only":
            if problem_dir is not None or benchmark is not None:
                self.fail(
                    f"{where}: verifier_only has no CLI registration, "
                    "so problem_dir and benchmark must be null"
                )
            if not verifiers or not tests:
                self.fail(f"{where}: verifier_only needs a verifier and a test node")
        else:
            if problem_dir is not None or benchmark is not None or verifiers or tests:
                self.fail(f"{where}: {status} must link no problem, benchmark, verifier or test")
            if status == "contract_only" and scoring == "unspecified":
                self.fail(f"{where}: contract_only needs a declared scoring rule")
            if status == "not_attempted" and scoring not in (None, "unspecified"):
                self.fail(f"{where}: a problem with declared scoring is contract_only, not not_attempted")


def check_audit(data: Any, repo_root: Path = DEFAULT_REPO_ROOT) -> AuditReport:
    """Lint the audit document; never raises on malformed data."""

    checker = _Checker(data, Path(repo_root))
    try:
        checker.check()
    except Exception as exc:  # fail closed on anything unexpected
        checker.fail(f"audit: lint aborted: {type(exc).__name__}: {exc}")
    return AuditReport(
        valid=not checker.issues,
        issues=tuple(checker.issues),
        status_counts=dict(checker.status_counts),
        value_counts=dict(checker.value_counts),
    )


def run_smoke_checks(data: Any) -> dict[str, bool]:
    """Run the smoke check of every verifier the audit names; ``False`` on error."""

    names: set[str] = set()
    for problem in data.get("problems", []) if isinstance(data, dict) else []:
        le = problem.get("libreevolve") if isinstance(problem, dict) else None
        if isinstance(le, dict) and isinstance(le.get("verifiers"), list):
            names.update(v for v in le["verifiers"] if isinstance(v, str))
    results: dict[str, bool] = {}
    for name in sorted(names):
        check = SMOKE_CHECKS.get(name)
        try:
            results[name] = bool(check()) if check is not None else False
        except Exception:
            results[name] = False
    return results


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--audit", type=Path, default=AUDIT_PATH)
    parser.add_argument("--repo-root", type=Path, default=DEFAULT_REPO_ROOT)
    args = parser.parse_args(argv)
    data = load_audit(args.audit)
    report = check_audit(data, args.repo_root)
    smoke = run_smoke_checks(data)
    for issue in report.issues:
        print(f"error: {issue}")
    for name, ok in smoke.items():
        if not ok:
            print(f"error: smoke check failed: {name}")
    print(json.dumps({"statuses": report.status_counts, "values": report.value_counts}, sort_keys=True))
    return 0 if report.valid and all(smoke.values()) else 1


__all__ = [
    "AUDIT_PATH",
    "AUDIT_SCHEMA",
    "AUDIT_VERSION",
    "AuditReport",
    "EXPECTED_IDS",
    "EXPECTED_PAPER_PROBLEMS",
    "REPOSITORY_STATUS",
    "SMOKE_CHECKS",
    "STATUSES",
    "check_audit",
    "load_audit",
    "run_smoke_checks",
]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
