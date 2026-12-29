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
    with pytest.raises(TraceExportError, match="cannot read history"):
        export_run_jsonl(tmp_path)
    text = export_history_jsonl(rows)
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


@pytest.mark.parametrize("before,after", [
    pytest.param("x = 1", "x = 1\n", id="add-final-lf"),
    pytest.param("x = 1\n", "x = 1", id="remove-final-lf"),
    pytest.param("a\fb\n", "a\f\fb\n", id="form-feed"),
    pytest.param("a\u2028b\n", "a\u2028\u2028b\n", id="unicode-line-separator"),
    pytest.param("a\u2029b\n", "a\u2029\u2029b\n", id="unicode-paragraph-separator"),
])
def test_physical_line_replacement_counts(before, after):
    rows = [row("root", code=before), row("child", "root", code=after)]
    records = [json.loads(line) for line in export_history_jsonl(rows).splitlines()]
    child = next(record for record in records if record["parent_id"] is not None)
    assert child["changes"] == [{
        "file_id": "file-000001",
        "kind": "modified",
        "lines_added": 1,
        "lines_deleted": 1,
    }]


def test_line_endings_are_normalized_before_counting_changes():
    rows = [row("root", code="x = 1\r\ny = 2\r"), row("child", "root", code="x = 1\ny = 2\n")]
    records = [json.loads(line) for line in export_history_jsonl(rows).splitlines()]
    child = next(record for record in records if record["parent_id"] is not None)
    assert child["changes"] == []


@pytest.mark.parametrize("kind,lines_added,lines_deleted", [
    ("added", 2, 0),
    ("deleted", 0, 2),
])
def test_added_and_deleted_file_counts(kind, lines_added, lines_deleted):
    shared = {"keep.py": "x = 1\n"}
    extended = {**shared, "changed.txt": "first\nsecond\n", "empty.txt": ""}
    before, after = (shared, extended) if kind == "added" else (extended, shared)
    rows = [row("root", files=before), row("child", "root", files=after)]
    records = [json.loads(line) for line in export_history_jsonl(rows).splitlines()]
    child = next(record for record in records if record["parent_id"] is not None)
    assert child["changes"] == [
        {"file_id": "file-000001", "kind": kind,
         "lines_added": lines_added, "lines_deleted": lines_deleted},
        {"file_id": "file-000002", "kind": kind, "lines_added": 0, "lines_deleted": 0},
    ]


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


def test_copied_sibling_lineage_and_conflicting_evidence_rejected():
    from copy import deepcopy
    from libreevolve.core.proposal_lineage import build_proposal_lineage

    first = row("first", "root", generation=1,
                metadata={"llm_calls": [{"id": "one", "model": "gpt-5.6-luna"}]})
    second = row("second", "root", generation=2,
                 metadata={"llm_calls": [{"id": "two", "model": "private"}]})
    first["metadata"]["proposal_lineage"] = build_proposal_lineage(
        program_id="first", generation=1, parent_id="root", lineage=["root"],
        metadata=first["metadata"])
    second["metadata"]["proposal_lineage"] = deepcopy(first["metadata"]["proposal_lineage"])
    with pytest.raises(TraceExportError, match="identity"):
        export_history_jsonl([row("root"), first, second])
    second["metadata"]["proposal_lineage"]["program_id"] = "second"
    with pytest.raises(TraceExportError, match="generation"):
        export_history_jsonl([row("root"), first, second])
    second["metadata"]["proposal_lineage"]["generation"] = 2
    with pytest.raises(TraceExportError, match="calls"):
        export_history_jsonl([row("root"), first, second])


@pytest.mark.parametrize("conflict", ["stored_ancestors", "stored_root", "history_ancestors"])
def test_ancestry_evidence_must_match_graph(conflict):
    from libreevolve.core.proposal_lineage import build_proposal_lineage

    child = row("child", "a", lineage=["a"])
    stored = build_proposal_lineage(program_id="child", generation=0, parent_id="a",
                                    lineage=["a"], metadata={})
    child["metadata"]["proposal_lineage"] = stored
    if conflict == "stored_ancestors":
        stored["ancestor_ids"] = ["b"]
    elif conflict == "stored_root":
        stored["root_seed_id"] = "b"
    else:
        child["lineage"] = ["b"]
    with pytest.raises(TraceExportError):
        export_history_jsonl([row("a"), row("b"), child])


def test_missing_legacy_ancestry_is_derived():
    records = [json.loads(line) for line in export_history_jsonl(
        [row("a"), row("b"), row("child", "a"), row("grandchild", "child")]
    ).splitlines()]
    by_id = {record["id"]: record for record in records}
    assert by_id["program-000004"]["root_id"] == "program-000001"


def test_integer_metrics_round_trip_exactly():
    numbers = [9007199254740993, 10**400]
    result = json.loads(export_history_jsonl([row("a", metrics={"a": numbers[0], "b": numbers[1]},
                                                    fitness=numbers[0])]))
    assert [metric["value"] for metric in result["metrics"]] == numbers
    assert result["fitness"] == numbers[0]


@pytest.mark.parametrize("candidate,parent", [("seed", "root"), ("generated", None)])
def test_candidate_type_must_agree_with_parent(candidate, parent):
    child = row("child", parent, metadata={"candidate_type": candidate})
    with pytest.raises(TraceExportError):
        export_history_jsonl([row("root"), child])


def test_recorded_candidate_type_and_legacy_classification():
    from libreevolve.core.proposal_lineage import build_proposal_lineage

    stored = build_proposal_lineage(program_id="child", generation=0, parent_id="root",
                                    lineage=["root"], metadata={"candidate_type": "generated"})
    child = row("child", "root", metadata={"proposal_lineage": stored})
    assert export_history_jsonl([row("root", metadata={"candidate_type": "seed"}), child])
    stored["candidate_type"] = "seed"
    with pytest.raises(TraceExportError):
        export_history_jsonl([row("root"), child])
    stored["candidate_type"] = None
    assert export_history_jsonl([row("root"), child])


def test_parent_generation_cannot_exceed_child():
    with pytest.raises(TraceExportError, match="generation"):
        export_history_jsonl([row("root", generation=2), row("child", "root", generation=1)])
    assert len(export_history_jsonl([row("root", generation=2),
                                     row("child", "root", generation=2)]).splitlines()) == 2


def test_stored_call_ids_must_match_calls_without_metadata_calls():
    from libreevolve.core.proposal_lineage import build_proposal_lineage

    stored = build_proposal_lineage(
        program_id="child", generation=0, parent_id="root", lineage=["root"],
        metadata={"llm_calls": [{"id": "one", "model": "gpt-5.6-luna"},
                                {"model": "private"}, {"id": "two"}]})
    child = row("child", "root", metadata={"proposal_lineage": stored})
    assert export_history_jsonl([row("root"), child])
    stored["llm_call_ids"] = ["two", "one"]
    with pytest.raises(TraceExportError, match="calls"):
        export_history_jsonl([row("root"), child])


@pytest.mark.parametrize("fitness", [10**400, -(10**400)])
def test_large_integer_fitness_round_trips(fitness):
    records = [json.loads(line) for line in export_history_jsonl(
        [row("root", fitness=fitness), row("child", "root", fitness=fitness)]).splitlines()]
    assert all(record["fitness"] == fitness for record in records)


@pytest.mark.parametrize("mode", ["derived", "recorded", "recorded_only"])
def test_duplicate_call_ids_rejected(mode):
    from libreevolve.core.proposal_lineage import build_proposal_lineage

    metadata = {"llm_calls": [{"id": "same", "model": "gpt-5.6-luna"},
                              {"id": "same", "model": "private-model"}]}
    if mode != "derived":
        metadata["proposal_lineage"] = build_proposal_lineage(
            program_id="child", generation=0, parent_id="root", lineage=["root"],
            metadata=metadata)
    if mode == "recorded_only":
        del metadata["llm_calls"]
    with pytest.raises(TraceExportError, match="duplicate.*call"):
        export_history_jsonl([row("root"), row("child", "root", metadata=metadata)])


