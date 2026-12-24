"""JSON construction records and a command-line validator for TCS hardness.

A construction record is a mapping with ``schema``
(:data:`CONSTRUCTION_SCHEMA`), ``version`` (:data:`SCHEMA_VERSION`) and
``problem``:

``"ramanujan_graph"``
    ``n``, ``edges`` (``[[u, v], ...]``), optional ``require_ramanujan``
    (default ``true``) and ``claimed_lambda_bound`` (rational, as an int or
    ``"p/q"`` string).

``"max_k_cut_gadget"``
    ``k``, ``primary``, ``auxiliary``, ``accepting`` (the source
    constraint's accepting tuples), ``edges`` (``[[u, v]]`` or
    ``[[u, v, weight]]``) and optional ``claimed_completeness``,
    ``claimed_soundness`` and ``claimed_ratio``.

:func:`verify_construction_record` never raises on malformed records; it
returns a :class:`ValidationReport` with ``valid=False``. Run as a module to
validate files::

    python -m libreevolve.problems.benchmarks.tcs_hardness.validate RECORD.json

The exit status is 0 when every record is valid, 1 otherwise, and 2 for an
unreadable file.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from fractions import Fraction
import json
from pathlib import Path
import sys
from typing import Any, Mapping, Sequence

from .gadget_verifier import verify_max_k_cut_gadget
from .ramanujan_verifier import verify_ramanujan_graph

CONSTRUCTION_SCHEMA = "libreevolve.tcs_hardness.construction"
REPORT_SCHEMA = "libreevolve.tcs_hardness.report"
SCHEMA_VERSION = 1
PROBLEMS = ("ramanujan_graph", "max_k_cut_gadget")

_RAMANUJAN_FIELDS = {"n", "edges", "require_ramanujan", "claimed_lambda_bound"}
_GADGET_FIELDS = {
    "k",
    "primary",
    "auxiliary",
    "accepting",
    "edges",
    "claimed_completeness",
    "claimed_soundness",
    "claimed_ratio",
}
_COMMON_FIELDS = {"schema", "version", "problem"}


@dataclass(frozen=True)
class ValidationReport:
    """Verdict for one record; ``details`` is the verifier's own record."""

    valid: bool
    problem: str
    issues: tuple[str, ...]
    details: Mapping[str, Any] = field(default_factory=dict)

    def to_record(self) -> dict[str, Any]:
        return {
            "schema": REPORT_SCHEMA,
            "version": SCHEMA_VERSION,
            "valid": self.valid,
            "problem": self.problem,
            "issues": list(self.issues),
            "details": dict(self.details),
        }


def verify_construction_record(record: object) -> ValidationReport:
    """Verify one construction record; malformed records fail closed."""

    problem = record.get("problem") if isinstance(record, Mapping) else None
    label = problem if isinstance(problem, str) else ""

    def fail(message: str) -> ValidationReport:
        return ValidationReport(valid=False, problem=label, issues=(message,))

    if not isinstance(record, Mapping):
        return fail("record must be a mapping")
    if record.get("schema") != CONSTRUCTION_SCHEMA:
        return fail(f"schema must be {CONSTRUCTION_SCHEMA!r}")
    version = record.get("version")
    if type(version) is not int or version != SCHEMA_VERSION:
        return fail(f"unsupported version {version!r}")
    if problem not in PROBLEMS:
        return fail(f"problem must be one of {PROBLEMS}")
    allowed = _COMMON_FIELDS | (
        _RAMANUJAN_FIELDS if problem == "ramanujan_graph" else _GADGET_FIELDS
    )
    unknown = sorted(str(key) for key in record if key not in allowed)
    if unknown:
        return fail(f"unknown fields for {problem}: {unknown}")

    if problem == "ramanujan_graph":
        require = record.get("require_ramanujan", True)
        if not isinstance(require, bool):
            return fail("require_ramanujan must be a boolean")
        graph = verify_ramanujan_graph(
            record.get("n"),
            record.get("edges"),
            require_ramanujan=require,
            claimed_lambda_bound=record.get("claimed_lambda_bound"),
        )
        return ValidationReport(graph.valid, label, graph.issues, graph.to_record())

    gadget = verify_max_k_cut_gadget(
        record.get("k"),
        record.get("primary"),
        record.get("auxiliary"),
        record.get("accepting"),
        record.get("edges"),
        claimed_completeness=record.get("claimed_completeness"),
        claimed_soundness=record.get("claimed_soundness"),
        claimed_ratio=record.get("claimed_ratio"),
    )
    return ValidationReport(gadget.valid, label, gadget.issues, gadget.to_record())


def ramanujan_record(n: int, edges: Sequence[Sequence[int]], **fields: Any) -> dict[str, Any]:
    """Build a JSON-safe ``ramanujan_graph`` construction record."""

    return {
        "schema": CONSTRUCTION_SCHEMA,
        "version": SCHEMA_VERSION,
        "problem": "ramanujan_graph",
        "n": n,
        "edges": [[int(u), int(v)] for u, v in edges],
        **{key: _json_value(value) for key, value in fields.items()},
    }


def gadget_record(gadget: Mapping[str, Any], **fields: Any) -> dict[str, Any]:
    """Build a JSON-safe ``max_k_cut_gadget`` record from a gadget mapping."""

    return {
        "schema": CONSTRUCTION_SCHEMA,
        "version": SCHEMA_VERSION,
        "problem": "max_k_cut_gadget",
        "k": gadget["k"],
        "primary": gadget["primary"],
        "auxiliary": gadget["auxiliary"],
        "accepting": [list(row) for row in gadget["accepting"]],
        "edges": [[_json_value(x) for x in edge] for edge in gadget["edges"]],
        **{key: _json_value(value) for key, value in fields.items()},
    }


def _json_value(value: Any) -> Any:
    if isinstance(value, Fraction):
        return value.numerator if value.denominator == 1 else str(value)
    return value


def main(argv: Sequence[str] | None = None) -> int:
    """Validate JSON record files and print one report per line."""

    parser = argparse.ArgumentParser(
        prog="python -m libreevolve.problems.benchmarks.tcs_hardness.validate",
        description="Exactly verify Ramanujan-graph and MAX-k-CUT gadget records.",
    )
    parser.add_argument("records", nargs="+", type=Path, help="JSON record files")
    args = parser.parse_args(argv)
    all_valid = True
    for path in args.records:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            print(f"{path}: cannot read record: {exc}", file=sys.stderr)
            return 2
        report = verify_construction_record(record)
        all_valid = all_valid and report.valid
        print(json.dumps({"file": str(path), **report.to_record()}, sort_keys=True))
    return 0 if all_valid else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
