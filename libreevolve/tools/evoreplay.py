"""Read-only counterfactual archive replay over verified recorded proposals.

The acceptance rule is an additional gate on proposals that originally reached
an archive. It receives a disposable Program and a snapshot of the alternative
archive immediately before the decision, and must return a bool. The recorded
proposal stream is held fixed even when its parent has disappeared: such
proposals are flagged, not presented as newly generated or evaluated results.
"""
from __future__ import annotations

import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from libreevolve.core.archive_event_replay import (
    ArchiveEventReplayEngine,
    ArchiveEventReplayError,
    _leading_empty_rounds,
    _migration_groups,
    _replay_snapshot,
    load_archive_event_records,
    load_history_program_snapshots,
)
from libreevolve.population.islands import IslandModel
from libreevolve.population.program import Program


def _retained(model: IslandModel) -> set[str]:
    return {program.id for program in model.novelty_reference_programs()}


def _best(model: IslandModel) -> dict[str, object] | None:
    program = model.best()
    return None if program is None else {"program_id": program.id, "recorded_score": program.fitness}


def _outcome(event: dict[str, Any]) -> dict[str, object]:
    return {key: event.get(key) for key in (
        "admitted", "reason", "cell_admitted", "elite_retained",
        "sampling_eligible", "search_state_changed", "island_id", "cell",
    )}


def replay_run(
    run_dir: str | Path,
    config: Any,
    *,
    acceptance_rule: Callable[[Program, dict], bool] | None = None,
    perf_bounds: tuple[float, float] = (0.0, 1.0),
    metric_order: list[str] | None = None,
) -> dict[str, object]:
    """Verify a completed run, then replay its proposals with an optional gate.

    ``config``, ``perf_bounds`` and ``metric_order`` must describe the saved
    archive. Missing producer commitment, final state, or completed status is
    an error. No policy is invoked until baseline verification succeeds.
    """
    root = Path(run_dir)
    try:
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
        runtime = manifest["runtime"]
        history = runtime["history"]
        if runtime["status"] != "completed":
            raise ValueError("run is not completed")
        expected = history["archive_state"]
        commitment = history["archive_admission_stream_commitment"]
        if not isinstance(expected, dict) or not isinstance(commitment, dict):
            raise ValueError("missing archive evidence")
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ArchiveEventReplayError("completed run and archive evidence required", code="invalid_run") from exc
    rows = load_archive_event_records(root / "archive_events.jsonl")
    programs = load_history_program_snapshots(root / "history.jsonl")
    engine = ArchiveEventReplayEngine(config, perf_bounds=perf_bounds, metric_order=metric_order)
    verified = engine.replay(rows, programs, expected_state=expected,
                             admission_stream_commitment=commitment)
    baseline = IslandModel(config, perf_bounds=perf_bounds, metric_order=list(metric_order or []))
    alternative = IslandModel(config, perf_bounds=perf_bounds, metric_order=list(metric_order or []))
    for _ in range(_leading_empty_rounds(_migration_groups(rows), expected)):
        baseline.migrate()
        alternative.migrate()
    trace: list[dict[str, object]] = []
    changed: set[str] = set()
    unavailable: list[str] = []
    first = None
    cursor = 0
    while cursor < len(rows):
        row = rows[cursor]
        if row["event_type"] == "migration":
            sequence = row["migration_sequence"]
            end = cursor + 1
            while end < len(rows) and rows[end].get("migration_sequence") == sequence:
                end += 1
            original_events = baseline.migrate()
            alternative_events = alternative.migrate()
            trace.append({"event_type": "migration", "event_index": cursor,
                          "migration_sequence": sequence, "recorded": original_events,
                          "counterfactual": alternative_events})
            cursor = end
            continue
        program_id = str(row["program_id"])
        source = programs.get(program_id)
        parent = source.parent_id if source else None
        parent_available = parent is None or parent in _retained(alternative)
        if not parent_available:
            unavailable.append(program_id)
        recorded = _outcome(row)
        if row["archive_sequence"] is None:
            hypothetical = dict(recorded)
        else:
            assert source is not None  # verified replay requires this snapshot
            baseline.add(_replay_snapshot(source))
            accepted = True if acceptance_rule is None else acceptance_rule(
                _replay_snapshot(source), copy.deepcopy(alternative.state_snapshot()))
            if not isinstance(accepted, bool):
                raise ValueError("acceptance_rule must return a bool")
            if accepted:
                hypothetical = _outcome(alternative.add(_replay_snapshot(source)))
            else:
                hypothetical = {"admitted": False, "reason": "counterfactual_rule",
                                "cell_admitted": False, "elite_retained": False,
                                "sampling_eligible": False, "search_state_changed": False,
                                "island_id": None, "cell": None}
        decision = {"event_type": "admission", "event_index": cursor,
                    "program_id": program_id, "parent_id": parent,
                    "parent_available": parent_available if source else None,
                    "recorded_score": row["selection_score"],
                    "recorded": recorded, "counterfactual": hypothetical}
        trace.append(decision)
        if recorded != hypothetical:
            changed.add(program_id)
            if first is None:
                first = decision
        cursor += 1
    baseline_ids, alternative_ids = _retained(baseline), _retained(alternative)
    return {"schema": "libreevolve.evoreplay.v1", "validation": verified,
            "score_basis": "recorded scores; no hypothetical evaluations",
            "first_changed_decision": first, "affected_program_ids": sorted(changed | (baseline_ids ^ alternative_ids)),
            "unavailable_parent_proposals": unavailable,
            "retention_changes": {"lost": sorted(baseline_ids - alternative_ids),
                                  "gained": sorted(alternative_ids - baseline_ids)},
            "final_best": {"recorded": _best(baseline), "counterfactual": _best(alternative)},
            "trace": trace}