@pytest.mark.parametrize("fitness", [10**400, -(10**400)])
def test_large_integer_fitness_keeps_validity_for_edit_class(fitness):
    records = [json.loads(line) for line in export_history_jsonl([
        row("root", fitness=fitness, evaluation={"is_valid": True}, code="x = 1\n"),
        row("child", "root", fitness=1, evaluation={"is_valid": True}, code="x = 2\n"),
    ]).splitlines()]
    root = next(record for record in records if record["parent_id"] is None)
    child = next(record for record in records if record["parent_id"] is not None)
    assert root["fitness"] == fitness
    assert child["edit_class"] == "hyperparameter_tweak"


def record_lineage(program):
    from libreevolve.core.proposal_lineage import build_proposal_lineage

    stored = build_proposal_lineage(
        program_id=program["id"], generation=program["generation"],
        parent_id=program["parent_id"], lineage=[], metadata=program["metadata"])
    program["metadata"]["proposal_lineage"] = stored
    return stored


@pytest.mark.parametrize("recorded", [False, True])
def test_siblings_must_agree_on_shared_call(recorded):
    first = row("a", "root", metadata={"llm_calls": [{"id": "one", "model": "gpt-5.6-luna"}]})
    if recorded:
        record_lineage(first)
        del first["metadata"]["llm_calls"]
    call = {"id": "one", "response_model": "gpt-5.6-luna"}
    rows = [row("root"), first, row("b", "root", metadata={"llm_calls": [call]})]
    assert export_history_jsonl(rows)
    call["response_model"] = "private"
    with pytest.raises(TraceExportError, match="call"):
        export_history_jsonl(rows)


@pytest.mark.parametrize("generation", ["5", None, 1.0, -1, True])
@pytest.mark.parametrize("recorded", [False, True])
def test_invalid_history_generation(generation, recorded):
    root = row("root", generation=1)
    if recorded:
        record_lineage(root)
    root["generation"] = generation
    with pytest.raises(TraceExportError, match="generation"):
        export_history_jsonl([root, row("child", "root", generation=1)])


@pytest.mark.parametrize("field", ["parent_id", "root_seed_id"])
@pytest.mark.parametrize("value", [7, ""])
def test_invalid_stored_root_identity(field, value):
    root = row("root")
    record_lineage(root)[field] = value
    with pytest.raises(TraceExportError):
        export_history_jsonl([root])


@pytest.mark.parametrize("role", ["mutation", None])
@pytest.mark.parametrize("mode", ["derived", "recorded", "stored_only", "metadata_backend"])
def test_producing_call_backend(role, mode):
    metadata = {"backend_idx": 0, "llm_calls": [
        {"role": "mutation", "backend_idx": 0},
        {"role": role, "backend_idx": 1},
        {"role": "review", "backend_idx": 0},
    ]}
    child = row("child", "root", metadata=metadata)
    if mode != "derived":
        stored = record_lineage(child)
        if mode == "stored_only":
            metadata.clear()
            metadata["proposal_lineage"] = stored
        elif mode == "metadata_backend":
            stored["backend_idx"] = None
    with pytest.raises(TraceExportError, match="backend"):
        export_history_jsonl([row("root"), child])


@pytest.mark.parametrize("index", [0, None])
def test_only_last_producer_with_known_backend_is_compared(index):
    child = row("child", "root", metadata={"backend_idx": 0, "llm_calls": [
        {"role": "mutation", "backend_idx": 1}, {"backend_idx": index},
        {"role": "review", "backend_idx": 1}]})
    assert export_history_jsonl([row("root"), child])


def test_proposal_backend_sources_must_agree():
    child = row("child", "root", metadata={"backend_idx": 0})
    record_lineage(child)["backend_idx"] = 1
    with pytest.raises(TraceExportError, match="backend"):
        export_history_jsonl([row("root"), child])


@pytest.mark.parametrize("metadata", [
    {"backend_idx": False}, {"llm_calls": [{"backend_idx": "1"}]},
    {"llm_calls": [{"id": 7}]}, {"llm_calls": [7]}, {"proposal_lineage": 7},
])
def test_malformed_attribution_is_not_missing(metadata):
    with pytest.raises(TraceExportError):
        export_history_jsonl([row("root"), row("child", "root", metadata=metadata)])


def test_invalid_stored_call_id():
    child = row("child", "root", metadata={"llm_calls": [{}]})
    record_lineage(child)["calls"][0]["call_id"] = 7
    with pytest.raises(TraceExportError):
        export_history_jsonl([row("root"), child])


@pytest.mark.parametrize("fields", [
    {"lineage": False}, {"metadata": []}, {"metadata": {"llm_calls": [{"role": 7}]}},
])
def test_invalid_lineage_evidence_is_not_missing(fields):
    with pytest.raises(TraceExportError):
        export_history_jsonl([row("root"), row("child", "root", **fields)])


@pytest.mark.parametrize("mode", ["derived", "stored_only", "metadata_backend"])
@pytest.mark.parametrize("role", ["mutation", None])
def test_shared_producer_backend_must_agree(mode, role):
    def sibling(pid, backend):
        child = row(pid, "root", metadata={"backend_idx": backend, "llm_calls": [
            {"id": "shared", "role": role}, {"role": "review"}]})
        if mode == "stored_only":
            child["metadata"] = {"proposal_lineage": record_lineage(child)}
        elif mode == "metadata_backend":
            record_lineage(child)["backend_idx"] = None
        return child

    rows = [row("root"), sibling("a", None), sibling("b", 0), sibling("c", None)]
    assert export_history_jsonl(rows + [sibling("d", 0)])
    with pytest.raises(TraceExportError, match="backend"):
        export_history_jsonl(rows + [sibling("d", 1)])


def test_shared_auxiliary_calls_do_not_bind_proposal_backends():
    calls = [{"id": "earlier"}, {"role": "mutation"}, {"id": "review", "role": "review"}]
    assert export_history_jsonl([row("root"), row("a", "root", metadata={
        "backend_idx": 0, "llm_calls": calls}), row("b", "root", metadata={
        "backend_idx": 1, "llm_calls": calls})])


@pytest.mark.parametrize("mode", ["derived", "stored_only", "both"])
@pytest.mark.parametrize("invalid", ["child", "missing"])
def test_inspirations_must_reference_other_programs(mode, invalid):
    selection = {"selected_program_ids": ["later"]}
    child = row("child", "root", metadata={"inspiration_selection": selection})
    if mode != "derived":
        stored = record_lineage(child)
        if mode == "stored_only":
            del child["metadata"]["inspiration_selection"]
    rows = [child, row("root"), row("later")]
    assert export_history_jsonl(rows)
    if mode == "stored_only":
        stored["inspirations"][0]["program_id"] = invalid
    else:
        selection["selected_program_ids"] = [invalid]
    with pytest.raises(TraceExportError, match="inspiration"):
        export_history_jsonl(rows)


@pytest.mark.parametrize("selection", [7, {"selected_program_ids": "root"},
                                       {"selected_program_ids": [7]}])
def test_malformed_inspiration_selection_rejected(selection):
    child = row("child", "root", metadata={"inspiration_selection": selection})
    with pytest.raises(TraceExportError, match="inspiration"):
        export_history_jsonl([row("root"), child])


def test_recorded_inspirations_must_match_supplied_selection():
    selection = {"selected_program_ids": ["a", "b"]}
    child = row("child", "root", metadata={"inspiration_selection": selection})
    record_lineage(child)
    selection["selected_program_ids"].reverse()
    with pytest.raises(TraceExportError, match="inspiration"):
        export_history_jsonl([row("root"), row("a"), row("b"), child])


