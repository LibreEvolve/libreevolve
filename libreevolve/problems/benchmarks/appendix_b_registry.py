"""AlphaEvolve Appendix B target registry (#263, part 2).

Ported and narrowed from the experimental ``appendix_b_registry`` module and
its ``alphaevolve_appendix_b.json``. The experimental registry hard-coded
long paper-summary "boundary" blocks. This version keeps only the facts a
comparison needs: for each Appendix B family, its rows (one instance each),
the bound or objective type, the direction, and the prior and reported
values as decimal strings at the precision the paper states. Values are
never padded or re-rounded.

Everything in the registry is labelled ``paper_reported_not_reproduced``.
It is a target table, not evidence. Rows link to an existing local verifier
(``module:function``) or a bundled benchmark only where one exists in main.

:func:`compare_outcome_to_row` compares a
:class:`~libreevolve.problems.benchmarks.math_outcomes.MathOutcome` against a
row's prior and reported values, at each value's own precision, with
decimals. The comparison is labelled by the outcome's proof status:

* ``no_local_outcome`` / ``local_claim_unverified``: no verified outcome.
* ``verification_not_reproducible``: the outcome says ``verified``, but its
  certification no longer binds to the claim, or its live proof fails.
* ``verified_fixture`` / ``verified_synthetic`` / ``verified_live_model``:
  the proof was re-checked just now. A live label additionally needs
  :func:`~libreevolve.problems.benchmarks.math_outcomes.is_live_verified`.

A match "at reported precision" only means agreement to the digits the paper
prints. It is not an exact reproduction.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
import importlib
import json
from pathlib import Path
from typing import Any

from ._evidence import is_identifier, parse_quantized, quantize, record_digest, sorted_issue_records
from ._outcome_proof import OutcomePromotionError, check_certification_binding, claim_value
from .math_outcomes import DIRECTIONS, MathOutcome, compare_to_prior, is_live_verified
from .result_certification import ResultCertification

REGISTRY_PATH = Path(__file__).with_name("alphaevolve_appendix_b.json")
REGISTRY_SCHEMA = "libreevolve.appendix_b_target_registry.v1"
ROW_COMPARISON_SCHEMA = "libreevolve.appendix_b_row_comparison.v1"
EVIDENCE_LABEL = "paper_reported_not_reproduced"
LOCAL_STATUSES = ("implemented_smoke", "verifier_only", "planned")
QUANTITIES = (
    "upper_bound",
    "lower_bound",
    "outer_side_length",
    "squared_distance_ratio",
    "minimum_triangle_area",
    "sum_of_radii",
)
_VERIFIER_PACKAGE = "libreevolve.problems.benchmarks."
_SECTION_PREFIX = "B."

REGISTRY_ISSUE_CODES = frozenset(
    {
        "invalid_schema",
        "invalid_field",
        "invalid_evidence_label",
        "duplicate_id",
        "invalid_row",
        "value_not_quantized",
        "reported_not_an_improvement",
        "unknown_verifier",
        "unknown_benchmark",
        "local_status_mismatch",
    }
)


@dataclass(frozen=True)
class RegistryIssue:
    code: str
    subject: str
    message: str

    def __post_init__(self) -> None:
        if self.code not in REGISTRY_ISSUE_CODES:
            raise ValueError(f"unknown registry issue code: {self.code}")


@dataclass(frozen=True)
class PaperValue:
    value: str
    precision: int

    def to_record(self) -> dict[str, Any]:
        return {"value": self.value, "precision": self.precision}


@dataclass(frozen=True)
class AppendixBRow:
    family_id: str
    row_id: str
    quantity: str
    parameters: tuple[tuple[str, int], ...]
    direction: str
    prior: PaperValue
    reported: PaperValue
    local_verifier: str | None
    local_benchmark: str | None


@dataclass(frozen=True)
class AppendixBFamily:
    family_id: str
    section_id: str
    title: str
    local_status: str
    rows: tuple[AppendixBRow, ...]


@dataclass(frozen=True)
class AppendixBRegistry:
    families: tuple[AppendixBFamily, ...]
    digest: str

    def rows(self) -> tuple[AppendixBRow, ...]:
        return tuple(row for family in self.families for row in family.rows)

    def row(self, row_id: str) -> AppendixBRow:
        for item in self.rows():
            if item.row_id == row_id:
                return item
        raise KeyError(row_id)


def _issue(code: str, subject: str, message: str) -> RegistryIssue:
    return RegistryIssue(code, subject, message)


def resolve_verifier(reference: str) -> object | None:
    """Import ``module:function`` from main's benchmark package, else ``None``."""

    module_name, sep, attribute = reference.partition(":")
    if not sep or not module_name.startswith(_VERIFIER_PACKAGE) or not attribute.isidentifier():
        return None
    try:
        module = importlib.import_module(module_name)
    except ImportError:
        return None
    target = getattr(module, attribute, None)
    return target if callable(target) else None


