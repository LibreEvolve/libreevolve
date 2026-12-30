"""Scope tiers for the bundled ``problems/examples`` tasks (#828).

Ported and adapted from the experimental ``example_scope`` module. Every
bundled example directory gets one explicit
``libreevolve.example_benchmark_scope.v1`` record that names its tier:

* ``smoke``: a quickstart or engine-contract fixture (``hello_world``,
  ``sorting``, the ``candidate_runner`` examples and similar). It exercises a
  code path; its score says nothing about discovery.
* ``toy``: a real objective on a deliberately small, exactly checkable
  instance, kept as a control.
* ``benchmark``: a task with optimization headroom and a documented verifier
  that could anchor benchmark evidence later.

``alphaevolve_comparable`` is ``False`` for every bundled record. No example
in this checkout has repeated-seed, equal-budget, independently certified
results, so none of them may be presented as comparable to AlphaEvolve's
reported numbers. The validator fails closed: a ``smoke`` or ``toy`` record
claiming comparability, a quickstart fixture classified above ``smoke``, an
example directory without a record, or a record without a directory is
rejected with a typed :class:`ExampleScopeError` that carries reason codes.

These records are documentation-grade labels, not evidence. They make no
claim about live model runs or remote services.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
from importlib.resources import files
import json
from pathlib import Path
import re
from typing import Any

EXAMPLE_BENCHMARK_SCOPE_SCHEMA = "libreevolve.example_benchmark_scope.v1"
SCOPE_LEVELS: tuple[str, ...] = ("smoke", "toy", "benchmark")
EXAMPLES_PACKAGE_PATH = "libreevolve/problems/examples"

# Quickstart fixtures must never be labelled anything but ``smoke``.
QUICKSTART_FIXTURES: frozenset[str] = frozenset({"hello_world", "sorting"})

RECORD_KEYS: frozenset[str] = frozenset(
    {
        "schema",
        "problem_id",
        "path",
        "level",
        "alphaevolve_comparable",
        "current_role",
        "reason",
        "required_upgrades",
    }
)

SCOPE_ISSUE_CODES: frozenset[str] = frozenset(
    {
        "invalid_records",
        "invalid_record",
        "invalid_keys",
        "invalid_schema",
        "invalid_problem_id",
        "duplicate_problem_id",
        "invalid_path",
        "invalid_level",
        "invalid_comparable_flag",
        "smoke_marked_comparable",
        "toy_marked_comparable",
        "quickstart_not_smoke",
        "missing_current_role",
        "missing_reason",
        "invalid_required_upgrades",
        "undocumented_example",
        "missing_example_directory",
    }
)

_ID_RE = re.compile(r"[a-z0-9][a-z0-9_]{0,63}")


@dataclass(frozen=True)
class ExampleScopeIssue:
    """One reason a scope record set was rejected."""

    code: str
    subject: str
    message: str

    def __post_init__(self) -> None:
        if self.code not in SCOPE_ISSUE_CODES:
            raise ValueError(f"unknown example scope issue code: {self.code}")


class ExampleScopeError(ValueError):
    """Raised when scope records are invalid or do not cover the examples."""

    def __init__(self, issues: Sequence[ExampleScopeIssue]) -> None:
        if not issues:
            raise ValueError("ExampleScopeError needs at least one issue")
        self.issues: tuple[ExampleScopeIssue, ...] = tuple(issues)
        summary = "; ".join(f"{i.code} ({i.subject}): {i.message}" for i in self.issues)
        super().__init__(f"invalid example benchmark scope: {summary}")

    @property
    def reasons(self) -> tuple[str, ...]:
        """Sorted, de-duplicated reason codes."""
        return tuple(sorted({issue.code for issue in self.issues}))


@dataclass(frozen=True)
class ExampleScopeRecord:
    """A validated scope classification for one bundled example."""

    problem_id: str
    level: str
    alphaevolve_comparable: bool
    current_role: str
    reason: str
    required_upgrades: tuple[str, ...]

    @property
    def path(self) -> str:
        return f"{EXAMPLES_PACKAGE_PATH}/{self.problem_id}"

    def to_record(self) -> dict[str, Any]:
        return {
            "schema": EXAMPLE_BENCHMARK_SCOPE_SCHEMA,
            "problem_id": self.problem_id,
            "path": self.path,
            "level": self.level,
            "alphaevolve_comparable": self.alphaevolve_comparable,
            "current_role": self.current_role,
            "reason": self.reason,
            "required_upgrades": list(self.required_upgrades),
        }


@dataclass(frozen=True)
class ExampleScopeReport:
    """The outcome of a successful validation."""

    records: tuple[ExampleScopeRecord, ...]
    comparable_problem_ids: tuple[str, ...]
    level_counts: tuple[tuple[str, int], ...]

    @property
    def smoke_only(self) -> bool:
        return all(record.level == "smoke" for record in self.records)


def _scope(
    problem_id: str,
    level: str,
    role: str,
    reason: str,
    *upgrades: str,
) -> ExampleScopeRecord:
    return ExampleScopeRecord(problem_id, level, False, role, reason, tuple(upgrades))


_BUNDLED_SCOPE: tuple[ExampleScopeRecord, ...] = (
    _scope(
        "bin_packing",
        "benchmark",
        "engineering_preview_offline_bin_packing_task",
        "Integer bin packing with fixed training and separately evaluated holdout corpora "
        "and a volume lower-bound quality; it is not the AlphaEvolve online bin-packing "
        "setup and has no repeated-seed certified results.",
        "Record repeated-seed, equal-budget runs with fixed evaluator, model and budget.",
        "Emit independently re-verified result artifacts before any comparison claim.",
    ),
    _scope(
        "candidate_runner_c",
        "smoke",
        "real_c_compiler_runner_contract_fixture",
        "Compiles and runs one toy C program that prints an integer near 42, with a "
        "sha256-pinned toolchain lock; it checks the runner contract, not discovery.",
        "Replace the scalar target with a codebase-scale workload.",
        "Provision a portable hermetic compiler image and repeated-seed evidence.",
    ),
    _scope(
        "candidate_runner_cpp",
        "smoke",
        "real_cpp_compiler_runner_contract_fixture",
        "Compiles and runs a toy C++ program with a pinned lock; it exercises the runner contract.",
        "Use a codebase-scale workload and a hermetic compiler environment.",
        "Record repeated-seed, equal-budget evidence.",
    ),
    _scope(
        "candidate_runner_rust",
        "smoke",
        "real_rust_compiler_runner_contract_fixture",
        "Compiles and runs a toy Rust program with a pinned lock; it exercises the runner contract.",
        "Use a codebase-scale workload and a hermetic compiler environment.",
        "Record repeated-seed, equal-budget evidence.",
    ),
    _scope(
        "candidate_runner_expression",
        "smoke",
        "non_python_build_runner_contract_fixture",
        "Exercises a non-Python primary file, a local build and run command and "
        "problem-owned scoring on an arithmetic expression; it is not a language benchmark.",
        "Use real compiled and interpreted toolchains with pinned dependency manifests.",
        "Record repeated-seed results in replayable runner environments.",
    ),
    _scope(
        "candidate_runner_python_oci",
        "smoke",
        "digest_pinned_oci_interpreted_runner_contract_fixture",
        "Builds and runs one toy Python program in a digest-pinned, network-disabled OCI "
        "image; it is not a hostile-code sandbox or a benchmark.",
        "Certify several runtimes, host platforms and images under repeated runs.",
        "Add codebase-scale workloads and equal-budget benchmark evidence.",
    ),
    _scope(
        "circle_packing",
        "benchmark",
        "appendix_b_construction_benchmark_candidate",
        "Packs 26 circles in the unit square with an exact Fraction verifier for an "
        "Appendix B target, but has no repeated-seed runs or certified result artifacts.",
        "Run repeated-seed, equal-budget searches and persist construction artifacts.",
        "Certify results against the Appendix B target registry before any comparison.",
    ),
    _scope(
        "embedded_evaluate_math",
        "smoke",
        "embedded_entrypoint_fixture",
        "Exercises candidate-owned evaluate(eval_inputs) loading on four arithmetic "
        "cases without a validate.py; it is not a benchmark.",
        "Attach a non-toy target family with benchmark-scale inputs.",
        "Record repeated-seed results and score attribution artifacts.",
    ),
    _scope(
        "geospatial_downscaling",
        "benchmark",
        "synthetic_precipitation_downscaling",
        "Seeded synthetic regions test block conservation, spatial RMSE and extreme "
        "skill. They do not establish performance on observed precipitation.",
        "Compare equal-budget runs on independent terrain regimes.",
        "Validate against observed fields before making real-world skill claims.",
    ),
    _scope(
        "graceful_labeling",
        "toy",
        "exact_graph_labeling_control",
        "Graceful labeling of small public paths, stars and caterpillars with exact integer "
        "checks; the seed already solves the public cases, so it is a control, not "
        "discovery evidence.",
        "Use harder held-out graph families where the seed leaves headroom.",
        "Record repeated-seed, equal-budget results with held-out verification artifacts.",
    ),
    _scope(
        "hello_world",
        "smoke",
        "quickstart_end_to_end_fixture",
        "Quickstart: a string greeting with five fixed cases that checks the end-to-end "
        "path on a suboptimal seed; it is never a research benchmark.",
        "Not planned: this stays a quickstart fixture.",
    ),
    _scope(
        "kernel_tiling",
        "toy",
        "cpu_modeled_tile_efficiency_control",
        "Small deterministic matrix products with a modeled traffic and padding score; "
        "this is not hardware performance evidence.",
        "Add independent hardware measurements and representative workloads before performance claims.",
        "Record repeated-seed, equal-budget runs with independent verification.",
    ),
    _scope(
        "latin_squares_mols",
        "toy",
        "exact_latin_square_control",
        "Public Latin square constructions at four orders with exact pair counts; "
        "the seed is not orthogonal at order 10. No discovery result is claimed.",
        "Add independent held-out cases and repeated-seed verification artifacts.",
    ),
    _scope(
        "low_discrepancy_seq",
        "benchmark",
        "offline_sequence_construction_benchmark",
        "Scores three public prefixes with exact 2D star discrepancy against a fixed "
        "Halton baseline; no search or optimality result is claimed.",
        "Record repeated-seed, equal-budget runs and independently verified sequence outputs.",
    ),
    _scope(
        "matrix_4x4_complex",
        "benchmark",
        "tensor_decomposition_benchmark_candidate",
        "Targets the <4,4,4> complex tensor decomposition from AlphaEvolve section 3.1 with "
        "an exact verifier; no scheme below the 64-multiplication seed is shipped or claimed.",
        "Record repeated-seed, equal-budget runs and certified rank witnesses.",
        "Compare only through certified results, never the cited paper value alone.",
    ),
    _scope(
        "matrix_multiplication",
        "toy",
        "exactly_checkable_tensor_decomposition_control",
        "The 2x2 tensor decomposition is the smallest instance, solved by Strassen's "
        "known rank-7 scheme; it is kept as an exactly checkable control.",
        "Use larger tensor targets with coefficient-domain certificates.",
        "Emit per-seed rank hit-rate reports.",
    ),
    _scope(
        "quantum_syndrome_decoder",
        "benchmark",
        "synthetic_quantum_decoding_benchmark_candidate",
        "Scores logical accuracy under seeded Pauli noise with ideal Z checks. "
        "Larger codes are evaluated separately; this is not hardware evidence.",
        "Record repeated-seed, equal-budget searches with a fixed noise model.",
        "Independently verify held-out logical accuracy for frozen decoders.",
    ),
    _scope(
        "scheduling_vector_bp",
        "benchmark",
        "synthetic_scheduling_benchmark_candidate",
        "A deterministic two-resource placement simulator on seeded synthetic traces; "
        "no production trace is used and no published result is reproduced or claimed.",
        "Record repeated-seed, equal-budget runs with held-out trace seeds.",
        "Document any comparison as synthetic, never as a production-cluster result.",
    ),
    _scope(
        "sorting",
        "smoke",
        "quickstart_plateau_fixture",
        "Quickstart: the seed is a correct bubble sort that already scores 1.0, so it "
        "shows plateau behaviour, not target discovery; it is never a research benchmark.",
        "Not planned: this stays a quickstart fixture.",
    ),
    _scope(
        "sorting_network_8",
        "benchmark",
        "bounded_rediscovery_benchmark_candidate",
        "Exhaustive zero-one validation of 8-input sorting networks against a known "
        "comparator target, without repeated-run evidence or certification.",
        "Record repeated-seed runs with fixed evaluator, model and budget.",
        "Emit hardening reports and certification artifacts.",
    ),
    _scope(
        "sorting_network_9",
        "benchmark",
        "bounded_rediscovery_benchmark_candidate",
        "Exhaustive zero-one validation of 9-input sorting networks with a declared run "
        "contract whose status is runnable_contract_not_certified.",
        "Record repeated-seed runs with fixed evaluator, model and budget.",
        "Emit hardening reports and certification artifacts.",
    ),
    _scope(
        "symbolic_regression",
        "toy",
        "expression_accuracy_simplicity_control",
        "A single small polynomial fit with separate extrapolation samples tests "
        "the accuracy versus expression size tradeoff, not scientific discovery.",
        "Use a broader target family and independently verify repeated equal-budget runs.",
    ),
    _scope(
        "workspace_math",
        "smoke",
        "workspace_packaging_fixture",
        "Exercises multi-file workspace evaluation and immutable asset handling, not "
        "discovery evidence.",
        "Attach a benchmark target family with non-toy scoring.",
        "Record repeated-seed results and independent verification artifacts.",
    ),
)


def bundled_example_scope() -> tuple[ExampleScopeRecord, ...]:
    """The scope records for the bundled examples, sorted by problem id."""
    return tuple(sorted(_BUNDLED_SCOPE, key=lambda record: record.problem_id))


def example_benchmark_scope_records() -> list[dict[str, Any]]:
    """Machine-readable ``example_benchmark_scope.v1`` records (fresh copies)."""
    return [record.to_record() for record in bundled_example_scope()]


def examples_root() -> Path:
    """Directory of the bundled example problems, as installed."""
    return Path(str(files("libreevolve.problems.examples")))


def discover_example_directories(root: str | Path | None = None) -> tuple[str, ...]:
    """Example problem directories under ``root``, using ``init``'s registry rule.

    A directory counts when its name does not start with ``_`` or ``.`` and it
    contains ``initial_programs/``, the same rule as
    :func:`libreevolve.cli_benchmarks.registered_problems`.
    """
    base = examples_root() if root is None else Path(root)
    if not base.is_dir():
        return ()
    return tuple(
        sorted(
            entry.name
            for entry in base.iterdir()
            if entry.is_dir()
            and not entry.name.startswith(("_", "."))
            and (entry / "initial_programs").is_dir()
        )
    )


def parse_example_scope_records(records: object) -> tuple[ExampleScopeRecord, ...]:
    """Validate raw records against the v1 schema and tier rules.

    Raises :class:`ExampleScopeError` listing every issue found.
    """
    issues: list[ExampleScopeIssue] = []
    if not isinstance(records, Sequence) or isinstance(records, (str, bytes)) or not records:
        raise ExampleScopeError(
            [ExampleScopeIssue("invalid_records", "records", "scope records must be a non-empty list")]
        )
    parsed: list[ExampleScopeRecord] = []
    seen: set[str] = set()
    for index, raw in enumerate(records):
        record = _parse_one(raw, f"records[{index}]", issues)
        if record is None:
            continue
        if record.problem_id in seen:
            issues.append(
                ExampleScopeIssue("duplicate_problem_id", record.problem_id, "problem ids must be unique")
            )
            continue
        seen.add(record.problem_id)
        parsed.append(record)
    if issues:
        raise ExampleScopeError(issues)
    return tuple(sorted(parsed, key=lambda record: record.problem_id))


def check_example_scope_coverage(
    records: Iterable[ExampleScopeRecord],
    directories: Iterable[str],
) -> None:
    """Require exactly one record per example directory, and no extras."""
    documented = {record.problem_id for record in records}
    present = set(directories)
    issues = [
        ExampleScopeIssue(
            "undocumented_example", name, "example directory has no scope record"
        )
        for name in sorted(present - documented)
    ]
    issues.extend(
        ExampleScopeIssue(
            "missing_example_directory", name, "scope record names no bundled example directory"
        )
        for name in sorted(documented - present)
    )
    if issues:
        raise ExampleScopeError(issues)


def validate_example_scope(
    records: object | None = None,
    *,
    root: str | Path | None = None,
) -> ExampleScopeReport:
    """Validate scope records and their coverage of the example tree.

    ``records`` defaults to the bundled records and ``root`` to the installed
    examples package. Raises :class:`ExampleScopeError` on any issue.
    """
    raw = example_benchmark_scope_records() if records is None else records
    parsed = parse_example_scope_records(raw)
    check_example_scope_coverage(parsed, discover_example_directories(root))
    counts = {level: 0 for level in SCOPE_LEVELS}
    for record in parsed:
        counts[record.level] += 1
    return ExampleScopeReport(
        records=parsed,
        comparable_problem_ids=tuple(r.problem_id for r in parsed if r.alphaevolve_comparable),
        level_counts=tuple((level, counts[level]) for level in SCOPE_LEVELS),
    )


def example_scope_digest(records: Iterable[ExampleScopeRecord]) -> str:
    """A sha256 over the canonical JSON of the records, in problem-id order."""
    ordered = sorted(records, key=lambda record: record.problem_id)
    payload = json.dumps(
        [record.to_record() for record in ordered],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def render_example_scope_summary(report: ExampleScopeReport) -> str:
    """A deterministic Markdown table of a validated report."""
    lines = [
        "Example benchmark scope",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| schema | {EXAMPLE_BENCHMARK_SCOPE_SCHEMA} |",
        f"| smoke_only | {'yes' if report.smoke_only else 'no'} |",
        f"| comparable_problem_count | {len(report.comparable_problem_ids)} |",
    ]
    lines.extend(f"| {level}_count | {count} |" for level, count in report.level_counts)
    lines.extend(
        [
            "",
            "| Problem | Level | AlphaEvolve comparable | Role |",
            "|---|---|---|---|",
        ]
    )
    for record in report.records:
        comparable = "yes" if record.alphaevolve_comparable else "no"
        lines.append(
            f"| {record.problem_id} | {record.level} | {comparable} | {record.current_role} |"
        )
    return "\n".join(lines)


def _parse_one(
    raw: object,
    subject: str,
    issues: list[ExampleScopeIssue],
) -> ExampleScopeRecord | None:
    if not isinstance(raw, Mapping):
        issues.append(ExampleScopeIssue("invalid_record", subject, "scope record must be an object"))
        return None
    start = len(issues)
    keys = set(raw)
    if keys != RECORD_KEYS:
        detail = []
        if RECORD_KEYS - keys:
            detail.append("missing " + ", ".join(sorted(RECORD_KEYS - keys)))
        if keys - RECORD_KEYS:
            detail.append("unexpected " + ", ".join(sorted(map(str, keys - RECORD_KEYS))))
        issues.append(ExampleScopeIssue("invalid_keys", subject, "; ".join(detail)))
    if raw.get("schema") != EXAMPLE_BENCHMARK_SCOPE_SCHEMA:
        issues.append(
            ExampleScopeIssue("invalid_schema", subject, f"expected {EXAMPLE_BENCHMARK_SCOPE_SCHEMA}")
        )
    problem_id = raw.get("problem_id")
    if not isinstance(problem_id, str) or _ID_RE.fullmatch(problem_id) is None:
        issues.append(
            ExampleScopeIssue("invalid_problem_id", subject, "problem_id must be a lowercase identifier")
        )
        problem_id = None
    else:
        subject = problem_id
        expected_path = f"{EXAMPLES_PACKAGE_PATH}/{problem_id}"
        if raw.get("path") != expected_path:
            issues.append(ExampleScopeIssue("invalid_path", subject, f"path must be {expected_path}"))
    level = raw.get("level")
    if level not in SCOPE_LEVELS:
        issues.append(
            ExampleScopeIssue("invalid_level", subject, f"level must be one of {', '.join(SCOPE_LEVELS)}")
        )
        level = None
    comparable = raw.get("alphaevolve_comparable")
    if not isinstance(comparable, bool):
        issues.append(
            ExampleScopeIssue("invalid_comparable_flag", subject, "alphaevolve_comparable must be a boolean")
        )
        comparable = None
    elif comparable and level in ("smoke", "toy"):
        issues.append(
            ExampleScopeIssue(
                f"{level}_marked_comparable",
                subject,
                f"{level} examples cannot be AlphaEvolve-comparable",
            )
        )
    if problem_id in QUICKSTART_FIXTURES and level is not None and level != "smoke":
        issues.append(
            ExampleScopeIssue("quickstart_not_smoke", subject, "quickstart fixtures must stay smoke")
        )
    role = raw.get("current_role")
    if not isinstance(role, str) or not role.strip():
        issues.append(ExampleScopeIssue("missing_current_role", subject, "current_role is required"))
    reason = raw.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        issues.append(ExampleScopeIssue("missing_reason", subject, "reason is required"))
    upgrades = raw.get("required_upgrades")
    if (
        not isinstance(upgrades, list)
        or not upgrades
        or not all(isinstance(item, str) and item.strip() for item in upgrades)
    ):
        issues.append(
            ExampleScopeIssue(
                "invalid_required_upgrades",
                subject,
                "required_upgrades must be a non-empty list of non-empty strings",
            )
        )
    if len(issues) != start:
        return None
    assert isinstance(problem_id, str) and isinstance(level, str) and isinstance(comparable, bool)
    assert isinstance(role, str) and isinstance(reason, str) and isinstance(upgrades, list)
    return ExampleScopeRecord(problem_id, level, comparable, role, reason, tuple(upgrades))


__all__ = [
    "EXAMPLE_BENCHMARK_SCOPE_SCHEMA",
    "EXAMPLES_PACKAGE_PATH",
    "QUICKSTART_FIXTURES",
    "RECORD_KEYS",
    "SCOPE_ISSUE_CODES",
    "SCOPE_LEVELS",
    "ExampleScopeError",
    "ExampleScopeIssue",
    "ExampleScopeRecord",
    "ExampleScopeReport",
    "bundled_example_scope",
    "check_example_scope_coverage",
    "discover_example_directories",
    "example_benchmark_scope_records",
    "example_scope_digest",
    "examples_root",
    "parse_example_scope_records",
    "render_example_scope_summary",
    "validate_example_scope",
]