def test_recorded_inspiration_order_must_be_sequential():
    child = row("child", "root", metadata={
        "inspiration_selection": {"selected_program_ids": ["other"]}})
    record_lineage(child)["inspirations"][0]["order"] = 1
    with pytest.raises(TraceExportError, match="inspiration"):
        export_history_jsonl([row("root"), row("other"), child])


@pytest.mark.parametrize("recorded", [False, True])
@pytest.mark.parametrize("field,key", [
    ("parent_selection", "selected_program_id"),
    ("causal_reward_baseline", "parent_id"),
])
def test_sampled_parent_must_match_history(recorded, field, key):
    metadata = {"parent_selection": {"selected_program_id": "a"},
                "causal_reward_baseline": {"parent_id": "a"}}
    child = row("child", "a", metadata=metadata)
    if recorded:
        record_lineage(child)
    rows = [child, row("a"), row("b")]
    assert export_history_jsonl(rows)
    metadata[field][key] = "b"
    with pytest.raises(TraceExportError, match="parent"):
        export_history_jsonl(rows)


@pytest.mark.parametrize("field", ["parent_selection", "causal_reward_baseline"])
def test_malformed_parent_evidence_rejected(field):
    with pytest.raises(TraceExportError, match="parent"):
        export_history_jsonl([row("root"), row("child", "root", metadata={field: []})])


@pytest.mark.parametrize("recorded", [False, True])
def test_inspiration_generation_cannot_exceed_proposal(recorded):
    child = row("child", "root", generation=1, metadata={
        "inspiration_selection": {"selected_program_ids": ["sibling"]}})
    sibling = row("sibling", "root", generation=1)
    if recorded:
        record_lineage(child)
        del child["metadata"]["inspiration_selection"]
        record_lineage(sibling)
    rows = [child, row("root"), sibling]
    assert export_history_jsonl(rows) == export_history_jsonl(rows[::-1])
    sibling["generation"] = 2
    if recorded:
        record_lineage(sibling)
    with pytest.raises(TraceExportError, match="inspiration generation"):
        export_history_jsonl(rows)


def test_archive_admission_must_belong_to_program(tmp_path):
    admission = {"program_id": "a", "island_id": 3}
    sibling = row("b", "root", metadata={"archive_admission": {"island_id": 2}})
    rows = [row("root"), row("a", "root", metadata={"archive_admission": admission}), sibling]
    assert [json.loads(line)["island"] for line in export_history_jsonl(rows).splitlines()] == [
        3, 2, None]
    sibling["metadata"]["archive_admission"] = admission.copy()
    (tmp_path / "history.jsonl").write_text(
        "".join(json.dumps(item) + "\n" for item in rows), encoding="utf-8")
    with pytest.raises(TraceExportError, match="archive_admission"):
        export_run_jsonl(tmp_path)


@pytest.mark.parametrize("recorded", [False, True])
def test_snapshot_parents_must_match_history(recorded):
    from libreevolve.core.prompt_context_snapshot import PROMPT_CONTEXT_SNAPSHOT_SCHEMA

    metadata = {"parent_selection": {"selected_program_id": "a"},
                "causal_reward_baseline": {"parent_id": "a"}}
    child = row("child", "a", metadata=metadata)
    if recorded:
        record_lineage(child)
    rows = [child, row("a"), row("b")]
    legacy = export_history_jsonl(rows)
    programs = [{"role": "parent", "program_id": "a", "included": True},
                {"role": "inspiration", "program_id": "b", "included": True}]
    snapshot = {"schema": PROMPT_CONTEXT_SNAPSHOT_SCHEMA, "programs": programs}
    metadata["prompt_diagnostics"] = {"prompt_context_snapshot": snapshot}
    assert export_history_jsonl(rows) == legacy
    programs.append({"role": "parent", "program_id": "b", "included": False})
    with pytest.raises(TraceExportError, match="parent"):
        export_history_jsonl(rows)
    snapshot["schema"] = "unknown"
    assert export_history_jsonl(rows) == legacy


@pytest.mark.parametrize("admission", [[], {"program_id": None}])
def test_invalid_archive_admission_rejected(admission):
    with pytest.raises(TraceExportError, match="archive_admission"):
        export_history_jsonl([row("root", metadata={"archive_admission": admission})])


@pytest.mark.parametrize("programs", [{}, [None]])
def test_invalid_snapshot_programs_rejected(programs):
    from libreevolve.core.prompt_context_snapshot import PROMPT_CONTEXT_SNAPSHOT_SCHEMA

    snapshot = {"schema": PROMPT_CONTEXT_SNAPSHOT_SCHEMA, "programs": programs}
    metadata = {"prompt_diagnostics": {"prompt_context_snapshot": snapshot}}
    with pytest.raises(TraceExportError, match="prompt_context_snapshot"):
        export_history_jsonl([row("root", metadata=metadata)])


def duplicate_work(attempt):
    from libreevolve.core.database import DUPLICATE_WORK_LINEAGE_SCHEMA

    return {"schema": DUPLICATE_WORK_LINEAGE_SCHEMA, "attempt": attempt,
            "original_evaluation": {"program_id": "cached", "parent_id": "b",
                                    "lineage": ["b"], "generation": 0}}


@pytest.mark.parametrize("field,conflict", [
    ("program_id", "cached"), ("parent_id", "b"), ("parent_id", None),
    ("lineage", ["b", "a"]), ("lineage", ["a"]), ("lineage", []),
    ("generation", 2), ("generation", True), ("generation", 1.0),
    ("backend_idx", 2), ("backend_idx", True), ("prompt_program_id", "other"),
])
def test_duplicate_attempt_must_match_current_proposal(field, conflict):
    attempt = {"program_id": "child", "parent_id": "a", "lineage": ["root", "a"],
               "generation": 1, "backend_idx": 1, "prompt_program_id": "template"}
    metadata = {"backend_idx": 1, "prompt_program_id": "template"}
    child = row("child", "a", generation=1, metadata=metadata)
    rows = [child, row("a", "root"), row("root"), row("b"), row("cached", "b")]
    expected = export_history_jsonl(rows)
    metadata["duplicate_work_lineage"] = duplicate_work(attempt)
    assert export_history_jsonl(rows) == expected
    attempt[field] = conflict
    with pytest.raises(TraceExportError):
        export_history_jsonl(rows)


@pytest.mark.parametrize("field,value", [
    ("backend_idx", 2), ("generation", 2), ("prompt_program_id", "other"),
])
def test_duplicate_attempt_checked_against_recorded_only_evidence(field, value):
    child = row("child", "root", generation=1,
                metadata={"backend_idx": 1, "prompt_program_id": "template"})
    stored = record_lineage(child)
    del child["generation"]
    child["metadata"] = {"proposal_lineage": stored,
                         "duplicate_work_lineage": duplicate_work({field: value})}
    with pytest.raises(TraceExportError):
        export_history_jsonl([row("root"), child])


@pytest.mark.parametrize("shared", [False, True])
def test_duplicate_attempt_backend_checked_against_producer(shared):
    call = {"id": "producer", "role": "mutation"}
    child = row("child", "root", metadata={"llm_calls": [call],
                "duplicate_work_lineage": duplicate_work({"backend_idx": 1})})
    rows = [child, row("root")]
    if shared:
        rows.append(row("sibling", "root", metadata={"llm_calls": [call], "backend_idx": 2}))
    else:
        call["backend_idx"] = 2
    with pytest.raises(TraceExportError, match="backend"):
        export_history_jsonl(rows)


def test_duplicate_attempt_schema_and_optional_fields():
    duplicate = duplicate_work({"program_id": "child"})
    rows = [row("root"), row("child", "root", metadata={"duplicate_work_lineage": duplicate})]
    assert export_history_jsonl(rows)
    duplicate["attempt"] = []
    with pytest.raises(TraceExportError, match="attempt"):
        export_history_jsonl(rows)
    duplicate["schema"] = "unknown"
    assert export_history_jsonl(rows)


