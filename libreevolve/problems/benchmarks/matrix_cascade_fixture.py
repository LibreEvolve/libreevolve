"""Deterministic cheap-to-expensive evaluation cascade fixture for ``<2, 2, 2>``.

This is a **fixture**: a recorded, offline calibration of a staged evaluation
cascade for 2x2 matrix multiplication schemes. It runs a fixed set of control
schemes through five stages, ordered from cheap to expensive, using the
dependency-aware :class:`~libreevolve.core.stage_scheduler.StageScheduler`:

``exact_structure`` (level 0)
    Field, shape, factor counts, rank claim and exactness of every
    coefficient (:func:`~.matrix_certification.parse_decomposition`).
``smoke_cases`` (level 1)
    Run the scheme exactly on the bundled problem's four public smoke cases.
``main_cases`` (level 2)
    The same on the twelve public main cases.
``exact_certificate`` (level 3)
    Rebuild the full ``4 x 4 x 4`` tensor exactly
    (:func:`~.matrix_certification.certify_decomposition`). This is the only
    authoritative correctness check; the case stages are cheap filters.
``rank_promotion`` (level 4)
    A decision gate, not a check: promote only a certified scheme whose rank
    is strictly below the bound (the naive rank 8 by default).

The first failing stage settles the verdict and later stages are pruned
without running. Each seed shuffles the order in which public cases are tried
with a run-local :class:`random.Random`, so a failing scheme may be caught on
a different first case per seed while the verdict stays the same.

Controls: Strassen's published rank-7 scheme (V. Strassen, 1969) must be
promoted; the naive rank-8 scheme must certify but not be promoted; and
deliberately broken copies (a wrong factor, a wrong shape, an understated
rank, a float-only near solution and a rational near miss) must each be
rejected at a pinned stage with a typed reason.

Honesty boundary: nothing here runs a model or searches. Strassen's scheme is a
classical published result used as a known-good control; the certificate
proves ``rank(<2,2,2>) <= 7`` over the integers and nothing new. The recorded
JSON artifacts are labelled ``"fixture": true`` and ``"claim_ready": false``.
Regenerate them with ``python -m libreevolve.problems.benchmarks.matrix_cascade_fixture``.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import random
from typing import Any, Callable, Mapping, Sequence

from libreevolve.core.stage_scheduler import (
    STAGE_STATUS_PRUNED,
    StageGraph,
    StageNode,
    StageScheduler,
    StageVerdict,
)
from libreevolve.problems.benchmarks.matrix_certification import (
    CertificationError,
    CertificationFailure,
    MatrixCertificate,
    MatrixDecomposition,
    ParsedDecomposition,
    apply_scheme,
    certify_decomposition,
    naive_decomposition,
    parse_decomposition,
    scalar_equals_int,
)

__all__ = [
    "CASCADE_FIXTURE_REPORT_SCHEMA",
    "CASCADE_SEED_TRACE_SCHEMA",
    "CONTROL_EXPECTATIONS",
    "FIXTURE_SEEDS",
    "MATRIX_CASCADE_ARTIFACT_DIR",
    "MATRIX_CASCADE_STAGES",
    "CascadeRejection",
    "CascadeResult",
    "ControlExpectation",
    "FixtureIssue",
    "STRASSEN_TERMS",
    "canonical_json",
    "control_decompositions",
    "load_case_sets",
    "matrix_cascade_fixture_artifacts",
    "run_matrix_cascade",
    "run_matrix_cascade_fixture",
    "strassen_decomposition",
    "validate_matrix_cascade_fixture",
    "write_matrix_cascade_fixture",
]

CASCADE_FIXTURE_REPORT_SCHEMA = "libreevolve.matrix_cascade_fixture_report.v1"
CASCADE_SEED_TRACE_SCHEMA = "libreevolve.matrix_cascade_seed_trace.v1"
TARGET_ID = "mm_2x2x2"
SHAPE = (2, 2, 2)
NAIVE_RANK = 8
FIXTURE_SEEDS: tuple[int, ...] = (0, 1, 2, 3)
CASE_SET_SCHEMA = "libreevolve.matrix_2x2_case_set.v1"

_HERE = Path(__file__).resolve().parent
MATRIX_EXAMPLE_FIXTURES = _HERE.parent / "examples" / "matrix_multiplication" / "fixtures"
MATRIX_CASCADE_ARTIFACT_DIR = _HERE / "artifacts" / "matrix_cascade_fixture" / "matrix" / TARGET_ID

MATRIX_CASCADE_STAGES: tuple[dict[str, Any], ...] = (
    {
        "name": "exact_structure",
        "depends_on": [],
        "level": 0,
        "estimated_cost": 1,
        "rationale": "Reject malformed, mis-shaped, rank-understated or inexact schemes before any arithmetic.",
    },
    {
        "name": "smoke_cases",
        "depends_on": ["exact_structure"],
        "level": 1,
        "estimated_cost": 4,
        "case_set": "smoke_cases",
        "rationale": "Four public exact products: a cheap filter for wrong factors.",
    },
    {
        "name": "main_cases",
        "depends_on": ["smoke_cases"],
        "level": 2,
        "estimated_cost": 12,
        "case_set": "main_cases",
        "rationale": "Twelve public exact products: a broader cheap filter.",
    },
    {
        "name": "exact_certificate",
        "depends_on": ["main_cases"],
        "level": 3,
        "estimated_cost": 64,
        "rationale": "Authoritative exact reconstruction of every tensor entry.",
    },
    {
        "name": "rank_promotion",
        "depends_on": ["exact_certificate"],
        "level": 4,
        "estimated_cost": 1,
        "rationale": "Decision gate: promote a certified scheme only if its rank beats the bound.",
    },
)


class CascadeRejection(str, Enum):
    """Typed reasons the cascade rejects a scheme outside the certifier's own."""

    CASE_MISMATCH = "case_mismatch"
    RANK_NOT_IMPROVING = "rank_not_improving"


