"""Offline privacy and graph contracts for portable trace projections."""
import json

import pytest

from libreevolve.tools.trace_export import TraceExportError, export_history_jsonl, export_run_jsonl


def row(pid, parent=None, **kwargs):
    return {"id": pid, "parent_id": parent, "generation": 0, "code": "x = 1\n",
            "metrics": {}, "metadata": {}, **kwargs}


def test_branches_seeds_and_order_are_deterministic():
    rows = [row("z", "a", code="x = 2\n"), row("b"), row("a"),
            row("y", "a", code="x = 3\n"), row("q", "z", code="x = 1\n")]
    text = export_history_jsonl(rows)
    assert text == export_history_jsonl(list(reversed(rows)))
    records = [json.loads(line) for line in text.splitlines()]
    assert len(records) == 5
    roots = [r for r in records if r["parent_id"] is None]
    assert len(roots) == 2 and all(r["edit_class"] is None for r in roots)
    ids = {r["id"] for r in records}
    assert all(r["parent_id"] in ids for r in records if r["parent_id"] is not None)
    assert sum(r["edit_class"] == "reversion" for r in records) == 1
    assert all(r["schema"] == "libreevolve.trace_projection.v1" for r in records)
    assert all(r["root_id"] in {s["id"] for s in roots} for r in records)


@pytest.mark.parametrize("rows", [
    [row("a"), row("a")], [row("a", "missing")],
    [row("a", "b"), row("b", "a")], [row("a", "a")],
    [row("", None)], [row("a", 5)],
])
def test_invalid_graph_rejected(rows):
    with pytest.raises(TraceExportError):
        export_history_jsonl(rows)


def test_privacy_counts_metrics_and_attribution(tmp_path):
    sentinel = "PRIVATE_SENTINEL_987"
    rows = [row(sentinel, files={f"{sentinel}.py": "x = 1\n", "other": "a\n"},
                metrics={sentinel: 2, "nan": float("nan"), "bool": True}),
            row("child", sentinel, files={f"{sentinel}.py": "x = 2\n", "other": "a\nb\n"},
                metrics={sentinel: 3, "bad": "value", "infinite": float("inf")},
                metadata={"island_id": 4, "model": sentinel, "prompt": sentinel,
                          "llm_calls": [{"model": sentinel}]} )]
    (tmp_path / "history.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    text = export_run_jsonl(tmp_path)
    assert sentinel not in text and "other" not in text and "NaN" not in text
    records = [json.loads(line) for line in text.splitlines()]
    child = next(r for r in records if r["parent_id"] is not None)
    assert child["island"] == 4
    assert len(child["changes"]) == 2
    assert sum(c["lines_added"] for c in child["changes"]) == 2
    assert sum(c["lines_deleted"] for c in child["changes"]) == 1
    assert len(child["metrics"]) == 1 and child["metrics"][0]["value"] == 3
    assert child["models"] in ([], ["unknown"])
    seed = next(r for r in records if r["parent_id"] is None)
    assert child["metrics"][0]["id"] == seed["metrics"][0]["id"]


def test_missing_source_is_not_a_deletion():
    child = row("child", "root")
    del child["code"]
    records = [json.loads(line) for line in export_history_jsonl([row("root"), child]).splitlines()]
    edge = next(r for r in records if r["parent_id"])
    assert edge["changes"] is None
    assert edge["edit_class"] == "unclassifiable"


def test_recorded_lineage_parent_conflict_rejected():
    from libreevolve.core.proposal_lineage import build_proposal_lineage

    child = row("child", "root")
    child["metadata"]["proposal_lineage"] = build_proposal_lineage(
        program_id="child", generation=0, parent_id="other", lineage=[], metadata={})
    with pytest.raises(TraceExportError):
        export_history_jsonl([row("root"), row("other"), child])


def test_model_allowlist_and_opaque_file_identity():
    rows = [row("root", files={"one.py": "a\n"}),
            row("a", "root", files={"one.py": "b\n"},
                metadata={"llm_calls": [{"model": "gpt-5.6-luna"}]}),
            row("b", "a", files={"one.py": "c\n"},
                metadata={"llm_calls": [{"model": "private-model"}]})]
    records = [json.loads(line) for line in export_history_jsonl(rows).splitlines()]
    children = [r for r in records if r["parent_id"]]
    assert {tuple(r["models"]) for r in children} == {("gpt-5.6-luna",), ("unknown",)}
    assert children[0]["changes"][0]["file_id"] == children[1]["changes"][0]["file_id"]
