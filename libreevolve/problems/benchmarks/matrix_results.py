"""Matrix result reports, publication bundles and evidence schemas (#829).

Ported from ``libreevolve-experimental``
(``libreevolve/problems/benchmarks/matrix_results.py``), cleaned for the
open-source boundary and adapted to what ``main`` already has:

* Appendix A targets come from :mod:`.appendix_a_audit` (#712), not from a
  separate registry. Target ids are ``mm_<m>x<n>x<p>``.
* Fresh exact checks come from :mod:`.matrix_certification` (#709). A
  publication bundle re-certifies its algorithm artifact on every validation;
  a stored certificate or report flag is never the authority.
* Bundles carry no absolute paths, host names or runner identities. The
  artifact root is a caller argument, so a bundle digest does not depend on
  where the bundle was written.

Record schemas (all JSON objects):

``MATRIX_RESULT_SCHEMA``
    Per-target multi-seed result report.
``MATRIX_ARTIFACT_INVENTORY_SCHEMA``
    Concrete-file identity check of a report's artifacts.
``MATRIX_PUBLICATION_BUNDLE_SCHEMA``
    Report + inventory + pinned report/inventory files under one root.
``MATRIX_NEAR_INTEGRALITY_SCHEMA``
    Raw search coefficients rounded to integers or half-integers.
``MATRIX_SWEEP_SPACE_SCHEMA``
    A declared hyperparameter sweep space and sampled configurations.
``MATRIX_SCALAR_FIELD_SCHEMA``
    Which scalar field (``Z``, ``Q``, ``Q(i)`` written ``C``, or ``F<p>``) a
    decomposition claim holds over.

These identifiers are the first versions on ``main``. They share names with
the experimental tree but add the required ``evidence_status`` field (and,
for reports and scalar-field claims, ``certification_field``), so records
written by the experimental code do not validate here unchanged.

Honesty boundary. Every record carries ``evidence_status``:

``verified_offline``
    Checked by offline code in this repository (exact certification,
    concrete-file digests). Only this status may back an
    ``alphaevolve_comparable`` report.
``contract_only``
    The record shape is declared; nothing has been executed.
``planned``
    Intended future evidence.
``unverified``
    Claimed by some source but not checked here.

Nothing in this module runs a search, calls a model or touches the network.
No record produced or accepted here is evidence of a live run, and a
certified decomposition is an upper bound on rank over its field, not a new
result.

Numbers: coefficients and fractions are compared in exact rational
arithmetic (:class:`fractions.Fraction` is exact for every finite float).
Where a float must be compared with a derived value, the tolerance is a named
module constant or a declared record field; raw floats are never compared
for equality.
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
import json
import math
from pathlib import Path
import re
from typing import Any, Iterable, Mapping

from . import appendix_a_audit
from ._evidence import ID_RE, SHA256_RE
from .matrix_artifact_identity import (
    digest_and_size,
    matrix_artifact_inventory_record,
    resolve_under_root,
    safe_relative_artifact_path,
    stable_json_sha256,
    write_canonical_json,
)
from .matrix_certification import (
    CertificationError,
    certify_record,
    parse_field,
    verify_certificate_record,
)

MATRIX_RESULT_SCHEMA = "libreevolve.matrix_result_report.v1"
MATRIX_ARTIFACT_INVENTORY_SCHEMA = "libreevolve.matrix_result_artifact_inventory.v1"
MATRIX_PUBLICATION_BUNDLE_SCHEMA = "libreevolve.matrix_publication_bundle.v1"
MATRIX_NEAR_INTEGRALITY_SCHEMA = "libreevolve.matrix_near_integrality_evidence.v1"
MATRIX_SWEEP_SPACE_SCHEMA = "libreevolve.matrix_sweep_space_evidence.v1"
MATRIX_SCALAR_FIELD_SCHEMA = "libreevolve.matrix_scalar_field_evidence.v1"

APPENDIX_A_TARGET_SUITE = "alphaevolve_appendix_a"
EVIDENCE_STATUSES = ("verified_offline", "contract_only", "planned", "unverified")
COEFFICIENT_DOMAINS = ("integer", "half_integer", "rational", "float")
PUBLICATION_COEFFICIENT_DOMAINS = ("integer", "half_integer")
EXACTNESS_STATUSES = ("verified", "failed", "not_checked")
ARTIFACT_KINDS = ("algorithm", "certificate", "summary", "notebook")
PUBLICATION_ARTIFACT_KINDS = ("algorithm", "certificate")
NEAR_INTEGRAL_ROUNDING_DOMAINS = ("integer", "half_integer")
SWEEP_DISTRIBUTIONS = ("uniform", "log_uniform", "choice")
SWEEP_DTYPES = ("float", "int")
SCALAR_FIELD_TYPES = ("real", "complex", "finite_field", "any_field")
SCALAR_FIELD_CHARACTERISTICS = ("zero", "positive", "any")
SCALAR_FIELD_APPLICABILITY = (
    "real_matrices",
    "complex_matrices",
    "finite_field_matrices",
    "all_fields",
)
SCALAR_FIELD_CERTIFICATE_SCOPES = (
    "real_only",
    "complex_only",
    "complex_and_real",
    "finite_field_only",
    "all_fields",
)
SCALAR_FIELD_COEFFICIENT_REPRESENTATIONS = (
    "integer",
    "half_integer",
    "rational",
    "complex_integer",
    "complex_half_integer",
    "finite_field",
)
#: Absolute tolerance between a stored ``hit_fraction`` float and the exact
#: ratio ``hit_count / seed_count``.
HIT_FRACTION_TOLERANCE = Fraction(1, 10**12)
#: Cap on coefficients per near-integrality record (keeps validation bounded).
MAX_NEAR_INTEGRAL_COEFFICIENTS = 1_000_000

_TARGET_ID_RE = re.compile(r"mm_([1-9][0-9]?)x([1-9][0-9]?)x([1-9][0-9]?)")
_INVENTORY_BAD_STATUSES = {
    "missing_count": ("missing_file",),
    "mismatch_count": ("hash_mismatch", "bytes_mismatch"),
    "invalid_count": ("invalid_artifact", "unsafe_path", "read_error"),
}


# --- results ------------------------------------------------------------------


@dataclass(frozen=True)
class MatrixResultIssue:
    code: str
    message: str


@dataclass(frozen=True)
class MatrixResultValidation:
    ok: bool
    alphaevolve_comparable: bool
    target_id: str | None
    evidence_status: str | None
    seed_count: int
    best_rank: int | None
    hit_fraction: Fraction | None
    issues: tuple[MatrixResultIssue, ...]


@dataclass(frozen=True)
class MatrixPublicationBundleValidation:
    ok: bool
    target_id: str | None
    report_ok: bool
    inventory_ok: bool
    recertified: bool
    alphaevolve_comparable: bool
    issues: tuple[MatrixResultIssue, ...]


@dataclass(frozen=True)
class MatrixNearIntegralityValidation:
    ok: bool
    target_id: str | None
    evidence_status: str | None
    candidate_count: int
    coefficient_count: int
    issues: tuple[MatrixResultIssue, ...]


@dataclass(frozen=True)
class MatrixSweepSpaceValidation:
    ok: bool
    target_id: str | None
    evidence_status: str | None
    hyperparameter_count: int
    sampled_configuration_count: int
    issues: tuple[MatrixResultIssue, ...]


@dataclass(frozen=True)
class MatrixScalarFieldValidation:
    ok: bool
    target_id: str | None
    evidence_status: str | None
    field_claim_count: int
    complex_claim_count: int
    issues: tuple[MatrixResultIssue, ...]


@dataclass(frozen=True)
class NearIntegralityDiagnostics:
    """Exact rounding diagnostics for one coefficient vector."""

    domain: str
    rounded: tuple[Fraction, ...]
    max_abs_error: Fraction
    worst_index: int | None
    tie_indices: tuple[int, ...]
    within_tolerance: bool

    def rounded_json(self) -> list[int | str]:
        return [_fraction_json(value) for value in self.rounded]


# --- Appendix A targets -------------------------------------------------------


_OUTCOMES = {"matches": "matched", "improves": "surpassed", "behind": "fell_behind"}


@lru_cache(maxsize=1)
def _appendix_a_targets() -> tuple[tuple[str, str], ...]:
    data = appendix_a_audit.load_audit()
    rows: list[tuple[str, str]] = []
    for entry in data["targets"]:
        m, n, p = entry["shape"]
        target_id = f"mm_{m}x{n}x{p}"
        record = {
            "id": target_id,
            "dimensions": [m, n, p],
            "field": entry["field"],
            "best_known_rank": entry["best_known"]["rank"],
            "alphaevolve_rank": entry["alphaevolve"]["rank"],
            "outcome": _OUTCOMES[entry["alphaevolve"]["comparison"]],
            "libreevolve_status": entry["libreevolve"]["status"],
            "complex_valued": (m, n, p) in appendix_a_audit.COMPLEX_SHAPES,
        }
        rows.append((target_id, json.dumps(record, sort_keys=True)))
    return tuple(rows)


def appendix_a_target_records() -> list[dict[str, Any]]:
    """Appendix A targets in audit order, as fresh dicts.

    ``outcome`` maps the audit comparison to ``matched``, ``surpassed`` or
    ``fell_behind``. ``libreevolve_status`` is the audit's own status
    (``certified``, ``claimed_only`` or ``not_attempted``).
    """

    return [json.loads(raw) for _, raw in _appendix_a_targets()]


def appendix_a_target_by_id(target_id: object) -> dict[str, Any] | None:
    for key, raw in _appendix_a_targets():
        if key == target_id:
            return json.loads(raw)
    return None


def paper_complex_target_ids() -> frozenset[str]:
    return frozenset(
        f"mm_{m}x{n}x{p}" for (m, n, p) in appendix_a_audit.COMPLEX_SHAPES
    )


# --- shared helpers -----------------------------------------------------------


class _Issues:
    def __init__(self) -> None:
        self.items: list[MatrixResultIssue] = []

    def add(self, code: str, message: str) -> None:
        self.items.append(MatrixResultIssue(code, message))

    def extend_prefixed(self, prefix: str, issues: Iterable[MatrixResultIssue]) -> None:
        for issue in issues:
            self.add(prefix + issue.code, issue.message)

    def __len__(self) -> int:
        return len(self.items)

    def frozen(self) -> tuple[MatrixResultIssue, ...]:
        return tuple(self.items)


def _load_record(
    value: object, label: str
) -> tuple[dict[str, Any] | None, list[MatrixResultIssue]]:
    """Accept a dict, or a path to a UTF-8 JSON object (LF or CRLF)."""

    if isinstance(value, dict):
        return dict(value), []
    if isinstance(value, (str, Path)):
        try:
            text = Path(value).read_bytes().decode("utf-8-sig")
        except OSError as exc:
            return None, [MatrixResultIssue("read_error", f"failed to read {label}: {exc}")]
        except UnicodeDecodeError:
            return None, [MatrixResultIssue("invalid_encoding", f"{label} must be UTF-8")]
        try:
            loaded = json.loads(text.replace("\r\n", "\n"), parse_constant=_reject_constant)
        except (json.JSONDecodeError, ValueError) as exc:
            return None, [MatrixResultIssue("invalid_json", f"invalid {label} JSON: {exc}")]
        if isinstance(loaded, dict):
            return loaded, []
    return None, [MatrixResultIssue("invalid_shape", f"{label} must be a JSON object")]


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite JSON constant {name}")


def _identifier(data: Mapping[str, Any], field: str, issues: _Issues) -> str | None:
    value = data.get(field)
    if not isinstance(value, str) or ID_RE.fullmatch(value) is None:
        issues.add(f"invalid_{field}", f"{field} must be a stable identifier")
        return None
    return value


def _nonempty_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _int(value: object, minimum: int) -> int | None:
    if type(value) is int and value >= minimum:
        return value
    return None


def _positive_int(value: object, field: str, issues: _Issues) -> int | None:
    result = _int(value, 1)
    if result is None:
        issues.add(f"invalid_{field}", f"{field} must be a positive integer")
    return result


def _nonnegative_int(value: object, field: str, issues: _Issues) -> int | None:
    result = _int(value, 0)
    if result is None:
        issues.add(f"invalid_{field}", f"{field} must be a non-negative integer")
    return result


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and SHA256_RE.fullmatch(value) is not None


def _finite_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def exact_number(value: object) -> Fraction | None:
    """Exact rational value of a JSON number or ``"p/q"`` string, else ``None``.

    Floats convert exactly (``Fraction(0.1)`` is the binary value, not 1/10).
    Booleans, non-finite floats and malformed strings give ``None``.
    """

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(value) if math.isfinite(value) else None
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,64}(/[1-9][0-9]{0,63})?", value):
        return Fraction(value)
    return None


def _fraction_json(value: Fraction) -> int | str:
    return value.numerator if value.denominator == 1 else str(value)


def _evidence_status(data: Mapping[str, Any], issues: _Issues) -> str | None:
    status = data.get("evidence_status")
    if status not in EVIDENCE_STATUSES:
        issues.add(
            "invalid_evidence_status",
            "evidence_status must be verified_offline, contract_only, planned or unverified",
        )
        return None
    return status


def _target(data: Mapping[str, Any], issues: _Issues) -> tuple[str | None, str | None]:
    target_id = _identifier(data, "target_id", issues)
    target_suite = _identifier(data, "target_suite", issues)
    if target_id is not None and target_suite == APPENDIX_A_TARGET_SUITE:
        if appendix_a_target_by_id(target_id) is None:
            issues.add(
                "unknown_appendix_a_target",
                "target_id is not one of the 54 Appendix A targets in the audit",
            )
    return target_id, target_suite


# --- result report ------------------------------------------------------------


def validate_matrix_result_report(report: object) -> MatrixResultValidation:
    """Validate a per-target multi-seed matrix result report."""

    data, read_issues = _load_record(report, "matrix result report")
    if data is None:
        return MatrixResultValidation(False, False, None, None, 0, None, None, tuple(read_issues))
    issues = _Issues()
    if data.get("schema") != MATRIX_RESULT_SCHEMA:
        issues.add("invalid_schema", "unsupported matrix result schema")
    target_id, target_suite = _target(data, issues)
    evidence_status = _evidence_status(data, issues)
    dimensions = data.get("dimensions")
    dims_ok = (
        isinstance(dimensions, list)
        and len(dimensions) == 3
        and all(_int(value, 1) is not None for value in dimensions)
    )
    if not dims_ok:
        issues.add("invalid_dimensions", "dimensions must be three positive integers [m, n, p]")
    else:
        assert isinstance(dimensions, list)
        match = _TARGET_ID_RE.fullmatch(target_id or "")
        if match is not None and [int(group) for group in match.groups()] != dimensions:
            issues.add("target_dimensions_mismatch", "dimensions must match the mm_<m>x<n>x<p> target_id")
        if target_suite == APPENDIX_A_TARGET_SUITE:
            target = appendix_a_target_by_id(target_id)
            if target is not None and target["dimensions"] != dimensions:
                issues.add("target_dimensions_mismatch", "dimensions must match the Appendix A audit")
    field_name = data.get("certification_field")
    try:
        parse_field(field_name)
    except CertificationError:
        issues.add("invalid_certification_field", "certification_field must be Z, Q, C or F<p>")
    seed_count = _positive_int(data.get("seed_count"), "seed_count", issues)
    best_rank = _positive_int(data.get("best_rank"), "best_rank", issues)
    hit_count = _nonnegative_int(data.get("hit_count"), "hit_count", issues)
    hit_fraction = _hit_fraction(data.get("hit_fraction"), issues)
    if seed_count is not None and hit_count is not None and hit_count > seed_count:
        issues.add("invalid_hit_count", "hit_count must be <= seed_count")
    elif seed_count and hit_count is not None and hit_fraction is not None:
        if abs(hit_fraction - Fraction(hit_count, seed_count)) > HIT_FRACTION_TOLERANCE:
            issues.add("invalid_hit_fraction", "hit_fraction must equal hit_count / seed_count")
    comparable = data.get("alphaevolve_comparable")
    if not isinstance(comparable, bool):
        issues.add("invalid_alphaevolve_comparable", "alphaevolve_comparable must be boolean")
        comparable = False
    coefficient_domain = data.get("coefficient_domain")
    if coefficient_domain not in COEFFICIENT_DOMAINS:
        issues.add("invalid_coefficient_domain", "unsupported coefficient domain")
    exactness = _validate_exactness(data.get("exactness_certificate"), issues)
    all_exact = _validate_seed_results(data.get("seed_results"), seed_count, best_rank, hit_count, issues)
    kinds = _validate_report_artifacts(data.get("artifacts"), issues)
    if evidence_status == "verified_offline" and exactness != "verified":
        issues.add(
            "verified_offline_without_exactness",
            "verified_offline reports require a verified exactness certificate",
        )
    if comparable:
        if evidence_status != "verified_offline":
            issues.add(
                "comparable_claim_not_verified_offline",
                "alphaevolve_comparable reports require evidence_status verified_offline",
            )
        if coefficient_domain not in PUBLICATION_COEFFICIENT_DOMAINS:
            issues.add(
                "non_publication_coefficient_domain",
                "alphaevolve_comparable reports require integer or half_integer coefficients",
            )
        if exactness != "verified":
            issues.add("paper_claim_exactness_not_verified", "alphaevolve_comparable reports require verified exactness")
        if all_exact is False:
            issues.add("paper_claim_seed_not_exact", "alphaevolve_comparable reports require exact per-seed results")
        if set(PUBLICATION_ARTIFACT_KINDS) - kinds:
            issues.add(
                "missing_publication_artifact",
                "alphaevolve_comparable reports require algorithm and certificate artifacts",
            )
    return MatrixResultValidation(
        ok=not issues,
        alphaevolve_comparable=comparable,
        target_id=target_id,
        evidence_status=evidence_status,
        seed_count=seed_count or 0,
        best_rank=best_rank,
        hit_fraction=hit_fraction,
        issues=issues.frozen(),
    )


def _hit_fraction(value: object, issues: _Issues) -> Fraction | None:
    number = exact_number(value) if not isinstance(value, str) or "/" in value else None
    if number is None or number < 0 or number > 1:
        issues.add("invalid_hit_fraction", "hit_fraction must be a finite number or 'h/s' string in [0, 1]")
        return None
    return number


def _validate_exactness(value: object, issues: _Issues) -> str | None:
    if not isinstance(value, dict):
        issues.add("invalid_exactness_certificate", "exactness_certificate must be an object")
        return None
    status = value.get("status")
    if status not in EXACTNESS_STATUSES:
        issues.add("invalid_exactness_status", "unsupported exactness status")
        status = None
    if not _nonempty_text(value.get("method")):
        issues.add("invalid_exactness_method", "exactness method is required")
    digest = value.get("certificate_sha256")
    if status == "verified" and digest is None:
        issues.add("missing_certificate_hash", "verified exactness requires certificate_sha256")
    elif digest is not None and not _is_sha256(digest):
        issues.add("invalid_certificate_hash", "certificate_sha256 must be a lowercase SHA-256 hex digest")
    return status


def _validate_seed_results(
    value: object,
    seed_count: int | None,
    best_rank: int | None,
    hit_count: int | None,
    issues: _Issues,
) -> bool | None:
    if not isinstance(value, list) or not value:
        issues.add("invalid_seed_results", "seed_results must be a non-empty list")
        return None
    if seed_count is not None and len(value) != seed_count:
        issues.add("invalid_seed_result_count", "seed_results length must equal seed_count")
    seen: set[int] = set()
    achieved = 0
    ranks: list[int] = []
    all_exact = True
    for record in value:
        if not isinstance(record, dict):
            issues.add("invalid_seed_result", "seed result must be an object")
            all_exact = False
            continue
        seed = record.get("seed")
        if type(seed) is not int:
            issues.add("invalid_seed", "seed must be an integer")
        elif seed in seen:
            issues.add("duplicate_seed", "seed_results must not repeat seeds")
        else:
            seen.add(seed)
        rank = _int(record.get("rank"), 1)
        if rank is None:
            issues.add("invalid_seed_rank", "seed rank must be a positive integer")
        else:
            ranks.append(rank)
        hit = record.get("achieved_best_rank")
        if not isinstance(hit, bool):
            issues.add("invalid_achieved_best_rank", "achieved_best_rank must be boolean")
        elif hit:
            achieved += 1
            if best_rank is not None and rank != best_rank:
                issues.add("inconsistent_seed_rank", "a best-rank seed must report best_rank")
        elif best_rank is not None and rank == best_rank:
            issues.add("inconsistent_seed_hit_flag", "a seed at best_rank must set achieved_best_rank")
        exact = record.get("exact")
        if not isinstance(exact, bool):
            issues.add("invalid_seed_exact", "seed exact must be boolean")
            all_exact = False
        elif not exact:
            all_exact = False
    if best_rank is not None and ranks and min(ranks) != best_rank:
        issues.add("inconsistent_best_rank", "best_rank must equal the minimum per-seed rank")
    if hit_count is not None and achieved != hit_count:
        issues.add("invalid_seed_hit_count", "the achieved_best_rank count must equal hit_count")
    return all_exact


def _validate_report_artifacts(value: object, issues: _Issues) -> set[str]:
    kinds: set[str] = set()
    if not isinstance(value, list) or not value:
        issues.add("invalid_artifacts", "artifacts must be a non-empty list")
        return kinds
    paths: set[str] = set()
    for artifact in value:
        if not isinstance(artifact, dict):
            issues.add("invalid_artifact", "artifact must be an object")
            continue
        kind = artifact.get("kind")
        if kind not in ARTIFACT_KINDS:
            issues.add("invalid_artifact_kind", "unsupported artifact kind")
        else:
            kinds.add(kind)
        path = artifact.get("path")
        if safe_relative_artifact_path(path) is None:
            issues.add("invalid_artifact_path", "artifact path must be safe and relative")
        elif path in paths:
            issues.add("duplicate_artifact_path", "artifact paths must be unique")
        else:
            paths.add(path)
        if not _is_sha256(artifact.get("sha256")):
            issues.add("invalid_artifact_hash", "artifact sha256 must be a lowercase SHA-256 hex digest")
        _positive_int(artifact.get("bytes"), "artifact_bytes", issues)
        if artifact.get("digest_policy", "raw") not in ("raw", "lf_normalized"):
            issues.add("invalid_artifact_digest_policy", "digest_policy must be raw or lf_normalized")
        if not isinstance(artifact.get("source_rights"), dict):
            issues.add("artifact_source_rights_missing", "artifact source_rights must be an object")
    return kinds


# --- artifact inventory -------------------------------------------------------


def matrix_result_artifact_inventory(report: object, artifact_root: str | Path) -> dict[str, Any]:
    """Check every report artifact against concrete files under ``artifact_root``.

    The returned record holds no absolute path, so it is identical for the
    same files under any root.
    """

    data, read_issues = _load_record(report, "matrix result report")
    root = Path(artifact_root)
    records: list[dict[str, Any]] = []
    issues = [{"code": issue.code, "message": issue.message} for issue in read_issues]
    if data is not None:
        artifacts = data.get("artifacts")
        if isinstance(artifacts, list):
            records = [matrix_artifact_inventory_record(item, root) for item in artifacts]
        else:
            issues.append({"code": "invalid_artifacts", "message": "artifacts must be a list"})
        if not records and isinstance(artifacts, list):
            issues.append(
                {"code": "empty_artifact_inventory", "message": "no artifact records to verify"}
            )
    counts = _inventory_counts(records)
    return {
        "schema": MATRIX_ARTIFACT_INVENTORY_SCHEMA,
        "report_schema": data.get("schema") if data is not None else None,
        "target_suite": data.get("target_suite") if data is not None else None,
        "target_id": data.get("target_id") if data is not None else None,
        "artifact_root_policy": "safe_relative_report_paths_under_artifact_root",
        **counts,
        "records_sha256": stable_json_sha256(records),
        "ok": (
            not issues
            and bool(records)
            and counts["verified_count"] == len(records)
        ),
        "issues": issues,
        "artifacts": records,
    }


def _inventory_counts(records: list[Any]) -> dict[str, int]:
    statuses = [record.get("status") for record in records if isinstance(record, dict)]
    counts = {
        "artifact_count": len(records),
        "verified_count": statuses.count("verified"),
    }
    for field, bad in _INVENTORY_BAD_STATUSES.items():
        counts[field] = sum(1 for status in statuses if status in bad)
    return counts


# --- publication bundle -------------------------------------------------------


def build_matrix_publication_bundle(
    report: Mapping[str, Any],
    artifact_root: str | Path,
    *,
    report_path: str = "report.json",
    inventory_path: str = "inventory.json",
) -> dict[str, Any]:
    """Write ``report`` and its inventory under ``artifact_root``; return the bundle.

    The report and inventory files are canonical JSON, pinned by
    LF-normalized digest. The bundle names neither the root nor any host, so
    :func:`bundle_digest` is the same for the same inputs under any root.
    Raises ``ValueError`` for an unsafe ``report_path``/``inventory_path``.
    """

    root = Path(artifact_root)
    for label, relative in (("report_path", report_path), ("inventory_path", inventory_path)):
        if safe_relative_artifact_path(relative) is None:
            raise ValueError(f"{label} must be a safe relative path")
    if report_path == inventory_path:
        raise ValueError("report_path and inventory_path must differ")
    report_dict = json.loads(json.dumps(dict(report), allow_nan=False))
    report_sha, report_bytes = write_canonical_json(root / report_path, report_dict)
    inventory = matrix_result_artifact_inventory(report_dict, root)
    inventory_sha, inventory_bytes = write_canonical_json(root / inventory_path, inventory)
    return {
        "schema": MATRIX_PUBLICATION_BUNDLE_SCHEMA,
        "target_suite": report_dict.get("target_suite"),
        "target_id": report_dict.get("target_id"),
        "evidence_status": report_dict.get("evidence_status"),
        "report_path": report_path,
        "report_sha256": report_sha,
        "report_bytes": report_bytes,
        "inventory_path": inventory_path,
        "inventory_sha256": inventory_sha,
        "inventory_bytes": inventory_bytes,
        "digest_policy": "lf_normalized",
        "report": report_dict,
        "inventory": inventory,
    }


def bundle_digest(bundle: Mapping[str, Any]) -> str:
    """Deterministic SHA-256 of a bundle (compact, key-sorted JSON)."""

    return stable_json_sha256(dict(bundle))


def validate_matrix_publication_bundle(
    bundle: object,
    artifact_root: str | Path,
    *,
    recertify: bool = True,
) -> MatrixPublicationBundleValidation:
    """Validate a publication bundle against the files under ``artifact_root``.

    Checks: the embedded report, the pinned report and inventory files, a
    fresh inventory of every report artifact, and (with ``recertify``) a
    fresh exact certification of the algorithm artifact by
    :mod:`.matrix_certification`, which must certify at ``best_rank`` with
    coefficients inside the declared ``coefficient_domain``. When a
    certificate artifact is present it must equal the fresh certificate.
    """

    data, read_issues = _load_record(bundle, "matrix publication bundle")
    if data is None:
        return MatrixPublicationBundleValidation(False, None, False, False, False, False, tuple(read_issues))
    root = Path(artifact_root)
    issues = _Issues()
    if data.get("schema") != MATRIX_PUBLICATION_BUNDLE_SCHEMA:
        issues.add("invalid_bundle_schema", "unsupported matrix publication bundle schema")
    target_id, target_suite = _target(data, issues)
    bundle_status = _evidence_status(data, issues)
    policy = data.get("digest_policy")
    if policy not in ("raw", "lf_normalized"):
        issues.add("invalid_digest_policy", "digest_policy must be raw or lf_normalized")
        policy = "raw"
    report = data.get("report")
    report_validation = validate_matrix_result_report(report)
    issues.extend_prefixed("report_", report_validation.issues)
    if isinstance(report, dict):
        for field in ("target_suite", "target_id", "evidence_status"):
            if data.get(field) != report.get(field):
                issues.add(f"{field}_mismatch", f"bundle {field} must match the embedded report")
    _validate_pinned_file(data, root, "report", policy, issues)
    _validate_pinned_file(data, root, "inventory", policy, issues)
    inventory = data.get("inventory")
    inventory_ok = _validate_inventory(inventory, data, root, issues)
    recertified = False
    if recertify and isinstance(report, dict) and report_validation.ok:
        recertified = _recertify(report, root, issues)
    if bundle_status == "verified_offline" and not recertified:
        issues.add(
            "verified_offline_without_recertification",
            "a verified_offline bundle must pass fresh exact re-certification",
        )
    return MatrixPublicationBundleValidation(
        ok=not issues,
        target_id=target_id,
        report_ok=report_validation.ok,
        inventory_ok=inventory_ok,
        recertified=recertified,
        alphaevolve_comparable=report_validation.alphaevolve_comparable and not issues,
        issues=issues.frozen(),
    )


def _validate_pinned_file(
    data: Mapping[str, Any], root: Path, label: str, policy: str, issues: _Issues
) -> None:
    resolved, problem = resolve_under_root(root, data.get(f"{label}_path"))
    if resolved is None:
        code = {
            "invalid_artifact_path": f"invalid_{label}_path",
            "artifact_path_outside_root": f"{label}_path_outside_root",
            "missing_artifact_file": f"missing_{label}_file",
            "artifact_path_not_file": f"{label}_path_not_file",
        }[problem or "invalid_artifact_path"]
        issues.add(code, f"{label}_path must name an existing file under the artifact root")
        return
    try:
        raw = resolved.read_bytes()
    except OSError as exc:
        issues.add(f"{label}_read_error", f"failed to read {label}_path: {exc}")
        return
    actual_sha, actual_bytes = digest_and_size(raw, policy)
    expected_sha = data.get(f"{label}_sha256")
    if not _is_sha256(expected_sha):
        issues.add(f"invalid_{label}_hash", f"{label}_sha256 must be a lowercase SHA-256 hex digest")
    elif expected_sha != actual_sha:
        issues.add(f"{label}_hash_mismatch", f"{label}_sha256 must match the {label} file")
    expected_bytes = data.get(f"{label}_bytes")
    if _int(expected_bytes, 1) is None:
        issues.add(f"invalid_{label}_bytes", f"{label}_bytes must be a positive integer")
    elif expected_bytes != actual_bytes:
        issues.add(f"{label}_bytes_mismatch", f"{label}_bytes must match the {label} file")
    try:
        loaded = json.loads(raw.decode("utf-8").replace("\r\n", "\n"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        issues.add(f"invalid_{label}_file_json", f"{label}_path must hold a JSON object")
        return
    if loaded != data.get(label):
        issues.add(f"{label}_file_mismatch", f"{label}_path JSON must match the embedded {label}")


def _validate_inventory(
    inventory: object, bundle: Mapping[str, Any], root: Path, issues: _Issues
) -> bool:
    if not isinstance(inventory, dict):
        issues.add("invalid_inventory", "bundle inventory must be an object")
        return False
    before = len(issues)
    if inventory.get("schema") != MATRIX_ARTIFACT_INVENTORY_SCHEMA:
        issues.add("invalid_inventory_schema", "inventory schema must be a matrix artifact inventory")
    for field in ("target_suite", "target_id"):
        if inventory.get(field) != bundle.get(field):
            issues.add(f"inventory_{field}_mismatch", f"inventory {field} must match the bundle")
    artifacts = inventory.get("artifacts")
    if not isinstance(artifacts, list) or not artifacts:
        issues.add("invalid_inventory_artifacts", "inventory artifacts must be a non-empty list")
        artifacts = []
    try:
        records_sha = stable_json_sha256(artifacts)
    except ValueError:
        records_sha = ""
    if not _is_sha256(inventory.get("records_sha256")):
        issues.add("invalid_inventory_records_hash", "records_sha256 must be a lowercase SHA-256 hex digest")
    elif inventory.get("records_sha256") != records_sha:
        issues.add("inventory_records_hash_mismatch", "records_sha256 must match the artifact records")
    for field, expected in _inventory_counts(artifacts).items():
        if inventory.get(field) != expected:
            issues.add(f"inventory_{field}_mismatch", f"inventory {field} must match the artifact records")
    if inventory.get("ok") is not True or inventory.get("issues"):
        issues.add("inventory_not_ok", "the stored inventory must have verified every artifact")
    # The stored inventory is never the authority: rebuild it from the files.
    report = bundle.get("report")
    if isinstance(report, dict):
        fresh = matrix_result_artifact_inventory(report, root)
        if not fresh["ok"]:
            issues.add("fresh_inventory_not_ok", "a fresh inventory of the report artifacts failed")
        if fresh != inventory:
            issues.add("inventory_stale", "the stored inventory differs from a fresh inventory")
    return len(issues) == before


def _recertify(report: Mapping[str, Any], root: Path, issues: _Issues) -> bool:
    artifacts = [item for item in report.get("artifacts", []) if isinstance(item, dict)]
    algorithms = [item for item in artifacts if item.get("kind") == "algorithm"]
    certificates = [item for item in artifacts if item.get("kind") == "certificate"]
    if len(algorithms) != 1:
        issues.add("recertification_unavailable", "fresh certification needs exactly one algorithm artifact")
        return False
    record = _read_json_artifact(root, algorithms[0].get("path"))
    if record is None:
        issues.add("recertification_unavailable", "the algorithm artifact is not a readable JSON object")
        return False
    dimensions = report.get("dimensions")
    assert isinstance(dimensions, list)
    shape = (dimensions[0], dimensions[1], dimensions[2])
    best_rank = report.get("best_rank")
    assert isinstance(best_rank, int)
    fresh = certify_record(record, expected_shape=shape)
    if not fresh.certified:
        reason = fresh.reason.value if fresh.reason is not None else "unknown"
        issues.add("recertification_failed", f"fresh exact certification failed: {reason}")
        return False
    ok = True
    if fresh.claimed_rank != best_rank:
        issues.add("recertified_rank_mismatch", "the certified rank must equal best_rank")
        ok = False
    if fresh.field != report.get("certification_field"):
        issues.add("recertified_field_mismatch", "the algorithm field must equal certification_field")
        ok = False
    domain = _coefficient_domain(record)
    declared = report.get("coefficient_domain")
    if domain is None or COEFFICIENT_DOMAINS.index(domain) > COEFFICIENT_DOMAINS.index(str(declared)):
        issues.add(
            "coefficient_domain_mismatch",
            "algorithm coefficients fall outside the declared coefficient_domain",
        )
        ok = False
    for certificate in certificates:
        stored = _read_json_artifact(root, certificate.get("path"))
        checked = verify_certificate_record(stored, record, expected_shape=shape)
        if not checked.certified:
            issues.add("certificate_mismatch", "a certificate artifact differs from the fresh certificate")
            ok = False
    return ok


def _read_json_artifact(root: Path, relative: object) -> dict[str, Any] | None:
    resolved, _ = resolve_under_root(root, relative)
    if resolved is None:
        return None
    try:
        loaded = json.loads(resolved.read_bytes().decode("utf-8").replace("\r\n", "\n"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _coefficient_domain(record: Mapping[str, Any]) -> str | None:
    """Smallest of integer / half_integer / rational holding every coefficient."""

    worst = 0
    for factor in ("u", "v", "w"):
        for value in _flatten(record.get(factor)):
            number = exact_number(value)
            if number is None:
                return None
            if number.denominator == 1:
                continue
            worst = max(worst, 1 if number.denominator == 2 else 2)
    return COEFFICIENT_DOMAINS[worst]


def _flatten(value: object) -> Iterable[object]:
    if isinstance(value, (list, tuple)):
        for item in value:
            yield from _flatten(item)
    else:
        yield value


# --- near-integrality ---------------------------------------------------------


def _nearest(value: Fraction, domain: str) -> tuple[Fraction, bool]:
    """Nearest integer or half-integer; ties go to the even numerator."""

    scale = 2 if domain == "half_integer" else 1
    scaled = value * scale
    floor = scaled.numerator // scaled.denominator
    remainder = scaled - floor
    tie = remainder == Fraction(1, 2)
    if remainder > Fraction(1, 2) or (tie and floor % 2 == 1):
        floor += 1
    return Fraction(floor, scale), tie


def near_integrality_diagnostics(
    raw_coefficients: Iterable[object],
    domain: str,
    max_abs_error: object,
) -> NearIntegralityDiagnostics:
    """Round ``raw_coefficients`` to ``domain`` exactly and measure the error.

    ``max_abs_error`` is the explicit tolerance (a finite non-negative number
    or ``"p/q"`` string). Every comparison is exact; a coefficient exactly
    halfway between two grid points is listed in ``tie_indices`` (rounded to
    the even neighbour). Raises ``ValueError`` for an unknown domain, a
    non-finite or non-numeric coefficient, or an invalid tolerance.
    """

    if domain not in NEAR_INTEGRAL_ROUNDING_DOMAINS:
        raise ValueError("domain must be integer or half_integer")
    tolerance = exact_number(max_abs_error)
    if tolerance is None or tolerance < 0:
        raise ValueError("max_abs_error must be a finite non-negative number")
    rounded: list[Fraction] = []
    ties: list[int] = []
    worst = Fraction(0)
    worst_index: int | None = None
    for index, raw in enumerate(raw_coefficients):
        if index >= MAX_NEAR_INTEGRAL_COEFFICIENTS:
            raise ValueError("too many coefficients")
        value = exact_number(raw)
        if value is None:
            raise ValueError(f"coefficient {index} is not a finite number")
        nearest, tie = _nearest(value, domain)
        rounded.append(nearest)
        if tie:
            ties.append(index)
        error = abs(value - nearest)
        if worst_index is None or error > worst:
            worst, worst_index = error, index
    return NearIntegralityDiagnostics(
        domain=domain,
        rounded=tuple(rounded),
        max_abs_error=worst,
        worst_index=worst_index,
        tie_indices=tuple(ties),
        within_tolerance=worst <= tolerance,
    )


def validate_matrix_near_integrality_evidence(evidence: object) -> MatrixNearIntegralityValidation:
    """Validate near-integral rounding evidence for matrix decompositions."""

    data, read_issues = _load_record(evidence, "near-integrality evidence")
    if data is None:
        return MatrixNearIntegralityValidation(False, None, None, 0, 0, tuple(read_issues))
    issues = _Issues()
    if data.get("schema") != MATRIX_NEAR_INTEGRALITY_SCHEMA:
        issues.add("invalid_schema", "unsupported matrix near-integrality evidence schema")
    target_id, _ = _target(data, issues)
    status = _evidence_status(data, issues)
    _validate_prompt_instruction(data.get("prompt_instruction"), issues)
    policy = _validate_rounding_policy(data.get("rounding_policy"), issues)
    candidates = data.get("candidate_records")
    if not isinstance(candidates, list) or (not candidates and status == "verified_offline"):
        issues.add("invalid_candidate_records", "candidate_records must be a list, non-empty when verified_offline")
        candidates = []
    seen: set[str] = set()
    coefficient_count = 0
    for candidate in candidates:
        coefficient_count += _validate_near_integral_candidate(candidate, policy, status, seen, issues)
    return MatrixNearIntegralityValidation(
        ok=not issues,
        target_id=target_id,
        evidence_status=status,
        candidate_count=len(candidates),
        coefficient_count=coefficient_count,
        issues=issues.frozen(),
    )


def _validate_prompt_instruction(value: object, issues: _Issues) -> None:
    if not isinstance(value, dict):
        issues.add("invalid_prompt_instruction", "prompt_instruction must be an object")
        return
    text = value.get("text")
    if not _nonempty_text(text):
        issues.add("missing_prompt_instruction_text", "prompt_instruction.text is required")
    else:
        assert isinstance(text, str)
        lowered = text.lower().replace("\r\n", "\n")
        if "near-integral" not in lowered and "near integral" not in lowered:
            issues.add("missing_near_integral_instruction", "the prompt must ask for near-integral solutions")
        if "matrix" not in lowered or "decomposition" not in lowered:
            issues.add("missing_matrix_decomposition_instruction", "the prompt must reference matrix decompositions")
    if not _is_sha256(value.get("prompt_sha256")):
        issues.add("invalid_prompt_sha256", "prompt_instruction.prompt_sha256 must be a SHA-256 hex digest")
    if not _nonempty_text(value.get("source")):
        issues.add("missing_prompt_source", "prompt_instruction.source is required")


def _validate_rounding_policy(value: object, issues: _Issues) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        issues.add("invalid_rounding_policy", "rounding_policy must be an object")
        return None
    ok = True
    if value.get("target_domain") not in NEAR_INTEGRAL_ROUNDING_DOMAINS:
        issues.add("invalid_rounding_target_domain", "target_domain must be integer or half_integer")
        ok = False
    if value.get("method") != "nearest":
        issues.add("invalid_rounding_method", "rounding method must be nearest")
    for field in ("max_abs_error", "report_tolerance"):
        number = exact_number(value.get(field))
        if number is None or number < 0:
            issues.add(f"invalid_{field}", f"rounding_policy.{field} must be a finite non-negative number")
            ok = False
    if value.get("certificate_scope") != "rounded_coefficients":
        issues.add("invalid_certificate_scope", "certificate_scope must be rounded_coefficients")
    return value if ok else None


def _validate_near_integral_candidate(
    candidate: object,
    policy: Mapping[str, Any] | None,
    status: str | None,
    seen: set[str],
    issues: _Issues,
) -> int:
    if not isinstance(candidate, dict):
        issues.add("invalid_candidate_record", "candidate records must be objects")
        return 0
    candidate_id = candidate.get("candidate_id")
    if not isinstance(candidate_id, str) or ID_RE.fullmatch(candidate_id) is None:
        issues.add("invalid_candidate_id", "candidate_id must be a stable identifier")
    elif candidate_id in seen:
        issues.add("duplicate_candidate_id", "candidate_id values must be unique")
    else:
        seen.add(candidate_id)
    raw = candidate.get("raw_coefficients")
    rounded = candidate.get("rounded_coefficients")
    if not isinstance(raw, list) or not raw:
        issues.add("invalid_raw_coefficients", "raw_coefficients must be a non-empty list")
        return 0
    if not isinstance(rounded, list) or len(rounded) != len(raw):
        issues.add("coefficient_count_mismatch", "rounded_coefficients must have one entry per raw coefficient")
        return 0
    if policy is None:
        return len(raw)
    domain = policy["target_domain"]
    try:
        diagnostics = near_integrality_diagnostics(raw, domain, policy["max_abs_error"])
    except ValueError:
        issues.add("invalid_raw_coefficient", "raw coefficients must be finite numbers")
        return len(raw)
    declared = [exact_number(value) for value in rounded]
    if any(value is None for value in declared):
        issues.add("invalid_rounded_coefficient", "rounded coefficients must be finite numbers")
        return len(raw)
    scale = 2 if domain == "half_integer" else 1
    for index, value in enumerate(declared):
        assert value is not None
        if (value * scale).denominator != 1:
            issues.add(
                f"rounded_coefficient_not_{domain}",
                f"rounded coefficient {index} is not in the {domain} domain",
            )
            break
        expected = diagnostics.rounded[index]
        if value != expected and not (
            index in diagnostics.tie_indices
            and abs(value - expected) == Fraction(1, scale)
        ):
            issues.add("rounded_coefficient_not_nearest", f"rounded coefficient {index} is not the nearest value")
            break
    if not diagnostics.within_tolerance:
        issues.add("rounding_error_exceeds_tolerance", "max rounding error exceeds rounding_policy.max_abs_error")
    reported = exact_number(candidate.get("max_abs_rounding_error"))
    if reported is None:
        issues.add("invalid_max_abs_rounding_error", "max_abs_rounding_error must be a finite number")
    else:
        report_tolerance = exact_number(policy["report_tolerance"])
        assert report_tolerance is not None
        if abs(reported - diagnostics.max_abs_error) > report_tolerance:
            issues.add(
                "max_abs_rounding_error_mismatch",
                "max_abs_rounding_error differs from the exact error by more than report_tolerance",
            )
    if status == "verified_offline" and not _nonempty_text(candidate.get("exactness_certificate_ref")):
        issues.add(
            "missing_exactness_certificate_ref",
            "verified_offline candidates must link the rounded coefficients to an exactness certificate",
        )
    return len(raw)


# --- sweep space --------------------------------------------------------------


def validate_matrix_sweep_space_evidence(evidence: object) -> MatrixSweepSpaceValidation:
    """Validate a declared matrix-search hyperparameter sweep space."""

    data, read_issues = _load_record(evidence, "sweep-space evidence")
    if data is None:
        return MatrixSweepSpaceValidation(False, None, None, 0, 0, tuple(read_issues))
    issues = _Issues()
    if data.get("schema") != MATRIX_SWEEP_SPACE_SCHEMA:
        issues.add("invalid_schema", "unsupported matrix sweep-space evidence schema")
    target_id, _ = _target(data, issues)
    status = _evidence_status(data, issues)
    if not _nonempty_text(data.get("source_ref")):
        issues.add("missing_source_ref", "source_ref is required")
    if not _nonempty_text(data.get("search_program_ref")):
        issues.add("missing_search_program_ref", "search_program_ref is required")
    specs = _validate_hyperparameters(data.get("hyperparameters"), issues)
    configurations = data.get("sampled_configurations")
    executed = status == "verified_offline"
    if not isinstance(configurations, list) or (executed and not configurations):
        issues.add(
            "invalid_sampled_configurations",
            "sampled_configurations must be a list, non-empty when verified_offline",
        )
        configurations = []
    if not executed and configurations:
        issues.add(
            "unexecuted_sweep_has_samples",
            "only verified_offline sweep evidence may list sampled configurations",
        )
    if configurations:
        _validate_sweep_configurations(configurations, specs, data.get("winning_configuration_id"), issues)
    elif data.get("winning_configuration_id") is not None:
        issues.add("unexpected_winning_configuration", "a sweep without samples has no winning configuration")
    return MatrixSweepSpaceValidation(
        ok=not issues,
        target_id=target_id,
        evidence_status=status,
        hyperparameter_count=len(specs),
        sampled_configuration_count=len(configurations),
        issues=issues.frozen(),
    )


def _validate_hyperparameters(value: object, issues: _Issues) -> dict[str, dict[str, Any]]:
    if not isinstance(value, list) or not value:
        issues.add("invalid_hyperparameters", "hyperparameters must be a non-empty list")
        return {}
    specs: dict[str, dict[str, Any]] = {}
    for record in value:
        if not isinstance(record, dict):
            issues.add("invalid_hyperparameter", "hyperparameter records must be objects")
            continue
        name = record.get("name")
        if not isinstance(name, str) or ID_RE.fullmatch(name) is None:
            issues.add("invalid_hyperparameter_name", "hyperparameter name must be a stable identifier")
            continue
        if name in specs:
            issues.add("duplicate_hyperparameter_name", "hyperparameter names must be unique")
            continue
        distribution = record.get("distribution")
        dtype = record.get("dtype", "float")
        spec: dict[str, Any] = {"distribution": distribution, "dtype": dtype}
        if distribution not in SWEEP_DISTRIBUTIONS:
            issues.add("invalid_hyperparameter_distribution", "unsupported sweep distribution")
            spec["distribution"] = None
        if dtype not in SWEEP_DTYPES:
            issues.add("invalid_hyperparameter_dtype", "hyperparameter dtype must be float or int")
        if distribution in ("uniform", "log_uniform"):
            low = exact_number(record.get("low"))
            high = exact_number(record.get("high"))
            if low is None or high is None or low >= high:
                issues.add("invalid_hyperparameter_range", "low and high must be finite with low < high")
            elif distribution == "log_uniform" and low <= 0:
                issues.add("invalid_hyperparameter_range", "log_uniform ranges must be positive")
            elif dtype == "int" and (low.denominator != 1 or high.denominator != 1):
                issues.add("invalid_hyperparameter_range", "int ranges must have integer bounds")
            else:
                spec["low"], spec["high"] = low, high
        elif distribution == "choice":
            choices = record.get("choices")
            if not isinstance(choices, list) or not choices:
                issues.add("invalid_hyperparameter_choices", "choice hyperparameters need non-empty choices")
                choices = []
            elif any(isinstance(item, float) for item in choices):
                issues.add(
                    "float_hyperparameter_choice",
                    "choice values must be strings, integers or booleans (floats cannot be matched exactly)",
                )
            spec["choices"] = choices
        specs[name] = spec
    return specs


def _validate_sweep_configurations(
    configurations: list[Any],
    specs: Mapping[str, Mapping[str, Any]],
    winning: object,
    issues: _Issues,
) -> None:
    if not isinstance(winning, str) or ID_RE.fullmatch(winning) is None:
        issues.add("missing_winning_configuration_id", "winning_configuration_id is required")
        winning = None
    sampled: set[str] = set()
    selected: set[str] = set()
    for record in configurations:
        if not isinstance(record, dict):
            issues.add("invalid_sampled_configuration", "sampled configuration records must be objects")
            continue
        configuration_id = record.get("configuration_id")
        if not isinstance(configuration_id, str) or ID_RE.fullmatch(configuration_id) is None:
            issues.add("invalid_configuration_id", "configuration_id must be a stable identifier")
            configuration_id = None
        elif configuration_id in sampled:
            issues.add("duplicate_configuration_id", "configuration_id values must be unique")
        else:
            sampled.add(configuration_id)
        _validate_configuration_values(record.get("hyperparameters"), specs, issues)
        if _finite_float(record.get("loss")) is None:
            issues.add("invalid_sweep_loss", "sampled configuration loss must be finite")
        _positive_int(record.get("rank"), "rank", issues)
        flag = record.get("selected", False)
        if not isinstance(flag, bool):
            issues.add("invalid_selected_flag", "selected must be boolean when present")
            flag = False
        if flag:
            if configuration_id is not None:
                selected.add(configuration_id)
            for field in ("exactness_certificate_ref", "final_decomposition_ref"):
                if not _nonempty_text(record.get(field)):
                    issues.add(f"missing_{field}", f"a selected configuration must include {field}")
    if not selected:
        issues.add("missing_selected_configuration", "at least one sampled configuration must be selected")
    if isinstance(winning, str):
        if winning not in sampled:
            issues.add("unknown_winning_configuration", "winning_configuration_id must match a sampled configuration")
        elif winning not in selected:
            issues.add("winning_configuration_not_selected", "winning_configuration_id must be a selected configuration")


def _validate_configuration_values(
    value: object, specs: Mapping[str, Mapping[str, Any]], issues: _Issues
) -> None:
    if not isinstance(value, dict):
        issues.add("invalid_configuration_hyperparameters", "configuration hyperparameters must be an object")
        return
    if set(specs) - set(value):
        issues.add("missing_configuration_hyperparameter", "a configuration must set every declared hyperparameter")
    if set(value) - set(specs):
        issues.add("unknown_configuration_hyperparameter", "a configuration sets an undeclared hyperparameter")
    for name, spec in specs.items():
        if name not in value:
            continue
        observed = value[name]
        if spec.get("distribution") in ("uniform", "log_uniform"):
            number = exact_number(observed) if not isinstance(observed, str) else None
            if number is None:
                issues.add("invalid_configuration_hyperparameter_value", "numeric hyperparameter values must be finite")
                continue
            if spec.get("dtype") == "int" and type(observed) is not int:
                issues.add("invalid_configuration_hyperparameter_value", "int hyperparameter values must be integers")
            low, high = spec.get("low"), spec.get("high")
            if isinstance(low, Fraction) and isinstance(high, Fraction) and not low <= number <= high:
                issues.add("configuration_hyperparameter_out_of_range", "a sampled value lies outside its declared range")
        elif spec.get("distribution") == "choice":
            choices = spec.get("choices", [])
            if not any(type(observed) is type(choice) and observed == choice for choice in choices):
                issues.add("configuration_hyperparameter_not_in_choices", "a sampled choice value is not declared")


# --- scalar field -------------------------------------------------------------


def validate_matrix_scalar_field_evidence(evidence: object) -> MatrixScalarFieldValidation:
    """Validate which scalar field a matrix decomposition claim holds over.

    ``certification_field`` ties each claim to a field that
    :mod:`.matrix_certification` can check exactly: ``Z``, ``Q``, ``C``
    (Gaussian rationals ``Q(i)``) or ``F<p>`` for a prime ``p``.
    """

    data, read_issues = _load_record(evidence, "scalar-field evidence")
    if data is None:
        return MatrixScalarFieldValidation(False, None, None, 0, 0, tuple(read_issues))
    issues = _Issues()
    if data.get("schema") != MATRIX_SCALAR_FIELD_SCHEMA:
        issues.add("invalid_schema", "unsupported matrix scalar-field evidence schema")
    target_id, target_suite = _target(data, issues)
    status = _evidence_status(data, issues)
    source_refs = data.get("source_refs")
    if not isinstance(source_refs, list) or not source_refs:
        issues.add("invalid_source_refs", "source_refs must be a non-empty list")
    else:
        for ref in source_refs:
            _validate_source_ref(ref, issues)
    claims = data.get("field_claims")
    if not isinstance(claims, list) or not claims:
        issues.add("invalid_field_claims", "field_claims must be a non-empty list")
        claims = []
    seen: set[str] = set()
    complex_count = 0
    appendix_target = target_id if target_suite == APPENDIX_A_TARGET_SUITE else None
    for claim in claims:
        if isinstance(claim, dict) and claim.get("scalar_field") == "complex":
            complex_count += 1
        _validate_field_claim(claim, appendix_target, status, seen, issues)
    return MatrixScalarFieldValidation(
        ok=not issues,
        target_id=target_id,
        evidence_status=status,
        field_claim_count=len(claims),
        complex_claim_count=complex_count,
        issues=issues.frozen(),
    )


def _validate_source_ref(value: object, issues: _Issues) -> None:
    if not isinstance(value, dict):
        issues.add("invalid_source_ref", "source_refs entries must be objects")
        return
    if _int(value.get("page"), 1) is None:
        issues.add("invalid_source_ref_page", "source ref page must be a positive integer")
    for field in ("source", "claim"):
        if not _nonempty_text(value.get(field)):
            issues.add(f"missing_source_ref_{field}", f"source ref {field} is required")


def _validate_field_claim(
    claim: object,
    appendix_target: str | None,
    status: str | None,
    seen: set[str],
    issues: _Issues,
) -> None:
    if not isinstance(claim, dict):
        issues.add("invalid_field_claim", "field claims must be objects")
        return
    claim_id = claim.get("claim_id")
    if not isinstance(claim_id, str) or ID_RE.fullmatch(claim_id) is None:
        issues.add("invalid_field_claim_id", "claim_id must be a stable identifier")
    elif claim_id in seen:
        issues.add("duplicate_field_claim_id", "claim_id values must be unique")
    else:
        seen.add(claim_id)
    field_type = claim.get("scalar_field")
    if field_type not in SCALAR_FIELD_TYPES:
        issues.add("invalid_scalar_field", "scalar_field must be real, complex, finite_field or any_field")
    characteristic = claim.get("characteristic")
    if characteristic not in SCALAR_FIELD_CHARACTERISTICS:
        issues.add("invalid_characteristic", "characteristic must be zero, positive or any")
    applicability = claim.get("applicability")
    if not isinstance(applicability, list) or not applicability or any(
        item not in SCALAR_FIELD_APPLICABILITY for item in applicability
    ):
        issues.add("invalid_applicability", "applicability must be a non-empty list of known scopes")
        applicability = []
    scope = claim.get("certificate_scope")
    if scope not in SCALAR_FIELD_CERTIFICATE_SCOPES:
        issues.add("invalid_certificate_scope", "unsupported scalar-field certificate scope")
    representation = claim.get("coefficient_representation")
    if representation not in SCALAR_FIELD_COEFFICIENT_REPRESENTATIONS:
        issues.add("invalid_coefficient_representation", "unsupported coefficient representation")
    if status == "verified_offline":
        for field in ("algorithm_ref", "certificate_ref"):
            if not _nonempty_text(claim.get(field)):
                issues.add(f"missing_{field}", f"verified_offline claims require {field}")
    try:
        cert_field = parse_field(claim.get("certification_field"))
    except CertificationError:
        issues.add("invalid_certification_field", "certification_field must be Z, Q, C or F<p>")
        return
    expected_kinds = {
        "real": ("Z", "Q"),
        "complex": ("C",),
        "finite_field": ("F",),
        "any_field": ("Z",),
    }.get(str(field_type))
    if expected_kinds is not None and cert_field.kind not in expected_kinds:
        issues.add(
            "certification_field_mismatch",
            "certification_field does not match scalar_field "
            "(real: Z/Q, complex: C = Q(i), finite_field: F<p>, any_field: Z)",
        )
    if field_type == "complex":
        if appendix_target is not None and appendix_target not in paper_complex_target_ids():
            issues.add("target_not_paper_complex_valued", "complex Appendix A claims need a complex-valued audit target")
        if characteristic != "zero":
            issues.add("invalid_complex_characteristic", "complex claims have characteristic zero")
        if not {"complex_matrices", "real_matrices"} <= set(applicability):
            issues.add(
                "missing_complex_real_applicability",
                "complex claims must cover complex and real matrix multiplication",
            )
        if scope != "complex_and_real":
            issues.add("invalid_complex_certificate_scope", "complex claims use complex_and_real scope")
        if representation not in ("complex_integer", "complex_half_integer"):
            issues.add(
                "invalid_complex_coefficient_representation",
                "complex claims need complex_integer or complex_half_integer coefficients",
            )
    elif field_type == "finite_field":
        if characteristic != "positive":
            issues.add("invalid_finite_field_characteristic", "finite-field claims have positive characteristic")
        prime = claim.get("prime_characteristic")
        order = claim.get("field_order")
        if _int(prime, 2) is None or prime != cert_field.prime:
            issues.add("invalid_prime_characteristic", "prime_characteristic must equal the p of F<p>")
        if order != prime:
            issues.add(
                "unsupported_field_order",
                "only prime fields F<p> can be certified, so field_order must equal prime_characteristic",
            )
        if "finite_field_matrices" not in applicability:
            issues.add("missing_finite_field_applicability", "finite-field claims must cover finite_field_matrices")
        if scope != "finite_field_only":
            issues.add("invalid_finite_field_certificate_scope", "finite-field claims use finite_field_only scope")
        if representation != "finite_field":
            issues.add("invalid_finite_field_representation", "finite-field claims use finite_field coefficients")
    elif field_type == "any_field":
        # An identity over Z maps into every field, so integer coefficients
        # certified over Z hold in every characteristic; half-integers do not
        # (2 is not invertible in characteristic 2).
        if representation != "integer":
            issues.add("any_field_requires_integer_coefficients", "any_field claims need integer coefficients over Z")
        if characteristic != "any" or scope != "all_fields" or "all_fields" not in applicability:
            issues.add("invalid_any_field_scope", "any_field claims use characteristic any and all_fields scope")
    elif field_type == "real":
        if characteristic != "zero":
            issues.add("invalid_real_characteristic", "real claims have characteristic zero")
        if representation in ("complex_integer", "complex_half_integer", "finite_field"):
            issues.add("invalid_real_coefficient_representation", "real claims need real coefficients")


__all__ = [
    "APPENDIX_A_TARGET_SUITE",
    "ARTIFACT_KINDS",
    "COEFFICIENT_DOMAINS",
    "EVIDENCE_STATUSES",
    "EXACTNESS_STATUSES",
    "HIT_FRACTION_TOLERANCE",
    "MATRIX_ARTIFACT_INVENTORY_SCHEMA",
    "MATRIX_NEAR_INTEGRALITY_SCHEMA",
    "MATRIX_PUBLICATION_BUNDLE_SCHEMA",
    "MATRIX_RESULT_SCHEMA",
    "MATRIX_SCALAR_FIELD_SCHEMA",
    "MATRIX_SWEEP_SPACE_SCHEMA",
    "MatrixNearIntegralityValidation",
    "MatrixPublicationBundleValidation",
    "MatrixResultIssue",
    "MatrixResultValidation",
    "MatrixScalarFieldValidation",
    "MatrixSweepSpaceValidation",
    "NearIntegralityDiagnostics",
    "appendix_a_target_by_id",
    "appendix_a_target_records",
    "build_matrix_publication_bundle",
    "bundle_digest",
    "exact_number",
    "matrix_result_artifact_inventory",
    "near_integrality_diagnostics",
    "paper_complex_target_ids",
    "validate_matrix_near_integrality_evidence",
    "validate_matrix_publication_bundle",
    "validate_matrix_result_report",
    "validate_matrix_scalar_field_evidence",
    "validate_matrix_sweep_space_evidence",
]
