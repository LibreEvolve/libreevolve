"""Read-only incremental snapshots and plain-text rendering for run monitors.

A snapshot reflects independently read artifacts, not an atomic view of a live
run. Island scores are the best observed admitted selection scores, not a
replay of the current archive. No polling, terminal control or CLI lives here.
"""
from __future__ import annotations

import copy
import json
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from libreevolve.core.budget import RunBudget, apply_controller_budget_event


class SnapshotError(ValueError):
    """An artifact could not be read as complete, strict JSON records."""


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate object name")
        result[key] = value
    return result


def _float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("non-finite number")
    return value


def _constant(text: str) -> None:
    raise ValueError("non-finite number")


def _decode(data: bytes, label: str) -> dict[str, Any]:
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_pairs,
                           parse_float=_float, parse_constant=_constant)
        if not isinstance(value, dict):
            raise ValueError("expected object")
        return value
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise SnapshotError(f"Malformed {label}: invalid strict JSON object") from exc


def _number(value: object) -> bool:
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and (not isinstance(value, float) or math.isfinite(value)) and value >= 0)


# Older call records identify the backend by name alone.
_BackendKey = tuple[int, str] | str
_CONTROLLER_BUDGET_EVENTS = "controller_budget_events.jsonl"


@dataclass
class _Stream:
    identity: tuple[int, int] | None = None
    offset: int = 0
    observed_size: int = 0
    anchor: bytes = b""
    lines: int = 0
    history_count: int = 0
    valid_count: int = 0
    island_best: dict[int, float] = field(default_factory=dict)
    backends: dict[_BackendKey, int] = field(default_factory=dict)
    tokens_reported: int | None = None
    calls_without_tokens: int = 0
    budget: RunBudget | None = None


@dataclass
class WatchSnapshot:
    """Budget counters from controller events cover only the current segment.

    Limits are omitted for those counters because a resumed run may have
    consumed budget before the current journal began.
    """
    history_count: int
    valid_count: int
    island_best: dict[int, float]
    backends: dict[_BackendKey, int]
    tokens_reported: int | None
    calls_without_tokens: int
    consumed: dict[str, int | float]
    limits: dict[str, int | float]
    stream_status: dict[str, str]
    budget_source: Literal["manifest", "controller events"] | None = None


class WatchReader:
    """Incrementally read complete lines; incomplete tails are retried on refresh."""

    def __init__(self, run_dir: str | Path):
        self.run_dir = Path(run_dir)
        self._streams = {name: _Stream() for name in
                         ("history.jsonl", "llm_calls.jsonl", "archive_events.jsonl",
                          _CONTROLLER_BUDGET_EVENTS)}

    def snapshot(self) -> WatchSnapshot:
        # Publish offsets and aggregates only after the entire refresh succeeds.
        streams = copy.deepcopy(self._streams)
        status = {}
        manifest_path = self.run_dir / "manifest.json"
        try:
            manifest = _decode(manifest_path.read_bytes(), "manifest.json")
            status["manifest.json"] = "available"
        except FileNotFoundError:
            manifest = {}
            status["manifest.json"] = "missing"
        except OSError as exc:
            raise SnapshotError("Cannot read manifest.json") from exc
        runtime = manifest.get("runtime")
        runtime = runtime if isinstance(runtime, dict) else {}
        consumed = runtime.get("consumed")
        budget_source: Literal["manifest", "controller events"] | None = None
        if isinstance(consumed, dict):
            budget_source = "manifest"
        else:
            consumed = {}
        for name in streams:
            if name == _CONTROLLER_BUDGET_EVENTS and budget_source == "manifest":
                continue
            streams[name], status[name] = self._read_stream(name, streams[name])
        journal = streams[_CONTROLLER_BUDGET_EVENTS]
        if budget_source is None and journal.budget is not None:
            try:
                consumed = journal.budget.consumed_counters()
            except (ValueError, OverflowError) as exc:
                raise SnapshotError(
                    f"Malformed {_CONTROLLER_BUDGET_EVENTS} through line {journal.lines}: "
                    "invalid budget counters"
                ) from exc
            budget_source = "controller events"
        config = manifest.get("config")
        config = config if isinstance(config, dict) else {}
        limits = runtime.get("limits")
        limits = limits if isinstance(limits, dict) else config
        if budget_source == "controller events":
            limits = {}
        history, calls, archive = (streams[name] for name in
                                   ("history.jsonl", "llm_calls.jsonl", "archive_events.jsonl"))
        result = WatchSnapshot(history.history_count, history.valid_count,
                               dict(archive.island_best), dict(calls.backends),
                               calls.tokens_reported, calls.calls_without_tokens,
                               {k: v for k, v in consumed.items() if isinstance(k, str) and _number(v)},
                               {k: v for k, v in limits.items() if isinstance(k, str) and k.startswith("max_") and _number(v)},
                               status, budget_source)
        self._streams = streams
        return result

    def _read_stream(self, name: str, state: _Stream) -> tuple[_Stream, str]:
        try:
            with (self.run_dir / name).open("rb") as stream:
                stat = os.fstat(stream.fileno())
                identity = (stat.st_dev, stat.st_ino)
                if state.identity != identity or stat.st_size < state.observed_size:
                    state = _Stream(identity=identity)
                if state.anchor:
                    stream.seek(state.offset - len(state.anchor))
                    if stream.read(len(state.anchor)) != state.anchor:
                        state = _Stream(identity=identity)
                stream.seek(state.offset)
                while True:
                    line = stream.readline()
                    if not line or not line.endswith(b"\n"):
                        break
                    record = _decode(line, f"{name} line {state.lines + 1}")
                    self._accumulate(name, state, record)
                    state.lines += 1
                    state.offset = stream.tell()
                    state.anchor = (state.anchor + line)[-4096:]
                state.observed_size = stat.st_size
                return state, "available"
        except FileNotFoundError:
            return _Stream(), "missing"
        except OSError as exc:
            raise SnapshotError(f"Cannot read {name}") from exc

    @staticmethod
    def _accumulate(name: str, state: _Stream, row: dict[str, Any]) -> None:
        if name == "history.jsonl":
            state.history_count += 1
            evaluation = row.get("evaluation")
            if isinstance(evaluation, dict) and evaluation.get("is_valid") is True:
                state.valid_count += 1
        elif name == "archive_events.jsonl":
            island, score = row.get("island_id"), row.get("selection_score")
            if (row.get("event_type") == "admission" and row.get("admitted") is True
                    and isinstance(island, int) and not isinstance(island, bool) and island >= 0
                    and isinstance(score, (int, float)) and not isinstance(score, bool)
                    and (not isinstance(score, float) or math.isfinite(score))):
                if island not in state.island_best or score > state.island_best[island]:
                    state.island_best[island] = score
        elif name == _CONTROLLER_BUDGET_EVENTS:
            if state.budget is None:
                # Replay only needs counters. Limits come from the manifest.
                state.budget = RunBudget(
                    max_generations=0,
                    max_evaluations=None,
                    max_evaluator_seconds=None,
                    max_runtime_seconds=None,
                    started_at=0.0,
                    started_at_utc="1970-01-01T00:00:00Z",
                )
            try:
                event = apply_controller_budget_event(state.budget, row)
            except (ValueError, OverflowError) as exc:
                raise SnapshotError(
                    f"Malformed {name} line {state.lines + 1}: invalid controller budget event"
                ) from exc
            if event["sequence"] != state.lines:
                raise SnapshotError(
                    f"Malformed {name} line {state.lines + 1}: expected sequence {state.lines}"
                )
        elif row.get("record_type", "call") == "call":
            backend = row.get("backend_name")
            backend = backend if isinstance(backend, str) and backend else "unknown"
            index = row.get("backend_idx")
            key: _BackendKey = backend
            if isinstance(index, int) and not isinstance(index, bool) and index >= 0:
                key = (index, backend)
            state.backends[key] = state.backends.get(key, 0) + 1
            usage = row.get("usage")
            tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
            if isinstance(tokens, int) and not isinstance(tokens, bool) and tokens >= 0:
                state.tokens_reported = (state.tokens_reported or 0) + tokens
            else:
                state.calls_without_tokens += 1


