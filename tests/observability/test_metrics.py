"""Offline tests for bounded run observability metrics (no model requests)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from libreevolve.core.run_inspection import (
    OBSERVABILITY_METRICS_SCHEMA,
    ErrorTaxonomy,
    LatencyWindow,
    RunInspectionError,
    RunMetricsCollector,
    build_run_observability_metrics,
    classify_error_text,
    inspect_run,
    render_observability_summary,
)


FAKE_SECRET = "sk-" + "proj-" + "abcdefghijklmnopqrstuvwxyz123456"  # pragma: allowlist secret
HOST_PATH = "/home/example-user/private/evaluator.py"
PROMPT_TEXT = "PROMPT-BODY-should-stay-private"


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _write_jsonl(path: Path, rows: list[object], *, extra_lines: list[str] = ()) -> None:
    lines = [json.dumps(row) for row in rows]
    lines.extend(extra_lines)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _history_row(program_id: str, *, call_ids: list[str], elapsed: float, error=None):
    return {
        "id": program_id,
        "code": "print('candidate source')",
        "fitness": 0.5,
        "generation": 1,
        "parent_id": "seed",
        "metadata": {"llm_calls": [{"id": cid, "prompt": PROMPT_TEXT} for cid in call_ids]},
        "metrics": {"score": 0.5},
        "evaluation": {
            "fitness": 0.5,
            "is_valid": error is None,
            "error": error,
            "elapsed_sec": elapsed,
            "stdout": "stdout text",
            "stderr": "",
            "stages": [
                {"name": "smoke", "passed": True, "error": None, "elapsed_sec": elapsed / 2},
                {
                    "name": "full",
                    "passed": error is None,
                    "error": error,
                    "elapsed_sec": elapsed / 2,
                },
            ],
        },
    }


def _make_run(tmp_path: Path) -> Path:
    run = tmp_path / "run"
    run.mkdir()
    _write_jsonl(
        run / "history.jsonl",
        [
            _history_row("prog-a", call_ids=["call-1", "call-2"], elapsed=2.0),
            _history_row(
                "prog-b",
                call_ids=["call-3"],
                elapsed=4.0,
                error=f"Traceback ValueError: bad input at {HOST_PATH} key={FAKE_SECRET}",
            ),
        ],
    )
    _write_jsonl(
        run / "failure_history.jsonl",
        [
            {
                "program_id": "prog-c",
                "generation": 2,
                "diff_error": f"SEARCH block not found in {HOST_PATH}",
                "evaluation": {"is_valid": None, "error": None, "stages": []},
            },
            {
                "program_id": "prog-d",
                "generation": 2,
                "diff_error": None,
                "is_valid": False,
                "evaluation": {"is_valid": False, "error": "evaluation timed out after 5s"},
            },
            {
                "program_id": "prog-b",
                "archive_admission": {"admitted": False},
                "admission_reason": "not_improving_cell",
                "evaluation": {"is_valid": True, "error": None},
            },
        ],
    )
    _write_jsonl(
        run / "llm_calls.jsonl",
        [
            {
                "record_type": "call",
                "id": "call-1",
                "status": "error",
                "latency_sec": 1.5,
                "error_type": "ProviderCallTimeoutError",
                "provider_failure_category": "timeout",
                "error": f"provider refused key {FAKE_SECRET} reading {HOST_PATH}",
                "prompt": PROMPT_TEXT,
            },
            {
                "record_type": "call",
                "id": "call-2",
                "status": "ok",
                "latency_sec": 0.5,
                "usage": {"total_tokens": 120},
                "cost_estimate": {"cost_microusd": 30},
                "output": "model output text",
            },
            {"record_type": "call", "id": "call-3", "status": "ok", "latency_sec": 1.0},
            {"record_type": "reward", "call_id": "call-2", "reward": 1.0},
        ],
        extra_lines=["{not json", "[1, 2]"],
    )
    _write_jsonl(
        run / "archive_events.jsonl",
        [
            {
                "event_type": "admission",
                "program_id": "prog-a",
                "admitted": True,
                "reason": "new_cell",
                "sampling_eligible": True,
            },
            {
                "event_type": "admission",
                "program_id": "prog-b",
                "admitted": False,
                "reason": "not_improving_cell",
                "sampling_eligible": False,
            },
            {"event_type": "migration", "program_id": "prog-a"},
        ],
    )
    (run / "manifest.json").write_text(
        json.dumps(
            {
                "runtime": {
                    "status": "completed",
                    "stop_reason": "max_evaluations",
                    "limits": {"max_evaluations": 10, "max_llm_calls": 4},
                    "consumed": {
                        "evaluations": 5,
                        "llm_calls": 3,
                        "runtime_seconds": 20.0,
                        "llm_tokens": 120,
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    return run


# --- bounded primitives -----------------------------------------------------


def test_latency_window_keeps_exact_totals_and_bounded_percentiles():
    window = LatencyWindow(capacity=4)
    for value in (10.0, 1.0, 2.0, 3.0, 4.0, 5.0):
        window.add(value)

    stats = window.to_dict()

    assert stats["count"] == 6
    assert stats["total_sec"] == pytest.approx(25.0)
    assert stats["min_sec"] == 1.0
    assert stats["max_sec"] == 10.0
    # Percentiles only see the four most recent samples: 2, 3, 4, 5.
    assert stats["percentile_window"] == 4
    assert stats["p50_sec"] == 3.0
    assert stats["p95_sec"] == 5.0


@pytest.mark.parametrize("bad", [-1.0, float("nan"), float("inf"), True, "1"])
def test_latency_window_rejects_invalid_samples(bad):
    with pytest.raises(ValueError):
        LatencyWindow().add(bad)


def test_latency_window_requires_positive_capacity():
    with pytest.raises(ValueError):
        LatencyWindow(capacity=0)


def test_error_taxonomy_caps_distinct_labels():
    taxonomy = ErrorTaxonomy(max_labels=2)
    for label in ("timeout", "timeout", "syntax_error", "memory", "rate_limited"):
        taxonomy.add(label)

    assert taxonomy.to_dict() == {"timeout": 2, "<other>": 2, "syntax_error": 1}
    assert taxonomy.total == 5


def test_error_taxonomy_replaces_unsafe_labels():
    taxonomy = ErrorTaxonomy()
    taxonomy.add(HOST_PATH)
    taxonomy.add(FAKE_SECRET)
    taxonomy.add("has spaces")

    assert taxonomy.to_dict() == {"<unlabeled>": 3}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("evaluation timed out after 5s", "timeout"),
        ("MemoryError raised", "memory"),
        ("Traceback ... ZeroDivisionError: division by zero", "ZeroDivisionError"),
        ("  File x, SyntaxError: invalid syntax", "syntax_error"),
        ("failed to apply diff hunk", "edit_apply_error"),
        ("HTTP 429 rate limit", "rate_limited"),
        ("something odd", "unclassified_error"),
        ("", "unknown_error"),
        (None, "unknown_error"),
    ],
)
def test_classify_error_text_maps_to_coarse_labels(text, expected):
    assert classify_error_text(text) == expected


def test_classify_error_text_never_echoes_paths_or_secrets():
    label = classify_error_text(f"bad thing at {HOST_PATH} with {FAKE_SECRET}")
    assert HOST_PATH not in label
    assert FAKE_SECRET not in label


# --- live collector with an injected clock ----------------------------------


def test_collector_times_blocks_with_injected_clock():
    clock = FakeClock()
    collector = RunMetricsCollector(clock)

    with collector.observe("llm_call", "prog-1"):
        clock.advance(2.0)
    with collector.observe("evaluation", "prog-1"):
        clock.advance(3.0)
    clock.advance(5.0)

    snapshot = collector.snapshot()

    assert snapshot["schema"] == OBSERVABILITY_METRICS_SCHEMA
    assert snapshot["wall_seconds"] == pytest.approx(10.0)
    llm = snapshot["stages"]["llm_call"]
    assert llm["count"] == 1 and llm["ok"] == 1 and llm["error"] == 0
    assert llm["latency"]["total_sec"] == pytest.approx(2.0)
    assert llm["throughput"]["per_wall_second"] == pytest.approx(0.1)
    assert llm["throughput"]["per_busy_second"] == pytest.approx(0.5)
    [trace] = snapshot["traces"]["items"]
    assert trace["trace_id"] == "prog-1"
    assert trace["stages"]["evaluation"]["latency_sec"] == pytest.approx(3.0)


def test_collector_records_errors_and_reraises_original_exception():
    clock = FakeClock()
    collector = RunMetricsCollector(clock)
    original = KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt) as raised:
        with collector.observe("evaluation", "prog-1"):
            clock.advance(1.25)
            raise original

    assert raised.value is original
    stage = collector.snapshot()["stages"]["evaluation"]
    assert stage["errors"] == {"KeyboardInterrupt": 1}
    assert stage["error_rate"] == 1.0
    assert stage["latency"]["max_sec"] == pytest.approx(1.25)


def test_collector_evicts_oldest_traces_and_bounds_memory():
    clock = FakeClock()
    collector = RunMetricsCollector(clock, max_traces=3, latency_window=2)
    for index in range(10):
        collector.record("proposal", f"prog-{index}", latency_sec=float(index))

    snapshot = collector.snapshot()

    assert snapshot["traces"]["retained"] == 3
    assert snapshot["traces"]["evicted"] == 7
    assert [t["trace_id"] for t in snapshot["traces"]["items"]] == [
        "prog-7",
        "prog-8",
        "prog-9",
    ]
    latency = snapshot["stages"]["proposal"]["latency"]
    assert latency["count"] == 10
    assert latency["percentile_window"] == 2


def test_collector_hashes_unsafe_trace_ids_and_rejects_bad_input():
    collector = RunMetricsCollector(FakeClock())
    collector.record("proposal", HOST_PATH, latency_sec=None, error_category=FAKE_SECRET)

    snapshot = collector.snapshot()
    rendered = json.dumps(snapshot)
    assert HOST_PATH not in rendered
    assert FAKE_SECRET not in rendered
    [trace] = snapshot["traces"]["items"]
    assert trace["trace_id"].startswith("trace-")
    assert snapshot["stages"]["proposal"]["latency_unknown"] == 1

    with pytest.raises(ValueError):
        collector.record("proposal", "p", latency_sec=-1.0)
    with pytest.raises(ValueError):
        collector.record("bad stage/name", "p", latency_sec=1.0)


# --- saved-run replay and trace joins ---------------------------------------


def test_saved_run_traces_join_proposal_llm_evaluation_and_archive(tmp_path):
    metrics = build_run_observability_metrics(_make_run(tmp_path))

    traces = {t["trace_id"]: t for t in metrics["traces"]["items"]}
    trace_a = traces["prog-a"]
    assert set(trace_a["stages"]) == {"proposal", "llm_call", "evaluation", "archive"}
    assert trace_a["llm_call_count"] == 2
    assert trace_a["stages"]["llm_call"] == {"count": 2, "error": 1, "latency_sec": 2.0}
    assert trace_a["stages"]["evaluation"]["latency_sec"] == pytest.approx(2.0)
    assert trace_a["archive"] == {
        "admitted": True,
        "reason": "new_cell",
        "sampling_eligible": True,
    }
    assert trace_a["errors"] == [{"stage": "llm_call", "category": "timeout"}]

    trace_b = traces["prog-b"]
    assert trace_b["archive"]["admitted"] is False
    assert {"stage": "evaluation", "category": "ValueError"} in trace_b["errors"]
    assert {"stage": "archive", "category": "not_improving_cell"} in trace_b["errors"]

    assert traces["prog-c"]["errors"] == [{"stage": "proposal", "category": "edit_apply_error"}]
    assert traces["prog-d"]["errors"] == [{"stage": "evaluation", "category": "timeout"}]


def test_saved_run_stage_latency_error_taxonomy_and_throughput(tmp_path):
    metrics = build_run_observability_metrics(_make_run(tmp_path))
    stages = metrics["stages"]

    assert metrics["wall_seconds"] == 20.0
    # Two history proposals, one edit failure and one pre-admission eval failure;
    # the archive-rejected failure row is not double counted.
    assert stages["proposal"]["count"] == 4
    assert stages["proposal"]["errors"] == {"edit_apply_error": 1}

    llm = stages["llm_call"]
    assert (llm["count"], llm["ok"], llm["error"]) == (3, 2, 1)
    assert llm["errors"] == {"timeout": 1}
    assert llm["latency"]["total_sec"] == pytest.approx(3.0)
    assert llm["latency"]["p50_sec"] == 1.0
    assert llm["throughput"]["per_wall_second"] == pytest.approx(3 / 20.0)
    assert llm["throughput"]["per_busy_second"] == pytest.approx(1.0)

    evaluation = stages["evaluation"]
    assert evaluation["count"] == 3
    assert evaluation["errors"] == {"ValueError": 1, "timeout": 1}
    assert evaluation["latency"]["count"] == 2
    assert evaluation["latency_unknown"] == 1

    assert metrics["evaluator_stages"]["smoke"]["ok"] == 2
    assert metrics["evaluator_stages"]["full"]["errors"] == {"ValueError": 1}

    assert stages["archive"]["count"] == 2
    assert metrics["archive"]["admitted"] == 1
    assert metrics["archive"]["rejected"] == 1
    assert metrics["archive"]["migration"] == 1
    assert metrics["archive"]["reasons"] == {"new_cell": 1, "not_improving_cell": 1}

    assert metrics["llm_reward_records"] == 1
    assert metrics["malformed_records"] == {"llm_calls.jsonl": 2}


def test_saved_run_budget_keeps_unknown_usage_unknown(tmp_path):
    budget = build_run_observability_metrics(_make_run(tmp_path))["budget"]

    assert budget["llm_tokens_reported"] == 120
    assert budget["llm_calls_without_token_usage"] == 2
    assert budget["llm_cost_microusd_estimated"] == 30
    assert budget["llm_calls_without_cost_estimate"] == 2
    manifest = budget["manifest"]
    assert manifest["stop_reason"] == "max_evaluations"
    assert manifest["dimensions"]["evaluations"] == {
        "consumed": 5.0,
        "limit": 10.0,
        "utilization": 0.5,
    }
    assert manifest["dimensions"]["llm_tokens"]["limit"] is None
    assert manifest["dimensions"]["llm_tokens"]["utilization"] is None


def test_saved_run_default_output_leaks_no_prompts_secrets_paths_or_raw_errors(tmp_path):
    rendered = json.dumps(build_run_observability_metrics(_make_run(tmp_path)))

    for forbidden in (
        FAKE_SECRET,
        HOST_PATH,
        "example-user",
        PROMPT_TEXT,
        "model output text",
        "candidate source",
        "stdout text",
        "provider refused",
        "bad input",
        "SEARCH block",
        str(tmp_path),
    ):
        assert forbidden not in rendered
    assert "excerpts" not in rendered


def test_saved_run_sensitive_opt_in_adds_scrubbed_bounded_excerpts(tmp_path):
    metrics = build_run_observability_metrics(_make_run(tmp_path), include_sensitive=True)
    rendered = json.dumps(metrics)

    assert metrics["include_sensitive"] is True
    traces = {t["trace_id"]: t for t in metrics["traces"]["items"]}
    kinds = {item["kind"] for item in traces["prog-a"]["excerpts"]}
    assert kinds == {"llm_error", "llm_prompt"}
    assert PROMPT_TEXT in rendered
    assert "provider refused" in rendered
    # Opt-in still keeps key-shaped secrets and host paths scrubbed.
    assert FAKE_SECRET not in rendered
    assert HOST_PATH not in rendered
    assert "<path>" in rendered
    assert "SEARCH block not found in <path>" in rendered
    for trace in traces.values():
        for excerpt in trace.get("excerpts", []):
            assert len(excerpt["text"]) <= 200 + len("...[truncated]")


def test_saved_run_rejects_non_boolean_opt_in_and_missing_dir(tmp_path):
    run = _make_run(tmp_path)
    with pytest.raises(ValueError):
        build_run_observability_metrics(run, include_sensitive="yes")
    with pytest.raises(RunInspectionError):
        build_run_observability_metrics(tmp_path / "missing")


def test_saved_run_trace_table_is_bounded(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    rows = [
        _history_row(f"prog-{index}", call_ids=[f"call-{index}"], elapsed=1.0)
        for index in range(20)
    ]
    _write_jsonl(run / "history.jsonl", rows)
    _write_jsonl(
        run / "llm_calls.jsonl",
        [
            {"record_type": "call", "id": f"call-{index}", "status": "ok", "latency_sec": 0.1}
            for index in range(20)
        ],
    )

    metrics = build_run_observability_metrics(run, max_traces=5, latency_window=3)

    assert metrics["traces"]["retained"] == 5
    assert metrics["traces"]["evicted"] == 15
    retained = [t["trace_id"] for t in metrics["traces"]["items"]]
    assert retained == [f"prog-{index}" for index in range(15, 20)]
    assert all(t["llm_call_count"] == 1 for t in metrics["traces"]["items"])
    assert metrics["stages"]["llm_call"]["count"] == 20
    assert metrics["stages"]["llm_call"]["latency"]["percentile_window"] == 3
    assert metrics["wall_seconds"] is None
    assert metrics["stages"]["llm_call"]["throughput"]["per_wall_second"] is None


def test_saved_run_caps_distinct_evaluator_stages(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    row = _history_row("prog-a", call_ids=[], elapsed=1.0)
    row["evaluation"]["stages"] = [
        {"name": f"stage{index}", "passed": True, "error": None, "elapsed_sec": 0.1}
        for index in range(6)
    ]
    _write_jsonl(run / "history.jsonl", [row])

    metrics = build_run_observability_metrics(run, max_evaluator_stages=3)

    assert set(metrics["evaluator_stages"]) == {"stage0", "stage1", "stage2", "<other>"}
    assert metrics["evaluator_stages"]["<other>"]["count"] == 3
    assert metrics["evaluator_stage_overflow"] == 3


def test_render_summary_uses_only_labels_and_numbers(tmp_path):
    summary = render_observability_summary(build_run_observability_metrics(_make_run(tmp_path)))

    assert summary.startswith("Observability: proposal n=4 err=1")
    assert "llm_call n=3 err=1 p50=1s p95=1.5s" in summary
    assert FAKE_SECRET not in summary and HOST_PATH not in summary
    assert render_observability_summary({"stages": {}}) is None
    assert render_observability_summary({}) is None


def test_inspect_run_exposes_observability_summary_for_legacy_history(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    _write_jsonl(run / "history.jsonl", [{"id": "p1", "code": "x = 1", "fitness": 1.0, "generation": 0}])
    _write_jsonl(
        run / "llm_calls.jsonl",
        [{"record_type": "call", "id": "c1", "status": "ok", "latency_sec": 0.25}],
    )

    result = inspect_run(run)

    assert result.observability_summary is not None
    assert "llm_call n=1 err=0" in result.observability_summary


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("failed in /home/u/x.py now", "failed in <path> now"),
        ("failed in C:\\Users\\u\\a.py now", "failed in <path> now"),
        ("search/replace and 1/2 stay", "search/replace and 1/2 stay"),
    ],
)
def test_sensitive_excerpts_scrub_posix_and_windows_host_paths(text, expected):
    from libreevolve.core.run_inspection import _sensitive_excerpt

    assert _sensitive_excerpt(text) == expected