# Strassen (1969), row-major entries (x11, x12, x21, x22); identical to the
# bundled problem's ``benchmark_candidates/strassen_rank7.py``.
STRASSEN_TERMS: tuple[tuple[tuple[int, ...], ...], ...] = (
    ((1, 0, 0, 1), (1, 0, 0, 1), (1, 0, 0, 1)),
    ((0, 0, 1, 1), (1, 0, 0, 0), (0, 0, 1, -1)),
    ((1, 0, 0, 0), (0, 1, 0, -1), (0, 1, 0, 1)),
    ((0, 0, 0, 1), (-1, 0, 1, 0), (1, 0, 1, 0)),
    ((1, 1, 0, 0), (0, 0, 0, 1), (-1, 1, 0, 0)),
    ((-1, 0, 1, 0), (1, 1, 0, 0), (0, 0, 0, 1)),
    ((0, 1, 0, -1), (0, 0, 1, 1), (1, 0, 0, 0)),
)


def _terms_copy() -> list[list[list[Any]]]:
    return [[list(f) for f in term] for term in STRASSEN_TERMS]


def strassen_decomposition(field: str = "Z") -> MatrixDecomposition:
    """Strassen's rank-7 scheme as a :class:`MatrixDecomposition`."""

    return MatrixDecomposition.from_terms(_terms_copy(), n=2, m=2, p=2, field=field)


def _wrong_factor() -> MatrixDecomposition:
    terms = _terms_copy()
    terms[1][2][3] = 1  # m2 should be subtracted from c22, not added
    return MatrixDecomposition.from_terms(terms, n=2, m=2, p=2, field="Z")


def _wrong_shape() -> MatrixDecomposition:
    terms = _terms_copy()
    terms[4][0] = [1, 1, 0]  # a 3-entry factor cannot index a 2x2 matrix
    return MatrixDecomposition.from_terms(terms, n=2, m=2, p=2, field="Z")


def _rank_understated() -> MatrixDecomposition:
    naive = naive_decomposition(2, 2, 2)
    return MatrixDecomposition(2, 2, 2, "Q", 7, naive.u, naive.v, naive.w)


def _float_near_solution() -> MatrixDecomposition:
    terms: list[list[list[Any]]] = _terms_copy()
    terms[0][0][0] = 1.0000000001  # rounds to Strassen in float, never exact
    return MatrixDecomposition.from_terms(terms, n=2, m=2, p=2, field="Q")


def _rational_near_miss() -> MatrixDecomposition:
    terms: list[list[list[Any]]] = _terms_copy()
    terms[6][2][0] = "1000000001/1000000000"
    return MatrixDecomposition.from_terms(terms, n=2, m=2, p=2, field="Q")


@dataclass(frozen=True)
class ControlExpectation:
    """The pinned outcome of one control scheme."""

    name: str
    promoted: bool
    failed_stage: str | None
    reason: str | None
    build: Callable[[], MatrixDecomposition]


