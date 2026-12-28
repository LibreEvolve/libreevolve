"""Inert release claim declarations; assertions are not rights or fact checks.

JSON contains a license statement reference and one scientific claim. Evidence
kinds are cited_observation, local_measurement and independent_reproduction.
Each status requires evidence of that kind; every reproduction entry also needs
a cited observation and a different actor and reference from the original author
and citation or original-author evidence. References and actors are identifiers,
not independently verified.
No source-rights receipt or publication decision is represented here.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json

SCHEMA = "libreevolve.release_claims.v1"
KINDS = frozenset({"cited_observation", "local_measurement", "independent_reproduction"})


@dataclass(frozen=True)
class LicenseStatement:
    identifier: str
    statement_reference: str


@dataclass(frozen=True)
class Evidence:
    id: str
    kind: str
    reference: str
    actor: str


@dataclass(frozen=True)
class ScientificClaim:
    identifier: str
    statement: str
    original_author: str
    status: str
    evidence: tuple[Evidence, ...]


@dataclass(frozen=True)
class ReleaseClaims:
    schema: str
    license: LicenseStatement
    claim: ScientificClaim

    def to_json(self) -> str:
        """Return canonical JSON suitable for another strict read."""
        return json.dumps(asdict(self), sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key: {key}")
        result[key] = value
    return result


def _fields(value: object, fields: set[str]) -> dict:
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError("invalid object fields")
    return value


def _text(value: object) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("expected nonempty trimmed text")
    return value


def read_release_claims(raw: str | bytes) -> ReleaseClaims:
    """Read strict JSON without accessing or validating the referenced evidence."""
    data = _fields(json.loads(raw, object_pairs_hook=_object), {"schema", "license", "claim"})
    if data["schema"] != SCHEMA:
        raise ValueError("invalid schema")
    license_data = _fields(data["license"], {"identifier", "statement_reference"})
    license_statement = LicenseStatement(*(_text(license_data[k]) for k in ("identifier", "statement_reference")))
    claim = _fields(data["claim"], {"identifier", "statement", "original_author", "status", "evidence"})
    identifier, statement, author, status = (
        _text(claim[k]) for k in ("identifier", "statement", "original_author", "status")
    )
    if status not in KINDS:
        raise ValueError("invalid claim status")
    if not isinstance(claim["evidence"], list) or not claim["evidence"]:
        raise ValueError("evidence must be a nonempty array")
    evidence = []
    ids = set()
    for item in claim["evidence"]:
        row = _fields(item, {"id", "kind", "reference", "actor"})
        entry = Evidence(*(_text(row[k]) for k in ("id", "kind", "reference", "actor")))
        if entry.kind not in KINDS or entry.id in ids:
            raise ValueError("invalid evidence kind or duplicate evidence id")
        ids.add(entry.id)
        evidence.append(entry)
    if not any(entry.kind == status for entry in evidence):
        raise ValueError("status requires corresponding evidence")
    reproductions = [entry for entry in evidence if entry.kind == "independent_reproduction"]
    if reproductions:
        citations = {entry.reference for entry in evidence if entry.kind == "cited_observation"}
        original_references = {entry.reference for entry in evidence if entry.actor == author}
        if not citations or any(
            entry.actor == author or entry.reference in citations | original_references
            for entry in reproductions
        ):
            raise ValueError("independent reproduction requires a distinct actor and reference")
    return ReleaseClaims(SCHEMA, license_statement, ScientificClaim(
        identifier, statement, author, status, tuple(sorted(evidence, key=lambda entry: entry.id))
    ))