@pytest.mark.parametrize("recorded", [False, True])
@pytest.mark.parametrize("invalid", ["child", "missing", "future", None, []])
def test_snapshot_inspirations_without_selection(recorded, invalid):
    from libreevolve.core.prompt_context_snapshot import PROMPT_CONTEXT_SNAPSHOT_SCHEMA

    entry = {"role": "inspiration", "program_id": "peer", "included": True}
    snapshot = {"schema": PROMPT_CONTEXT_SNAPSHOT_SCHEMA, "programs": [entry]}
    child = row("child", "root", generation=1, metadata={
        "prompt_diagnostics": {"prompt_context_snapshot": snapshot}})
    if recorded:
        record_lineage(child)
    rows = [child, row("root"), row("peer", "root", generation=1),
            row("future", "root", generation=2)]
    assert export_history_jsonl(rows) == export_history_jsonl(rows[::-1])
    entry["program_id"] = invalid
    with pytest.raises(TraceExportError, match="inspiration"):
        export_history_jsonl(rows)


def test_truncated_snapshot_checks_omitted_inspirations():
    from libreevolve.core.prompt_context_snapshot import PROMPT_CONTEXT_SNAPSHOT_SCHEMA

    entry = {"role": "inspiration", "program_id": "a", "included": False}
    snapshot = {"schema": PROMPT_CONTEXT_SNAPSHOT_SCHEMA, "programs": [entry],
                "programs_truncated": 1}
    child = row("child", "root", metadata={
        "inspiration_selection": {"selected_program_ids": ["a", "b"]},
        "prompt_diagnostics": {"prompt_context_snapshot": snapshot}})
    rows = [child, row("root"), row("a"), row("b")]
    assert export_history_jsonl(rows)
    entry["program_id"] = "child"
    with pytest.raises(TraceExportError, match="inspiration"):
        export_history_jsonl(rows)


@pytest.mark.parametrize("recorded", [False, True])
@pytest.mark.parametrize("source", ["crossover_context", "crossover_decision"])
def test_crossover_primary_parent_must_match_history(recorded, source):
    from libreevolve.core.mutation_operators import CROSSOVER_DECISION_SCHEMA
    from libreevolve.core.prompt import CROSSOVER_PROMPT_CONTEXT_SCHEMA

    context = {"primary_parent_id": "a", "secondary_parent_id": "b"}
    if source == "crossover_context":
        context["schema"] = CROSSOVER_PROMPT_CONTEXT_SCHEMA
        metadata = {"prompt_diagnostics": {source: context}}
    else:
        context["schema"] = CROSSOVER_DECISION_SCHEMA
        metadata = {source: context}
    child = row("child", "a", metadata=metadata)
    if recorded:
        record_lineage(child)
    rows = [child, row("a"), row("b")]
    assert export_history_jsonl(rows)
    context.update(primary_parent_id="b", secondary_parent_id="a")
    with pytest.raises(TraceExportError, match="parent"):
        export_history_jsonl(rows)
    del context["primary_parent_id"]
    context["secondary_parent_id"] = "b"
    assert export_history_jsonl(rows)
    context.update(schema="unknown", primary_parent_id="b")
    assert export_history_jsonl(rows)


@pytest.mark.parametrize("with_calls", [False, True])
@pytest.mark.parametrize("field", ["prompt_program_id", "prompt_sha256"])
def test_prompt_identity_must_agree_when_supplied(field, with_calls):
    metadata = {"prompt_program_id": "template", "prompt_diagnostics": {"prompt_sha256": "a" * 64}}
    if with_calls:
        metadata["llm_calls"] = [{"id": "one", "prompt_sha256": "c" * 64}]
    child = row("child", "root", metadata=metadata)
    stored = record_lineage(child)
    rows = [row("root"), child]
    expected = export_history_jsonl(rows)
    stored[field] = None
    assert export_history_jsonl(rows) == expected
    stored[field] = "other" if field == "prompt_program_id" else "b" * 64
    with pytest.raises(TraceExportError, match="prompt"):
        export_history_jsonl(rows)
    source = metadata if field == "prompt_program_id" else metadata["prompt_diagnostics"]
    del source[field]
    assert export_history_jsonl(rows) == expected


@pytest.mark.parametrize("field", ["prompt_program_id", "prompt_sha256"])
@pytest.mark.parametrize("source", ["recorded", "metadata"])
def test_malformed_prompt_identity_is_not_missing(field, source):
    child = row("child", "root", metadata={"prompt_program_id": "p",
                "prompt_diagnostics": {"prompt_sha256": "a" * 64}})
    stored = record_lineage(child)
    target = child["metadata"]
    if source == "recorded":
        target = stored
    elif field == "prompt_sha256":
        target = target["prompt_diagnostics"]
    target[field] = 7
    with pytest.raises(TraceExportError, match="prompt"):
        export_history_jsonl([row("root"), child])


@pytest.mark.parametrize("metadata", [
    {"prompt_diagnostics": {"inspiration_provenance": {
        "schema": "libreevolve.inspiration_role_provenance.v1",
        "selected_inspiration_roles": [{"program_id": "child"}]}}},
    {"inspiration_selection": {"selected_inspiration_roles": [{"program_id": "missing"}]}},
    {"inspiration_selection": {"metric_diversity": {
        "schema": "libreevolve.metric_diverse_inspiration.v1", "visible_program_ids": ["child"]}}},
    {"prompt_diagnostics": {"metric_diverse_inspiration": {
        "schema": "libreevolve.metric_diverse_inspiration.v1", "selected_program_ids": ["missing"]}}},
    {"prompt_diagnostics": {"metric_diverse_inspiration": {
        "schema": "libreevolve.metric_diverse_inspiration.v1", "records": [{"program_id": "child"}]}}},
])
def test_other_inspiration_evidence_without_selection_ids(metadata):
    with pytest.raises(TraceExportError, match="inspiration"):
        export_history_jsonl([row("root"), row("child", "root", metadata=metadata)])


@pytest.mark.parametrize("metadata", [
    {"prompt_retention": {"sha256": "b" * 64}},
    {"inspiration_selection": {"metric_diversity": {
        "schema": "libreevolve.metric_diverse_inspiration.v1", "prompt_sha256": "b" * 64}}},
    {"prompt_diagnostics": {"metric_diverse_inspiration": {
        "schema": "libreevolve.metric_diverse_inspiration.v1", "prompt_sha256": "b" * 64}}},
])
def test_other_rendered_prompt_digests_must_agree(metadata):
    metadata.setdefault("prompt_diagnostics", {})["prompt_sha256"] = "a" * 64
    with pytest.raises(TraceExportError, match="prompt"):
        export_history_jsonl([row("root"), row("child", "root", metadata=metadata)])


@pytest.mark.parametrize("child", [
    '{"id":"child","parent_id":"missing","parent_id":"root"}',
    '{"id":"child","parent_id":"root","metadata":{"llm_calls":[{"id":"one","id":"two"}]}}',
])
def test_duplicate_json_fields_rejected(tmp_path, child):
    path = tmp_path / "history.jsonl"
    path.write_text(json.dumps(row("root")) + "\n" + child + "\n", encoding="utf-8")
    with pytest.raises(TraceExportError, match="cannot read history"):
        export_run_jsonl(tmp_path)


