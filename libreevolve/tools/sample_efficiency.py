"""Read-only sample efficiency diagnostics for one saved run.

Mutation provider attempts are grouped by the recorded attempt_index reset; the
ordered call IDs, not generation or position in history, join a sample to a
candidate. A failed logical call is a known non-candidate. Unlinked successful
calls and ambiguous links are unknown outcomes. The curve starts with the best
valid seed at sample zero. AUC uses the post-sample value on each unit interval
(right-endpoint steps); it is unknown if a value or outcome is unknown.

Ratios use *all logical mutation samples* as denominator, including failed
calls. A missing boolean or outcome makes the relevant ratio unknown. Timing
uses only a complete async controller's own execution intervals: their summed
length divided by the span from earliest start to latest finish. It describes
that controller's dispatches, not the whole run or evaluator-reported latency.
"""

from __future__ import annotations

import json
import math
from pathlib import Path


def _rows(path: Path) -> list[dict] | None:
    if not path.exists():
        return None
    rows = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ValueError("expected an object")
                rows.append(value)
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError(f"cannot read {path.name}: {exc}") from exc
    return rows


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        result = float(value)
    except OverflowError:
        return None
    return result if math.isfinite(result) else None


def _calls(row: dict) -> list[str]:
    metadata = row.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
    calls = metadata.get("llm_calls")
    if calls is None and isinstance(row.get("llm"), dict):
        calls = row["llm"].get("calls")
    if not isinstance(calls, list):
        lineage = metadata.get("proposal_lineage")
        ids = lineage.get("llm_call_ids") if isinstance(lineage, dict) else None
        return [i for i in ids if isinstance(i, str) and i] if isinstance(ids, list) else []
    return [c['id'] for c in calls if isinstance(c, dict) and isinstance(c.get('id'), str) and c['id']]


def _ratio(values: list[bool | None], complete: bool) -> dict:
    known = sum(v is not None for v in values)
    positive = sum(v is True for v in values)
    total = len(values) if complete else None
    return {"numerator": positive, "known": known, "denominator": total,
            "value": positive / total if complete and total and known == total else None}


def _timing(run: Path) -> dict:
    result = {"evaluator_seconds": None, "wall_seconds": None, "parallelism": None,
              "interval_count": None}
    path = run / "manifest.json"
    if not path.exists():
        return result
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError(f"cannot read manifest.json: {exc}") from exc
    runtime = manifest.get("runtime", {}) if isinstance(manifest, dict) else {}
    if not isinstance(runtime, dict):
        return result
    controllers = []
    for key in ("async_evaluation_window", "controller_telemetry"):
        block = runtime.get(key)
        if key == "controller_telemetry" and isinstance(block, dict):
            block = block.get("cross_generation_lookahead")
        if isinstance(block, dict):
            dispatch = block.get("async_candidate_evaluation_controller")
            if isinstance(dispatch, dict) and isinstance(dispatch.get("controller"), dict):
                controllers.append(dispatch["controller"])
    if len(controllers) != 1:
        return result
    controller = controllers[0]
    records = controller.get("task_records")
    count = controller.get("submitted_count")
    if (not isinstance(records, list) or isinstance(count, bool) or not isinstance(count, int)
            or count <= 0 or controller.get("released_count") != count
            or controller.get("task_records_truncated") is not False or len(records) != count):
        return result
    intervals = []
    ids = set()
    for row in records:
        if not isinstance(row, dict):
            return result
        cid = row.get("candidate_id")
        start, end = _number(row.get("started_monotonic_sec")), _number(row.get("finished_monotonic_sec"))
        if not isinstance(cid, str) or not cid or cid in ids or start is None or end is None or end < start:
            return result
        ids.add(cid)
        intervals.append((start, end))
    total = sum(end - start for start, end in intervals)
    wall = max(end for _, end in intervals) - min(start for start, _ in intervals)
    if not math.isfinite(total) or not math.isfinite(wall):
        return result
    return {"evaluator_seconds": total, "wall_seconds": wall,
            "parallelism": total / wall if wall > 0 and math.isfinite(total / wall) else None,
            "interval_count": count}