def _paper_value(value: object, subject: str, issues: list[RegistryIssue]) -> PaperValue | None:
    if not isinstance(value, Mapping) or set(value) != {"value", "precision"}:
        issues.append(_issue("invalid_row", subject, "must be {value, precision}"))
        return None
    if parse_quantized(value["value"], value["precision"]) is None:
        issues.append(_issue("value_not_quantized", subject, "value must be a decimal string at its precision"))
        return None
    return PaperValue(value["value"], value["precision"])


def _parse_row(
    family_id: str, item: object, index: int, known: frozenset[str], issues: list[RegistryIssue]
) -> AppendixBRow | None:
    subject = f"{family_id}.rows[{index}]"
    keys = {"row_id", "quantity", "parameters", "direction", "prior", "reported", "local_verifier", "local_benchmark"}
    if not isinstance(item, Mapping) or set(item) != keys:
        issues.append(_issue("invalid_row", subject, f"exactly {sorted(keys)}"))
        return None
    if not is_identifier(item["row_id"]) or item["quantity"] not in QUANTITIES or item["direction"] not in DIRECTIONS:
        issues.append(_issue("invalid_row", subject, "bad row_id, quantity or direction"))
        return None
    params = item["parameters"]
    if not isinstance(params, Mapping) or any(
        not is_identifier(key) or type(value) is not int or value < 1 for key, value in params.items()
    ):
        issues.append(_issue("invalid_row", subject, "parameters map identifiers to positive ints"))
        return None
    prior = _paper_value(item["prior"], f"{subject}.prior", issues)
    reported = _paper_value(item["reported"], f"{subject}.reported", issues)
    if prior is None or reported is None:
        return None
    better = Decimal(reported.value) < Decimal(prior.value) if item["direction"] == "minimize" else (
        Decimal(reported.value) > Decimal(prior.value)
    )
    if not better:
        issues.append(_issue("reported_not_an_improvement", subject, "reported must improve on prior"))
    verifier = item["local_verifier"]
    if verifier is not None and (not isinstance(verifier, str) or resolve_verifier(verifier) is None):
        issues.append(_issue("unknown_verifier", subject, f"{verifier!r} is not a callable in main"))
    benchmark = item["local_benchmark"]
    if benchmark is not None and benchmark not in known:
        issues.append(_issue("unknown_benchmark", subject, f"{benchmark!r} is not a bundled benchmark"))
    return AppendixBRow(
        family_id=family_id,
        row_id=item["row_id"],
        quantity=item["quantity"],
        parameters=tuple(sorted(params.items())),
        direction=item["direction"],
        prior=prior,
        reported=reported,
        local_verifier=verifier,
        local_benchmark=benchmark,
    )


def _check_local_status(family: AppendixBFamily, issues: list[RegistryIssue]) -> None:
    has_benchmark = any(row.local_benchmark for row in family.rows)
    has_verifier = any(row.local_verifier for row in family.rows)
    expected = "implemented_smoke" if has_benchmark else "verifier_only" if has_verifier else "planned"
    if family.local_status != expected:
        issues.append(
            _issue("local_status_mismatch", family.family_id, f"rows support {expected!r}, not {family.local_status!r}")
        )


def validate_appendix_b_registry(record: object) -> tuple[AppendixBRegistry | None, tuple[RegistryIssue, ...]]:
    """Validate a ``libreevolve.appendix_b_target_registry.v1`` document."""

    from libreevolve.cli_benchmarks import benchmark_names

    if not isinstance(record, Mapping):
        return None, (_issue("invalid_field", "registry", "must be an object"),)
    issues: list[RegistryIssue] = []
    if record.get("schema") != REGISTRY_SCHEMA:
        issues.append(_issue("invalid_schema", "schema", f"expected {REGISTRY_SCHEMA}"))
    if record.get("evidence_label") != EVIDENCE_LABEL:
        issues.append(_issue("invalid_evidence_label", "evidence_label", f"must be {EVIDENCE_LABEL!r}"))
    boundary = record.get("claim_boundary")
    if not isinstance(boundary, str) or "local evidence" not in boundary:
        issues.append(_issue("invalid_field", "claim_boundary", "must disclaim local evidence"))
    if set(record) != {"schema", "source", "evidence_label", "value_policy", "claim_boundary", "families"}:
        issues.append(_issue("invalid_field", "registry", "unexpected or missing top-level fields"))
    known = frozenset(benchmark_names())
    families: list[AppendixBFamily] = []
    seen: set[str] = set()
    raw = record.get("families")
    if not isinstance(raw, list) or not raw:
        issues.append(_issue("invalid_field", "families", "must be a non-empty list"))
        raw = []
    for index, item in enumerate(raw):
        keys = {"family_id", "section_id", "title", "local_status", "rows"}
        if not isinstance(item, Mapping) or set(item) != keys:
            issues.append(_issue("invalid_field", f"families[{index}]", f"exactly {sorted(keys)}"))
            continue
        family_id = item["family_id"]
        if (
            not is_identifier(family_id)
            or not isinstance(item["section_id"], str)
            or not item["section_id"].startswith(_SECTION_PREFIX)
            or not isinstance(item["title"], str)
            or not item["title"].strip()
            or item["local_status"] not in LOCAL_STATUSES
            or not isinstance(item["rows"], list)
            or not item["rows"]
        ):
            issues.append(_issue("invalid_field", f"families[{index}]", "bad id, section, title, status or rows"))
            continue
        rows = []
        for row_index, row_item in enumerate(item["rows"]):
            row = _parse_row(family_id, row_item, row_index, known, issues)
            if row is not None:
                rows.append(row)
        for identifier in [family_id, *(row.row_id for row in rows)]:
            if identifier in seen:
                issues.append(_issue("duplicate_id", identifier, "ids must be unique across the registry"))
            seen.add(identifier)
        family = AppendixBFamily(family_id, item["section_id"], item["title"], item["local_status"], tuple(rows))
        _check_local_status(family, issues)
        families.append(family)
    if issues:
        return None, tuple(issues)
    return AppendixBRegistry(tuple(families), record_digest(dict(record))), ()


