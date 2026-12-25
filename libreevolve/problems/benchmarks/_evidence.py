"""Shared canonical-record helpers for benchmark evidence records (#263).

Every benchmark record in this family is hashed from canonical JSON
(sorted keys, compact separators, ``allow_nan=False``). Raw floats are never
hashed or compared exactly: a measured value is first quantized to a declared
number of decimal places and carried as a decimal *string*, so the same
measurement yields the same bytes on every platform (NumPy and scikit-learn
results can differ in the last bit on arm64).

Evidence tiers keep provenance explicit:

* ``fixture``: a checked-in, hand-authored record or artifact.
* ``synthetic``: produced offline by deterministic code (fake LLM, scripted
  mutations, generated cases).
* ``live_model``: produced by a real model run. A record may only carry this
  tier when it binds the run's own manifest and LLM call log by digest; see
  :mod:`libreevolve.problems.benchmarks.math_outcomes`.
"""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any

from ._path_policy import safe_relative_path

EVIDENCE_TIERS = ("fixture", "synthetic", "live_model")
MAX_PRECISION = 12
SHA256_RE = re.compile(r"[0-9a-f]{64}")
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_HASH_CHUNK = 64 * 1024


def canonical_json(record: object) -> str:
    """Canonical JSON text; raises ``ValueError`` on NaN or infinity."""

    return json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False)


def record_digest(record: object) -> str:
    """SHA-256 hex digest of :func:`canonical_json`."""

    return hashlib.sha256(canonical_json(record).encode("utf-8")).hexdigest()


def is_sha256(value: object) -> bool:
    return isinstance(value, str) and SHA256_RE.fullmatch(value) is not None


def is_identifier(value: object) -> bool:
    return isinstance(value, str) and ID_RE.fullmatch(value) is not None


def valid_precision(value: object) -> bool:
    return type(value) is int and 0 <= value <= MAX_PRECISION


def quantize(value: object, precision: int) -> str:
    """Round a finite number to ``precision`` decimals (half-even) as a string.

    Floats go through ``repr`` (the shortest round-tripping text), so the
    result does not depend on binary noise beyond the declared precision.
    ``-0`` is normalised to ``0``. Raises ``ValueError`` for booleans,
    non-numbers, non-finite values and invalid precisions.
    """

    if not valid_precision(precision):
        raise ValueError(f"precision must be an int in [0, {MAX_PRECISION}]")
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("value must be a finite number or decimal string")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("value must be finite")
    try:
        number = Decimal(repr(value) if isinstance(value, float) else str(value))
    except InvalidOperation as exc:
        raise ValueError(f"not a decimal number: {value!r}") from exc
    if not number.is_finite():
        raise ValueError("value must be finite")
    step = Decimal(1).scaleb(-precision)
    rounded = number.quantize(step, rounding=ROUND_HALF_EVEN)
    if rounded == 0:
        rounded = abs(rounded)
    return format(rounded, "f")


def parse_quantized(value: object, precision: int) -> Decimal | None:
    """Return the Decimal for a well-formed quantized string, else ``None``.

    The string must already be in the canonical form :func:`quantize` emits
    for ``precision``, so two records that agree on the value agree on bytes.
    """

    if not isinstance(value, str) or not valid_precision(precision):
        return None
    try:
        canonical = quantize(value, precision)
    except ValueError:
        return None
    if canonical != value:
        return None
    return Decimal(value)


def hash_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_HASH_CHUNK), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def resolve_artifact(root: Path, relative: object) -> Path | None:
    """Resolve a portable relative artifact path under ``root``.

    Returns ``None`` for an unsafe path shape, a path that escapes ``root``
    after resolution (for example through a link), or a non-file.
    """

    safe = safe_relative_path(relative)
    if safe is None:
        return None
    base = root.resolve()
    candidate = (base / Path(*safe.parts)).resolve()
    try:
        candidate.relative_to(base)
    except ValueError:
        return None
    if not candidate.is_file():
        return None
    return candidate


def sorted_issue_records(issues: list[Any]) -> list[dict[str, str]]:
    """Deduplicated issue dicts sorted by ``(code, subject, message)``."""

    unique = {(item.code, item.subject, item.message) for item in issues}
    return [
        {"code": code, "subject": subject, "message": message}
        for code, subject, message in sorted(unique)
    ]


__all__ = [
    "EVIDENCE_TIERS",
    "MAX_PRECISION",
    "canonical_json",
    "hash_file",
    "is_identifier",
    "is_sha256",
    "parse_quantized",
    "quantize",
    "record_digest",
    "resolve_artifact",
    "sorted_issue_records",
    "valid_precision",
]