@pytest.mark.parametrize("source", ["metadata", "decision", "partner", "context"])
def test_crossover_secondary_parent_must_agree(source):
    from libreevolve.core.mutation_operators import CROSSOVER_DECISION_SCHEMA
    from libreevolve.core.prompt import CROSSOVER_PROMPT_CONTEXT_SCHEMA

    decision = {"schema": CROSSOVER_DECISION_SCHEMA, "kind": "crossover",
                "primary_parent_id": "a", "secondary_parent_id": "b",
                "partner": {"program_id": "b"}}
    context = {"schema": CROSSOVER_PROMPT_CONTEXT_SCHEMA, "secondary_parent_id": "b"}
    metadata = {"secondary_parent_ids": ["b"], "crossover_decision": decision,
                "prompt_diagnostics": {"crossover_context": context}}
    rows = [row("child", "a", metadata=metadata), row("a"), row("b"), row("c")]
    assert export_history_jsonl(rows) == export_history_jsonl(rows[::-1])
    if source == "metadata":
        metadata["secondary_parent_ids"] = ["c"]
    elif source == "partner":
        decision["partner"]["program_id"] = "c"
    else:
        (decision if source == "decision" else context)["secondary_parent_id"] = "c"
    with pytest.raises(TraceExportError, match="secondary"):
        export_history_jsonl(rows)


@pytest.mark.parametrize("ids", [None, [], "b", ["b", "b"], ["bad id"], ["a"], ["child"],
                                 ["b", "missing"], ["b", "future"]])
def test_secondary_parent_list_validation(ids):
    child = row("child", "a", metadata={"secondary_parent_ids": ["b", "c"]})
    rows = [child, row("a"), row("b"), row("c"), row("future", generation=1)]
    assert export_history_jsonl(rows)
    child["metadata"]["secondary_parent_ids"] = ids
    with pytest.raises(TraceExportError, match="secondary"):
        export_history_jsonl(rows)


@pytest.mark.parametrize("source", ["decision", "context"])
@pytest.mark.parametrize("invalid", ["child", "a", "missing", "future", [], None])
def test_secondary_parent_without_list(source, invalid):
    from libreevolve.core.mutation_operators import CROSSOVER_DECISION_SCHEMA
    from libreevolve.core.prompt import CROSSOVER_PROMPT_CONTEXT_SCHEMA

    if source == "decision":
        evidence = {"schema": CROSSOVER_DECISION_SCHEMA, "kind": "crossover"}
        metadata = {"crossover_decision": evidence}
    else:
        evidence = {"schema": CROSSOVER_PROMPT_CONTEXT_SCHEMA}
        metadata = {"prompt_diagnostics": {"crossover_context": evidence}}
    evidence["secondary_parent_id"] = invalid
    with pytest.raises(TraceExportError, match="secondary"):
        export_history_jsonl([row("child", "a", metadata=metadata), row("a"),
                              row("future", generation=1)])


def test_point_mutation_fallback_has_no_secondary_parent():
    from libreevolve.core.mutation_operators import CROSSOVER_DECISION_SCHEMA

    decision = {"schema": CROSSOVER_DECISION_SCHEMA, "kind": "point_mutation",
                "primary_parent_id": "a", "secondary_parent_id": None,
                "partner": None, "fallback_reason": "no_candidate_partners"}
    child = row("child", "a", metadata={"crossover_decision": decision})
    rows = [child, row("a"), row("b")]
    assert export_history_jsonl(rows)
    child["metadata"]["secondary_parent_ids"] = ["b"]
    with pytest.raises(TraceExportError, match="secondary"):
        export_history_jsonl(rows)


@pytest.mark.parametrize("source, copy", [
    ("selection", "nested"), ("selection", "diagnostic"), ("nested", "diagnostic"),
    ("recorded", "nested"), ("recorded", "diagnostic"),
])
def test_full_inspiration_selections_must_agree_in_order(source, copy):
    def diversity():
        return {"schema": "libreevolve.metric_diverse_inspiration.v1",
                "selected_program_ids": ["a", "b"], "visible_program_ids": ["a"]}

    selection = {"selected_program_ids": ["a", "b"]}
    diagnostics = {}
    child = row("child", "root", metadata={"inspiration_selection": selection,
                                           "prompt_diagnostics": diagnostics})
    if source == "recorded":
        record_lineage(child)
    if source == "nested":
        selection["metric_diversity"] = diversity()
    if source != "selection":
        del selection["selected_program_ids"]
    duplicate = diversity()
    if copy == "nested":
        selection["metric_diversity"] = duplicate
    else:
        diagnostics["metric_diverse_inspiration"] = duplicate
    rows = [child, row("root"), row("a"), row("b")]
    assert export_history_jsonl(rows)
    duplicate["selected_program_ids"].reverse()
    with pytest.raises(TraceExportError, match="inspiration"):
        export_history_jsonl(rows)


@pytest.mark.parametrize("included", [[False], [True], [True, False], [False, True]])
def test_recorded_visibility_matches_snapshot(included):
    from libreevolve.core.prompt_context_snapshot import PROMPT_CONTEXT_SNAPSHOT_SCHEMA

    programs = [{"role": "inspiration", "program_id": "a", "included": value}
                for value in included]
    snapshot = {"schema": PROMPT_CONTEXT_SNAPSHOT_SCHEMA, "programs": programs,
                "programs_truncated": 1}
    child = row("child", "root", metadata={
        "inspiration_selection": {"selected_program_ids": ["a", "b"]},
        "prompt_diagnostics": {"prompt_context_snapshot": snapshot}})
    first, truncated = record_lineage(child)["inspirations"]
    truncated["prompt_visible"] = True
    rows = [child, row("root"), row("a"), row("b")]
    assert export_history_jsonl(rows)
    first["prompt_visible"] = None
    assert export_history_jsonl(rows)
    first["prompt_visible"] = not any(included)
    with pytest.raises(TraceExportError, match="inspiration"):
        export_history_jsonl(rows)


@pytest.mark.parametrize("first, second", [
    ("snapshot", "snapshot"), ("secondary", "secondary"), ("secondary", "snapshot"),
    ("secondary", "primary"), ("snapshot", "selection"), ("diversity", "roles"),
])
def test_cycles_include_all_lineage_references(first, second):
    from libreevolve.core.prompt_context_snapshot import PROMPT_CONTEXT_SNAPSHOT_SCHEMA

    def sibling(pid, peer, source):
        if source == "primary":
            return row(pid, peer)
        entry = {"program_id": peer, "role": "inspiration", "included": False}
        metadata = {
            "snapshot": {"prompt_diagnostics": {"prompt_context_snapshot": {
                "schema": PROMPT_CONTEXT_SNAPSHOT_SCHEMA, "programs": [entry]}}},
            "secondary": {"secondary_parent_ids": [peer]},
            "selection": {"inspiration_selection": {"selected_program_ids": [peer]}},
            "roles": {"inspiration_selection": {"selected_inspiration_roles": [entry]}},
            "diversity": {"prompt_diagnostics": {"metric_diverse_inspiration": {
                "schema": "libreevolve.metric_diverse_inspiration.v1",
                "selected_program_ids": [peer]}}},
        }[source]
        return row(pid, "root", metadata=metadata)

    with pytest.raises(TraceExportError, match="cycle"):
        export_history_jsonl([sibling("a", "b", first), row("root"), sibling("b", "a", second)])


def test_seed_digest_must_match_pinned_workspace():
    validation = {"pinned_workspace_sha256": "a" * 64}
    seed = row("root", metadata={"seed_validation": validation})
    expected = export_history_jsonl([seed])
    stored = record_lineage(seed)
    assert export_history_jsonl([seed]) == expected
    del stored["seed_digest"]
    assert export_history_jsonl([seed]) == expected
    stored["seed_digest"] = "b" * 64
    with pytest.raises(TraceExportError, match="seed"):
        export_history_jsonl([seed])
    del validation["pinned_workspace_sha256"]
    assert export_history_jsonl([seed]) == expected