def load_appendix_b_registry(path: str | Path = REGISTRY_PATH) -> AppendixBRegistry:
    """Load and validate the bundled registry; raises ``ValueError`` if invalid."""

    text = Path(path).read_bytes().decode("utf-8").replace("\r\n", "\n")
    registry, issues = validate_appendix_b_registry(json.loads(text))
    if registry is None:
        raise ValueError(f"invalid Appendix B registry: {sorted_issue_records(list(issues))}")
    return registry


def _compare_at(outcome_value: str, outcome_precision: int, target: PaperValue, direction: str) -> str:
    if target.precision > outcome_precision:
        return "not_comparable_precision"
    rounded = quantize(outcome_value, target.precision)
    return compare_to_prior(rounded, target.value, direction, target.precision)


def _proof_status(
    outcome: MathOutcome,
    certification: ResultCertification | None,
    claim: Mapping[str, Any] | None,
    live_root: str | Path | None,
) -> str:
    if outcome.status != "verified":
        return "local_claim_unverified"
    if certification is None or claim is None or certification.digest != outcome.certification_digest:
        return "verification_not_reproducible"
    try:
        check_certification_binding(
            certification,
            claim,
            evidence_tier=outcome.evidence_tier,
            claimed_value=outcome.value,
            value_of_claim=claim_value(claim, outcome.precision),
        )
    except OutcomePromotionError:
        return "verification_not_reproducible"
    if outcome.evidence_tier == "live_model":
        if live_root is None or not is_live_verified(outcome, certification, claim, live_root=live_root):
            return "verification_not_reproducible"
    return f"verified_{outcome.evidence_tier}"


def compare_outcome_to_row(
    row: AppendixBRow,
    outcome: MathOutcome | None,
    *,
    certification: ResultCertification | None = None,
    claim: Mapping[str, Any] | None = None,
    live_root: str | Path | None = None,
) -> dict[str, Any]:
    """Compare ``outcome`` with a registry row; returns a versioned record.

    The outcome must name the row (``instance_id == row_id``, the family as
    ``problem_family``) and share its direction, else ``ValueError``.
    """

    base: dict[str, Any] = {
        "schema": ROW_COMPARISON_SCHEMA,
        "row_id": row.row_id,
        "family_id": row.family_id,
        "direction": row.direction,
        "prior": row.prior.to_record(),
        "reported": row.reported.to_record(),
        "paper_values_label": EVIDENCE_LABEL,
    }
    if outcome is None:
        return {**base, "status": "no_local_outcome", "outcome": None, "vs_prior": None, "vs_reported": None}
    if outcome.instance_id != row.row_id or outcome.problem_family != row.family_id:
        raise ValueError("outcome does not name this registry row")
    if outcome.direction != row.direction:
        raise ValueError("outcome direction differs from the row direction")
    return {
        **base,
        "status": _proof_status(outcome, certification, claim, live_root),
        "outcome": {
            "value": outcome.value,
            "precision": outcome.precision,
            "evidence_tier": outcome.evidence_tier,
            "outcome_status": outcome.status,
        },
        "vs_prior": _compare_at(outcome.value, outcome.precision, row.prior, row.direction),
        "vs_reported": _compare_at(outcome.value, outcome.precision, row.reported, row.direction),
        "comparison_note": "compared at each paper value's stated precision; a match is not an exact reproduction",
    }


__all__ = [
    "AppendixBFamily",
    "AppendixBRegistry",
    "AppendixBRow",
    "EVIDENCE_LABEL",
    "LOCAL_STATUSES",
    "PaperValue",
    "QUANTITIES",
    "REGISTRY_ISSUE_CODES",
    "REGISTRY_PATH",
    "REGISTRY_SCHEMA",
    "ROW_COMPARISON_SCHEMA",
    "RegistryIssue",
    "compare_outcome_to_row",
    "load_appendix_b_registry",
    "resolve_verifier",
    "validate_appendix_b_registry",
]
