"""Internal, offline evidence for reviewing simulated harness edits.

Input is an ordered UTF-8 JSONL byte stream. Each row has a nonnegative
integer ``generation`` and a ``status`` of ``pass`` or ``fail``. Pointers
cover the complete row bytes, including any line ending. This module neither
persists expectations nor applies edits or restores artifacts; callers must
record the returned expectation before performing an edit.
"""

from dataclasses import dataclass
import hashlib
import json
import math


@dataclass(frozen=True)
class Failure:
    offset: int
    length: int
    sha256: str


@dataclass(frozen=True)
class Generation:
    generation: int
    record_count: int
    failures: tuple[Failure, ...]


@dataclass(frozen=True)
class Trajectory:
    trace_sha256: str
    record_count: int
    failure_count: int
    generations: tuple[Generation, ...]


@dataclass(frozen=True)
class EditExpectation:
    trace_sha256: str
    original_sha256: str
    edited_sha256: str
    minimum: float


@dataclass(frozen=True)
class EditReview:
    expectation: EditExpectation
    observation: float
    passed: bool


def _sha(data: bytes) -> str:
    if not isinstance(data, bytes):
        raise ValueError("evidence must be bytes")
    return hashlib.sha256(data).hexdigest()


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(_value):
    raise ValueError("nonfinite JSON value")


def index_trace(trace: bytes) -> Trajectory:
    """Summarize an ordered trace without retaining any raw row contents."""
    trace_sha256 = _sha(trace)
    batches = []
    current = None
    count = 0
    failures = []
    offset = 0
    total_failures = 0
    rows = trace.splitlines(keepends=True)
    for row in rows:
        try:
            record = json.loads(
                row.decode("utf-8"), object_pairs_hook=_object,
                parse_constant=_invalid_constant,
            )
        except (ValueError, UnicodeDecodeError, RecursionError) as exc:
            raise ValueError("invalid trace record") from exc
        if not isinstance(record, dict):
            raise ValueError("trace record must be an object")
        generation = record.get("generation")
        status = record.get("status")
        if type(generation) is not int or generation < 0 or status not in ("pass", "fail"):
            raise ValueError("invalid generation or status")
        if current is not None and generation < current:
            raise ValueError("trace generations are out of order")
        if current is not None and generation != current:
            batches.append(Generation(current, count, tuple(failures)))
            count, failures = 0, []
        current = generation
        count += 1
        if status == "fail":
            failures.append(Failure(offset, len(row), _sha(row)))
            total_failures += 1
        offset += len(row)
    if current is not None:
        batches.append(Generation(current, count, tuple(failures)))
    return Trajectory(trace_sha256, len(rows), total_failures, tuple(batches))


def _number(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("observation and minimum must be finite numbers")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError("observation and minimum must be finite numbers") from exc
    if not math.isfinite(number):
        raise ValueError("observation and minimum must be finite numbers")
    return number


def prepare_edit(trace: bytes, original: bytes, edited: bytes, *, minimum: float) -> EditExpectation:
    """Commit to baseline evidence, both artifact versions and a minimum score."""
    trajectory = index_trace(trace)
    original_sha256 = _sha(original)
    edited_sha256 = _sha(edited)
    if original_sha256 == edited_sha256:
        raise ValueError("edit must change the artifact")
    return EditExpectation(trajectory.trace_sha256, original_sha256, edited_sha256, _number(minimum))


def review_edit(
    expectation: EditExpectation, trace: bytes, original: bytes, edited: bytes, *, observation: float,
) -> EditReview:
    """Evaluate a measurement against the committed evidence and threshold."""
    if not isinstance(expectation, EditExpectation):
        raise ValueError("invalid expectation")
    if (index_trace(trace).trace_sha256 != expectation.trace_sha256
            or _sha(original) != expectation.original_sha256
            or _sha(edited) != expectation.edited_sha256):
        raise ValueError("evidence or edit differs from expectation")
    minimum = _number(expectation.minimum)
    measured = _number(observation)
    return EditReview(expectation, measured, measured >= minimum)
