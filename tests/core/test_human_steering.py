"""Offline contract for generation-boundary steering snapshots."""

import hashlib
import io
import json
import sys
from collections import UserString

import pytest

from libreevolve.core.human_steering import (
    MAX_HINT_CHARS,
    MAX_STEERING_BYTES,
    SteeringStatus,
    read_steering,
)
from libreevolve.core.prompt_guards import HoldoutLeakGuard


GUARD = HoldoutLeakGuard.from_partition(None, ["secret-case-label"])


def read(path, previous=None, *, generation=4, known=("a", "b"), guard=GUARD):
    return read_steering(path, generation=generation, known_lineages=known,
                         timestamp="2026-01-01T00:00:00Z", guard=guard,
                         previous=previous)


def write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def test_absent_and_partial_file_preserve_previous(tmp_path):
    path = tmp_path / "steering.json"
    assert read(path).status is SteeringStatus.ABSENT
    write(path, {"hint": "try a smaller search", "pin": ["a"]})
    accepted = read(path).decision
    path.write_text('{"hint": "partial', encoding="utf-8")
    result = read(path, accepted)
    assert result.status is SteeringStatus.REJECTED
    assert result.decision is accepted
    path.unlink()
    assert read(path, accepted).decision is accepted


def test_replacement_repeat_and_provenance(tmp_path):
    path = tmp_path / "steering.json"
    write(path, {"hint": "try a smaller search", "pin": ["a"]})
    first = read(path)
    assert first.status is SteeringStatus.ACCEPTED
    assert first.decision.digest == hashlib.sha256(path.read_bytes()).hexdigest()
    assert first.decision.timestamp == "2026-01-01T00:00:00Z"
    assert first.decision.generation == 4
    repeated = read(path, first.decision, generation=5)
    assert repeated.status is SteeringStatus.UNCHANGED
    assert repeated.decision is first.decision
    write(path, {"hint": "explore alternatives", "ban": ["b"]})
    second = read(path, first.decision, generation=6)
    assert second.status is SteeringStatus.ACCEPTED
    assert second.decision.hint == "explore alternatives"
    assert second.decision.pin == () and second.decision.ban == ("b",)
    assert second.decision.generation == 6
    assert second.decision.digest != first.decision.digest


@pytest.mark.parametrize("raw", [
    '{"hint":"safe", "hint":"other"}',
    '{"hint":"safe", "unknown":true}',
    '{"hint":"safe", "pin":["a"], "ban":["a"]}',
    '{"pin":["missing"]}',
    '{"ban":["a", "a"]}',
    '{"pin":"a"}',
    '{"hint":42}',
    '{"hint":""}',
    '{"hint":"secret-case-label"}',
    '{"hint":"held_out_score"}',
    '{"hint":"' + 'x' * (MAX_HINT_CHARS + 1) + '"}',
    '[]',
    '{"hint": NaN}',
    '{"hint": "\\ud800"}',
])
def test_invalid_documents_are_atomic_and_diagnostics_are_redacted(tmp_path, raw):
    path = tmp_path / "steering.json"
    write(path, {"hint": "prior hint", "pin": ["a"]})
    previous = read(path).decision
    path.write_text(raw, encoding="utf-8")
    result = read(path, previous)
    assert result.status is SteeringStatus.REJECTED
    assert result.decision is previous
    assert raw not in repr(result)
    assert "secret-case-label" not in repr(result)
    assert "prior hint" not in repr(result)


def test_size_io_errors_and_context_revalidation(tmp_path):
    path = tmp_path / "steering.json"
    write(path, {"pin": ["a"]})
    previous = read(path).decision
    assert read(path, previous, known=("b",)).status is SteeringStatus.REJECTED
    path.write_bytes(b"x" * (MAX_STEERING_BYTES + 1))
    assert read(path, previous).decision is previous
    path.unlink()
    path.mkdir()
    assert read(path, previous).status is SteeringStatus.REJECTED
    assert read(path, previous).decision is previous