def _safe(value: object, limit: int = 48) -> str:
    text = str(value)
    return "".join(ch if ch.isprintable() and ch not in "\u2028\u2029" else "?"
                   for ch in text[:limit])


def _backend_order(key: _BackendKey) -> tuple[int, str]:
    return key if isinstance(key, tuple) else (-1, key)


def render_snapshot(snapshot: WatchSnapshot) -> str:
    """Render bounded fields as plain text, without terminal control sequences."""
    lines = ["Run snapshot (independent artifact reads)",
             f"History: {snapshot.valid_count} valid / {snapshot.history_count} recorded",
             "Island best observed admitted selection score:"]
    for island, score in sorted(snapshot.island_best.items())[:20]:
        lines.append(f"  {_safe(island)}: {_safe(score)}")
    if len(snapshot.island_best) > 20:
        lines.append("  ...")
    lines.append("Backend selections (call records):")
    for key in sorted(snapshot.backends, key=_backend_order)[:20]:
        if isinstance(key, tuple):
            index, name = key
            label = f"[{_safe(index)}] {_safe(name)}"
        else:
            label = _safe(key)
        lines.append(f"  {label}: {_safe(snapshot.backends[key])}")
    if len(snapshot.backends) > 20:
        lines.append("  ...")
    tokens = "unknown" if snapshot.tokens_reported is None else _safe(snapshot.tokens_reported)
    lines.append(f"Reported tokens: {tokens}; calls with unknown tokens: {snapshot.calls_without_tokens}")
    controller_events = snapshot.budget_source == "controller events"
    source = "controller events; current segment only" if controller_events else "recorded"
    lines.append(f"Budget consumed ({source}):")
    if not snapshot.consumed:
        lines.append("  unknown")
    for key, value in sorted(snapshot.consumed.items())[:20]:
        limit_key = "max_generations" if key == "generations_completed" else "max_" + key
        maximum = snapshot.limits.get(limit_key)
        if controller_events:
            lines.append(f"  {_safe(key)}: {_safe(value)}")
        else:
            lines.append(f"  {_safe(key)}: {_safe(value)} / {_safe(maximum) if maximum is not None else 'unknown'}")
    if controller_events:
        lines.append("  runtime_seconds: unknown")
    lines.append("Streams: " + ", ".join(f"{_safe(k)}={_safe(v)}" for k, v in snapshot.stream_status.items()))
    return "\n".join(lines)