@pytest.mark.parametrize("source", ["lineage", "provenance", "selection"])
def test_secondary_parent_role_agrees_with_crossover(source):
    selection = {"selected_program_ids": ["b"]}
    metadata = {"inspiration_selection": selection, "secondary_parent_ids": ["b"]}
    child = row("child", "a", metadata=metadata)
    role = {"program_id": "b", "role": "secondary_parent"}
    if source == "lineage":
        record_lineage(child)["inspirations"][0].update(role)
    elif source == "provenance":
        metadata["prompt_diagnostics"] = {"inspiration_provenance": {
            "schema": "libreevolve.inspiration_role_provenance.v1",
            "selected_inspiration_roles": [role]}}
    else:
        selection["selected_inspiration_roles"] = [role]
    rows = [child, row("a"), row("b"), row("c")]
    assert export_history_jsonl(rows)
    metadata["secondary_parent_ids"] = ["c"]
    with pytest.raises(TraceExportError, match="secondary"):
        export_history_jsonl(rows)


@pytest.mark.parametrize("fields", [
    {"kind": "crossover"},
    {"kind": "crossover", "partner": "b", "secondary_parent_id": "b"},
    {"kind": "crossover", "fallback_reason": "no_candidate_partners", "secondary_parent_id": "b"},
])
def test_invalid_crossover_partner_evidence(fields):
    from libreevolve.core.mutation_operators import CROSSOVER_DECISION_SCHEMA

    metadata = {"crossover_decision": {"schema": CROSSOVER_DECISION_SCHEMA, **fields}}
    with pytest.raises(TraceExportError, match="secondary"):
        export_history_jsonl([row("child", "a", metadata=metadata), row("a"), row("b")])


@pytest.mark.parametrize("source", ["stored", "validation"])
def test_malformed_seed_digest_is_not_missing(source):
    validation = {"pinned_workspace_sha256": "a" * 64}
    seed = row("root", metadata={"seed_validation": validation})
    stored = record_lineage(seed)
    if source == "stored":
        stored["seed_digest"] = []
    else:
        validation["pinned_workspace_sha256"] = ""
    with pytest.raises(TraceExportError, match="seed"):
        export_history_jsonl([seed])


@pytest.mark.parametrize("recorded", [False, True])
@pytest.mark.parametrize("invalid", [1, False, "0"])
def test_backend_reward_matches_producer(recorded, invalid):
    child = row("child", "root", metadata={"backend_idx": 0, "llm_calls": [
        {"id": "call", "role": "mutation", "backend_idx": 0}]})
    if recorded:
        record_lineage(child)
    rows = [row("root"), child]
    legacy = export_history_jsonl(rows)
    child["metadata"]["backend_reward"] = {"backend_idx": 0}
    assert export_history_jsonl(rows) == legacy
    child["metadata"]["backend_reward"]["backend_idx"] = invalid
    with pytest.raises(TraceExportError, match="backend"):
        export_history_jsonl(rows)


def test_shared_producer_reward_indices_must_agree():
    rows = [row("root")] + [
        row(pid, "root", metadata={"llm_calls": [{"id": "shared"}],
                                   "backend_reward": {"backend_idx": index}})
        for index, pid in enumerate(("a", "b"))]
    with pytest.raises(TraceExportError, match="backend"):
        export_history_jsonl(rows)


@pytest.fixture(params=["selection", "diagnostics"])
def metric_history(request):
    diversity = {"schema": "libreevolve.metric_diverse_inspiration.v1",
                 "visible_program_ids": ["a"], "records": [{"program_id": "a", "generation": 1}]}
    selection = {"selected_program_ids": ["a", "b"]}
    diagnostics = {}
    if request.param == "selection":
        selection["metric_diversity"] = diversity
    else:
        diagnostics["metric_diverse_inspiration"] = diversity
    child = row("child", "root", generation=2, metadata={
        "inspiration_selection": selection, "prompt_diagnostics": diagnostics})
    rows = [child, row("root")] + [row(pid, "root", generation=1) for pid in "abc"]
    return rows, diversity


@pytest.mark.parametrize("conflict", ["visible", "record", "record_only"])
def test_metric_visibility_with_partial_selection(metric_history, conflict):
    rows, diversity = metric_history
    assert export_history_jsonl(rows)
    if conflict == "visible":
        diversity["visible_program_ids"].append("c")
    elif conflict == "record":
        diversity["records"][0]["program_id"] = "b"
    else:
        del diversity["visible_program_ids"]
        diversity["records"][0]["program_id"] = "c"
    with pytest.raises(TraceExportError, match="inspiration"):
        export_history_jsonl(rows)


@pytest.mark.parametrize("invalid", [3, -1, True, 1.0, None])
def test_metric_record_generation(metric_history, invalid):
    rows, diversity = metric_history
    record = diversity["records"][0]
    del record["generation"]
    assert export_history_jsonl(rows)
    record["generation"] = invalid
    with pytest.raises(TraceExportError, match="generation"):
        export_history_jsonl(rows)


def delta_diagnostics(source, peer):
    snapshot = {"schema": "libreevolve.prompt_context_snapshot.v1", "programs": []}
    diagnostics = {"prompt_context_snapshot": snapshot}
    if source == "snapshot":
        snapshot["programs"].append({"role": "semantic_delta_child", "program_id": peer})
    else:
        snapshot["programs_truncated"] = 1
        diagnostics["semantic_delta_context"] = {
            "schema": "libreevolve.semantic_delta_context.v1", "rendered_child_ids": [peer]}
    return diagnostics


@pytest.mark.parametrize("source", ["snapshot", "context"])
def test_semantic_delta_dependencies(source):
    child = row("child", "root", generation=2, metadata={
        "prompt_diagnostics": delta_diagnostics(source, "peer")})
    rows = [child, row("root")]
    assert export_history_jsonl(rows + [row("peer", "root", generation=1)])
    with pytest.raises(TraceExportError):
        export_history_jsonl(rows)
    with pytest.raises(TraceExportError):
        export_history_jsonl(rows + [row("peer", "root", generation=3)])


def test_semantic_delta_cycle_across_prompt_sources():
    a = row("a", "root", metadata={"prompt_diagnostics": delta_diagnostics("snapshot", "b")})
    b = row("b", "root", metadata={"prompt_diagnostics": delta_diagnostics("context", "a")})
    with pytest.raises(TraceExportError, match="cycle"):
        export_history_jsonl([a, b, row("root")])


@pytest.mark.parametrize("source, field", [
    ("parent_selection", "parent_selection_strategy"),
    ("inspiration_selection", "inspiration_strategy"),
])
def test_recorded_selection_strategy_matches_metadata(source, field):
    selection = {"strategy": "metric"}
    child = row("child", "root", metadata={source: selection})
    stored = record_lineage(child)
    rows = [row("root"), child]
    expected = export_history_jsonl(rows)
    stored[field] = "exploit"
    with pytest.raises(TraceExportError, match="strategy"):
        export_history_jsonl(rows)
    del selection["strategy"]
    assert export_history_jsonl(rows) == expected
    del stored[field]
    selection["strategy"] = "metric"
    assert export_history_jsonl(rows) == expected


@pytest.mark.parametrize("reward", [[], {"backend_idx": -1}])
def test_invalid_backend_reward_without_other_indices(reward):
    with pytest.raises(TraceExportError, match="backend"):
        export_history_jsonl([row("root"), row("child", "root", metadata={"backend_reward": reward})])


@pytest.mark.parametrize("conflict", ["visible", "record", "strategy"])
def test_metric_copies_must_agree(metric_history, conflict):
    rows, diversity = metric_history
    metadata = rows[0]["metadata"]
    selection = metadata["inspiration_selection"]
    diagnostics = metadata["prompt_diagnostics"]
    other = {"schema": diversity["schema"], "selection_strategy": "metric"}
    if "metric_diversity" in selection:
        diagnostics["metric_diverse_inspiration"] = other
    else:
        selection["metric_diversity"] = other
    selection["strategy"] = "metric"
    assert export_history_jsonl(rows)
    if conflict == "visible":
        other["visible_program_ids"] = ["a", "b"]
    elif conflict == "record":
        other["records"] = [{"program_id": "b"}]
    else:
        other["selection_strategy"] = "exploit"
    with pytest.raises(TraceExportError, match="inspiration"):
        export_history_jsonl(rows)