CONTROL_EXPECTATIONS: tuple[ControlExpectation, ...] = (
    ControlExpectation("strassen_rank7", True, None, None, strassen_decomposition),
    ControlExpectation(
        "naive_rank8",
        False,
        "rank_promotion",
        CascadeRejection.RANK_NOT_IMPROVING.value,
        lambda: naive_decomposition(2, 2, 2),
    ),
    ControlExpectation(
        "wrong_factor",
        False,
        "smoke_cases",
        CascadeRejection.CASE_MISMATCH.value,
        _wrong_factor,
    ),
    ControlExpectation(
        "wrong_shape",
        False,
        "exact_structure",
        CertificationFailure.SHAPE_MISMATCH.value,
        _wrong_shape,
    ),
    ControlExpectation(
        "rank_understated",
        False,
        "exact_structure",
        CertificationFailure.CLAIMED_RANK_BELOW_FACTORS.value,
        _rank_understated,
    ),
    ControlExpectation(
        "float_near_solution",
        False,
        "exact_structure",
        CertificationFailure.NON_EXACT_COEFFICIENT.value,
        _float_near_solution,
    ),
    ControlExpectation(
        "rational_near_miss",
        False,
        "smoke_cases",
        CascadeRejection.CASE_MISMATCH.value,
        _rational_near_miss,
    ),
)


def control_decompositions() -> dict[str, MatrixDecomposition]:
    return {item.name: item.build() for item in CONTROL_EXPECTATIONS}


# --- public case sets ---------------------------------------------------------

Case = tuple[tuple[int, ...], tuple[int, ...]]


def load_case_sets(directory: Path = MATRIX_EXAMPLE_FIXTURES) -> dict[str, tuple[Case, ...]]:
    """Load the bundled problem's public 2x2 case sets, failing closed."""

    case_sets, _ = _load_case_sets_with_digests(directory)
    return case_sets


def _load_case_sets_with_digests(
    directory: Path,
) -> tuple[dict[str, tuple[Case, ...]], dict[str, str]]:
    """Parse and hash the same normalized text for each public case set."""

    case_sets: dict[str, tuple[Case, ...]] = {}
    digests: dict[str, str] = {}
    for name in ("smoke_cases", "main_cases"):
        text = (directory / f"{name}.json").read_text(encoding="utf-8").replace("\r\n", "\n")
        document = json.loads(text)
        if (
            type(document) is not dict
            or document.get("schema") != CASE_SET_SCHEMA
            or document.get("id") != name
            or type(document.get("cases")) is not list
        ):
            raise ValueError(f"{name}: unexpected case set document")
        cases: list[Case] = []
        for index, case in enumerate(document["cases"]):
            flat = []
            for key in ("a", "b"):
                rows = case.get(key) if type(case) is dict else None
                if type(rows) is not list or len(rows) != 2 or any(
                    type(r) is not list or len(r) != 2 or any(type(x) is not int for x in r)
                    for r in rows
                ):
                    raise ValueError(f"{name} case {index} {key} is not a 2x2 integer matrix")
                flat.append(tuple(x for r in rows for x in r))
            cases.append((flat[0], flat[1]))
        case_sets[name] = tuple(cases)
        digests[name] = _sha256(text)
    return case_sets, digests


def _naive_product(a: Sequence[int], b: Sequence[int]) -> tuple[int, ...]:
    return tuple(
        sum(a[i * 2 + j] * b[j * 2 + k] for j in range(2)) for i in range(2) for k in range(2)
    )


# --- cascade ------------------------------------------------------------------


@dataclass(frozen=True)
class CascadeResult:
    """One scheme's pass through the cascade for one seed."""

    promoted: bool
    failed_stage: str | None
    reason: str | None
    rank: int | None
    certificate: MatrixCertificate | None
    trace: dict[str, Any]


def _stage_graph() -> StageGraph:
    graph = StageGraph.from_stage_specs(MATRIX_CASCADE_STAGES)
    graph.require_increasing_levels([int(stage["level"]) for stage in MATRIX_CASCADE_STAGES])
    return graph


