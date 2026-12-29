"""Offline alpha evidence reports; candidate code executes only in workers.

Verification uses the installed bundled bin-packing validator, never a path
supplied by a run. SHA evidence identifies the bytes sampled for this report;
it is not attestation or a hostile-code security boundary.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import difflib
from enum import Enum
import errno
import hashlib
import html
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

from libreevolve.core.jsonl import strict_json_dumps, strict_json_loads_object
from libreevolve.core.redaction import redact_sensitive_text
from libreevolve.core.run_inspection import inspect_run
from libreevolve.report_render import (
    render_backend_rewards, render_edit_counts, render_island_movements,
    render_lineage, render_objectives,
)
from libreevolve.core.evaluator import (
    _assign_windows_kill_job, _close_windows_job, _terminate_process_tree,
    _validator_env,
)

VERIFY_TIMEOUT_SECONDS = 10.0
MAX_OUTPUT_BYTES = 65536
MAX_SOURCE_BYTES = 1_000_000
MAX_MANIFEST_BYTES = 16_000_000
MAX_LLM_STREAM_RECORDS = 100_000
MAX_PRIVATE_HISTORY_ROWS = 200
MAX_PRIVATE_ARCHIVE_EVENTS = 100_000
MAX_ATTEMPT_FAILURE_GROUPS = 8
MAX_ATTEMPT_LABEL_CHARS = 80
BUNDLED_PROBLEM = Path(__file__).parent / "problems" / "examples" / "bin_packing"


def _bytes(path: Path, limit: int = MAX_SOURCE_BYTES) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{path.name}: artifact exceeds {limit} bytes")
    return data


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def _number(value):
    try:
        return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None
    except OverflowError:
        return None


def _darwin_process_exit_observer(process: subprocess.Popen):
    """Register a non-reaping exit observer for a Darwin worker."""
    if sys.platform != "darwin":
        return None
    observer = None
    try:
        import select

        observer = select.kqueue()
        event = select.kevent(
            process.pid,
            filter=select.KQ_FILTER_PROC,
            flags=select.KQ_EV_ADD,
            fflags=select.KQ_NOTE_EXIT,
        )
        observer.control([event], 0, 0)
        return observer
    except (AttributeError, OSError) as exc:
        if observer is not None:
            try:
                observer.close()
            except OSError:
                pass
        raise OSError("Darwin verification requires a kqueue process observer") from exc


def _process_exited(process: subprocess.Popen, observer=None) -> bool:
    """Observe POSIX worker exit without reaping its process group leader.

    ``Popen.poll()`` reaps an exited child.  If the worker spawned a
    descendant that inherited its session, reaping the leader first can make
    a later ``killpg(worker_pid, ...)`` fail on some POSIX implementations,
    leaving that descendant running.  ``waitid(..., WNOWAIT)`` observes the
    exit while retaining the zombie leader until the cleanup path has killed
    the whole group. Darwin uses a ``kqueue`` process event because its Python
    builds do not expose ``waitid(..., WNOWAIT)``. Windows has no equivalent
    here and keeps the normal ``Popen.poll`` path.
    """
    if os.name == "nt":
        return process.poll() is not None
    if sys.platform == "darwin":
        if observer is None:
            raise OSError("Darwin verification requires a kqueue process observer")
        return bool(observer.control(None, 1, 0))
    try:
        observed = os.waitid(
            os.P_PID,
            process.pid,
            os.WEXITED | os.WNOHANG | os.WNOWAIT,
        )
    except (AttributeError, ChildProcessError) as exc:
        # Reaping with poll() here would recreate the process-group race. The
        # supported Python 3.11+ POSIX platforms provide waitid; unknown
        # platforms fail closed rather than execute without cleanup proof.
        raise OSError("POSIX verification requires waitid with WNOWAIT") from exc
    except OSError as exc:
        raise OSError("POSIX verification could not observe worker exit safely") from exc
    return observed is not None and observed.si_pid == process.pid


def _wait_for_process_group_exit(pgid: int, timeout: float = 2.0) -> None:
    """Wait briefly for a killed POSIX worker group to disappear."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError):
            return
        if time.monotonic() >= deadline:
            return
        time.sleep(0.01)