def test_malformed_semantic_delta_ids():
    diagnostics = delta_diagnostics("context", "peer")
    diagnostics["semantic_delta_context"]["rendered_child_ids"] = "peer"
    with pytest.raises(TraceExportError, match="semantic delta"):
        export_history_jsonl([row("root"), row("peer", "root"),
                              row("child", "root", metadata={"prompt_diagnostics": diagnostics})])


def test_cache_source_identity_and_local_ancestry():
    attempt = {"program_id": "child", "run_id": "run", "workspace_sha256": "current"}
    original = {"program_id": "source", "run_id": "run", "parent_id": "other",
                "lineage": ["other"], "lineage_status": "resolved_from_run_history"}
    cache = {"source_program_id": "source", "source_run_id": "run",
             "workspace_sha256": "current", "stored_workspace_sha256": "old"}
    duplicate = duplicate_work(attempt)
    duplicate["original_evaluation"] = original
    rows = [row("root"), row("other"), row("source", "other"),
            row("child", "root", metadata={"duplicate_work_lineage": duplicate,
                                          "evaluation_cache": cache})]
    assert export_history_jsonl(rows)
    for obj, key, bad in [(cache, "source_program_id", "other"),
                          (cache, "source_run_id", "elsewhere"),
                          (cache, "workspace_sha256", "wrong"),
                          (original, "parent_id", "root"),
                          (original, "lineage", ["root"])]:
        old = obj[key]
        obj[key] = bad
        with pytest.raises(TraceExportError):
            export_history_jsonl(rows)
        obj[key] = old
    cache["source_program_id"] = original["program_id"] = "child"
    with pytest.raises(TraceExportError):
        export_history_jsonl(rows)
    original["run_id"] = cache["source_run_id"] = "external"
    original["lineage_status"] = "not_in_run_history"
    assert export_history_jsonl(rows)


def test_snapshot_delta_matches_index_and_allows_truncation():
    diagnostics = {"semantic_delta_context": {"schema": "libreevolve.semantic_delta_context.v1",
                                             "rendered_child_ids": ["a", "b"]},
                   "prompt_context_snapshot": {"schema": "libreevolve.prompt_context_snapshot.v1",
                     "programs_truncated": 1, "programs": [{"role": "semantic_delta_child",
                                                            "program_id": "a", "visible_index": 0}]}}
    rows = [row("root"), row("a", "root"), row("b", "root"),
            row("child", "root", metadata={"prompt_diagnostics": diagnostics})]
    assert export_history_jsonl(rows)
    diagnostics["prompt_context_snapshot"]["programs"][0]["program_id"] = "b"
    with pytest.raises(TraceExportError, match="semantic delta"):
        export_history_jsonl(rows)


@pytest.mark.parametrize("source", ["snapshot", "provenance", "selection_roles"])
def test_prompt_roles_and_snapshot_belong_to_selection(source):
    selection = {"selected_program_ids": ["a"]}
    diagnostics = {}
    entry = {"program_id": "b", "role": "inspiration"}
    if source == "snapshot":
        diagnostics["prompt_context_snapshot"] = {"schema": "libreevolve.prompt_context_snapshot.v1", "programs": [entry]}
    elif source == "provenance":
        diagnostics["inspiration_provenance"] = {"schema": "libreevolve.inspiration_role_provenance.v1", "selected_inspiration_roles": [entry]}
    else:
        selection["selected_inspiration_roles"] = [entry]
    rows = [row("root"), row("a", "root"), row("b", "root"),
            row("child", "root", metadata={"inspiration_selection": selection, "prompt_diagnostics": diagnostics})]
    with pytest.raises(TraceExportError, match="selection"):
        export_history_jsonl(rows)
    del selection["selected_program_ids"]
    assert export_history_jsonl(rows)


@pytest.mark.parametrize("recorded", [True, False])
def test_provenance_strategy_matches_selection(recorded):
    metadata = {"inspiration_selection": {"strategy": "metric"}, "prompt_diagnostics": {
        "inspiration_provenance": {"schema": "libreevolve.inspiration_role_provenance.v1", "selection_strategy": "metric"}}}
    child = row("child", "root", metadata=metadata)
    if recorded:
        record_lineage(child)
    rows = [row("root"), child]
    assert export_history_jsonl(rows)
    metadata["prompt_diagnostics"]["inspiration_provenance"]["selection_strategy"] = "exploit"
    with pytest.raises(TraceExportError, match="strategy"):
        export_history_jsonl(rows)


@pytest.mark.parametrize("source", ["selection", "selection_diversity", "diagnostics_diversity"])
def test_metric_leader_references_checked_even_when_not_visible(source):
    targets = [{"metric": "score", "program_id": "b"}]
    selection = {"selected_program_ids": ["a"]}
    diagnostics = {}
    if source == "selection":
        selection["target_metrics"] = targets
    elif source == "selection_diversity":
        selection["metric_diversity"] = {"schema": "libreevolve.metric_diverse_inspiration.v1", "target_metrics": targets}
    else:
        diagnostics["metric_diverse_inspiration"] = {"schema": "libreevolve.metric_diverse_inspiration.v1", "target_metrics": targets}
    child = row("child", "root", generation=2, metadata={"inspiration_selection": selection, "prompt_diagnostics": diagnostics})
    rows = [row("root"), row("a", "root", generation=1), row("b", "root", generation=1), child]
    assert export_history_jsonl(rows)
    for bad in ("missing", "child"):
        targets[0]["program_id"] = bad
        with pytest.raises(TraceExportError):
            export_history_jsonl(rows)
    targets[0]["program_id"] = "b"
    rows[2]["generation"] = 3
    with pytest.raises(TraceExportError, match="generation"):
        export_history_jsonl(rows)
    rows[2]["generation"] = 2
    rows[2]["metadata"] = {"inspiration_selection": {"target_metrics": [{"program_id": "child"}]}}
    with pytest.raises(TraceExportError, match="cycle"):
        export_history_jsonl(rows)


@pytest.mark.parametrize("calls", [True, False])
@pytest.mark.parametrize("field", ["prompt_context_policy_sha256", "mutation_instruction_variant", "prompt_alternative_selection"])
def test_recorded_template_matches_derived_when_both_present(calls, field):
    diagnostics = {"prompt_context_policy": {"sha256": "digest", "mutation_instruction_variant": "one"},
                   "prompt_alternative_selection": {"choice": "a"}}
    metadata = {"prompt_diagnostics": diagnostics}
    if calls:
        metadata["llm_calls"] = []
    child = row("child", "root", metadata=metadata)
    stored = record_lineage(child)
    rows = [row("root"), child]
    assert export_history_jsonl(rows)
    stored["template_selection"][field] = {"choice": "b"} if field == "prompt_alternative_selection" else "wrong"
    with pytest.raises(TraceExportError, match="template"):
        export_history_jsonl(rows)
    del stored["template_selection"][field]
    assert export_history_jsonl(rows)


def test_crossover_decision_has_one_partner_but_standalone_list_can_have_multiple():
    from libreevolve.core.mutation_operators import CROSSOVER_DECISION_SCHEMA
    metadata = {"secondary_parent_ids": ["b", "c"]}
    rows = [row("a"), row("b"), row("c"), row("child", "a", metadata=metadata)]
    assert export_history_jsonl(rows)
    metadata["crossover_decision"] = {"schema": CROSSOVER_DECISION_SCHEMA, "kind": "crossover"}
    with pytest.raises(TraceExportError, match="secondary"):
        export_history_jsonl(rows)
    metadata["secondary_parent_ids"] = ["b"]
    assert export_history_jsonl(rows)