def run_matrix_cascade(
    decomposition: MatrixDecomposition,
    *,
    seed: int,
    promotion_bound: int = NAIVE_RANK,
    case_sets: Mapping[str, tuple[Case, ...]] | None = None,
) -> CascadeResult:
    """Run one scheme through the staged cascade; never raises on bad schemes.

    ``promotion_bound`` is exclusive: a certified scheme is promoted only if
    its claimed rank is strictly below it.
    """

    cases = dict(case_sets) if case_sets is not None else load_case_sets()
    rng = random.Random(seed)  # run-local; never reseeds the process
    state: dict[str, Any] = {"parsed": None, "certificate": None}
    stage_details: dict[str, dict[str, Any]] = {}

    def execute(node: StageNode) -> StageVerdict:
        spec = node.spec
        detail: dict[str, Any] = {"reason": None, "detail": None}
        stage_details[node.name] = detail
        if node.name == "exact_structure":
            try:
                state["parsed"] = parse_decomposition(decomposition, expected_shape=SHAPE)
            except CertificationError as exc:
                detail.update(reason=exc.reason.value, detail=exc.detail)
                return StageVerdict(False)
            detail["detail"] = f"{state['parsed'].claimed_rank} exact terms over {state['parsed'].field.name}"
            return StageVerdict(True)
        parsed: ParsedDecomposition = state["parsed"]
        if "case_set" in spec:
            name = str(spec["case_set"])
            order = list(range(len(cases[name])))
            rng.shuffle(order)
            detail["case_order"] = order
            failing = []
            for index in order:
                a, b = cases[name][index]
                got = apply_scheme(parsed, a, b)
                want = _naive_product(a, b)
                if not all(scalar_equals_int(parsed, g, t) for g, t in zip(got, want)):
                    failing.append(index)
            detail["cases_checked"] = len(order)
            detail["failing_cases"] = failing
            if failing:
                detail.update(
                    reason=CascadeRejection.CASE_MISMATCH.value,
                    detail=f"{name} case {failing[0]} differs from the exact product",
                )
                return StageVerdict(False)
            return StageVerdict(True)
        if node.name == "exact_certificate":
            certificate = certify_decomposition(decomposition, expected_shape=SHAPE)
            state["certificate"] = certificate
            detail["detail"] = certificate.detail
            if not certificate.certified:
                assert certificate.reason is not None
                detail["reason"] = certificate.reason.value
                return StageVerdict(False)
            return StageVerdict(True)
        if node.name == "rank_promotion":
            rank = parsed.claimed_rank
            detail["detail"] = f"rank {rank} vs exclusive bound {promotion_bound}"
            if rank >= promotion_bound:
                detail["reason"] = CascadeRejection.RANK_NOT_IMPROVING.value
                return StageVerdict(False)
            return StageVerdict(True)
        raise AssertionError(f"unknown stage {node.name}")

    outcome = StageScheduler(_stage_graph(), clock=lambda: 0.0).run(execute)
    stages = []
    for node in outcome.graph.nodes:
        record = outcome.records[node.name]
        entry: dict[str, Any] = {
            "name": node.name,
            "status": record.status,
            "prune_reason": record.prune_reason,
        }
        if record.status != STAGE_STATUS_PRUNED:
            entry.update(stage_details.get(node.name, {}))
        stages.append(entry)
    failed = outcome.failed.name if outcome.failed is not None else None
    reason = stage_details[failed]["reason"] if failed is not None else None
    parsed_final: ParsedDecomposition | None = state["parsed"]
    rank = parsed_final.claimed_rank if parsed_final is not None else None
    certificate: MatrixCertificate | None = state["certificate"]
    trace = {
        "seed": seed,
        "promoted": outcome.passed,
        "failed_stage": failed,
        "reason": reason,
        "rank": rank,
        "inverse_rank": None if rank is None else _fraction_text(Fraction(1, rank)),
        "promotion_bound": promotion_bound,
        "execution_order": [node.name for node, _ in outcome.executed],
        "stages": stages,
        "certificate": None if certificate is None else certificate.to_record(),
    }
    return CascadeResult(outcome.passed, failed, reason, rank, certificate, trace)


def _fraction_text(value: Fraction) -> str:
    return str(value.numerator) if value.denominator == 1 else f"{value.numerator}/{value.denominator}"


# --- fixture artifacts --------------------------------------------------------


def canonical_json(payload: Any) -> str:
    """Stable JSON text for committed fixtures (sorted keys, LF, trailing newline)."""

    return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"