def _process_group_exists(pgid: int) -> bool:
    """Return whether a process group is still observable by this process."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except OSError as exc:
        return exc.errno != errno.ESRCH
    return True


def _verify(code: bytes, validator: bytes, entrypoint: str) -> dict:
    evidence = {"code_sha256": _sha(code), "validator_sha256": _sha(validator),
                "entrypoint": entrypoint, "status": "error", "correctness": None,
                "score": None}
    started = time.monotonic()
    try:
        request = json.dumps(dict(evidence, code=code.decode("utf-8"),
                                  validator=validator.decode("utf-8"))).encode("utf-8")
        # File stdin avoids blocking writes when a worker cannot start. Pipe
        # readers retain at most the cap and kill on overflow; no communicate()
        # accumulation or unbounded output file is used.
        with tempfile.TemporaryDirectory(prefix="libreevolve-alpha-") as temp:
            input_path = Path(temp) / "request.json"
            input_path.write_bytes(request)
            with input_path.open("rb") as stdin:
                release = Path(temp) / "worker-release"
                env = _validator_env([])
                env["LIBREEVOLVE_ALPHA_RELEASE"] = str(release)
                containment = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
                               if os.name == "nt" else {"start_new_session": True})
                process = subprocess.Popen(
                    [sys.executable, "-I", "-B", str(Path(__file__).with_name("alpha_verify_worker.py"))],
                    stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    cwd=temp, shell=False, env=env, **containment,
                )
                job = None
                exit_observer = None
                buffers = [bytearray(), bytearray()]
                overflow = threading.Event()

                def drain(stream, target):
                    while chunk := stream.read(4096):
                        remaining = MAX_OUTPUT_BYTES - len(target)
                        target.extend(chunk[:remaining])
                        if len(chunk) > remaining:
                            overflow.set()
                            break
                    stream.close()

                readers = [threading.Thread(target=drain, args=(stream, target), daemon=True)
                           for stream, target in zip((process.stdout, process.stderr), buffers)]
                # Darwin can report EPERM while the exited group leader is
                # still an unreaped zombie. Decide whether cleanup failed
                # only after wait() and the group-disappearance check below.
                posix_group_cleanup_error = None
                try:
                    exit_observer = _darwin_process_exit_observer(process)
                    job = _assign_windows_kill_job(process)
                    # Fail closed before the worker reads or executes code if
                    # Windows cannot guarantee kill-on-close containment.
                    if os.name == "nt" and not (job and job.get("assigned")):
                        raise OSError("Could not assign verification worker to Windows kill job")
                    for reader in readers:
                        reader.start()
                    release.touch()
                    deadline = started + VERIFY_TIMEOUT_SECONDS
                    while not _process_exited(process, exit_observer) and not overflow.is_set():
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            evidence["status"] = "timeout"
                            break
                        overflow.wait(min(0.02, remaining))
                finally:
                    # Always reap descendants, including after successful root
                    # exit. The evaluator helper skips exited roots on POSIX,
                    # so explicitly kill their still-existing session group.
                    if os.name == "nt":
                        if job is not None:
                            closed = _close_windows_job(job)
                            if not closed.get("closed"):
                                if job.get("assigned"):
                                    evidence["status"] = "cleanup_failed"
                                    evidence["cleanup_error"] = "Could not close Windows verification job"
                                _terminate_process_tree(process)
                        else:
                            _terminate_process_tree(process)
                    else:
                        # Kill the session group even when the worker has
                        # already exited.  Its process group leader remains
                        # unreaped until below, allowing descendants to be
                        # terminated as well.
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        except OSError as exc:
                            posix_group_cleanup_error = exc
                            try:
                                process.kill()
                            except (OSError, ProcessLookupError):
                                pass
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        _terminate_process_tree(process)
                        process.wait(timeout=2)
                    for reader in readers:
                        if reader.ident is not None:
                            reader.join(timeout=1)
                    if os.name != "nt":
                        _wait_for_process_group_exit(process.pid)
                        if (
                            posix_group_cleanup_error is not None
                            and _process_group_exists(process.pid)
                        ):
                            evidence["status"] = "cleanup_failed"
                            evidence["cleanup_error"] = str(posix_group_cleanup_error)[:500]
                    if exit_observer is not None:
                        exit_observer.close()
                    for stream, reader in zip((process.stdout, process.stderr), readers):
                        if reader.ident is None:
                            stream.close()
                if evidence["status"] in {"timeout", "cleanup_failed"}:
                    return evidence
                if overflow.is_set() or any(reader.is_alive() for reader in readers):
                    evidence["status"] = "output_limit"
                    return evidence
                if process.returncode:
                    evidence.update(status="worker_failed", returncode=process.returncode)
                    return evidence
                result = strict_json_loads_object(bytes(buffers[0]).decode("utf-8"), source="worker")
                strict_json_dumps(result)
                if any(result.get(key) != evidence[key] for key in ("code_sha256", "validator_sha256")):
                    raise ValueError("Worker evidence mismatch")
                evidence.update(result)
    except (OSError, ValueError, UnicodeError) as exc:
        evidence["error"] = str(exc)[:1000]
    finally:
        evidence["elapsed_seconds"] = time.monotonic() - started
    return evidence


def _attempt_outcomes(rows: list[dict], ledger_status: str) -> dict:
    """Summarize observed calls, never provider messages, prompts or outputs."""
    result = {"source": "llm_calls.jsonl", "ledger_status": ledger_status,
              "successful_calls": 0, "failed_calls": 0, "timeout_calls": 0,
              "unknown_status_calls": 0, "failure_groups": [],
              "other_failure_calls": 0,
              "note": "Counts describe observed provider calls, including retries; timeouts are a subset of failures. "
                      "A successful provider response does not establish a valid, retained or improving candidate."}
    groups = {}
    categories = {"timeout", "rate_limit", "transport", "provider_response",
                  "provider_server_error", "provider_client_error", "unknown"}
    for row in rows:
        if row.get("status") == "ok":
            result["successful_calls"] += 1
        elif row.get("status") == "error":
            result["failed_calls"] += 1
            category = row.get("provider_failure_category")
            if not isinstance(category, str) or category not in categories:
                category = "unknown"
            error_type = row.get("error_type")
            # Older ledgers may lack the category but retain a timeout class.
            if category == "timeout" or error_type in ("ProviderCallTimeoutError", "TimeoutError", "TimeoutExpired", "APITimeoutError"):
                result["timeout_calls"] += 1
                category = "timeout"
            error_type = (" ".join(redact_sensitive_text(error_type).split())[:MAX_ATTEMPT_LABEL_CHARS]
                          if isinstance(error_type, str) else "Unknown / unavailable")
            key = (category, error_type)
            if key in groups or len(groups) < MAX_ATTEMPT_FAILURE_GROUPS:
                groups[key] = groups.get(key, 0) + 1
            else:
                result["other_failure_calls"] += 1
        else:
            result["unknown_status_calls"] += 1
    result["failure_groups"] = [{"category": category, "error_type": error_type, "calls": count}
                                for (category, error_type), count in groups.items()]
    result["status"] = "complete" if ledger_status == "complete" and not result["unknown_status_calls"] else "partial" if rows else "unknown"
    prefix = {"missing": "Provider call ledger is missing; attempt outcomes are unknown. ",
              "partial": "Provider call ledger is incomplete or cannot be reconciled with the recorded call count; observed counts are partial. ",
              "complete": ""}[ledger_status]
    result["summary"] = prefix + (
        f"Observed provider attempts: {result['successful_calls']} successful, "
        f"{result['failed_calls']} failed ({result['timeout_calls']} timeouts), "
        f"{result['unknown_status_calls']} with unknown status."
        if rows else ("No provider calls were recorded." if ledger_status == "complete"
                      else "No provider call outcomes could be established.")
    )
    if rows and result["failed_calls"] == len(rows):
        result["summary"] += " Every observed provider call failed; no successful response was recorded."
    return result


def _usage(run_dir: Path, manifest: dict, issues: list) -> dict:
    runtime = _object(manifest.get("runtime"))
    consumed = _object(runtime.get("consumed"))
    result = {"source": "runtime.consumed", "total_tokens": None,
              "input_tokens": None, "output_tokens": None, "estimated_cost_usd": None,
              "recorded_tokens": _number(consumed.get("llm_tokens")),
              "recorded_cost_microusd": _number(consumed.get("llm_cost_microusd")),
              "calls": _number(consumed.get("llm_calls")), "models": [],
              "configured_models": [], "status": "unknown",
              "note": "Cost is an estimate from configured rates, not provider billing."}
    backends = _object(manifest.get("config")).get("backends", [])
    if isinstance(backends, list):
        result["configured_models"] = [b["model"] for b in backends
                                       if isinstance(b, dict) and isinstance(b.get("model"), str)]
        if backends and all(isinstance(b, dict) and b.get("type") == "codex" for b in backends):
            result["note"] = (
                "Codex CLI reports token usage. Subscription charges and remaining quota "
                "are not reported; a missing dollar estimate does not mean zero cost. "
                "Call and runtime limits bound local work; an in-flight call can exceed "
                "a token threshold."
            )
    path = run_dir / "llm_calls.jsonl"
    rows = []
    complete = True
    if path.exists():
        try:
            with path.open("rb") as stream:
                stream_records = 0
                while line := stream.readline(MAX_SOURCE_BYTES + 1):
                    stream_records += 1
                    if len(line) > MAX_SOURCE_BYTES or stream_records > MAX_LLM_STREAM_RECORDS:
                        raise ValueError("LLM call stream exceeds report limit")
                    if line.strip():
                        row = strict_json_loads_object(line.decode("utf-8"), source="llm_calls.jsonl")
                        strict_json_dumps(row)
                        record_type = row.get("record_type", "call")
                        if record_type == "reward":
                            continue
                        if record_type != "call":
                            raise ValueError("LLM call stream has an invalid record_type")
                        rows.append(row)
        except (OSError, ValueError, UnicodeError) as exc:
            complete = False
            issues.append({"artifact": "llm_calls.jsonl", "status": "corrupt", "detail": str(exc)[:500]})
    else:
        complete = False
    result["models"] = sorted({model for row in rows
                                for model in (_object(row.get("backend_metadata")).get("model", row.get("model")),)
                                if isinstance(model, str)})
    result["observed_backend_names"] = sorted({row["backend_name"] for row in rows
                                               if isinstance(row.get("backend_name"), str)})
    result["observed_call_records"] = len(rows)
    expected = result["calls"]
    complete = complete and expected is not None and expected == len(rows)
    result["attempt_outcomes"] = _attempt_outcomes(
        rows, "complete" if complete else "partial" if path.exists() else "missing")
    for key in ("input_tokens", "output_tokens", "total_tokens"):
        values = [_number(_object(row.get("usage")).get(key)) for row in rows]
        if complete and all(value is not None for value in values):
            result[key] = sum(values)
    costs = [_number(_object(row.get("cost_estimate")).get("cost_microusd")) for row in rows]
    if complete and all(value is not None for value in costs):
        result["estimated_cost_usd"] = sum(costs) / 1_000_000
    result["status"] = "complete" if complete and result["total_tokens"] is not None and result["estimated_cost_usd"] is not None else "partial" if rows or consumed else "unknown"
    return result


def _read_report_jsonl(path: Path, limit: int, *, keep_tail: bool = False) -> list[dict]:
    """Read a strictly bounded optional report stream without repairing it."""
    rows = []
    records = 0
    with path.open("rb") as stream:
        while line := stream.readline(MAX_SOURCE_BYTES + 1):
            if len(line) > MAX_SOURCE_BYTES:
                raise ValueError("record exceeds report limit")
            if not line.strip():
                continue
            records += 1
            if records > MAX_LLM_STREAM_RECORDS:
                raise ValueError("stream exceeds report record limit")
            if len(rows) >= limit and not keep_tail:
                raise ValueError("stream exceeds report record limit")
            row = strict_json_loads_object(line.decode("utf-8"), source=path.name)
            strict_json_dumps(row)
            if len(rows) >= limit:
                rows.pop(0)
            rows.append(row)
    return rows


def _private_panels(run_dir: Path, manifest: dict, issues: list) -> dict:
    """Build bounded private HTML summaries from saved records only."""
    panels = {
        "history_status": "unavailable", "recorded_search": {"status": "unavailable"},
        "objectives": {"status": "unavailable", "count": 0},
        "island_movements": {"status": "unavailable", "attributed": 0, "rows": []},
        "backend_rewards": {"status": "unavailable", "denominator": 0, "rows": []},
        "evotrace": {"status": "unavailable"},
    }
    history_path = run_dir / "history.jsonl"
    try:
        history = _read_report_jsonl(history_path, MAX_PRIVATE_HISTORY_ROWS, keep_tail=True)
        if not history:
            raise ValueError("history is empty")
    except (OSError, ValueError, UnicodeError) as exc:
        issues.append({"artifact": "history.jsonl", "status": "unavailable", "detail": str(exc)[:500]})
        return panels
    panels["history_status"] = "available"
    metrics = next((row.get("metrics") for row in history if isinstance(row.get("metrics"), dict)), {})
    config = _object(manifest.get("config"))
    aggregation = _object(config.get("fitness_aggregation"))
    raw_objectives = aggregation.get("objectives")
    if not isinstance(raw_objectives, list):
        raw_objectives = list(metrics)[:2] if isinstance(metrics, dict) else []
    metric_specs = _object(_object(manifest.get("problem")).get("metrics"))
    objectives = []
    objective_names = []
    for item in raw_objectives[:2]:
        if isinstance(item, str):
            name = item
            direction = _object(metric_specs.get(name)).get("direction")
        elif isinstance(item, dict):
            name = item.get("name")
            direction = item.get("direction") or _object(metric_specs.get(name)).get("direction")
        else:
            continue
        if isinstance(name, str):
            objective_names.append(name)
            if direction in ("maximize", "minimize"):
                objectives.append((name, direction))
    panels["objectives"] = {"status": "available" if objectives else "unavailable", "count": len(objective_names),
                            "names": objective_names}
    render_history = []
    seen_ids = set()
    for row in history:
        pid, parent = row.get("id"), row.get("parent_id")
        if (not isinstance(pid, str) or not pid or len(pid) > 120 or pid in seen_ids
                or (parent is not None and (not isinstance(parent, str) or not parent or len(parent) > 120))):
            continue
        seen_ids.add(pid)
        render_history.append({key: row.get(key) for key in ("id", "parent_id", "metrics")})
    panels["_render_data"] = {
        "history": render_history,
        "objectives": objectives,
    }
    panels["recorded_search"] = {"status": "available", "history_rows": len(history),
                                 "history_window": "latest bounded records",
                                 "objective_names": objective_names}
    try:
        from libreevolve.tools.evotrace import analyze_history_rows
        panels["evotrace"] = {"status": "available", **analyze_history_rows(history).report}
    except Exception as exc:
        panels["evotrace"] = {"status": "unavailable"}
        issues.append({"artifact": "history.jsonl", "status": "evotrace_unavailable", "detail": str(exc)[:500]})

    archive_path = run_dir / "archive_events.jsonl"
    try:
        archive_rows = _read_report_jsonl(archive_path, MAX_PRIVATE_ARCHIVE_EVENTS)
        movements = []
        observed_migrations = 0
        for row in archive_rows:
            pid = row.get("program_id")
            source, target = row.get("source_island"), row.get("target_island")
            if row.get("event_type") == "migration":
                observed_migrations += 1
            if (row.get("event_type") == "migration" and isinstance(pid, str)
                    and all(type(value) is int and value >= 0 for value in (source, target))):
                movements.append({"program_id": pid, "source_island": source, "target_island": target})
        panels["island_movements"] = {"status": "available" if movements else "unavailable",
                                      "attributed": len(movements), "denominator": observed_migrations,
                                      "rows": movements[:MAX_PRIVATE_HISTORY_ROWS]}
    except (OSError, ValueError, UnicodeError) as exc:
        issues.append({"artifact": "archive_events.jsonl", "status": "unavailable", "detail": str(exc)[:500]})

    reward_counts = Counter()
    reward_wins = Counter()
    for row in history:
        reward = _object(_object(row.get("metadata")).get("backend_reward"))
        backend, value = reward.get("backend_idx"), reward.get("reward")
        if type(backend) is int and backend >= 0 and _number(value) is not None:
            reward_counts[backend] += 1
            if value > 0:
                reward_wins[backend] += 1
    reward_rows = [{"backend_idx": idx, "wins": reward_wins[idx], "denominator": count}
                   for idx, count in sorted(reward_counts.items())]
    panels["backend_rewards"] = {"status": "available" if reward_rows else "unavailable",
                                 "denominator": sum(reward_counts.values()), "rows": reward_rows}
    return panels


def read_exported_primary(run_dir: Path, primary: str) -> bytes:
    """Read ``best_workspace/<primary>`` of a run, confined to the run directory.

    Shared by ``alpha report`` and ``alpha export`` so both review the same
    bytes under the same containment and size rules. Raises ``ValueError``
    for a path that escapes the run or exceeds :data:`MAX_SOURCE_BYTES`, and
    ``OSError`` when it cannot be read.
    """
    run_dir = Path(run_dir)
    candidate = run_dir / "best_workspace" / primary
    candidate.resolve().relative_to(run_dir.resolve())
    return _bytes(candidate)


def _verify_splits(raw: bytes, validator: bytes) -> dict:
    """Training and held-out verification of ``raw``, each in a fresh worker."""
    return {"training": _verify(raw, validator, "evaluate"),
            "holdout": _verify(raw, validator, "evaluate_holdout")}


def verify_candidate(code: str | bytes) -> dict:
    """Verify frozen primary text with the bundled validator in two workers.

    Returns code, code_sha256, validator_sha256, training and holdout. Each
    split contains status, correctness (bool or null), score (number or null),
    hashes, entrypoint and elapsed_seconds. Invalid packing is a completed
    evaluation with correctness=False; a timeout has correctness=None.
    """
    raw = code.encode("utf-8") if isinstance(code, str) else code
    if not isinstance(raw, bytes) or len(raw) > MAX_SOURCE_BYTES:
        raise ValueError("Candidate must be UTF-8 text of at most 1000000 bytes")
    validator = _bytes(BUNDLED_PROBLEM / "validate.py")
    return {"code": raw.decode("utf-8"), "code_sha256": _sha(raw),
            "validator_sha256": _sha(validator), **_verify_splits(raw, validator)}


def build_report(run_dir: Path) -> dict:
    """Reevaluate the exported primary and bundled baseline; never writes the run."""
    run_dir = Path(run_dir)
    issues = []
    manifest = {}
    manifest_status = "missing"
    try:
        manifest = strict_json_loads_object(
            _bytes(run_dir / "manifest.json", MAX_MANIFEST_BYTES).decode("utf-8"), source="manifest.json")
        strict_json_dumps(manifest)
        manifest_status = "present"
    except (OSError, ValueError, UnicodeError) as exc:
        manifest_status = "missing" if not (run_dir / "manifest.json").exists() else "corrupt"
        manifest = {}
        issues.append({"artifact": "manifest.json", "status": manifest_status, "detail": str(exc)[:500]})
    runtime = _object(manifest.get("runtime"))
    if "runtime" in manifest and not isinstance(manifest["runtime"], dict):
        issues.append({"artifact": "manifest.json", "status": "invalid_runtime", "detail": "runtime must be an object"})
    consumed = _object(runtime.get("consumed"))
    report = {"schema": "libreevolve.alpha_report.v1", "run_dir": str(run_dir),
              "status": "unverified", "manifest_status": manifest_status,
              "runtime": {"status": runtime.get("status"), "stop_reason": runtime.get("stop_reason"),
                          "elapsed_seconds": _number(consumed.get("runtime_seconds")),
                          "evaluation_counts": {key: _number(consumed.get(key)) for key in
                                                ("evaluations", "seed_evaluations", "candidate_evaluations", "evaluator_timeouts")},
                          "abort": runtime.get("abort")},
              "usage": _usage(run_dir, manifest, issues), "issues": issues,
              "baseline": None, "best": None, "export_status": "absent",
              "search_outcome": "No exported result was independently verified.",
              "recoverable_history": None,
              "private_panels": None,
              "score_delta": {"training": None, "holdout": None},
              "diff": None, "scope": "Bundled bin_packing training and heldout reevaluation; local subprocess, not a security sandbox. Holdout is reporting-only, not search fitness."}
    report["private_panels"] = _private_panels(run_dir, manifest, issues)
    try:
        validator = _bytes(BUNDLED_PROBLEM / "validate.py")
        baseline = _bytes(BUNDLED_PROBLEM / "initial_programs" / "seed.py")
    except (OSError, ValueError) as exc:
        issues.append({"artifact": "bundled_fixture", "status": "unavailable", "detail": str(exc)[:500]})
        return report
    report["validator_sha256"] = _sha(validator)

    def evaluate(raw, path):
        return {"path": path, "code_sha256": _sha(raw), "code": raw.decode("utf-8"),
                **_verify_splits(raw, validator)}

    try:
        report["baseline"] = evaluate(baseline, "bundled/initial_programs/seed.py")
    except UnicodeError as exc:
        issues.append({"artifact": "bundled_fixture", "status": "corrupt", "detail": str(exc)[:500]})
        return report
    try:
        primary = "seed.py"
        best_record = _object(manifest.get("best_program"))
        seed_sources = _object(manifest.get("problem")).get("seed_sources")
        if isinstance(seed_sources, list):
            declared = [source.get("primary_file") for source in seed_sources if isinstance(source, dict)]
            if declared and any(item != "seed.py" for item in declared):
                raise ValueError("Manifest seed primaries do not match the alpha seed.py contract")
        if "primary_file" in best_record:
            primary = best_record["primary_file"]
        if not isinstance(primary, str) or primary != "seed.py":
            raise ValueError("Alpha bin_packing verification requires primary seed.py")
        raw = read_exported_primary(run_dir, primary)
        report["export_status"] = "present"
        report["best"] = evaluate(raw, "best_workspace/" + primary)
        report["search_outcome"] = ("Selected export is unchanged from the bundled seed."
                                    if raw == baseline else "Selected export differs from the bundled seed; see independent score changes below.")
        report["best"]["primary_evidence"] = "manifest.best_program.primary_file" if best_record.get("primary_file") else "alpha seed.py convention; manifest has no primary declaration"
        exported = _object(_object(_object(runtime.get("best_artifact_export")).get("paths")).get("best.py"))
        expected_sha = exported.get("sha256")
        report["best"]["manifest_primary_sha256"] = expected_sha
        report["best"]["manifest_primary_match"] = _sha(raw) == expected_sha if isinstance(expected_sha, str) else None
        report["best"]["manifest_primary_match_kind"] = "exact_bytes" if expected_sha == _sha(raw) else None
        if isinstance(expected_sha, str) and expected_sha != _sha(raw):
            try:
                compatibility = run_dir / "best.py"
                compatibility.resolve().relative_to(run_dir.resolve())
                compatibility_raw = _bytes(compatibility)
                report["best"]["compatibility_export_sha256"] = _sha(compatibility_raw)
                if (_sha(compatibility_raw) == expected_sha
                        and compatibility_raw.replace(b"\r\n", b"\n") == raw.replace(b"\r\n", b"\n")):
                    report["best"]["manifest_primary_match"] = True
                    report["best"]["manifest_primary_match_kind"] = "manifest_verified_best.py_with_CRLF_normalized"
            except (OSError, ValueError):
                pass
        if report["best"]["manifest_primary_match"] is False:
            issues.append({"artifact": "best_workspace/seed.py", "status": "hash_mismatch",
                           "detail": "Export differs from manifest best.py primary hash; metrics describe current bytes only."})
        report["diff"] = "".join(difflib.unified_diff(baseline.decode("utf-8").splitlines(True),
                                  raw.decode("utf-8").splitlines(True), fromfile="baseline/seed.py", tofile="best_workspace/seed.py"))
        passed = True
        for split in ("training", "holdout"):
            before, after = report["baseline"][split], report["best"][split]
            valid = all(item["status"] == "completed" and item["correctness"] is True for item in (before, after))
            passed = passed and valid
            if valid:
                report["score_delta"][split] = after["score"] - before["score"]
        report["status"] = "verified" if passed else "verification_failed"
        if passed and report["best"]["manifest_primary_match"] is False:
            report["status"] = "verified_modified_export"
    except (OSError, ValueError, UnicodeError) as exc:
        issues.append({"artifact": "best_workspace/seed.py", "status": "unavailable", "detail": str(exc)[:500]})
        report["status"] = "no_result"
        if (run_dir / "history.jsonl").exists():
            try:
                _bytes(run_dir / "history.jsonl", MAX_MANIFEST_BYTES)
                recovered = inspect_run(run_dir)
                report["recoverable_history"] = {
                    "status": "available_for_explicit_export", "selection": recovered.selection,
                    "line_number": recovered.best_line_number,
                    "primary_file": recovered.workspace[0] if recovered.workspace else None,
                    "note": "History selection only; no exported result was verified."}
            except (OSError, ValueError, UnicodeError) as history_exc:
                report["recoverable_history"] = {"status": "unavailable", "detail": str(history_exc)[:500]}
    return report


def render_html(report: dict) -> str:
    """Render escaped semantic HTML with embedded CSS and no active content."""
    def escape(value):
        return html.escape("Unknown / unavailable" if value is None else str(value), quote=True)

    def block(title, value):
        text = json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) if not isinstance(value, str) else value
        return f"<section><h2>{escape(title)}</h2><pre>{escape(text)}</pre></section>"

    body = f"<header><p class=eyebrow>Local evidence report · Engineering preview</p><h1>LibreEvolve alpha result</h1><p>{escape(report.get('status'))}</p><p>{escape(report.get('scope'))}</p><p>This local report can contain source code and sensitive run details. It is not a public share export.</p></header>"
    attempts = _object(_object(report.get("usage")).get("attempt_outcomes"))
    body += '<section><h2>Recorded search summaries and provider attempts</h2>'
    body += ''.join(f"<p>{escape(value)}</p>" for value in
                    (attempts.get("summary"), attempts.get("note")))
    candidate_evaluations = _object(_object(report.get("runtime")).get("evaluation_counts")).get("candidate_evaluations")
    if candidate_evaluations == 0:
        body += '<p>The run recorded no generated candidate evaluations.</p>'
    elif candidate_evaluations is not None:
        body += f'<p>Generated candidate evaluations recorded by the run: {escape(candidate_evaluations)}. These counts do not establish validity or archive retention.</p>'
    body += '</section>'
    panels = _object(report.get("private_panels"))
    recorded = _object(panels.get("recorded_search"))
    body += '<section><h2>Recorded search summaries</h2>'
    if recorded.get("status") == "available":
        body += (f'<p>Saved history rows: {escape(recorded.get("history_rows"))}; '
                 f'objectives with recorded directions: {escape(", ".join(recorded.get("objective_names", [])) or "Unavailable")}.</p>')
    else:
        body += '<p>Unavailable: saved candidate history could not be read.</p>'
    body += '</section>'
    if panels.get("history_status") == "available":
        rows = _object(panels.get("_render_data"))
        # Render functions consume only bounded rows retained for this page.
        body += render_objectives(rows.get("history", []), rows.get("objectives", []))
        body += render_lineage(rows.get("history", []))
        movements = _object(panels.get("island_movements"))
        if movements.get("status") == "available":
            body += render_island_movements(movements.get("rows", []), movements.get("denominator"))
        else:
            body += '<section><h2>Recorded island movements</h2><p>Unavailable: no attributable migration records.</p></section>'
        rewards = _object(panels.get("backend_rewards"))
        if rewards.get("status") == "available":
            body += render_backend_rewards(rewards.get("rows", []))
        else:
            body += '<section><h2>Recorded backend wins</h2><p>Unavailable: no attributed backend reward records.</p></section>'
        trace = _object(panels.get("evotrace"))
        body += (render_edit_counts(trace) if trace.get("status") == "available" else
                 '<section><h2>Edit categories</h2><p>Unavailable: saved history could not be summarized.</p></section>')
    body += '<section><h2>Fresh bundled verification</h2>'
    body += f'<p>{escape(report.get("search_outcome"))}</p></section>'
    body += block("Run status", report.get("runtime")) + block("Usage and estimated cost", report.get("usage"))
    body += '<section><h2>Independent reevaluation</h2><div class="table-scroll" role="region" aria-label="Independent reevaluation table" tabindex="0"><table><caption>Higher quality is better; correctness is required</caption><thead><tr><th scope="col">Program / split</th><th scope="col">Status</th><th scope="col">Correctness</th><th scope="col">Score</th></tr></thead><tbody>'
    for name in ("baseline", "best"):
        program = _object(report.get(name))
        for split in ("training", "holdout"):
            row = _object(program.get(split))
            body += f'<tr><th scope="row">{name} / {split}</th>' + ''.join(f'<td>{escape(row.get(key))}</td>' for key in ("status", "correctness", "score")) + '</tr>'
    body += '</tbody></table></div></section>'
    body += block("Score change (best minus baseline)", report.get("score_delta"))
    body += block("Artifact issues", report.get("issues")) + block("Source diff", report.get("diff"))
    for name in ("baseline", "best"):
        body += block(name.capitalize() + " code", _object(report.get(name)).get("code"))
    body += block("Machine-readable evidence", report)
    styles = """
    :root{color-scheme:light dark;--paper:#fafbf9;--ink:#18251f;
      --muted:#4e6056;--line:#b5c1b8;--surface:#edf1ec;--accent:#176b49}
    *{box-sizing:border-box}
    body{font:1rem/1.6 system-ui,sans-serif;margin:0;color:var(--ink);background:var(--paper)}
    main{max-width:72rem;margin:auto;padding:2.5rem clamp(1rem,4vw,3rem);overflow-wrap:anywhere}
    header{border-top:.25rem solid var(--accent);padding-top:1.5rem;margin-bottom:3rem}
    .eyebrow{color:var(--muted);font-size:.875rem}
    h1{font-size:clamp(1.8rem,4vw,3rem);line-height:1.15;letter-spacing:-.035em}
    h2{font-size:1.25rem;line-height:1.35;margin:0 0 1rem}
    p{max-width:75ch}
    section{margin:2.5rem 0;padding-top:1.5rem;border-top:1px solid var(--line)}
    pre{font:.875rem/1.65 ui-monospace,monospace;white-space:pre-wrap;overflow-wrap:anywhere;
      background:var(--surface);padding:1rem;margin:0;tab-size:4}
    .table-scroll{overflow-x:auto;max-width:100%}
    .table-scroll:focus-visible{outline:3px solid var(--accent);outline-offset:3px}
    table{border-collapse:collapse;width:100%}
    caption{text-align:left;color:var(--muted);padding:0 0 1rem}
    th,td{text-align:left;border-bottom:1px solid var(--line);padding:.75rem;white-space:nowrap}
    th{font-weight:600}thead{background:var(--surface)}
    @media(prefers-color-scheme:dark){:root{--paper:#111b16;--ink:#e5eee7;
      --muted:#b0c1b5;--line:#506358;--surface:#1c2a21;--accent:#81d4a7}}
    @media print{:root{color-scheme:light;--paper:#fff;--ink:#000;--muted:#333;
      --line:#888;--surface:#f4f4f4;--accent:#000}main{padding:0;max-width:none}
      .table-scroll{overflow:visible}th,td{white-space:normal}}
    """
    return '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; base-uri \'none\'; form-action \'none\'"><title>LibreEvolve alpha result</title><style>' + styles + '</style></head><body><main>' + body + '</main></body></html>'


# --------------------------------------------------------------------------
# Portable verified run evidence bundle (#335, AE-I10)
#
# ``export_evidence_bundle`` writes a self-contained directory:
#
#   bundle_manifest.json                 libreevolve.alpha_evidence_bundle.v1
#   best_workspace/<primary>             the verified candidate (LF)
#   run/<record>                         sanitized copies of audit records
#   receipts/export_verification.json    the export-time fresh verification
#
# Every file except the manifest is listed in ``files`` with the SHA-256 of
# its LF-normalized bytes, and ``files_digest`` binds that list. The bundle
# holds no validator or held-out case: ``check_evidence_bundle`` re-scores the
# candidate with the *installed* bundled validator in fresh isolated workers
# (the same ``_verify_splits`` path as ``alpha report`` and ``alpha export``)
# and compares the scores with the claims under an absolute tolerance.
#
# Honesty boundary: a passing receipt says the bundle bytes match their
# digests and that the installed validator reproduces the claimed training
# and held-out scores. It does not say how the run produced the candidate, it
# does not detect a forger who rewrites every file and digest consistently
# *and* still reproduces the claimed scores, and worker execution is local,
# not a security sandbox.

EVIDENCE_BUNDLE_SCHEMA = "libreevolve.alpha_evidence_bundle.v1"
EVIDENCE_BUNDLE_RECEIPT_SCHEMA = "libreevolve.alpha_evidence_bundle_receipt.v1"
EVIDENCE_EXPORT_RECEIPT_SCHEMA = "libreevolve.alpha_evidence_export_verification.v1"
EVIDENCE_BUNDLE_MANIFEST = "bundle_manifest.json"
EVIDENCE_WORKSPACE_DIR = "best_workspace"
EVIDENCE_RUN_DIR = "run"
EVIDENCE_EXPORT_RECEIPT = "receipts/export_verification.json"
#: Audit records copied (sanitized) when the run has them. Quarantine
#: streams (``*_invalid.jsonl``) are added as well; prompts are not.
EVIDENCE_RUN_RECORDS = (
    "manifest.json", "history.jsonl", "failure_history.jsonl", "archive_events.jsonl",
    "controller_budget_events.jsonl", "llm_calls.jsonl", "evaluator_results.jsonl",
)
EVIDENCE_DIGEST_NORMALIZATION = "sha256_of_bytes_with_crlf_replaced_by_lf"
EVIDENCE_BOUNDARY = "local_host_subprocesses_not_a_security_sandbox"
EVIDENCE_MAX_FILES = 64
EVIDENCE_SCORE_TOLERANCE = 1e-9
_EVIDENCE_SPLITS = ("training", "holdout")
_EVIDENCE_PRIMARY_METRIC = "quality"
_PLACEHOLDER_RUN = "<run>"
_PLACEHOLDER_HOME = "<home>"
_PLACEHOLDER_ABS = "<abs-path>"
_POSIX_ABS_PATH = re.compile(
    r"(?<![\w.~<>/-])/(?:home|Users|tmp|var|private|root|mnt|opt|srv|etc|usr|Volumes|media"
    r"|run|data|workspace|builds|github|Library|nix|snap|proc)(?=/|\b)[^\s\"'<>|,;)\]}]*"
)
_WINDOWS_ABS_PATH = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:(?:\\|/(?!/))[^\s\"'<>|,;)\]}]*")
_UNC_PATH = re.compile(r"\\\\[A-Za-z0-9._$-]+\\[^\s\"'<>|,;)\]}]*")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


class EvidenceBundleError(ValueError):
    """The run cannot be bundled. ``reason`` is a short typed label."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class EvidenceBundleFailure(str, Enum):
    """Typed reasons a bundle check fails closed."""

    MANIFEST_MALFORMED = "manifest_malformed"
    MANIFEST_DIGEST_MISMATCH = "manifest_digest_mismatch"
    UNSAFE_ENTRY = "unsafe_entry"
    FILE_MISSING = "file_missing"
    FILE_ADDED = "file_added"
    FILE_DIGEST_MISMATCH = "file_digest_mismatch"
    SENSITIVE_CONTENT = "sensitive_content"
    RECEIPT_INCONSISTENT = "receipt_inconsistent"
    VALIDATOR_MISMATCH = "validator_mismatch"
    VERIFICATION_FAILED = "verification_failed"
    SCORE_MISMATCH = "score_mismatch"


@dataclass(frozen=True)
class EvidenceBundleReceipt:
    """Versioned result of :func:`check_evidence_bundle`; holds no host path."""

    status: str
    reason: EvidenceBundleFailure | None
    detail: str
    checks: tuple[dict, ...]
    bundle_schema: str | None = None
    files_digest: str | None = None
    code_sha256: str | None = None
    validator_sha256: str | None = None
    claimed_scores: dict = field(default_factory=dict)
    recomputed_scores: dict = field(default_factory=dict)
    score_tolerance: float = EVIDENCE_SCORE_TOLERANCE
    schema: str = EVIDENCE_BUNDLE_RECEIPT_SCHEMA
    boundary: str = EVIDENCE_BOUNDARY

    @property
    def passed(self) -> bool:
        return self.status == "passed"

    def to_dict(self) -> dict:
        return {
            "schema": self.schema, "status": self.status,
            "reason": self.reason.value if self.reason is not None else None,
            "detail": self.detail, "checks": [dict(check) for check in self.checks],
            "bundle_schema": self.bundle_schema, "files_digest": self.files_digest,
            "code_sha256": self.code_sha256, "validator_sha256": self.validator_sha256,
            "claimed_scores": dict(self.claimed_scores),
            "recomputed_scores": dict(self.recomputed_scores),
            "score_tolerance": self.score_tolerance,
            "verifier_process": {"python": sys.version.split()[0],
                                 "scoring": "fresh python -I worker per split"},
            "boundary": self.boundary,
        }


def _lf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def evidence_file_sha256(data: bytes) -> str:
    """Digest of ``data`` with CRLF normalized to LF (checkout-safe)."""
    return _sha(_lf(data))


def evidence_files_digest(files: dict) -> str:
    """SHA-256 binding the content-addressed file list of a bundle."""
    canonical = json.dumps(files, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                           allow_nan=False)
    return _sha(canonical.encode("ascii"))


def _sanitize_text(text: str, replacements: tuple[tuple[str, str], ...] = ()) -> str:
    for needle, placeholder in replacements:
        if needle:
            text = text.replace(needle, placeholder)
    text = _UNC_PATH.sub(_PLACEHOLDER_ABS, text)
    text = _WINDOWS_ABS_PATH.sub(_PLACEHOLDER_ABS, text)
    text = _POSIX_ABS_PATH.sub(_PLACEHOLDER_ABS, text)
    return redact_sensitive_text(text)


def _sanitize_value(value, replacements: tuple[tuple[str, str], ...] = ()):
    if isinstance(value, str):
        return _sanitize_text(value, replacements)
    if isinstance(value, list):
        return [_sanitize_value(item, replacements) for item in value]
    if isinstance(value, dict):
        return {_sanitize_text(str(key), replacements): _sanitize_value(item, replacements)
                for key, item in value.items()}
    return value


def _host_replacements(root_dir: Path, label: str = _PLACEHOLDER_RUN) -> tuple[tuple[str, str], ...]:
    pairs = []
    for root in {str(root_dir), str(root_dir.resolve()), str(root_dir.absolute())}:
        for variant in {root, root.replace("\\", "/")}:
            pairs.append((variant, label))
    try:
        home = str(Path.home())
    except (KeyError, RuntimeError):
        home = ""
    if len(home) > 1:
        pairs.extend([(home, _PLACEHOLDER_HOME), (home.replace("\\", "/"), _PLACEHOLDER_HOME)])
    # Longest first, so a run inside the home directory keeps its own label.
    return tuple(sorted(set(pairs), key=lambda pair: -len(pair[0])))


def _json_loads_strict(text: str):
    def reject(token):
        raise ValueError(f"non-finite JSON number {token}")
    return json.loads(text, parse_constant=reject)


def _dump_json(value) -> str:
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n"


def _dump_jsonl_row(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False)


def _sanitize_record(name: str, raw: bytes, replacements) -> bytes:
    """LF-normalized, redacted, host-path-free copy of one run record."""
    text = _lf(raw).decode("utf-8")
    if name.endswith(".json"):
        return _dump_json(_sanitize_value(_json_loads_strict(text), replacements)).encode("ascii")
    lines = []
    for line in text.split("\n"):
        if not line.strip():
            continue
        try:
            lines.append(_dump_jsonl_row(_sanitize_value(_json_loads_strict(line), replacements)))
        except ValueError:
            # Quarantined or torn rows stay text, but are still sanitized.
            lines.append(_sanitize_text(line, replacements))
    return ("\n".join(lines) + "\n" if lines else "").encode("utf-8")


def _finite_score(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def _within(a: float | None, b: float | None, tolerance: float) -> bool:
    return a is not None and b is not None and abs(a - b) <= tolerance


def _split_receipt(evidence: dict, include_metrics: bool) -> dict:
    record = {key: evidence.get(key) for key in ("entrypoint", "status", "correctness", "score")}
    if include_metrics and isinstance(evidence.get("metrics"), dict):
        record["metrics"] = {key: value for key, value in sorted(evidence["metrics"].items())
                             if _finite_score(value) is not None or isinstance(value, bool)}
    return record


def export_evidence_bundle(run_dir: str | os.PathLike[str],
                           destination: str | os.PathLike[str]) -> dict:
    """Write a portable verified evidence bundle for a saved alpha run.

    ``destination`` must not exist. The candidate is the run's
    ``best_workspace`` primary, which must equal the best history program
    (after LF normalization) and must pass fresh training and held-out
    verification with the installed bundled validator; its training score
    must reproduce the run's recorded ``quality``. Returns the bundle
    manifest. Raises :class:`EvidenceBundleError`; nothing is left behind.
    Executes candidate code in local subprocesses (not a sandbox).
    """
    run_path = Path(run_dir)
    dest = Path(destination)
    if dest.exists() or dest.is_symlink():
        raise EvidenceBundleError("destination_exists", "bundle destination already exists")
    try:
        inspection = inspect_run(run_path)
    except (OSError, ValueError, UnicodeError) as exc:
        raise EvidenceBundleError("run_unreadable", f"run records are unreadable: {exc}") from exc
    if inspection.workspace is None:
        raise EvidenceBundleError("no_candidate", "run has no recoverable candidate workspace")
    primary, workspace = inspection.workspace
    if set(workspace) != {primary} or primary != "seed.py":
        raise EvidenceBundleError("unsupported_workspace",
                                  "evidence bundles support the single-file seed.py alpha task")
    try:
        raw = read_exported_primary(run_path, primary)
    except (OSError, ValueError) as exc:
        raise EvidenceBundleError("best_workspace_unreadable", str(exc)) from exc
    code = _lf(raw)
    if code != _lf(workspace[primary].encode("utf-8")):
        raise EvidenceBundleError("best_workspace_not_in_history",
                                  "best_workspace differs from the best history program")
    replacements = _host_replacements(run_path)
    try:
        code_text = code.decode("utf-8")
    except UnicodeError as exc:
        raise EvidenceBundleError("best_workspace_unreadable", str(exc)) from exc
    if _sanitize_text(code_text, replacements) != code_text:
        raise EvidenceBundleError(
            "candidate_contains_sensitive_text",
            "the candidate contains a host path or credential-like text; it cannot be bundled unchanged")

    verification = verify_candidate(code)
    claimed = {}
    for split in _EVIDENCE_SPLITS:
        evidence = verification[split]
        score = _finite_score(evidence.get("score"))
        if evidence.get("status") != "completed" or evidence.get("correctness") is not True or score is None:
            raise EvidenceBundleError(
                "verification_failed", f"fresh {split} verification did not pass ({evidence.get('status')})")
        claimed[split] = score
    recorded = _finite_score(_object(inspection.best.get("metrics")).get(_EVIDENCE_PRIMARY_METRIC))
    if not _within(recorded, claimed["training"], EVIDENCE_SCORE_TOLERANCE):
        raise EvidenceBundleError(
            "run_score_not_reproduced",
            f"fresh training score {claimed['training']!r} differs from the run's recorded {recorded!r}")

    contents: dict[str, bytes] = {f"{EVIDENCE_WORKSPACE_DIR}/{primary}": code}
    records = list(EVIDENCE_RUN_RECORDS) + sorted(
        path.name for path in run_path.glob("*_invalid.jsonl") if path.name not in EVIDENCE_RUN_RECORDS)
    for name in records:
        source = run_path / name
        if source.is_symlink() or not source.is_file():
            continue
        try:
            contents[f"{EVIDENCE_RUN_DIR}/{name}"] = _sanitize_record(
                name, _bytes(source, MAX_MANIFEST_BYTES), replacements)
        except (OSError, ValueError, UnicodeError) as exc:
            raise EvidenceBundleError("run_record_unreadable", f"{name}: {exc}") from exc
    if f"{EVIDENCE_RUN_DIR}/manifest.json" not in contents:
        raise EvidenceBundleError("run_unreadable", "run has no manifest.json")
    receipt = {
        "schema": EVIDENCE_EXPORT_RECEIPT_SCHEMA,
        "code_sha256": _sha(code),
        "validator_sha256": verification["validator_sha256"],
        # Held-out split: score and status only, never cases or per-case metrics.
        "training": _split_receipt(verification["training"], include_metrics=True),
        "holdout": _split_receipt(verification["holdout"], include_metrics=False),
        "boundary": EVIDENCE_BOUNDARY,
    }
    contents[EVIDENCE_EXPORT_RECEIPT] = _dump_json(receipt).encode("ascii")
    files = {rel: {"sha256": evidence_file_sha256(data), "bytes": len(data)}
             for rel, data in sorted(contents.items())}
    manifest = {
        "schema": EVIDENCE_BUNDLE_SCHEMA,
        "problem": "bin_packing",
        "primary_file": primary,
        "candidate": f"{EVIDENCE_WORKSPACE_DIR}/{primary}",
        "code_sha256": _sha(code),
        "validator_sha256": verification["validator_sha256"],
        "primary_metric": _EVIDENCE_PRIMARY_METRIC,
        "claimed_scores": claimed,
        "source_run": {
            "runtime_status": inspection.runtime_status,
            "best_program_id": _sanitize_value(inspection.best.get("id"), replacements),
            "recorded_score": recorded,
        },
        "export_receipt": EVIDENCE_EXPORT_RECEIPT,
        "digest_normalization": EVIDENCE_DIGEST_NORMALIZATION,
        "redaction": "libreevolve.redaction.v2+host_paths",
        "files": files,
        "files_digest": evidence_files_digest(files),
        "boundary": EVIDENCE_BOUNDARY,
    }
    staging = dest.with_name(dest.name + ".partial")
    if staging.exists() or staging.is_symlink():
        raise EvidenceBundleError("destination_exists", "an earlier partial bundle is in the way")
    try:
        staging.mkdir(parents=True)
        for rel, data in contents.items():
            target = staging.joinpath(*rel.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        (staging / EVIDENCE_BUNDLE_MANIFEST).write_bytes(_dump_json(manifest).encode("ascii"))
        os.replace(staging, dest)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return manifest


class _BundleFailed(Exception):
    def __init__(self, reason: EvidenceBundleFailure, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


def _safe_relpath(rel: object) -> bool:
    if not isinstance(rel, str) or not rel or "\\" in rel or rel.startswith("/") or ":" in rel:
        return False
    parts = rel.split("/")
    return all(part not in ("", ".", "..") for part in parts) and rel != EVIDENCE_BUNDLE_MANIFEST


def _check_bundle_manifest(bundle: Path) -> dict:
    fail = EvidenceBundleFailure.MANIFEST_MALFORMED
    path = bundle / EVIDENCE_BUNDLE_MANIFEST
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("missing or not a plain file")
        manifest = _json_loads_strict(_lf(_bytes(path, MAX_MANIFEST_BYTES)).decode("utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise _BundleFailed(fail, f"cannot read {EVIDENCE_BUNDLE_MANIFEST}: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("schema") != EVIDENCE_BUNDLE_SCHEMA:
        raise _BundleFailed(fail, "unsupported bundle schema")
    problems = []
    files = manifest.get("files")
    if not isinstance(files, dict) or not files or len(files) > EVIDENCE_MAX_FILES or not all(
        _safe_relpath(rel) and isinstance(entry, dict) and isinstance(entry.get("sha256"), str)
        and _SHA256_RE.fullmatch(entry["sha256"]) and type(entry.get("bytes")) is int
        for rel, entry in files.items()
    ):
        problems.append("files")
    for key in ("files_digest", "code_sha256", "validator_sha256"):
        if not isinstance(manifest.get(key), str) or not _SHA256_RE.fullmatch(manifest[key]):
            problems.append(key)
    for key in ("candidate", "export_receipt"):
        if not isinstance(files, dict) or not isinstance(manifest.get(key), str) or manifest[key] not in files:
            problems.append(key)
    claimed = manifest.get("claimed_scores")
    if not isinstance(claimed, dict) or any(_finite_score(claimed.get(s)) is None for s in _EVIDENCE_SPLITS):
        problems.append("claimed_scores")
    if problems:
        raise _BundleFailed(fail, "malformed bundle manifest fields: " + ", ".join(problems))
    return manifest


def _bundle_tree(bundle: Path) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for current, dirs, names in os.walk(bundle, followlinks=False):
        here = Path(current)
        for name in sorted(dirs + names):
            entry = here / name
            rel = entry.relative_to(bundle).as_posix()
            if entry.is_symlink() or (getattr(os.path, "isjunction", None) and os.path.isjunction(entry)):
                raise _BundleFailed(EvidenceBundleFailure.UNSAFE_ENTRY, f"link in bundle: {rel}")
            if name in names:
                if not entry.is_file():
                    raise _BundleFailed(EvidenceBundleFailure.UNSAFE_ENTRY, f"not a regular file: {rel}")
                if rel != EVIDENCE_BUNDLE_MANIFEST:
                    found[rel] = entry
        if len(found) > EVIDENCE_MAX_FILES:
            raise _BundleFailed(EvidenceBundleFailure.FILE_ADDED, "bundle holds too many files")
    return found


def _check_sanitized(rel: str, data: bytes) -> None:
    text = _lf(data).decode("utf-8")
    if rel.endswith(".json"):
        value = _json_loads_strict(text)
        clean = _sanitize_value(value) == value
    elif rel.endswith(".jsonl"):
        clean = True
        for line in text.split("\n"):
            if not line.strip():
                continue
            try:
                value = _json_loads_strict(line)
                clean = clean and _sanitize_value(value) == value
            except ValueError:
                clean = clean and _sanitize_text(line) == line
    else:
        clean = _sanitize_text(text) == text
    if not clean:
        raise _BundleFailed(EvidenceBundleFailure.SENSITIVE_CONTENT,
                            f"{rel} holds a host path or credential-like text")


def check_evidence_bundle(bundle_dir: str | os.PathLike[str], *,
                          score_tolerance: float = EVIDENCE_SCORE_TOLERANCE) -> EvidenceBundleReceipt:
    """Check a bundle offline and re-score it in fresh isolated workers.

    Never raises for a bad bundle; returns a receipt whose ``reason`` is the
    first failed check. ``score_tolerance`` is the caller's absolute
    tolerance; a tolerance stored in the bundle is never trusted.
    """
    if isinstance(score_tolerance, bool) or not isinstance(score_tolerance, (int, float)) or not (
            math.isfinite(score_tolerance) and score_tolerance >= 0):
        raise ValueError("score_tolerance must be a finite number >= 0")
    bundle = Path(bundle_dir)
    checks: list[dict] = []
    state: dict = {"claimed_scores": {}, "recomputed_scores": {}}

    def passed(name: str, detail: str = "") -> None:
        checks.append({"check": name, "passed": True, "detail": detail})

    try:
        manifest = _check_bundle_manifest(bundle)
        state.update(bundle_schema=manifest["schema"], code_sha256=manifest["code_sha256"],
                     validator_sha256=manifest["validator_sha256"],
                     claimed_scores={s: float(manifest["claimed_scores"][s]) for s in _EVIDENCE_SPLITS})
        passed("manifest", EVIDENCE_BUNDLE_SCHEMA)

        files = manifest["files"]
        digest = evidence_files_digest(files)
        if digest != manifest["files_digest"]:
            raise _BundleFailed(EvidenceBundleFailure.MANIFEST_DIGEST_MISMATCH,
                                "files_digest does not bind the manifest's file list")
        state["files_digest"] = digest
        passed("files_digest", digest)

        try:
            tree = _bundle_tree(bundle)
        except OSError as exc:
            raise _BundleFailed(EvidenceBundleFailure.UNSAFE_ENTRY, f"cannot walk bundle: {exc}") from exc
        missing = sorted(set(files) - set(tree))
        if missing:
            raise _BundleFailed(EvidenceBundleFailure.FILE_MISSING, f"missing bundle files: {missing}")
        added = sorted(set(tree) - set(files))
        if added:
            raise _BundleFailed(EvidenceBundleFailure.FILE_ADDED, f"unlisted bundle files: {added}")
        contents: dict[str, bytes] = {}
        changed = []
        for rel in sorted(files):
            try:
                data = _bytes(tree[rel], MAX_MANIFEST_BYTES)
            except (OSError, ValueError) as exc:
                raise _BundleFailed(EvidenceBundleFailure.FILE_DIGEST_MISMATCH, f"{rel}: {exc}") from exc
            if evidence_file_sha256(data) != files[rel]["sha256"]:
                changed.append(rel)
            contents[rel] = _lf(data)
        if changed:
            raise _BundleFailed(EvidenceBundleFailure.FILE_DIGEST_MISMATCH, f"changed bundle files: {changed}")
        passed("file_digests", f"{len(files)} file(s) match; no file added or missing")

        try:
            for rel, data in contents.items():
                _check_sanitized(rel, data)
        except (ValueError, UnicodeError) as exc:
            raise _BundleFailed(EvidenceBundleFailure.SENSITIVE_CONTENT, f"unreadable bundle text: {exc}") from exc
        passed("sanitized", "no host path or credential-like text")

        code = contents[manifest["candidate"]]
        if _sha(code) != manifest["code_sha256"]:
            raise _BundleFailed(EvidenceBundleFailure.RECEIPT_INCONSISTENT,
                                "candidate bytes differ from code_sha256")
        try:
            export_receipt = _json_loads_strict(contents[manifest["export_receipt"]].decode("utf-8"))
        except (ValueError, UnicodeError) as exc:
            raise _BundleFailed(EvidenceBundleFailure.RECEIPT_INCONSISTENT, f"export receipt: {exc}") from exc
        if (not isinstance(export_receipt, dict)
                or export_receipt.get("schema") != EVIDENCE_EXPORT_RECEIPT_SCHEMA
                or export_receipt.get("code_sha256") != manifest["code_sha256"]
                or export_receipt.get("validator_sha256") != manifest["validator_sha256"]):
            raise _BundleFailed(EvidenceBundleFailure.RECEIPT_INCONSISTENT,
                                "export receipt does not bind this candidate and validator")
        passed("export_receipt", EVIDENCE_EXPORT_RECEIPT_SCHEMA)

        try:
            validator = _bytes(BUNDLED_PROBLEM / "validate.py")
        except (OSError, ValueError) as exc:
            raise _BundleFailed(EvidenceBundleFailure.VALIDATOR_MISMATCH, f"installed validator: {exc}") from exc
        if _sha(validator) != manifest["validator_sha256"]:
            raise _BundleFailed(EvidenceBundleFailure.VALIDATOR_MISMATCH,
                                "installed bundled validator differs from the one the bundle was verified with")
        passed("validator", manifest["validator_sha256"])

        splits = _verify_splits(code, validator)
        for split in _EVIDENCE_SPLITS:
            evidence = splits[split]
            score = _finite_score(evidence.get("score"))
            state["recomputed_scores"][split] = score
            if evidence.get("status") != "completed" or evidence.get("correctness") is not True or score is None:
                raise _BundleFailed(EvidenceBundleFailure.VERIFICATION_FAILED,
                                    f"fresh {split} verification did not pass ({evidence.get('status')})")
        passed("fresh_verification", "training and held-out workers completed and correct")

        for split in _EVIDENCE_SPLITS:
            recomputed = state["recomputed_scores"][split]
            claims = [("manifest", state["claimed_scores"][split]),
                      ("export receipt", _finite_score(_object(export_receipt.get(split)).get("score")))]
            if split == "training":
                claims.append(("source run", _finite_score(_object(manifest.get("source_run")).get("recorded_score"))))
            for source, claim in claims:
                if not _within(recomputed, claim, float(score_tolerance)):
                    raise _BundleFailed(EvidenceBundleFailure.SCORE_MISMATCH,
                                        f"recomputed {split} score {recomputed!r} differs from the {source} claim {claim!r}")
        passed("scores", f"recomputed scores match every claim within {float(score_tolerance)!r}")
    except _BundleFailed as failure:
        detail = _sanitize_text(failure.detail, _host_replacements(bundle, "<bundle>"))[:1000]
        checks.append({"check": failure.reason.value, "passed": False, "detail": detail})
        return EvidenceBundleReceipt(status="failed", reason=failure.reason, detail=detail,
                                     checks=tuple(checks), score_tolerance=float(score_tolerance), **state)
    return EvidenceBundleReceipt(status="passed", reason=None, detail="", checks=tuple(checks),
                                 score_tolerance=float(score_tolerance), **state)