@pytest.mark.parametrize("conflict", ["self", "resolved_self", "source", "source_parent", "source_ancestry", "workspace"])
def test_cache_conflicts_individually(conflict):
    attempt = {"run_id": "run", "program_id": "child", "workspace_sha256": "current"}
    original = {"run_id": "run", "program_id": "source", "parent_id": "other", "lineage": ["other"]}
    duplicate = duplicate_work(attempt)
    duplicate["original_evaluation"] = original
    cache = {"source_run_id": "run", "source_program_id": "source", "workspace_sha256": "current", "stored_workspace_sha256": "old"}
    rows = [row("root"), row("other"), row("source", "other"),
            row("child", "root", metadata={"duplicate_work_lineage": duplicate, "evaluation_cache": cache})]
    assert export_history_jsonl(rows)
    if conflict == "self":
        original["program_id"] = cache["source_program_id"] = "child"
    elif conflict == "resolved_self":
        del attempt["run_id"]
        original["lineage_status"] = "resolved_from_run_history"
        original["program_id"] = cache["source_program_id"] = "child"
    elif conflict == "source":
        cache["source_program_id"] = "other"
    elif conflict == "source_parent":
        original["parent_id"] = "root"
    elif conflict == "source_ancestry":
        original["lineage"] = ["root"]
    else:
        cache["workspace_sha256"] = "different"
    with pytest.raises(TraceExportError):
        export_history_jsonl(rows)


def test_filtered_sampler_roles_are_pool_evidence(tmp_path):
    from libreevolve.core.loop import _filter_inspirations_by_policy
    from tests.population.test_metric_diverse_inspirations import _trade_off_db

    db = _trade_off_db(tmp_path)
    pool = db.sample_diverse(20, strategy="metric_diverse")
    selected, selection = _filter_inspirations_by_policy(
        pool, db.last_sample_metadata(), required_metric="speed", metric_thresholds={},
        metric_ranking=None, requested_count=1, pool_requested_count=20)
    roles = selection["selected_inspiration_roles"]
    assert len(roles) == len(pool) > len(selected) == 1
    child = row("child", "root", metadata={"inspiration_selection": selection})
    record_lineage(child)
    rows = [row("root"), child, *(row(program.id) for program in pool)]
    assert export_history_jsonl(rows)
    excluded = next(role for role in roles if role["program_id"] != selected[0].id)
    child["metadata"]["prompt_diagnostics"] = {"inspiration_provenance": {
        "schema": "libreevolve.inspiration_role_provenance.v1",
        "selected_inspiration_roles": [excluded]}}
    with pytest.raises(TraceExportError, match="role outside selection"):
        export_history_jsonl(rows)
    del child["metadata"]["prompt_diagnostics"]
    excluded["program_id"] = "missing"
    with pytest.raises(TraceExportError, match="inspiration reference"):
        export_history_jsonl(rows)


@pytest.mark.parametrize("source", ["selection", "metric_diversity", "diagnostics"])
def test_empty_recorded_inspirations_conflict_with_full_selection(source):
    selection = {"selected_program_ids": ["peer"]}
    child = row("child", "root", metadata={"inspiration_selection": selection})
    stored = record_lineage(child)
    if source != "selection":
        diversity = {"schema": "libreevolve.metric_diverse_inspiration.v1",
                     "selected_program_ids": selection.pop("selected_program_ids")}
        if source == "metric_diversity":
            selection["metric_diversity"] = diversity
        else:
            child["metadata"]["prompt_diagnostics"] = {"metric_diverse_inspiration": diversity}
    rows = [row("root"), row("peer"), child]
    stored["inspirations"] = []
    with pytest.raises(TraceExportError, match="conflicting inspiration selections"):
        export_history_jsonl(rows)
    del stored["inspirations"]
    assert export_history_jsonl(rows)


def cached_child(pid, source, generation=1):
    duplicate = duplicate_work({"run_id": "run", "program_id": pid})
    duplicate["original_evaluation"] = {
        "run_id": "run", "program_id": source, "parent_id": "root",
        "lineage": ["root"], "lineage_status": "resolved_from_run_history"}
    return row(pid, "root", generation=generation, metadata={
        "duplicate_work_lineage": duplicate, "evaluation_cache": {}})


@pytest.mark.parametrize("dependency", ["cache", "prompt"])
def test_local_cache_dependency_cycles(dependency):
    a = cached_child("a", "b")
    b = (cached_child("b", "a") if dependency == "cache" else
         row("b", "root", generation=1, metadata={
             "inspiration_selection": {"selected_program_ids": ["a"]}}))
    rows = [row("root"), a, b]
    with pytest.raises(TraceExportError, match="cycle"):
        export_history_jsonl(rows)
    original = a["metadata"]["duplicate_work_lineage"]["original_evaluation"]
    original.update(run_id="external", lineage_status="not_in_run_history")
    assert export_history_jsonl(rows)


def test_local_cache_source_cannot_be_from_future():
    child = cached_child("child", "source")
    rows = [child, row("root"), row("source", "root", generation=2)]
    with pytest.raises(TraceExportError, match="generation"):
        export_history_jsonl(rows)


@pytest.mark.parametrize("original_gen,cache_gen", [
    (8, 1), (1, 8), (8, 8), (None, 8), (8, None), (True, 1), (1, 1.0)])
def test_cache_source_generation_agreement(original_gen, cache_gen):
    child = cached_child("child", "source")
    metadata = child["metadata"]
    metadata["evaluation_cache"]["source_generation"] = cache_gen
    metadata["duplicate_work_lineage"]["original_evaluation"]["generation"] = original_gen
    with pytest.raises(TraceExportError, match="generation"):
        export_history_jsonl([row("root"), row("source", "root", generation=1), child])


@pytest.mark.parametrize("stored", [True, False])
def test_original_workspace_matches_cached_workspace(stored):
    child = cached_child("child", "source")
    metadata = child["metadata"]
    cache = metadata["evaluation_cache"]
    cache["workspace_sha256"] = "current"
    if stored:
        cache["stored_workspace_sha256"] = "stored"
    original = metadata["duplicate_work_lineage"]["original_evaluation"]
    original["workspace_sha256"] = "stored" if stored else "current"
    rows = [row("root"), row("source", "root", generation=1), child]
    assert export_history_jsonl(rows)
    original["workspace_sha256"] = "current" if stored else "stored"
    with pytest.raises(TraceExportError, match="workspace"):
        export_history_jsonl(rows)


def test_filtered_sampler_roles_beyond_filtered_id_limit():
    filtered = [f"peer-{i}" for i in range(21)]
    selection = {
        "selected_program_ids": [],
        "pre_filter_selected_count": len(filtered),
        "inspiration_filter_filtered_count": len(filtered),
        "inspiration_filter_filtered_program_ids": filtered[:20],
        "selected_inspiration_roles": [{"program_id": pid} for pid in filtered],
    }
    child = row("child", "root", metadata={"inspiration_selection": selection})
    rows = [row("root"), child, *(row(pid) for pid in filtered)]
    assert export_history_jsonl(rows)
    rows[-1]["metadata"]["inspiration_selection"] = {"selected_program_ids": ["child"]}
    with pytest.raises(TraceExportError, match="cycle"):
        export_history_jsonl(rows)


def test_external_source_generation_checked_only_against_cache():
    child = cached_child("child", "source")
    metadata = child["metadata"]
    original = metadata["duplicate_work_lineage"]["original_evaluation"]
    original.update(run_id="external", lineage_status="not_in_run_history", generation=8)
    metadata["evaluation_cache"]["source_generation"] = 8
    rows = [row("root"), row("source", "root", generation=1), child]
    assert export_history_jsonl(rows)
    original["generation"] = 9
    with pytest.raises(TraceExportError, match="generation"):
        export_history_jsonl(rows)
