"""Standalone, fail-closed reader for a generation-boundary steering snapshot.

The UTF-8 JSON object accepts only ``hint`` (a bounded nonempty string),
``pin`` and ``ban`` (lists of known lineage IDs). Missing fields clear the
corresponding directive. A producer should write a complete temporary file and
atomically replace the snapshot. The reader opens and reads the file once; it
cannot guarantee a coherent snapshot from an in-place concurrent writer.

Callers provide the current holdout guard, lineage IDs, generation, timestamp,
and previous accepted decision each time. They must also guard the fully
assembled prompt before dispatch. This module does not poll or mutate a run.
"""

from __future__ import annotations

from collections import UserString
from collections.abc import Collection
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import json
from pathlib import Path

from libreevolve.core.evidence_partition import text_has_held_out_label
from libreevolve.core.prompt_guards import HoldoutLeakGuard

MAX_STEERING_BYTES = 64 * 1024
MAX_HINT_CHARS = 4096
MAX_LINEAGES = 1024
MAX_LINEAGE_CHARS = 512


class SteeringStatus(str, Enum):
    ABSENT = "absent"
    REJECTED = "rejected"
    UNCHANGED = "unchanged"
    ACCEPTED = "accepted"


@dataclass(frozen=True)
class SteeringDecision:
    generation: int
    timestamp: str
    digest: str
    hint: str | None = field(repr=False)
    pin: tuple[str, ...]
    ban: tuple[str, ...]


@dataclass(frozen=True)
class SteeringRead:
    status: SteeringStatus
    decision: SteeringDecision | None
    reason: str | None = None


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError("invalid JSON constant")


def _lineages(value: object, known: Collection[str]) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > MAX_LINEAGES:
        raise ValueError("invalid lineages")
    if any(not isinstance(item, str) or not item or len(item) > MAX_LINEAGE_CHARS
           or item not in known for item in value):
        raise ValueError("invalid lineages")
    if len(set(value)) != len(value):
        raise ValueError("duplicate lineages")
    return tuple(value)


def read_steering(
    path: str | Path,
    *,
    generation: int,
    known_lineages: Collection[str],
    timestamp: str,
    guard: HoldoutLeakGuard,
    previous: SteeringDecision | None = None,
) -> SteeringRead:
    """Read once and return a typed outcome without exposing input in diagnostics.

    The digest is SHA-256 over the exact file bytes. A repeat is unchanged only
    after validating against the current lineages and guard. Rejection and file
    absence leave the previous decision untouched, including its provenance.
    """
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
        raise ValueError("generation must be a non-negative integer")
    if not isinstance(timestamp, str) or not timestamp:
        raise ValueError("timestamp must be a non-empty string")
    if not isinstance(guard, HoldoutLeakGuard):
        raise TypeError("guard must be a HoldoutLeakGuard")
    if isinstance(known_lineages, (str, UserString)):
        raise TypeError("known_lineages must be a collection of lineage IDs, not a string")
    try:
        with open(path, "rb") as stream:
            content = stream.read(MAX_STEERING_BYTES + 1)
    except FileNotFoundError:
        return SteeringRead(SteeringStatus.ABSENT, previous)
    except OSError:
        return SteeringRead(SteeringStatus.REJECTED, previous, "read_error")
    if len(content) > MAX_STEERING_BYTES:
        return SteeringRead(SteeringStatus.REJECTED, previous, "size_limit")
    known = frozenset(known_lineages)
    try:
        document = json.loads(content.decode("utf-8"), object_pairs_hook=_object,
                              parse_constant=_invalid_constant)
        if not isinstance(document, dict) or set(document) - {"hint", "pin", "ban"}:
            raise ValueError("invalid directives")
        hint = document.get("hint")
        if "hint" in document:
            if (not isinstance(hint, str) or not hint.strip() or len(hint) > MAX_HINT_CHARS
                    or any(0xD800 <= ord(char) <= 0xDFFF for char in hint)):
                raise ValueError("invalid hint")
            if text_has_held_out_label(hint) or guard.scan(hint):
                raise ValueError("hint rejected")
        pin = _lineages(document.get("pin", []), known)
        ban = _lineages(document.get("ban", []), known)
        if set(pin) & set(ban):
            raise ValueError("conflicting lineages")
    except (UnicodeDecodeError, ValueError, RecursionError):
        return SteeringRead(SteeringStatus.REJECTED, previous, "invalid_document")
    digest = hashlib.sha256(content).hexdigest()
    if previous is not None and digest == previous.digest:
        return SteeringRead(SteeringStatus.UNCHANGED, previous)
    decision = SteeringDecision(generation, timestamp, digest, hint, pin, ban)
    return SteeringRead(SteeringStatus.ACCEPTED, decision)
