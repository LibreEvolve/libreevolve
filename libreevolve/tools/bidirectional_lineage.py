"""Read-only attribution over validated history and archive replay evidence.

The caller supplies history rows and the *verified* result of archive event
replay. This module does not load files or validate the underlying evidence;
verification requires the replay engine's independently supplied state and
admission-stream commitment. Fitness is maximized. Failed or invalid programs
are excluded from score and elite credit, but remain in the parent graph.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
import math

from libreevolve.core.proposal_lineage import lineage_from_history_record
from libreevolve.population.lineage import PhylogenyGraph, score_key


def analyze_bidirectional_lineage(
    history: Sequence[Mapping[str, object]],
    archive_replay: Mapping[str, object],
    *,
    failed_program_ids: Iterable[str] = (),
) -> dict:
    """Return deterministic attribution data; do not mutate the supplied evidence.

    Descendants exclude the program itself and traverse parent edges only.
    Gain is the best valid descendant's fitness minus the program's valid
    fitness, or null when either is unavailable. Winning path credit includes
    the winning program and all its parent ancestors. Ties use the graph's
    rounded score convention then the smallest program id. Yield groups count
    programs and final unique elites by the program's recorded mutation mode
    or producing backend. Backend yields group by the producing call's index
    and name, or by name alone when the index is missing. The backend_idx and
    label fields are null when unavailable. Descendant
    counts are summed per program and may overlap across ancestors; maximum
    gain is the largest available individual gain in the group. A program
    is counted once per group, not once per island or inspiration reference.
    """
    if (archive_replay.get("schema") != "libreevolve.archive_event_replay.v1"
            or archive_replay.get("status") != "verified"):
        raise ValueError("a verified archive replay report is required")
    try:
        islands = archive_replay["archive_state"]["archive_contents"]["islands"]
        if not isinstance(islands, list):
            raise TypeError
        elite_ids = set()
        for island in islands:
            ids = island["archive"]["elite_program_ids"]
            if not isinstance(ids, list) or any(not isinstance(pid, str) for pid in ids):
                raise TypeError
            elite_ids.update(ids)
    except (KeyError, TypeError):
        raise ValueError("invalid archive replay state") from None

    failed = frozenset(failed_program_ids)
    graph = PhylogenyGraph.from_history_rows(history, failed_program_ids=failed)
    if not elite_ids.issubset(graph.program_ids):
        raise ValueError("archive elite absent from history")
    valid_ids = {node.program_id for node in graph if node.valid and node.program_id not in failed}
    elite_ids &= valid_ids
    winner = min(valid_ids, key=lambda pid: (-score_key(graph.node(pid).fitness), pid), default=None)
    path = list(graph.path_to_root(winner)) if winner is not None else []
    path_ids = set(path)
    programs = []
    for pid in sorted(graph.program_ids):
        node = graph.node(pid)
        descendants = set(graph.descendants(pid))
        scored = descendants & valid_ids
        best = max((graph.node(child).fitness for child in scored), default=None)
        gain = best - node.fitness if best is not None and pid in valid_ids else None
        if gain is not None and not math.isfinite(gain):
            raise ValueError("progeny gain is outside the finite float range")
        programs.append({
            "program_id": pid,
            "descendant_count": len(descendants),
            "elite_descendant_count": len(descendants & elite_ids),
            "max_progeny_gain": gain,
            "inspired_count": len(graph.inspired(pid)),
            "winning_path_credit": pid in path_ids,
        })

    by_id = {item["program_id"]: item for item in programs}
    groups = {"mutation_mode_yield": defaultdict(list),
              "backend_yield": defaultdict(list)}
    for row in history:
        lineage = lineage_from_history_record(row)
        metadata = row.get("metadata")
        metadata = metadata if isinstance(metadata, Mapping) else {}
        mode = metadata.get("mutation_mode")
        mode = mode if isinstance(mode, str) and mode else None
        # Match RunLineage.check: legacy calls may omit the mutation role.
        producing = [call for call in lineage.calls if call.role in (None, "mutation")]
        call = producing[-1] if producing else None
        backend = (call.backend_idx, call.backend_name) if call else (None, None)
        for name, label in (("mutation_mode_yield", mode), ("backend_yield", backend)):
            groups[name][label].append(lineage.program_id)
    yields = {
        name: [{
            "label": label[1] if name == "backend_yield" else label,
            **({"backend_idx": label[0]} if name == "backend_yield" else {}),
            "program_count": len(ids),
            "elite_count": len(set(ids) & elite_ids),
            "descendant_count": sum(by_id[pid]["descendant_count"] for pid in ids),
            "elite_descendant_count": sum(by_id[pid]["elite_descendant_count"] for pid in ids),
            "max_progeny_gain": max((by_id[pid]["max_progeny_gain"] for pid in ids
                                     if by_id[pid]["max_progeny_gain"] is not None), default=None),
        } for label, ids in sorted(values.items(), key=lambda item: (
            (item[0][0] is not None, item[0][0] if item[0][0] is not None else 0,
             item[0][1] is not None, item[0][1] or "")
            if name == "backend_yield" else (item[0] is not None, item[0] or "")))]
        for name, values in groups.items()
    }
    return {"schema": "libreevolve.bidirectional_lineage.v1", "winner_id": winner,
            "winning_path": path, "programs": programs, **yields}
