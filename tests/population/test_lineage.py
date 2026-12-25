"""Per-proposal parent, inspiration, model-lane and LLM-call lineage (#327).

The multi-generation runs drive the real ``evolve`` loop with a scripted
in-process LLM, so they make no model requests.
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

import libreevolve.core.loop as loop_module
from libreevolve.cli import _build_config
from libreevolve.core.database import _program_history_record, _program_snapshot
from libreevolve.core.loop import evolve
from libreevolve.core.proposal_lineage import (
    LINEAGE_SOURCE_DERIVED,
    LINEAGE_SOURCE_RECORDED,
    LineageReadError,
    PROPOSAL_LINEAGE_METADATA_KEY,
    PROPOSAL_LINEAGE_SCHEMA,
    ProposalLineage,
    RunLineage,
    build_proposal_lineage,
    lineage_from_history_record,
    read_run_lineage,
)
from libreevolve.core.run_inspection import inspect_run
from libreevolve.population.program import Program
from libreevolve.problems.loader import load_problem
from tests.core.test_loop_characterization import _FakeLLM

EXAMPLES = Path(__file__).resolve().parents[2] / "libreevolve" / "problems" / "examples"
MATH_DIFF = "<<<SEARCH\n    return x + 1\n===\n    return x * (x + 1)\n>>>REPLACE"
GENERATIONS = 5


class _LaneFakeLLM(_FakeLLM):
    """Scripted LLM whose call records carry model and lane telemetry.

    The enriched record goes to the call sink, as the real ensemble does.
    """

    def generate(self, prompt, role="mutation"):
        sink, self._sink = self._sink, None
        try:
            response, idx = super().generate(prompt, role=role)
        finally:
            self._sink = sink
        with self._lock:
            call = self.call_history[-1]
            call.update(
                backend_name="scripted",
                backend_metadata={"model": "scripted-model-1", "model_lane": "fast"},
                strategy="lane_schedule",
                prompt_sha256=f"{len(prompt):064x}",
            )
        if sink is not None:
            sink(dict(call))
        return response, idx


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _write_rows(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


@pytest.fixture(scope="module")
def run_dir(tmp_path_factory) -> Path:
    tmp_path = tmp_path_factory.mktemp("lineage_run")
    problem = load_problem(EXAMPLES / "embedded_evaluate_math")
    config = _build_config(
        problem,
        max_generations=GENERATIONS,
        max_evaluations=GENERATIONS + 1,
        max_llm_calls=GENERATIONS,
        max_llm_provider_attempts=GENERATIONS,
        seed=1234,
    )
    config.mutation_mode = "diff"
    config.num_inspirations = 2
    config.log_dir = str(tmp_path / "runs")
    llm = _LaneFakeLLM(responses=(MATH_DIFF,))
    with patch.object(loop_module, "build_llm", return_value=llm):
        evolve(problem, config)
    return tmp_path / "runs" / problem.name


def test_every_generated_program_has_complete_recorded_lineage(run_dir):
    history = _rows(run_dir / "history.jsonl")
    calls = {row["id"]: row for row in _rows(run_dir / "llm_calls.jsonl")}
    generated = [row for row in history if row["parent_id"] is not None]
    assert len(generated) == GENERATIONS
    assert len({row["generation"] for row in generated}) == GENERATIONS

    lineage = read_run_lineage(run_dir)
    assert len(lineage) == len(history)
    assert lineage.check() == []
    for row in generated:
        record = lineage.get(row["id"])
        metadata = row["metadata"]
        assert metadata[PROPOSAL_LINEAGE_METADATA_KEY]["schema"] == PROPOSAL_LINEAGE_SCHEMA
        assert record.source == LINEAGE_SOURCE_RECORDED
        assert record.candidate_type == "generated"
        assert record.parent_id == row["parent_id"] in lineage
        assert record.ancestor_ids == tuple(row["lineage"])
        assert lineage.get(record.root_seed_id).candidate_type == "seed"
        assert record.parent_selection_strategy == metadata["parent_selection"]["strategy"]
        # Inspirations keep the sampled order and carry a role.
        assert list(record.inspiration_ids) == (
            metadata["inspiration_selection"]["selected_program_ids"]
        )
        assert [ref.order for ref in record.inspirations] == list(
            range(len(record.inspirations))
        )
        assert all(ref.role for ref in record.inspirations)
        # Program <-> llm_calls.jsonl links.
        assert record.llm_call_ids
        assert list(record.llm_call_ids) == [c["id"] for c in metadata["llm_calls"]]
        for call in record.calls:
            logged = calls[call.call_id]
            assert call.backend_idx == logged["backend_idx"] == record.backend_idx
            assert call.request_sha256 == logged["prompt_sha256"]
            assert call.model == "scripted-model-1"
            assert call.lane == "fast_breadth"
            assert call.scheduler_strategy == "lane_schedule"
        assert record.models == ("scripted-model-1",)
        assert record.prompt_program_id == metadata["prompt_program_id"]
        assert record.prompt_sha256 == metadata["prompt_diagnostics"]["prompt_sha256"]
        assert record.template_selection["mutation_instruction_variant"] == "default"

    # Later generations sample earlier programs as inspirations.
    assert any(record.inspirations for record in lineage.records())


def test_seed_lineage_records_immutable_seed_digest(run_dir):
    lineage = read_run_lineage(run_dir)
    seeds = [r for r in lineage.records() if r.parent_id is None]
    assert seeds
    for seed in seeds:
        assert seed.candidate_type == "seed"
        assert seed.root_seed_id == seed.program_id
        assert seed.ancestor_ids == ()
        assert seed.llm_call_ids == ()
        assert seed.seed_digest and len(seed.seed_digest) == 64
        assert seed.program_id.endswith(seed.seed_digest[:16])


def test_lineage_queries_walk_ancestry_children_and_inspirations(run_dir):
    lineage = read_run_lineage(run_dir)
    deepest = max(lineage.records(), key=lambda r: len(r.ancestor_ids))
    chain = lineage.ancestry(deepest.program_id)
    assert chain[0].candidate_type == "seed"
    assert chain[-1] == deepest
    assert [r.program_id for r in chain[:-1]] == list(deepest.ancestor_ids)
    for parent, child in zip(chain, chain[1:]):
        assert child.program_id in lineage.children(parent.program_id)
    for record in lineage.records():
        for inspiration_id in record.inspiration_ids:
            assert record.program_id in lineage.inspired(inspiration_id)
    exported = json.loads(json.dumps(lineage.chain_record(deepest.program_id)))
    assert [item["program_id"] for item in exported["chain"]] == [
        r.program_id for r in chain
    ]
    for call_id in deepest.llm_call_ids:
        assert lineage.call(call_id)["id"] == call_id


def test_lineage_survives_snapshot_and_history_restore(run_dir):
    for row in _rows(run_dir / "history.jsonl"):
        program = Program(
            id=row["id"],
            code=row["code"],
            fitness=row["fitness"],
            generation=row["generation"],
            parent_id=row["parent_id"],
            lineage=row["lineage"],
            metadata=row["metadata"],
            metrics=row["metrics"],
            evaluation=row["evaluation"],
            files=row["files"],
            primary_file=row["primary_file"],
        )
        restored = _program_history_record(_program_snapshot(program))
        assert lineage_from_history_record(restored) == lineage_from_history_record(row)
        assert restored["metadata"][PROPOSAL_LINEAGE_METADATA_KEY] == (
            row["metadata"][PROPOSAL_LINEAGE_METADATA_KEY]
        )


def test_old_runs_without_lineage_records_still_load(run_dir, tmp_path):
    legacy_dir = tmp_path / "legacy"
    legacy_dir.mkdir()
    rows = _rows(run_dir / "history.jsonl")
    for row in rows:
        row["metadata"].pop(PROPOSAL_LINEAGE_METADATA_KEY)
    _write_rows(legacy_dir / "history.jsonl", rows)
    (legacy_dir / "llm_calls.jsonl").write_bytes((run_dir / "llm_calls.jsonl").read_bytes())

    legacy = read_run_lineage(legacy_dir)
    recorded = read_run_lineage(run_dir)
    assert legacy.check() == []
    for program_id in recorded.program_ids:
        assert legacy.get(program_id).source == LINEAGE_SOURCE_DERIVED
        assert legacy.get(program_id) == recorded.get(program_id)


def test_minimal_legacy_rows_derive_partial_lineage():
    rows = [
        {"id": "seed-a", "generation": 0, "parent_id": None, "lineage": [], "metadata": {}},
        {"id": "child-b", "generation": 1, "parent_id": "seed-a", "lineage": ["seed-a"]},
    ]
    lineage = RunLineage(rows)
    child = lineage.get("child-b")
    assert child.source == LINEAGE_SOURCE_DERIVED
    assert child.root_seed_id == "seed-a"
    assert child.inspirations == () and child.calls == ()
    assert [issue.code for issue in lineage.check()] == ["missing_llm_calls"]


def test_check_reports_tampered_call_stream_and_stored_record(run_dir, tmp_path):
    tampered = tmp_path / "tampered"
    tampered.mkdir()
    history = _rows(run_dir / "history.jsonl")
    calls = _rows(run_dir / "llm_calls.jsonl")
    calls[0]["backend_idx"] = 7
    dropped = calls.pop()
    generated = next(row for row in history if row["parent_id"] is not None)
    generated["metadata"][PROPOSAL_LINEAGE_METADATA_KEY]["parent_selection_strategy"] = "forged"
    _write_rows(tampered / "history.jsonl", history)
    _write_rows(tampered / "llm_calls.jsonl", calls)

    issues = read_run_lineage(tampered).check()
    codes = {issue.code for issue in issues}
    assert {"llm_call_mismatch", "unknown_llm_call", "record_mismatch"} <= codes
    assert any(dropped["id"] in issue.detail for issue in issues)


@pytest.mark.parametrize("collide", [False, True])
def test_nested_program_id_cannot_redirect_history(run_dir, collide):
    rows = _rows(run_dir / "history.jsonl")
    child = rows[-1]
    wrong_id = rows[0]["id"] if collide else "unrelated"
    child["metadata"][PROPOSAL_LINEAGE_METADATA_KEY]["program_id"] = wrong_id
    lineage = RunLineage(rows, _rows(run_dir / "llm_calls.jsonl"))
    assert lineage.program_ids == tuple(row["id"] for row in rows)
    assert lineage.get(child["id"]).program_id == child["id"]
    assert lineage.get(rows[0]["id"]).parent_id is None
    assert [(i.program_id, i.code) for i in lineage.check()] == [
        (child["id"], "program_id_mismatch")
    ]


def test_missing_nested_id_remains_unreadable(run_dir):
    row = _rows(run_dir / "history.jsonl")[-1]
    del row["metadata"][PROPOSAL_LINEAGE_METADATA_KEY]["program_id"]
    with pytest.raises(ValueError, match="program_id"):
        lineage_from_history_record(row)


def test_duplicate_history_id_is_ambiguous(run_dir):
    rows = _rows(run_dir / "history.jsonl")
    with pytest.raises(LineageReadError, match="duplicate"):
        RunLineage([*rows, rows[0]])


def test_generation_cannot_precede_parent_but_same_generation_is_possible():
    rows = [
        {"id": "s", "generation": 0},
        {"id": "p", "generation": 2, "parent_id": "s", "lineage": ["s"]},
        {"id": "c", "generation": 2, "parent_id": "p", "lineage": ["s", "p"]},
    ]
    assert not any(i.code == "parent_generation" for i in RunLineage(rows).check())
    rows[-1]["generation"] = 0
    assert ("c", "parent_generation") in {
        (i.program_id, i.code) for i in RunLineage(rows).check()
    }


def test_check_reports_broken_parent_and_inspiration_links(run_dir):
    rows = _rows(run_dir / "history.jsonl")
    child = next(row for row in rows if row["parent_id"] is not None)
    record = dict(child["metadata"][PROPOSAL_LINEAGE_METADATA_KEY])
    record["inspirations"] = [
        {"program_id": "ghost", "order": 1, "role": "x", "prompt_visible": None}
    ]
    child["metadata"][PROPOSAL_LINEAGE_METADATA_KEY] = record
    rows = [row for row in rows if row["id"] != child["parent_id"]]
    codes = {issue.code for issue in RunLineage(rows).check()}
    assert {"unknown_parent", "unknown_inspiration", "inspiration_order"} <= codes


def test_show_lineage_summary_names_inspirations_models_and_calls(run_dir):
    inspection = inspect_run(run_dir)
    summary = inspection.lineage_summary
    best = read_run_lineage(run_dir).get(inspection.best["id"])
    if best.parent_id is None:
        pytest.skip("the seed was selected as best")
    assert "models=scripted-model-1" in summary
    assert "lanes=fast_breadth" in summary
    assert f"llm_calls={','.join(best.llm_call_ids)}" in summary
    assert f"prompt_program={best.prompt_program_id}" in summary


def test_build_records_template_alternatives_and_role_provenance():
    metadata = {
        "candidate_type": "generated",
        "backend_idx": 1,
        "prompt_program_id": "prompt-1",
        "parent_selection": {"strategy": "explore"},
        "inspiration_selection": {
            "strategy": "mixed",
            "selected_program_ids": ["insp-2", "insp-1", "insp-3"],
        },
        "prompt_diagnostics": {
            "prompt_sha256": "a" * 64,
            "inspiration_provenance": {
                "selected_inspiration_roles": [
                    {"program_id": "insp-2", "role": "metric_niche:score"},
                    {"program_id": "insp-1", "role": "strategy_selection"},
                ]
            },
            "prompt_alternative_selection": {"choices": [{"name": "tone", "index": 2}]},
        },
        "llm_calls": [
            {
                "id": "c1",
                "role": "mutation",
                "backend_idx": 1,
                "provider_profile": {"model": "gpt-5.6-luna"},
                "backend_metadata": {"model_lane": "strong"},
                "scheduler_policy": {"strategy": "sliding_ucb"},
            }
        ],
    }
    record = ProposalLineage.from_record(
        build_proposal_lineage(
            program_id="child",
            generation=3,
            parent_id="parent",
            lineage=["seed", "parent"],
            metadata=metadata,
        )
    )
    assert [(r.program_id, r.role, r.prompt_visible) for r in record.inspirations] == [
        ("insp-2", "metric_niche:score", True),
        ("insp-1", "strategy_selection", True),
        ("insp-3", "inspiration:mixed", False),
    ]
    (call,) = record.calls
    assert (call.model, call.lane, call.scheduler_strategy) == (
        "gpt-5.6-luna",
        "strong_depth",
        "sliding_ucb",
    )
    assert record.template_selection["prompt_alternative_selection"] == {
        "choices": [{"name": "tone", "index": 2}]
    }
    assert record.root_seed_id == "seed"
    assert ProposalLineage.from_record(record.to_record()) == record


def test_rendered_inspiration_visibility_takes_precedence_over_sampler_roles():
    selection = ["hidden", "shown", "truncated"]
    metadata = {
        "inspiration_selection": {"selected_program_ids": selection},
        "prompt_diagnostics": {
            "inspiration_provenance": {
                "selected_inspiration_roles": [
                    {"program_id": pid, "role": "niche"} for pid in selection
                ]
            },
            "prompt_context_snapshot": {
                "schema": "libreevolve.prompt_context_snapshot.v1",
                "programs": [
                    {"program_id": "hidden", "role": "parent", "included": True},
                    {"program_id": "hidden", "role": "inspiration", "included": False},
                    {"program_id": "shown", "role": "inspiration", "included": True},
                ],
                "programs_truncated": 1,
            },
        },
    }
    record = build_proposal_lineage(
        program_id="child", generation=2, parent_id="hidden", lineage=["hidden"],
        metadata=metadata,
    )
    assert [(r["program_id"], r["role"], r["prompt_visible"]) for r in record["inspirations"]] == [
        ("hidden", "niche", False),
        ("shown", "niche", True),
        ("truncated", "niche", None),
    ]


def test_from_record_rejects_wrong_schema():
    with pytest.raises(ValueError, match="schema"):
        ProposalLineage.from_record({"schema": "libreevolve.proposal_lineage.v0"})