def _sha256(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


CLAIM_BOUNDARY = (
    "Recorded offline fixture. It shows that the staged exact cascade promotes "
    "Strassen's published rank-7 scheme (1969), certifies but does not promote "
    "the naive rank-8 scheme, and rejects broken copies at pinned stages with "
    "typed reasons across four seeds. It runs no model and makes no search, "
    "AlphaEvolve-reproduction or new-result claim."
)


def run_matrix_cascade_fixture(
    seeds: Sequence[int] = FIXTURE_SEEDS,
) -> tuple[dict[str, Any], dict[int, dict[str, Any]]]:
    """Execute every control for every seed; return ``(report, traces_by_seed)``."""

    case_sets, case_set_digests = _load_case_sets_with_digests(MATRIX_EXAMPLE_FIXTURES)
    controls = control_decompositions()
    traces: dict[int, dict[str, Any]] = {}
    observed: dict[str, list[dict[str, Any]]] = {name: [] for name in controls}
    for seed in seeds:
        rows = {}
        for item in CONTROL_EXPECTATIONS:
            result = run_matrix_cascade(controls[item.name], seed=seed, case_sets=case_sets)
            rows[item.name] = result.trace
            observed[item.name].append(
                {
                    "seed": seed,
                    "promoted": result.promoted,
                    "failed_stage": result.failed_stage,
                    "reason": result.reason,
                }
            )
        traces[seed] = {
            "schema": CASCADE_SEED_TRACE_SCHEMA,
            "fixture": True,
            "target_id": TARGET_ID,
            "seed": seed,
            "candidates": rows,
        }
    trace_files = {
        seed: canonical_json(trace) for seed, trace in traces.items()
    }
    strassen = certify_decomposition(strassen_decomposition(), expected_shape=SHAPE)
    report = {
        "schema": CASCADE_FIXTURE_REPORT_SCHEMA,
        "fixture": True,
        "fixture_scope": "deterministic_local_cascade_calibration",
        "claim_ready": False,
        "claim_boundary": CLAIM_BOUNDARY,
        "target_id": TARGET_ID,
        "shape": list(SHAPE),
        "seeds": list(seeds),
        "stages": [dict(stage) for stage in MATRIX_CASCADE_STAGES],
        "case_set_sha256": case_set_digests,
        "controls": [
            {
                "name": item.name,
                "expected": {
                    "promoted": item.promoted,
                    "failed_stage": item.failed_stage,
                    "reason": item.reason,
                },
                "observed": observed[item.name],
                "matches_expectation": all(
                    row["promoted"] == item.promoted
                    and row["failed_stage"] == item.failed_stage
                    and row["reason"] == item.reason
                    for row in observed[item.name]
                ),
            }
            for item in CONTROL_EXPECTATIONS
        ],
        "strassen_certificate": strassen.to_record(),
        "trace_artifacts": [
            {"path": f"cascade_seed_{seed}.json", "seed": seed, "sha256": _sha256(text)}
            for seed, text in trace_files.items()
        ],
    }
    return report, traces


def matrix_cascade_fixture_artifacts() -> dict[str, str]:
    """Return ``{relative file name: canonical JSON text}`` for the fixture."""

    report, traces = run_matrix_cascade_fixture()
    files = {f"cascade_seed_{seed}.json": canonical_json(trace) for seed, trace in traces.items()}
    files["cascade_fixture_report.json"] = canonical_json(report)
    return files


def write_matrix_cascade_fixture(root: Path = MATRIX_CASCADE_ARTIFACT_DIR) -> list[Path]:
    """(Re)write the committed fixture artifacts atomically."""

    root.mkdir(parents=True, exist_ok=True)
    written = []
    for name, text in matrix_cascade_fixture_artifacts().items():
        target = root / name
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes(text.encode("utf-8"))
        os.replace(tmp, target)
        written.append(target)
    return written


@dataclass(frozen=True)
class FixtureIssue:
    code: str
    message: str


def validate_matrix_cascade_fixture(
    root: Path = MATRIX_CASCADE_ARTIFACT_DIR,
) -> list[FixtureIssue]:
    """Re-run the fixture and compare it with the committed artifacts.

    The committed files are never trusted: they must equal a fresh run byte
    for byte (after CRLF normalization), every control must match its pinned
    expectation, and the Strassen certificate must re-certify.
    """

    issues: list[FixtureIssue] = []
    fresh = matrix_cascade_fixture_artifacts()
    for name, text in fresh.items():
        path = root / name
        if not path.is_file():
            issues.append(FixtureIssue("missing_artifact", f"{name} is missing"))
            continue
        stored = path.read_bytes().decode("utf-8").replace("\r\n", "\n")
        if stored != text:
            issues.append(FixtureIssue("artifact_drift", f"{name} differs from a fresh run"))
    report = json.loads(fresh["cascade_fixture_report.json"])
    for control in report["controls"]:
        if not control["matches_expectation"]:
            issues.append(
                FixtureIssue("control_mismatch", f"{control['name']} deviates from its expectation")
            )
    if not report["strassen_certificate"]["certified"]:
        issues.append(FixtureIssue("strassen_not_certified", "Strassen control failed to certify"))
    return issues


if __name__ == "__main__":  # pragma: no cover - maintenance entry point
    for path in write_matrix_cascade_fixture():
        print(path)
