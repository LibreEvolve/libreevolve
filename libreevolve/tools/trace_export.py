"""Offline, privacy-preserving projection of saved histories to JSONL.

This is a LibreEvolve-specific format, not an external compatibility claim.
No filesystem output is created by these functions.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from difflib import SequenceMatcher
from graphlib import CycleError, TopologicalSorter
from io import StringIO
import json
import math
from pathlib import Path

from libreevolve.core.database import (
    DUPLICATE_WORK_LINEAGE_METADATA_KEY, DUPLICATE_WORK_LINEAGE_SCHEMA,
)
from libreevolve.core.jsonl import strict_json_loads_object
from libreevolve.core.mutation_operators import (
    CROSSOVER_DECISION_METADATA_KEY, CROSSOVER_DECISION_SCHEMA, CrossoverError,
    MUTATION_KIND_CROSSOVER, MUTATION_KIND_POINT, SECONDARY_PARENT_ROLE,
    secondary_parent_ids_from_record, validate_secondary_parent_ids,
)
from libreevolve.core.prompt import CROSSOVER_PROMPT_CONTEXT_SCHEMA
from libreevolve.core.prompt_context_snapshot import (
    PROGRAM_ROLE_INSPIRATION, PROGRAM_ROLE_PARENT, PROGRAM_ROLE_SEMANTIC_DELTA,
    PROMPT_CONTEXT_SNAPSHOT_SCHEMA,
)
from libreevolve.core.proposal_lineage import (
    build_proposal_lineage, CallLineage, lineage_from_history_record, LINEAGE_SOURCE_RECORDED,
    ProposalLineage,
)
from libreevolve.core.semantic_delta import SEMANTIC_DELTA_CONTEXT_SCHEMA
from libreevolve.tools.evotrace import _row_island, _row_sources, analyze_history_rows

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
    if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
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


def _record(value: object, schema: str | None = None) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or (schema is not None and value.get("schema") != schema):
        return {}
    return value


def _check_attempt(
    metadata: Mapping[str, object], lineage: ProposalLineage, ancestors: tuple[str, ...],
    cache_source: str | None, parents: Mapping[str, str | None],
) -> Mapping[str, object]:
    # Only the attempt describes this proposal. The cached evaluation can be
    # from another branch or even another run.
    duplicate = _record(metadata.get(DUPLICATE_WORK_LINEAGE_METADATA_KEY),
                        DUPLICATE_WORK_LINEAGE_SCHEMA)
    attempt = duplicate.get("attempt", {})
    if not isinstance(attempt, Mapping):
        raise TraceExportError("invalid duplicate work attempt")
    if "program_id" in attempt and attempt["program_id"] != lineage.program_id:
        raise TraceExportError("attempt identity disagrees with history")
    if "parent_id" in attempt and attempt["parent_id"] != lineage.parent_id:
        raise TraceExportError("attempt parent disagrees with history")
    if "lineage" in attempt:
        chain = attempt["lineage"]
        if not isinstance(chain, (list, tuple)) or tuple(chain) != ancestors:
            raise TraceExportError("attempt ancestry disagrees with history graph")
    generation = attempt.get("generation", lineage.generation)
    if (isinstance(generation, bool) or not isinstance(generation, int)
            or generation != lineage.generation):
        raise TraceExportError("attempt generation disagrees with history")
    _check_identity_field("prompt_program_id",
                          _record(metadata.get("proposal_lineage")).get("prompt_program_id"),
                          metadata.get("prompt_program_id"), attempt.get("prompt_program_id"))
    _check_backend(attempt.get("backend_idx"))
    if cache_source is not None:
        original = _record(duplicate.get("original_evaluation"))
        if "parent_id" in original and original["parent_id"] != parents[cache_source]:
            raise TraceExportError("cache source parent disagrees with history")
        chain = []
        cursor = parents[cache_source]
        while cursor is not None:
            chain.append(cursor)
            cursor = parents[cursor]
        if original.get("lineage") is not None and original["lineage"] != list(reversed(chain)):
            raise TraceExportError("cache source ancestry disagrees with history")
    return attempt


def _check_cache_source(
    metadata: Mapping[str, object], lineage: ProposalLineage, lineages: Mapping[str, ProposalLineage],
) -> str | None:
    """Validate shared cache evidence and return only a local dependency."""
    duplicate = _record(metadata.get(DUPLICATE_WORK_LINEAGE_METADATA_KEY),
                        DUPLICATE_WORK_LINEAGE_SCHEMA)
    attempt = _record(duplicate.get("attempt"))
    cache = _record(metadata.get("evaluation_cache"))
    original = _record(duplicate.get("original_evaluation"))
    _check_identity_field("cache source program", cache.get("source_program_id"), original.get("program_id"))
    _check_identity_field("cache source run", cache.get("source_run_id"), original.get("run_id"))
    _check_identity_field("workspace_sha256", cache.get("workspace_sha256"), attempt.get("workspace_sha256"))
    _check_identity_field("original workspace_sha256", original.get("workspace_sha256"),
                          cache.get("stored_workspace_sha256", cache.get("workspace_sha256")))
    generations = [value for value in (cache.get("source_generation"), original.get("generation"))
                   if value is not None]
    if any(isinstance(g, bool) or not isinstance(g, int) or g < 0 for g in generations):
        raise TraceExportError("invalid cache source generation")
    if len(set(generations)) > 1:
        raise TraceExportError("conflicting cache source generations")
    source = original.get("program_id") or cache.get("source_program_id")
    source_run = original.get("run_id") or cache.get("source_run_id")
    attempt_run = attempt.get("run_id")
    resolved = original.get("lineage_status") == "resolved_from_run_history"
    same_run = source_run is not None and source_run == attempt_run
    if not resolved and not (same_run and source in lineages):
        return None
    if source_run is not None and attempt_run is not None and not same_run:
        raise TraceExportError("resolved cache source is external")
    if not isinstance(source, str) or source not in lineages:
        raise TraceExportError("missing resolved cache source")
    if source == lineage.program_id:
        raise TraceExportError("attempt reuses its own evaluation")
    generation = lineages[source].generation
    if generation > lineage.generation:
        raise TraceExportError("cache source generation exceeds attempt generation")
    if generations and generations[0] != generation:
        raise TraceExportError("cache source generation disagrees with history")
    return source


def _check_identity_field(field: str, *values: object) -> None:
    supplied = [value for value in values if value is not None]
    if any(not isinstance(value, str) or not value for value in supplied):
        raise TraceExportError(f"invalid {field}")
    if len(set(supplied)) > 1:
        raise TraceExportError(f"conflicting {field}")


def _secondary_parents(
    row: Mapping[str, object], lineage: ProposalLineage, lineages: Mapping[str, ProposalLineage],
    role_ids: set[str],
) -> tuple[str, ...]:
    metadata = _record(row.get("metadata"))
    diagnostics = _record(metadata.get("prompt_diagnostics"))
    context = _record(diagnostics.get("crossover_context"), CROSSOVER_PROMPT_CONTEXT_SCHEMA)
    decision = _record(metadata.get(CROSSOVER_DECISION_METADATA_KEY), CROSSOVER_DECISION_SCHEMA)
    for source in (context, decision):
        if "primary_parent_id" in source and source["primary_parent_id"] != lineage.parent_id:
            raise TraceExportError("crossover primary parent disagrees with history")

    # A v1 crossover names one partner. The list can also occur on its own.
    kind = decision.get("kind")
    fallback = kind == MUTATION_KIND_POINT or decision.get("fallback_reason") is not None
    partner = decision.get("partner")
    if partner is not None and not isinstance(partner, Mapping):
        raise TraceExportError("invalid secondary parent record")
    try:
        parents = secondary_parent_ids_from_record(row)
        for source, key in ((context, "secondary_parent_id"), (decision, "secondary_parent_id"),
                            (_record(partner), "program_id")):
            if key not in source or (source is decision and fallback and source[key] is None):
                continue
            named = validate_secondary_parent_ids(
                [source[key]], program_id=lineage.program_id, parent_id=lineage.parent_id)
            if parents and named != parents:
                raise TraceExportError("conflicting crossover secondary parents")
            parents = named
        if role_ids and not parents:
            parents = validate_secondary_parent_ids(
                sorted(role_ids), program_id=lineage.program_id, parent_id=lineage.parent_id)
        if role_ids.difference(parents):
            raise TraceExportError("conflicting secondary parent role")
    except CrossoverError as exc:
        raise TraceExportError("invalid crossover secondary parent") from exc
    if kind == MUTATION_KIND_CROSSOVER and len(parents) != 1:
        raise TraceExportError("crossover must have one secondary parent")
    if parents and (lineage.parent_id is None or fallback):
        raise TraceExportError("unexpected secondary parent")
    for pid in parents:
        if pid not in lineages:
            raise TraceExportError("missing secondary parent")
        if lineages[pid].generation > lineage.generation:
            raise TraceExportError("secondary parent generation exceeds child generation")
    return parents


def _prompt_dependencies(
    row: Mapping[str, object], lineage: ProposalLineage, lineages: Mapping[str, ProposalLineage],
) -> set[str]:
    metadata = _record(row.get("metadata"))
    diagnostics = _record(metadata.get("prompt_diagnostics"))
    selection = _record(metadata.get("inspiration_selection"))
    diversity = [_record(value, "libreevolve.metric_diverse_inspiration.v1") for value in (
        selection.get("metric_diversity"), diagnostics.get("metric_diverse_inspiration"))]

    provenance = _record(diagnostics.get("inspiration_provenance"),
                         "libreevolve.inspiration_role_provenance.v1")

    # Per-call request digests have a different scope from the rendered prompt.
    stored = _record(metadata.get("proposal_lineage"))
    _check_identity_field("inspiration_strategy", stored.get("inspiration_strategy"),
                          selection.get("strategy"), provenance.get("selection_strategy"),
                          *(source.get("selection_strategy") for source in diversity))
    _check_identity_field("prompt_sha256", stored.get("prompt_sha256"),
                          diagnostics.get("prompt_sha256"),
                          _record(metadata.get("prompt_retention")).get("sha256"),
                          *(source.get("prompt_sha256") for source in diversity))

    references: set[str] = set()
    secondary_roles: set[str] = set()

    def check_reference(pid: object, kind: str) -> str:
        if not isinstance(pid, str) or pid == lineage.program_id or pid not in lineages:
            raise TraceExportError(f"invalid {kind} reference")
        if lineages[pid].generation > lineage.generation:
            raise TraceExportError(f"{kind} generation exceeds proposal generation")
        references.add(pid)
        return pid

    def check_inspiration(value: object, role: object = None) -> str:
        pid = check_reference(value, "inspiration")
        if role == SECONDARY_PARENT_ROLE:
            secondary_roles.add(pid)
        return pid

    # Only full selections preserve the sample order. Visibility can be partial.
    selected = None
    for source in (selection, *diversity):
        if "selected_program_ids" not in source:
            continue
        ids = source["selected_program_ids"]
        if not isinstance(ids, list):
            raise TraceExportError("invalid inspiration ids")
        ordered = tuple(check_inspiration(pid) for pid in ids)
        if selected is not None and selected != ordered:
            raise TraceExportError("conflicting inspiration selections")
        selected = ordered

    if lineage.source == LINEAGE_SOURCE_RECORDED and isinstance(stored.get("inspirations"), list):
        if selected is not None and selected != lineage.inspiration_ids:
            raise TraceExportError("conflicting inspiration selections")
        # Snapshot-only histories also serialize an empty list without a full selection.
        if selected is None and lineage.inspiration_ids:
            selected = lineage.inspiration_ids

    delta = _record(diagnostics.get("semantic_delta_context"), SEMANTIC_DELTA_CONTEXT_SCHEMA)
    children = delta.get("rendered_child_ids", [])
    if not isinstance(children, list):
        raise TraceExportError("invalid semantic delta child ids")
    for child in children:
        check_reference(child, "semantic delta child")

    # The snapshot may be truncated or be the only evidence of an inspiration.
    snapshot = _record(diagnostics.get("prompt_context_snapshot"), PROMPT_CONTEXT_SNAPSHOT_SCHEMA)
    programs = snapshot.get("programs", [])
    if not isinstance(programs, list):
        raise TraceExportError("invalid prompt_context_snapshot programs")
    rendered: dict[str, bool] = {}
    for entry in programs:
        if not isinstance(entry, Mapping):
            raise TraceExportError("invalid prompt_context_snapshot program")
        if entry.get("role") == PROGRAM_ROLE_SEMANTIC_DELTA:
            child = check_reference(entry.get("program_id"), "semantic delta child")
            if "rendered_child_ids" in delta and "visible_index" in entry:
                index = entry["visible_index"]
                if (isinstance(index, bool) or not isinstance(index, int) or index < 0
                        or index >= len(children) or children[index] != child):
                    raise TraceExportError("semantic delta snapshot disagrees with context")
            continue
        if "program_id" not in entry:
            continue
        if entry.get("role") == PROGRAM_ROLE_PARENT and entry["program_id"] != lineage.parent_id:
            raise TraceExportError("parent in prompt_context_snapshot disagrees with history")
        if entry.get("role") == PROGRAM_ROLE_INSPIRATION:
            pid = check_inspiration(entry["program_id"])
            if selected is not None and pid not in selected:
                raise TraceExportError("snapshot inspiration outside selection")
            included = entry.get("included")
            if isinstance(included, bool):
                rendered[pid] = included or rendered.get(pid, False)

    for order, inspiration in enumerate(lineage.inspirations):
        if inspiration.order != order:
            raise TraceExportError("invalid inspiration order")
        pid = check_inspiration(inspiration.program_id, inspiration.role)
        if (pid in rendered and inspiration.prompt_visible is not None
                and inspiration.prompt_visible != rendered[pid]):
            raise TraceExportError("inspiration visibility disagrees with prompt snapshot")

    selected_ids = set(selected) if selected is not None else None
    visible_ids = None
    for source in diversity:
        if "visible_program_ids" not in source:
            continue
        visible = source["visible_program_ids"]
        if not isinstance(visible, list):
            raise TraceExportError("invalid inspiration ids")
        visible_set = {check_inspiration(pid) for pid in visible}
        if selected_ids is not None and not visible_set <= selected_ids:
            raise TraceExportError("visible inspiration outside selection")
        if visible_ids is not None and visible_ids != visible_set:
            raise TraceExportError("conflicting visible inspirations")
        visible_ids = visible_set

    # The loop retains sampler roles from before filtering. Its list of
    # excluded IDs is capped at 20, so it may only describe part of the pool.
    filtered = selection.get("inspiration_filter_filtered_program_ids", [])
    filtered_count = selection.get("inspiration_filter_filtered_count", 0)
    if not isinstance(filtered, list):
        raise TraceExportError("invalid filtered inspiration ids")
    filtered_ids = {check_inspiration(pid) for pid in filtered}
    truncated = type(filtered_count) is int and filtered_count > len(filtered) == 20

    def check_records(entries: object, *, metric: bool = False, sampler: bool = False) -> None:
        if not isinstance(entries, list):
            raise TraceExportError("invalid inspiration records")
        for entry in entries:
            if not isinstance(entry, Mapping):
                raise TraceExportError("invalid inspiration record")
            if not metric and "program_id" not in entry:
                continue
            pid = check_inspiration(entry.get("program_id"), entry.get("role"))
            if not metric:
                if sampler and (pid in filtered_ids or truncated):
                    continue
                if selected_ids is not None and pid not in selected_ids:
                    raise TraceExportError("inspiration role outside selection")
                continue
            allowed = visible_ids if visible_ids is not None else selected_ids
            if allowed is not None and pid not in allowed:
                raise TraceExportError("metric record outside visible inspirations")
            if "generation" in entry:
                generation = entry["generation"]
                if (isinstance(generation, bool) or not isinstance(generation, int)
                        or generation < 0 or generation != lineages[pid].generation):
                    raise TraceExportError("inspiration generation disagrees with history")

    check_records(selection.get("selected_inspiration_roles", []), sampler=True)
    check_records(provenance.get("selected_inspiration_roles", []))
    for source in (selection, *diversity):
        targets = source.get("target_metrics", [])
        if not isinstance(targets, list):
            raise TraceExportError("invalid target metrics")
        for target in targets:
            if not isinstance(target, Mapping):
                raise TraceExportError("invalid target metric")
            if "program_id" in target:
                check_reference(target["program_id"], "metric leader")
    for source in diversity:
        check_records(source.get("records", []), metric=True)
    references.update(_secondary_parents(row, lineage, lineages, secondary_roles))
    return references


def _validated_lineage(
    row: Mapping[str, object], pid: str, parent: str | None,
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
    for field, key in (("parent_selection", "selected_program_id"),
                       ("causal_reward_baseline", "parent_id")):
        evidence = metadata.get(field)
        if evidence is None:
            continue
        if not isinstance(evidence, Mapping):
            raise TraceExportError(f"invalid parent evidence in {field}")
        if key in evidence and evidence[key] != parent:
            raise TraceExportError(f"parent in {field} disagrees with history")
    _check_calls(metadata.get("llm_calls"), "id")
    selection = metadata.get("inspiration_selection")
    if selection is not None and not isinstance(selection, Mapping):
        raise TraceExportError("invalid inspiration selection")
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
        _check_identity_field("parent_selection_strategy", stored.get("parent_selection_strategy"),
                              _record(metadata.get("parent_selection")).get("strategy"))
        _check_calls(stored.get("calls"), "call_id")
    _check_identity_field("seed_digest", _record(stored).get("seed_digest"),
                          _record(metadata.get("seed_validation")).get("pinned_workspace_sha256"))
    try:
        lineage = lineage_from_history_record(row)
    except (ValueError, TypeError) as exc:
        raise TraceExportError("invalid proposal lineage") from exc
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
        try:
            derived = ProposalLineage.from_record(build_proposal_lineage(
                program_id=pid, generation=lineage.generation, parent_id=parent,
                lineage=[], metadata=metadata))
        except (ValueError, TypeError) as exc:
            raise TraceExportError("invalid history call attribution") from exc
        def compare_templates(left: Mapping[str, object], right: Mapping[str, object]) -> None:
            for key in left.keys() & right.keys():
                a, b = left[key], right[key]
                if isinstance(a, Mapping) and isinstance(b, Mapping):
                    compare_templates(a, b)
                elif a is not None and b is not None and a != b:
                    raise TraceExportError("conflicting template selection")
        compare_templates(_record(lineage.template_selection), _record(derived.template_selection))
        if "llm_calls" in metadata and (lineage.calls != derived.calls or lineage.llm_call_ids != derived.llm_call_ids):
            raise TraceExportError("proposal lineage calls disagree with history")

    return lineage


def _check_backends(
    metadata: Mapping[str, object], attempt: Mapping[str, object],
    lineage: ProposalLineage, producer_backends: dict[str, int],
) -> None:
    backend = metadata.get("backend_idx")
    _check_backend(backend)
    reward = metadata.get("backend_reward")
    if reward is not None and not isinstance(reward, Mapping):
        raise TraceExportError("invalid backend reward")
    reward_backend = _record(reward).get("backend_idx")
    _check_backend(reward_backend)
    _check_backend(lineage.backend_idx)
    producer = next((call for call in reversed(lineage.calls)
                     if call.role in (None, "mutation")), None)
    indices = {backend, reward_backend, lineage.backend_idx, attempt.get("backend_idx")}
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


def _check_graph(
    by_id: Mapping[str, Mapping[str, object]], lineages: Mapping[str, ProposalLineage],
) -> dict[str, str]:
    # EvoTrace sees primary parents and sampled lineage. Check all additional
    # links together with those edges before walking any ancestry chain.
    graph = TopologicalSorter()
    cache_sources = {}
    for pid, row in by_id.items():
        lineage = lineages[pid]
        parent = lineage.parent_id
        metadata = _record(row.get("metadata"))
        if parent is not None and parent not in by_id:
            raise TraceExportError("missing parent")
        for candidate_type in (lineage.candidate_type, metadata.get("candidate_type")):
            if parent is None and candidate_type not in (None, "seed"):
                raise TraceExportError("non-seed program has no parent")
            if parent is not None and candidate_type == "seed":
                raise TraceExportError("seed program has a parent")
        if parent is not None and lineage.generation < lineages[parent].generation:
            raise TraceExportError("parent generation exceeds child generation")
        dependencies = _prompt_dependencies(row, lineage, lineages)
        if parent is not None:
            dependencies.add(parent)
        source = _check_cache_source(metadata, lineage, lineages)
        if source is not None:
            dependencies.add(source)
            cache_sources[pid] = source
        graph.add(pid, *dependencies)
    try:
        graph.prepare()
    except CycleError:
        raise TraceExportError("lineage cycle") from None
    return cache_sources


def export_history_jsonl(rows: Sequence[Mapping[str, object]]) -> str:
    """Validate the full parent graph, then return a deterministic JSONL string."""
    by_id: dict[str, Mapping[str, object]] = {}
    parents: dict[str, str | None] = {}
    lineages: dict[str, ProposalLineage] = {}
    calls_by_id: dict[str, CallLineage] = {}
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
        lineage = _validated_lineage(row, pid, parent)
        for call in lineage.calls:
            if call.call_id is None:
                continue
            if calls_by_id.setdefault(call.call_id, call) != call:
                raise TraceExportError("conflicting records for shared LLM call id")
        by_id[pid] = row
        parents[pid] = parent
        lineages[pid] = lineage

    cache_sources = _check_graph(by_id, lineages)
    roots: dict[str, str] = {}
    producer_backends: dict[str, int] = {}
    for pid, row in by_id.items():
        lineage = lineages[pid]
        metadata = _record(row.get("metadata"))
        chain = []
        cursor = parents[pid]
        while cursor is not None:
            chain.append(cursor)
            cursor = parents[cursor]
        expected = tuple(reversed(chain))
        attempt = _check_attempt(metadata, lineage, expected, cache_sources.get(pid), parents)
        _check_backends(metadata, attempt, lineage, producer_backends)
        roots[pid] = expected[0] if expected else pid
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
        old = StringIO(parent.get(path, ""), newline="\n").readlines()
        new = StringIO(child.get(path, ""), newline="\n").readlines()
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
        with (Path(run_dir) / "history.jsonl").open(encoding="utf-8") as stream:
            rows = [strict_json_loads_object(line) for line in stream if line.strip()]
    except (ValueError, OSError) as exc:
        raise TraceExportError("cannot read history") from exc
    return export_history_jsonl(rows)