def analyze_run(run_dir: str | Path, *, threshold: float | None = None) -> dict:
    """Return a JSON-safe report without writing to the run directory."""
    target = _number(threshold) if threshold is not None else None
    if threshold is not None and target is None:
        raise ValueError("threshold must be finite")
    run = Path(run_dir)
    calls = _rows(run / "llm_calls.jsonl")
    history = _rows(run / "history.jsonl")
    # Failed proposals may be saved separately, sometimes also in history.
    failures = _rows(run / "failure_history.jsonl") or []
    events = _rows(run / "archive_events.jsonl") or []
    admissions: dict[str, list[dict]] = {}
    for event in events:
        pid = event.get("program_id")
        if event.get("event_type") == "admission" and isinstance(pid, str):
            admissions.setdefault(pid, []).append(event)
    groups: list[list[dict]] = []
    complete = calls is not None
    seen_ids: set[str] = set()
    for call in calls or []:
        if call.get("record_type") not in (None, "call") or call.get("role") != "mutation":
            continue
        cid, index = call.get("id"), call.get("attempt_index")
        if not isinstance(cid, str) or not cid or cid in seen_ids or isinstance(index, bool) or not isinstance(index, int) or index < 0:
            complete = False
            continue
        seen_ids.add(cid)
        if index == 0:
            groups.append([call])
        elif not groups or index != len(groups[-1]):
            complete = False
        else:
            groups[-1].append(call)

    rows = history or []
    # Deduplicate identical candidate records across history and failure streams.
    candidates: dict[str, list[dict]] = {}
    links: dict[str, set[str]] = {}
    history_ids = {row.get("id") for row in rows if isinstance(row.get("id"), str)}
    for original in rows + failures:
        row = original
        is_failure = "id" not in row and isinstance(row.get("program_id"), str)
        if is_failure:
            row = {**row, "id": row["program_id"], "fitness": row.get("score"),
                   "metadata": {"archive_admission": row.get("archive_admission")}}
        pid = row.get("id")
        if not isinstance(pid, str) or not pid:
            continue
        for cid in _calls(row):
            links.setdefault(cid, set()).add(pid)
        if not is_failure or pid not in history_ids:
            candidates.setdefault(pid, []).append(row)
    sample_links: dict[str, set[int]] = {}
    for index, group in enumerate(groups):
        for call in group:
            for pid in links.get(call["id"], set()):
                sample_links.setdefault(pid, set()).add(index)
    seed_scores = []
    for row in rows:
        meta, ev = row.get("metadata"), row.get("evaluation")
        if isinstance(meta, dict) and meta.get("candidate_type") == "seed" and isinstance(ev, dict) and ev.get("is_valid") is True:
            score = _number(row.get("fitness"))
            if score is not None:
                seed_scores.append(score)
    best = max(seed_scores) if seed_scores else None
    curve = [{"samples": 0, "best_fitness": best, "outcome": "seed"}]
    validity: list[bool | None] = []
    admitted: list[bool | None] = []
    retained: list[bool | None] = []
    uncertain = history is None or not complete
    first = 0 if target is not None and best is not None and best >= target else None
    first_uncertain = uncertain
    auc = 0.0
    auc_known = not uncertain
    for n, group in enumerate(groups, 1):
        ids = [r['id'] for r in group]
        pids = set().union(*(links.get(cid, set()) for cid in ids))
        valid = admission = retention = None
        pid = None
        if group[-1].get("will_retry") is True or group[-1].get("will_fallback") is True:
            outcome = "missing"
        elif len(pids) > 1 or any(len(candidates[p]) != 1 or len(sample_links[p]) != 1 for p in pids):
            outcome = "ambiguous"
        elif len(pids) == 1:
            pid = next(iter(pids))
            row = candidates[pid][0]
            ev, meta = row.get("evaluation"), row.get("metadata")
            ev = ev if isinstance(ev, dict) else {}
            meta = meta if isinstance(meta, dict) else {}
            archive = meta.get("archive_admission")
            archive = archive if isinstance(archive, dict) else {}
            matching_events = admissions.get(pid, [])
            if len(matching_events) == 1:
                event = matching_events[0]
                archive = {key: (event.get(key) if key not in archive or archive[key] == event.get(key) else None)
                           for key in ("admitted", "elite_retained")}
            elif len(matching_events) > 1:
                archive = {}
            score = _number(row.get("fitness"))
            if ev.get("is_valid") is False:
                valid = False
            elif ev.get("is_valid") is True and score is not None:
                valid = True
                best = score if best is None else max(best, score)
            admission = archive.get("admitted") if isinstance(archive.get("admitted"), bool) else None
            retention = archive.get("elite_retained") if isinstance(archive.get("elite_retained"), bool) else None
            outcome = "candidate" if valid is not None else "missing"
        elif all(r.get("status") == "error" for r in group):
            outcome = "failed"
            valid = admission = retention = False
        else:
            outcome = "missing"
        if outcome in ("missing", "ambiguous"):
            first_uncertain = True
            auc_known = False
        validity.append(valid)
        admitted.append(admission)
        retained.append(retention)
        if first is None and not first_uncertain and target is not None and best is not None and best >= target:
            first = n
        if best is None:
            auc_known = False
        else:
            auc += best
        curve.append({"samples": n, "best_fitness": best, "outcome": outcome,
                      "call_ids": ids, "candidate_id": pid})
    if first is not None:
        threshold_status = "reached"
    elif target is None:
        threshold_status = "not_requested"
    elif first_uncertain:
        threshold_status = "unknown"
    else:
        threshold_status = "unreached"
    return {"schema": "libreevolve.sample_efficiency.v1",
            "sample_count": len(groups) if complete else None, "curve": curve,
            "auc": auc if groups and auc_known and math.isfinite(auc) else None,
            "auc_convention": "post-sample right endpoint, unit sample intervals",
            "threshold": target, "samples_to_threshold": first, "threshold_status": threshold_status,
            "ratios": {"valid": _ratio(validity, complete), "admitted": _ratio(admitted, complete),
                       "retained": _ratio(retained, complete)}, "timing": _timing(run)}
