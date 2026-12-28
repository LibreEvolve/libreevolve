"""Offline, privacy-preserving projection of saved histories to JSONL.

This is a LibreEvolve-specific format, not an external compatibility claim.
No filesystem output is created by these functions.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from difflib import SequenceMatcher
import json
import math
from pathlib import Path

from libreevolve.core.prompt_context_snapshot import (
    PROGRAM_ROLE_PARENT, PROMPT_CONTEXT_SNAPSHOT_SCHEMA,
)
from libreevolve.core.proposal_lineage import (
    build_proposal_lineage, CallLineage, lineage_from_history_record, ProposalLineage,
)
from libreevolve.tools.evotrace import _read_jsonl, _row_island, _row_sources, analyze_history_rows

TRACE_SCHEMA = "libreevolve.trace_projection.v1"
# Only exact public model names may cross the boundary; arbitrary metadata cannot.
_PUBLIC_MODELS = frozenset({"gpt-5.6-luna"})


class TraceExportError(ValueError):
    """A history cannot be projected without losing graph integrity."""


def _number(value: object) -> int | float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    return None


def _check_backend(value: object) -> None:
    if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
        raise TraceExportError("invalid backend index")


def _check_calls(calls: object, id_key: str) -> None:
    if calls is None:
        return
    if not isinstance(calls, list):
        raise TraceExportError("invalid LLM calls")
    for call in calls:
        if not isinstance(call, Mapping):
            raise TraceExportError("invalid LLM call")
        call_id = call.get(id_key)
        if call_id is not None and (not isinstance(call_id, str) or not call_id):
            raise TraceExportError("invalid LLM call id")
        role = call.get("role")
        if role is not None and not isinstance(role, str):
            raise TraceExportError("invalid LLM call role")
        _check_backend(call.get("backend_idx"))


def _check_snapshot_parent(diagnostics: object, parent: str | None) -> None:
    if not isinstance(diagnostics, Mapping):
        return
    snapshot = diagnostics.get("prompt_context_snapshot")
    if not isinstance(snapshot, Mapping) or snapshot.get("schema") != PROMPT_CONTEXT_SNAPSHOT_SCHEMA:
        return
    programs = snapshot.get("programs", [])
    if not isinstance(programs, list):
        raise TraceExportError("invalid prompt_context_snapshot programs")
    for entry in programs:
        if not isinstance(entry, Mapping):
            raise TraceExportError("invalid prompt_context_snapshot program")
        if (entry.get("role") == PROGRAM_ROLE_PARENT and "program_id" in entry
                and entry["program_id"] != parent):
            raise TraceExportError("parent in prompt_context_snapshot disagrees with history")


def _validated_lineage(
    row: Mapping[str, object], pid: str, parent: str | None,
    producer_backends: dict[str, int],
) -> ProposalLineage:
    # The legacy reader defaults or discards malformed evidence during parsing.
    generation = row.get("generation", 0)
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
        raise TraceExportError("invalid history generation")
    metadata = row.get("metadata")
    if metadata is None:
        metadata = {}
    if not isinstance(metadata, Mapping):
        raise TraceExportError("invalid history metadata")
    admission = metadata.get("archive_admission")
    if admission is not None:
        if not isinstance(admission, Mapping):
            raise TraceExportError("invalid archive_admission")
        if "program_id" in admission and admission["program_id"] != pid:
            raise TraceExportError("archive_admission identity disagrees with history")
    _check_snapshot_parent(metadata.get("prompt_diagnostics"), parent)
    for field, key in (("parent_selection", "selected_program_id"),
                       ("causal_reward_baseline", "parent_id")):
        evidence = metadata.get(field)
        if evidence is None:
            continue
        if not isinstance(evidence, Mapping):
            raise TraceExportError(f"invalid parent evidence in {field}")
        if key in evidence and evidence[key] != parent:
            raise TraceExportError(f"parent in {field} disagrees with history")
    backend = metadata.get("backend_idx")
    _check_backend(backend)
    _check_calls(metadata.get("llm_calls"), "id")
    selection = metadata.get("inspiration_selection")
    if selection is not None and not isinstance(selection, Mapping):
        raise TraceExportError("invalid inspiration selection")
    selected = selection.get("selected_program_ids") if selection is not None else None
    if selected is not None and (not isinstance(selected, list) or
                                 any(not isinstance(item, str) or not item for item in selected)):
        raise TraceExportError("invalid inspiration ids")
    stored = metadata.get("proposal_lineage")
    if stored is not None:
        if not isinstance(stored, Mapping):
            raise TraceExportError("invalid proposal lineage")
        if stored.get("program_id") != pid:
            raise TraceExportError("proposal lineage identity disagrees with history")
        for key in ("parent_id", "root_seed_id"):
            value = stored.get(key)
            if value is not None and (not isinstance(value, str) or not value):
                raise TraceExportError(f"invalid proposal lineage {key}")
        _check_calls(stored.get("calls"), "call_id")
    try:
        lineage = lineage_from_history_record(row)
    except (ValueError, TypeError) as exc:
        raise TraceExportError("invalid proposal lineage") from exc
    if selected is not None and tuple(selected) != lineage.inspiration_ids:
        raise TraceExportError("proposal lineage inspirations disagree with history")
    if lineage.parent_id != parent:
        raise TraceExportError("proposal lineage parent disagrees with history")
    if "generation" in row and lineage.generation != generation:
        raise TraceExportError("proposal lineage generation disagrees with history")

    call_ids = tuple(call.call_id for call in lineage.calls if call.call_id is not None)
    if (len(call_ids) != len(set(call_ids)) or
            len(lineage.llm_call_ids) != len(set(lineage.llm_call_ids))):
        raise TraceExportError("duplicate LLM call id")
    if stored is not None:
        if "llm_call_ids" in stored and lineage.llm_call_ids != call_ids:
            raise TraceExportError("proposal lineage calls disagree with call ids")
        if "llm_calls" in metadata:
            try:
                derived = ProposalLineage.from_record(build_proposal_lineage(
                    program_id=pid, generation=lineage.generation, parent_id=parent,
                    lineage=[], metadata=metadata))
            except (ValueError, TypeError) as exc:
                raise TraceExportError("invalid history call attribution") from exc
            if lineage.calls != derived.calls or lineage.llm_call_ids != derived.llm_call_ids:
                raise TraceExportError("proposal lineage calls disagree with history")

    producer = next((call for call in reversed(lineage.calls)
                     if call.role in (None, "mutation")), None)
    indices = {backend, lineage.backend_idx}
    if producer is not None:
        indices.add(producer.backend_idx)
    # A shared producing call can lack its own index even when proposals supply one.
    producer_id = producer.call_id if producer is not None else None
    if producer_id is not None:
        indices.add(producer_backends.get(producer_id))
    indices.discard(None)
    if len(indices) > 1:
        raise TraceExportError("conflicting proposal backend indices")
    if producer_id is not None and indices:
        producer_backends[producer_id] = indices.pop()
    return lineage


def export_history_jsonl(rows: Sequence[Mapping[str, object]]) -> str:
    """Validate the full parent graph, then return a deterministic JSONL string."""
    by_id: dict[str, Mapping[str, object]] = {}
    parents: dict[str, str | None] = {}
    lineages = {}
    calls_by_id: dict[str, CallLineage] = {}
    producer_backends: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            raise TraceExportError("history row must be an object")
        pid = row.get("id")
        if not isinstance(pid, str) or not pid:
            raise TraceExportError("missing program identity")
        if pid in by_id:
            raise TraceExportError("duplicate program identity")
        parent = row.get("parent_id")
        if parent is not None and (not isinstance(parent, str) or not parent):
            raise TraceExportError("invalid parent identity")
        lineage = _validated_lineage(row, pid, parent, producer_backends)
        for call in lineage.calls:
            if call.call_id is None:
                continue
            if calls_by_id.setdefault(call.call_id, call) != call:
                raise TraceExportError("conflicting records for shared LLM call id")
        by_id[pid] = row
        parents[pid] = parent
        lineages[pid] = lineage
    roots: dict[str, str] = {}
    for pid in sorted(by_id):
        path: list[str] = []
        visiting: set[str] = set()
        cursor = pid
        while cursor not in roots:
            if cursor in visiting:
                raise TraceExportError("parent cycle")
            if cursor not in by_id:
                raise TraceExportError("missing parent")
            visiting.add(cursor)
            path.append(cursor)
            parent = parents[cursor]
            if parent is None:
                roots[cursor] = cursor
                break
            cursor = parent
        root = roots[cursor]
        roots.update({node: root for node in path})

    for pid, row in by_id.items():
        parent = parents[pid]
        lineage = lineages[pid]
        for order, inspiration in enumerate(lineage.inspirations):
            if inspiration.order != order:
                raise TraceExportError("invalid inspiration order")
            if inspiration.program_id == pid or inspiration.program_id not in by_id:
                raise TraceExportError("invalid inspiration reference")
            if lineages[inspiration.program_id].generation > lineage.generation:
                raise TraceExportError("inspiration generation exceeds proposal generation")
        metadata = row.get("metadata")
        metadata = metadata if isinstance(metadata, Mapping) else {}
        for candidate_type in (lineage.candidate_type, metadata.get("candidate_type")):
            if parent is None and candidate_type not in (None, "seed"):
                raise TraceExportError("non-seed program has no parent")
            if parent is not None and candidate_type == "seed":
                raise TraceExportError("seed program has a parent")
        if parent is not None and lineage.generation < lineages[parent].generation:
            raise TraceExportError("parent generation exceeds child generation")
        chain = []
        cursor = parents[pid]
        while cursor is not None:
            chain.append(cursor)
            cursor = parents[cursor]
        expected = tuple(reversed(chain))
        # Empty ancestry and null roots occur in legacy records with no evidence.
        for ancestors in (lineage.ancestor_ids, row.get("lineage")):
            if ancestors is None:
                continue
            if not isinstance(ancestors, (list, tuple)) or (ancestors and tuple(ancestors) != expected):
                raise TraceExportError("ancestry disagrees with history graph")
        if lineage.root_seed_id is not None and lineage.root_seed_id != roots[pid]:
            raise TraceExportError("root seed disagrees with history graph")

    ids = {pid: f"program-{i:06d}" for i, pid in enumerate(sorted(by_id), 1)}
    sources = {pid: _row_sources(row) for pid, row in by_id.items()}
    paths = sorted({path for files in sources.values() if files for path in files})
    file_ids = {path: f"file-{i:06d}" for i, path in enumerate(paths, 1)}
    metric_names = sorted({name for row in rows for name in _metrics(row)})
    metric_ids = {name: f"metric-{i:06d}" for i, name in enumerate(metric_names, 1)}
    ordered = []
    for pid in sorted(by_id):
        row = by_id[pid]
        fitness = row.get("fitness")
        if isinstance(fitness, int) and not isinstance(fitness, bool):
            try:
                float(fitness)
            except OverflowError:
                # EvoTrace requires finite fitness to preserve evaluation validity.
                # Its outcome and delta are not included in this projection.
                row = {**row, "fitness": 0.0}
        ordered.append(row)
    analysis = analyze_history_rows(ordered)
    if analysis.report["issues"]:
        raise TraceExportError("history cannot be analyzed")
    edges = {edge["program_id"]: edge for edge in analysis.edges}
    records = []
    for pid in sorted(by_id):
        row, parent = by_id[pid], parents[pid]
        edge = edges.get(pid)
        if parent is not None and edge is None:
            raise TraceExportError("history edge cannot be analyzed")
        metadata = row.get("metadata")
        island = _row_island(metadata if isinstance(metadata, Mapping) else {})
        models = sorted({m if m in _PUBLIC_MODELS else "unknown"
                         for m in lineages[pid].models})
        records.append({
            "schema": TRACE_SCHEMA,
            "id": ids[pid], "parent_id": ids[parent] if parent is not None else None,
            "root_id": ids[roots[pid]],
            "generation": lineages[pid].generation,
            "island": int(island) if island != "unassigned" else None,
            "models": models,
            "metrics": [{"id": metric_ids[k], "value": v} for k, v in sorted(_metrics(row).items())],
            "fitness": _number(row.get("fitness")),
            "edit_class": edge["edit_class"] if edge else None,
            "unclassifiable_reason": edge["unclassifiable_reason"] if edge else None,
            "changes": _changes(sources[parent], sources[pid], file_ids) if parent else [],
        })
    return "".join(json.dumps(record, sort_keys=True, ensure_ascii=True, allow_nan=False,
                               separators=(",", ":")) + "\n" for record in records)


def _metrics(row: Mapping[str, object]) -> dict[str, int | float]:
    metrics = row.get("metrics")
    if not isinstance(metrics, Mapping):
        return {}
    result = {}
    for name, value in metrics.items():
        number = _number(value)
        if isinstance(name, str) and number is not None:
            result[name] = number
    return result


def _changes(parent: dict[str, str] | None, child: dict[str, str] | None,
             file_ids: Mapping[str, str]) -> list[dict] | None:
    if parent is None or child is None:
        return None
    changes = []
    for path in sorted(set(parent) | set(child)):
        if parent.get(path) == child.get(path):
            continue
        old = parent.get(path, "").splitlines()
        new = child.get(path, "").splitlines()
        added = deleted = 0
        for tag, i, j, k, end in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
            if tag != "equal":
                deleted += j - i
                added += end - k
        changes.append({"file_id": file_ids[path], "lines_added": added,
                        "lines_deleted": deleted,
                        "kind": "added" if path not in parent else
                                "deleted" if path not in child else "modified"})
    return changes


def export_run_jsonl(run_dir: str | Path) -> str:
    """Read history.jsonl from a run and return its projection without writing it."""
    try:
        rows = list(_read_jsonl(Path(run_dir) / "history.jsonl"))
    except (ValueError, OSError) as exc:
        raise TraceExportError("cannot read history") from exc
    return export_history_jsonl(rows)