def test_lineages_are_materialized_only_after_bounded_read(tmp_path, monkeypatch):
    class CountingCollection:
        def __init__(self, values):
            self.values = values
            self.iterations = 0

        def __iter__(self):
            self.iterations += 1
            return iter(self.values)

        def __len__(self):
            return len(self.values)

    path = tmp_path / "steering.json"
    write(path, {"hint": "accepted", "pin": ["a"]})
    previous = read(path).decision

    missing = tmp_path / "missing.json"
    known = CountingCollection(["a", "b"])
    for _ in range(60):
        result = read(missing, previous, known=known)
        assert result.status is SteeringStatus.ABSENT
        assert result.decision is previous
    assert known.iterations == 0

    def read_error(*args, **kwargs):
        raise OSError("unavailable")

    monkeypatch.setattr("builtins.open", read_error)
    failed = read(path, previous, known=known)
    assert failed.status is SteeringStatus.REJECTED
    assert failed.decision is previous
    assert known.iterations == 0

    monkeypatch.undo()
    path.write_bytes(b"x" * (MAX_STEERING_BYTES + 1))
    oversized = read(path, previous, known=known)
    assert oversized.status is SteeringStatus.REJECTED
    assert oversized.decision is previous
    assert known.iterations == 0

    write(path, {"pin": ["a"], "ban": ["b"]})
    accepted = read(path, previous, known=known)
    assert accepted.status is SteeringStatus.ACCEPTED
    assert accepted.decision.pin == ("a",)
    assert accepted.decision.ban == ("b",)
    assert known.iterations == 1

    missing_b = CountingCollection(["a"])
    rejected = read(path, previous, known=missing_b)
    assert rejected.status is SteeringStatus.REJECTED
    assert rejected.decision is previous
    assert missing_b.iterations == 1


def test_prompt_guard_is_rechecked_for_unchanged_bytes(tmp_path):
    path = tmp_path / "steering.json"
    write(path, {"hint": "secret-case-label"})
    accepted = read(path, guard=HoldoutLeakGuard()).decision
    assert read(path, accepted).status is SteeringStatus.REJECTED


@pytest.mark.parametrize("directive", ["pin", "ban"])
@pytest.mark.parametrize("known", ["lineage-123", UserString("lineage-123")])
def test_bare_string_lineages_rejected_before_open(tmp_path, monkeypatch, directive, known):
    path = tmp_path / "steering.json"
    write(path, {directive: ["123"]})

    def unexpected_open(*args, **kwargs):
        pytest.fail("snapshot must not be opened with invalid lineage collection")

    monkeypatch.setattr("builtins.open", unexpected_open)
    with pytest.raises(TypeError, match="known_lineages"):
        read(path, known=known)


@pytest.mark.parametrize("directive", ["pin", "ban"])
def test_lineage_membership_uses_iterated_ids(tmp_path, directive):
    class SubstringCollection:
        def __iter__(self):
            return iter(["lineage-123"])

        def __len__(self):
            return 1

        def __contains__(self, item):
            return item in "lineage-123"

    path = tmp_path / "steering.json"
    write(path, {directive: ["123"]})
    assert read(path, known=SubstringCollection()).status is SteeringStatus.REJECTED
    write(path, {directive: ["lineage-123"]})
    assert read(path, known=SubstringCollection()).status is SteeringStatus.ACCEPTED


def test_snapshot_change_between_opens_reads_once(tmp_path, monkeypatch):
    snapshots = [b'{"hint":"first", "pin":["a"]}',
                 b'{"hint":"second", "ban":["b"]}']
    opened = []

    def simulated_open(*args, **kwargs):
        opened.append(1)
        return io.BytesIO(snapshots[min(len(opened) - 1, 1)])

    monkeypatch.setattr("builtins.open", simulated_open)
    result = read(tmp_path / "steering.json")
    assert len(opened) == 1
    assert result.status is SteeringStatus.ACCEPTED
    assert result.decision.hint == "first"
    assert result.decision.pin == ("a",)
    assert result.decision.ban == ()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot replace an open file")
def test_atomic_replacement_during_read_keeps_one_snapshot(tmp_path, monkeypatch):
    import builtins

    path = tmp_path / "steering.json"
    replacement = tmp_path / "replacement.json"
    write(path, {"hint": "first", "pin": ["a"]})
    write(replacement, {"hint": "second", "ban": ["b"]})
    real_open = builtins.open

    def replace_after_open(name, *args, **kwargs):
        stream = real_open(name, *args, **kwargs)
        replacement.replace(path)
        return stream

    monkeypatch.setattr(builtins, "open", replace_after_open)
    result = read(path)
    assert result.status is SteeringStatus.ACCEPTED
    assert result.decision.hint == "first"
    assert result.decision.pin == ("a",)
    assert result.decision.ban == ()
