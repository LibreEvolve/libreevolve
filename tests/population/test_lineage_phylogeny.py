"""Phylogeny graph queries and stepping-stone resurfacing (#358).

Everything here is offline. The ``evolve`` run uses the scripted in-process
LLM from the lineage tests, so it makes no model requests.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import random
from unittest.mock import patch

import pytest

import libreevolve.core.loop as loop_module
from libreevolve.cli import _build_config
from libreevolve.core.config import Config
from libreevolve.core.database import ProgramDatabase
from libreevolve.core.loop import evolve
from libreevolve.core.proposal_lineage import (
    LINEAGE_SOURCE_DERIVED,
    LINEAGE_SOURCE_RECORDED,
    PROPOSAL_LINEAGE_METADATA_KEY,
    LineageReadError,
    build_proposal_lineage,
    read_run_lineage,
)
from libreevolve.population import lineage as lineage_module
from libreevolve.population.lineage import (
    EDGE_INSPIRATION,
    EDGE_PARENT,
    PHYLOGENY_GRAPH_SCHEMA,
    PhylogenyError,
    PhylogenyGraph,
    read_phylogeny,
)
from libreevolve.population.program import Program
from libreevolve.population.resurfacing import (
    GATE_REJECTION_REASONS,
    is_resurfacing_eligible,
)
from libreevolve.population.stepping_stones import (
    STEPPING_STONE_DECISION_SCHEMA,
    SteppingStoneError,
    SteppingStonePolicy,
    SteppingStoneResurfacer,
    score_stepping_stones,
)
from libreevolve.problems.loader import load_problem
from tests.population.test_lineage import MATH_DIFF, _LaneFakeLLM

EXAMPLES = Path(__file__).resolve().parents[2] / "libreevolve" / "problems" / "examples"

# Synthetic lineage (history order S, A, B, C, D, E, F, G):
#
#   S (g0, 0.10, seed)
#   |- A (g1, 0.05)               low score, but its line improves a lot
#   |  |- C (g2, 0.20)
#   |  |  `- E (g3, 0.90)  inspirations [B]
#   |  `- D (g2, 0.15)
#   `- B (g1, 0.40)
#      `- F (g2, 0.42)     inspirations [C, D]
#         `- G (g3, invalid)
SPEC = [
    # id, generation, parent, fitness, valid, inspirations, model
    ("S", 0, None, 0.10, True, [], None),
    ("A", 1, "S", 0.05, True, [], "model-a"),
    ("B", 1, "S", 0.40, True, [], "model-b"),
    ("C", 2, "A", 0.20, True, [], "model-a"),
    ("D", 2, "A", 0.15, True, [], "model-b"),
    ("E", 3, "C", 0.90, True, ["B"], "model-a"),
    ("F", 2, "B", 0.42, True, ["C", "D"], "model-b"),
    ("G", 3, "F", 0.0, False, [], "model-b"),
]


def _chain(spec: list[tuple], program_id: str) -> list[str]:
    parents = {row[0]: row[2] for row in spec}
    chain: list[str] = []
    parent = parents[program_id]
    while parent is not None:
        chain.append(parent)
        parent = parents[parent]
    return list(reversed(chain))


def _metadata(
    program_id: str,
    parent: str | None,
    valid: bool,
    inspirations: list[str],
    model: str | None,
    *,
    sampling_eligible: bool = True,
) -> dict:
    metadata: dict = {
        "candidate_type": "seed" if parent is None else "generated",
        "archive_admission": {
            "program_id": program_id,
            "reason": "empty_cell" if valid else "invalid_evaluation",
            "evaluation_is_valid": valid,
            "sampling_eligible": valid and sampling_eligible,
            "descriptors": {},
        },
    }
    if inspirations:
        metadata["inspiration_selection"] = {
            "strategy": "diverse",
            "selected_program_ids": list(inspirations),
        }
    if model is not None:
        metadata["llm_calls"] = [
            {
                "id": f"call-{program_id}",
                "role": "mutation",
                "backend_idx": 0,
                "backend_metadata": {"model": model, "model_lane": "fast"},
            }
        ]
    return metadata


def _rows(spec: list[tuple] = SPEC, *, with_lineage: bool = True) -> list[dict]:
    rows = []
    for program_id, generation, parent, fitness, valid, inspirations, model in spec:
        metadata = _metadata(program_id, parent, valid, inspirations, model)
        chain = _chain(spec, program_id)
        if with_lineage:
            metadata[PROPOSAL_LINEAGE_METADATA_KEY] = build_proposal_lineage(
                program_id=program_id,
                generation=generation,
                parent_id=parent,
                lineage=chain,
                metadata=metadata,
            )
        rows.append(
            {
                "id": program_id,
                "generation": generation,
                "parent_id": parent,
                "lineage": chain,
                "fitness": fitness,
                "evaluation": {"is_valid": valid},
                "metadata": metadata,
            }
        )
    return rows


@pytest.fixture
def graph() -> PhylogenyGraph:
    return PhylogenyGraph.from_history_rows(_rows())


# ------------------------------------------------------------------ queries


def test_nodes_carry_parents_inspirations_roles_models_and_lanes(graph):
    assert graph.program_ids == ("S", "A", "B", "C", "D", "E", "F", "G")
    assert graph.issues == ()
    e = graph.node("E")
    assert e.parent_id == "C"
    assert e.inspiration_ids == ("B",)
    assert e.inspirations[0].role == "inspiration:diverse"
    assert e.models == ("model-a",)
    assert e.lanes == ("fast_breadth",)
    assert e.lineage_source == LINEAGE_SOURCE_RECORDED
    assert [(edge.source, edge.kind, edge.role, edge.order) for edge in graph.parents("F")] == [
        ("B", EDGE_PARENT, None, None),
        ("C", EDGE_INSPIRATION, "inspiration:diverse", 0),
        ("D", EDGE_INSPIRATION, "inspiration:diverse", 1),
    ]
    assert graph.roots() == ("S",)
    assert graph.leaves() == ("D", "E", "G")
    assert graph.inspired("C") == ("F",)
    g = graph.node("G")
    assert not g.valid and not g.resurfacing_eligible and g.sampling_eligible is False


def test_path_to_root_and_depth(graph):
    assert graph.path_to_root("E") == ("S", "A", "C", "E")
    assert graph.path_to_root("S") == ("S",)
    assert graph.path_to_root("G") == ("S", "B", "F", "G")
    assert {pid: graph.depth(pid) for pid in graph.program_ids} == {
        "S": 0, "A": 1, "B": 1, "C": 2, "D": 2, "E": 3, "F": 2, "G": 3,
    }


def test_ancestors_and_descendants(graph):
    assert graph.ancestors("E") == ("C", "A", "S")
    assert graph.ancestors("E", include_inspirations=True) == ("C", "B", "A", "S")
    assert graph.ancestors("S") == ()
    assert graph.descendants("A") == ("C", "D", "E")
    assert graph.descendants("A", include_inspirations=True) == ("C", "D", "E", "F", "G")
    assert graph.descendants("B") == ("F", "G")
    assert graph.descendants("E") == ()
    assert graph.children("C", include_inspirations=True) == ("E", "F")


def test_most_recent_common_ancestor(graph):
    mrca = graph.most_recent_common_ancestor
    assert mrca("E", "D") == "A"
    assert mrca("E", "F") == "S"
    assert mrca("E", "G", "D") == "S"
    assert mrca("C", "E") == "C"
    assert mrca("E") == "E"
    assert mrca("E", "F", include_inspirations=True) == "C"
    with pytest.raises(ValueError):
        mrca()


def test_branching_statistics(graph):
    stats = graph.branching_statistics()
    assert stats["mean_depth"] == pytest.approx(14 / 8)
    assert stats["mean_branching"] == pytest.approx(7 / 5)
    del stats["mean_depth"], stats["mean_branching"]
    assert stats == {
        "node_count": 8,
        "parent_edge_count": 7,
        "inspiration_edge_count": 3,
        "root_count": 1,
        "leaf_count": 3,
        "internal_node_count": 5,
        "max_depth": 3,
        "max_branching": 2,
        "branching_histogram": {"0": 3, "1": 3, "2": 2},
    }


def test_subtree_summaries(graph):
    a = graph.subtree_summary("A")
    assert (a.size, a.descendant_count, a.valid_descendant_count) == (4, 3, 3)
    assert (a.leaf_count, a.max_relative_depth, a.best_descendant_id) == (2, 2, "E")
    assert a.best_descendant_fitness == pytest.approx(0.90)
    assert a.mean_descendant_fitness == pytest.approx((0.20 + 0.15 + 0.90) / 3)
    assert a.improvement == pytest.approx(0.85)
    b = graph.subtree_summary("B")
    assert (b.valid_descendant_count, b.best_descendant_id) == (1, "F")
    assert b.improvement == pytest.approx(0.02)
    leaf = graph.subtree_summary("E")
    assert leaf.best_descendant_id is None and leaf.improvement is None
    assert leaf.leaf_count == 1 and leaf.size == 1
    wide = graph.subtree_summary("A", include_inspirations=True)
    assert wide.descendant_count == 5 and wide.valid_descendant_count == 4
    assert json.loads(json.dumps(a.to_record()))["best_descendant_id"] == "E"


def test_best_descendants_skip_invalid_programs(graph):
    best = graph.best_descendants()
    assert {pid: winner for pid, (winner, _) in best.items()} == {
        "S": "E", "A": "E", "C": "E", "B": "F",
    }
    assert "F" not in best  # its only child G is invalid


def test_ancestor_progression_and_record_are_json_safe(graph):
    progression = graph.ancestor_progression("E")
    assert [step["program_id"] for step in progression] == ["S", "A", "C", "E"]
    assert progression[-1]["inspiration_ids"] == ["B"]
    record = json.loads(json.dumps(graph.to_record(), allow_nan=False))
    assert record["schema"] == PHYLOGENY_GRAPH_SCHEMA
    assert len(record["nodes"]) == 8 and len(record["edges"]) == 10


def test_gate_rejection_reasons_match_resurfacing():
    assert lineage_module._GATE_REJECTION_REASONS == GATE_REJECTION_REASONS


# --------------------------------------------------------------- validation


def test_unknown_parent_and_inspiration_are_reported():
    rows = _rows()
    rows = [row for row in rows if row["id"] != "B"]
    with pytest.raises(PhylogenyError, match="unknown"):
        PhylogenyGraph.from_history_rows(rows)
    loose = PhylogenyGraph.from_history_rows(rows, strict=False)
    codes = {(issue.program_id, issue.code) for issue in loose.issues}
    assert codes == {("F", "unknown_parent"), ("E", "unknown_inspiration")}
    assert "F" in loose.roots()
    assert loose.path_to_root("G") == ("F", "G")


def test_primary_parent_queries_reject_cycles():
    rows = [
        {"id": "a", "generation": 1, "parent_id": "b"},
        {"id": "b", "generation": 1, "parent_id": "a"},
        {"id": "winner", "generation": 2, "parent_id": "a"},
        {"id": "seed", "generation": 0, "parent_id": None},
    ]
    with pytest.raises(PhylogenyError, match="cycle"):
        PhylogenyGraph.from_history_rows(rows)
    loose = PhylogenyGraph.from_history_rows(rows, strict=False)
    assert {issue.code for issue in loose.issues} == {"cycle"}
    for query in (loose.path_to_root, loose.depth, loose.ancestor_progression):
        with pytest.raises(PhylogenyError, match="cycle"):
            query("winner")
    assert loose.path_to_root("seed") == ("seed",)
    assert loose.depth("seed") == 0
    assert [step["program_id"] for step in loose.ancestor_progression("seed")] == ["seed"]


def test_duplicate_ids_are_rejected():
    with pytest.raises(PhylogenyError, match="duplicate"):
        PhylogenyGraph.from_history_rows(_rows() + _rows()[:1])


def test_mixed_parent_and_inspiration_cycle_is_rejected():
    rows = _rows()
    rows[1]["metadata"][PROPOSAL_LINEAGE_METADATA_KEY]["inspirations"] = [
        {"program_id": "E", "order": 0, "role": "inspiration", "prompt_visible": None}
    ]
    with pytest.raises(PhylogenyError, match="cycle"):
        PhylogenyGraph.from_history_rows(rows)


def test_inspiration_cycle_preserves_primary_parent_queries():
    rows = _rows([
        ("seed", 0, None, 0.1, True, [], None),
        ("a", 1, "seed", 0.2, True, ["b"], None),
        ("b", 1, "seed", 0.3, True, ["a"], None),
    ])
    with pytest.raises(PhylogenyError, match="cycle"):
        PhylogenyGraph.from_history_rows(rows)
    loose = PhylogenyGraph.from_history_rows(rows, strict=False)
    assert {issue.code for issue in loose.issues} == {"cycle"}
    assert loose.path_to_root("a") == ("seed", "a")
    assert loose.depth("b") == 1
    assert [step["program_id"] for step in loose.ancestor_progression("b")] == [
        "seed", "b",
    ]


def test_old_rows_without_lineage_records_load_with_same_edges():
    legacy = PhylogenyGraph.from_history_rows(_rows(with_lineage=False))
    recorded = PhylogenyGraph.from_history_rows(_rows())
    assert {node.lineage_source for node in legacy} == {LINEAGE_SOURCE_DERIVED}
    assert legacy.edges == recorded.edges
    minimal = PhylogenyGraph.from_history_rows(
        [
            {"id": "root", "fitness": 0.2},
            {"id": "kid", "parent_id": "root", "generation": 1, "fitness": 0.3},
        ]
    )
    assert minimal.path_to_root("kid") == ("root", "kid")
    assert minimal.node("kid").valid is False  # no evaluation recorded


def test_missing_history_is_a_read_error(tmp_path):
    with pytest.raises(LineageReadError):
        read_phylogeny(tmp_path)


# ---------------------------------------------------------- stepping stones


def _policy(**overrides) -> SteppingStonePolicy:
    values = {
        "enabled": True,
        "min_improvement": 0.3,
        "min_age_generations": 1,
        "selection": "rank",
    }
    values.update(overrides)
    return SteppingStonePolicy(**values)


def test_resurfacing_picks_the_low_scoring_stepping_stone(graph):
    resurfacer = SteppingStoneResurfacer(_policy(max_own_fitness=0.12))
    decision = resurfacer.select(graph, current_generation=3, k=1)
    assert decision.reason == "selected"
    assert decision.selected_ids == ("A",)
    assert [c.program_id for c in decision.candidates] == ["A", "S"]
    a = decision.candidates[0]
    assert a.best_descendant_id == "E"
    assert a.improvement == pytest.approx(0.85)
    record = decision.to_record()
    assert record["schema"] == STEPPING_STONE_DECISION_SCHEMA
    json.dumps(record, allow_nan=False)
    assert resurfacer.resurfaced_counts() == {"A": 1}


def test_scoring_filters_age_eligibility_and_exclusions(graph):
    ranked = score_stepping_stones(graph, _policy(), current_generation=3)
    assert [c.program_id for c in ranked] == ["A", "S", "C"]
    aged = score_stepping_stones(graph, _policy(min_age_generations=2), current_generation=3)
    assert [c.program_id for c in aged] == ["A", "S"]
    blocked = score_stepping_stones(
        graph, _policy(), current_generation=3, ineligible_ids={"A"}, exclude_ids={"C"}
    )
    assert [c.program_id for c in blocked] == ["S"]
    strict = score_stepping_stones(graph, _policy(min_improvement=0.86), current_generation=3)
    assert strict == []


def test_invalid_programs_resurface_only_when_explicitly_allowed():
    spec = [row if row[0] != "A" else ("A", 1, "S", 0.0, False, [], "model-a") for row in SPEC]
    graph = PhylogenyGraph.from_history_rows(_rows(spec))
    default = score_stepping_stones(graph, _policy(), current_generation=3)
    assert "A" not in [c.program_id for c in default]
    allowed = score_stepping_stones(graph, _policy(allow_invalid=True), current_generation=3)
    by_id = {c.program_id: c for c in allowed}
    assert by_id["A"].valid is False and by_id["A"].own_fitness is None
    assert by_id["A"].baseline_fitness == pytest.approx(0.10)  # nearest valid ancestor S
    # Logged failures are excluded the same way.
    failed = PhylogenyGraph.from_history_rows(_rows(), failed_program_ids={"A"})
    assert "A" not in [
        c.program_id for c in score_stepping_stones(failed, _policy(), current_generation=3)
    ]


def test_disabled_policy_draws_nothing(graph):
    resurfacer = SteppingStoneResurfacer()
    assert not resurfacer.enabled and resurfacer.policy.is_default
    before = resurfacer.snapshot()
    decision = resurfacer.select(graph, current_generation=3, k=2)
    assert (decision.reason, decision.selected_ids, decision.triggered) == ("disabled", (), False)
    assert resurfacer.snapshot() == before
    role_off = SteppingStoneResurfacer(_policy(roles=("inspiration",)))
    assert role_off.select(graph, current_generation=3, role="parent").reason == "role_not_enabled"


def test_max_resurfaces_per_program_rotates_candidates(graph):
    resurfacer = SteppingStoneResurfacer(_policy(max_resurfaces_per_program=1))
    picks = [resurfacer.select(graph, current_generation=3).selected_ids for _ in range(4)]
    assert picks == [("A",), ("S",), ("C",), ()]


def _sample_run(resurfacer: SteppingStoneResurfacer, graph, count: int) -> list[tuple]:
    return [
        resurfacer.select(graph, current_generation=3, k=1).to_record()["selected_ids"]
        for _ in range(count)
    ]


def test_seeded_sampling_is_deterministic_and_snapshot_restores(graph):
    policy = _policy(selection="sample", pool_size=3, rate=0.5, seed=11, min_improvement=0.0)
    full = SteppingStoneResurfacer(policy)
    expected = _sample_run(full, graph, 12)
    assert _sample_run(SteppingStoneResurfacer(policy), graph, 12) == expected
    assert any(expected) and not all(expected)  # rate 0.5 skips some calls

    partial = SteppingStoneResurfacer(policy)
    head = _sample_run(partial, graph, 5)
    snapshot = json.loads(json.dumps(partial.snapshot()))
    restored = SteppingStoneResurfacer.restore(snapshot, policy)
    assert restored.decision_count == 5
    assert restored.resurfaced_counts() == partial.resurfaced_counts()
    assert head + _sample_run(restored, graph, 7) == expected


def test_snapshot_rejects_tampering_and_policy_changes(graph):
    policy = _policy(selection="sample", seed=3)
    resurfacer = SteppingStoneResurfacer(policy)
    resurfacer.select(graph, current_generation=3)
    snapshot = resurfacer.snapshot()
    tampered = copy.deepcopy(snapshot)
    tampered["decision_count"] = 99
    with pytest.raises(SteppingStoneError, match="digest"):
        SteppingStoneResurfacer.restore(tampered, policy)
    with pytest.raises(SteppingStoneError, match="different policy"):
        SteppingStoneResurfacer.restore(snapshot, _policy(selection="sample", seed=4))
    assert SteppingStoneResurfacer.restore(snapshot).policy == policy


@pytest.mark.parametrize(
    "mapping",
    [
        {"rate": 1.5},
        {"rate": float("nan")},
        {"min_improvement": -0.1},
        {"roles": "parent"},
        {"roles": ["sibling"]},
        {"selection": "random"},
        {"pool_size": 0},
        {"enabled": 1},
        {"unknown": True},
    ],
)
def test_policy_validation(mapping):
    with pytest.raises(SteppingStoneError):
        SteppingStonePolicy.from_mapping(mapping)


def test_policy_record_round_trips():
    policy = SteppingStonePolicy.from_mapping(
        {"enabled": True, "roles": ["parent", "inspiration"], "max_own_fitness": 0.2}
    )
    assert SteppingStonePolicy.from_record(policy.to_record()) == policy
    assert SteppingStonePolicy.from_mapping(None) == SteppingStonePolicy()


# ------------------------------------------------------------ database seam


def _objective_schema() -> dict:
    return {
        "metrics": [
            {"name": "score", "direction": "maximize", "primary": True, "bounds": [0.0, 1.0]}
        ],
        "primary_metric": "score",
        "primary_bounds": [0.0, 1.0],
        "metric_count": 1,
    }


def _db(tmp_path, seed: int = 7) -> ProgramDatabase:
    return ProgramDatabase(
        Config(log_dir=str(tmp_path / f"runs-{seed}"), problem_name="t", n_islands=2),
        objective_schema=_objective_schema(),
        rng=random.Random(seed),
    )


def _populate(db: ProgramDatabase) -> list[Program]:
    programs = []
    for index, (pid, generation, parent, fitness, valid, inspirations, _model) in enumerate(SPEC):
        metadata = {}
        if inspirations:
            metadata["inspiration_selection"] = {
                "strategy": "diverse",
                "selected_program_ids": list(inspirations),
            }
        program = Program(
            id=pid,
            code="x=" + "1" * (index * 40 + 1),
            fitness=fitness,
            generation=generation,
            parent_id=parent,
            lineage=_chain(SPEC, pid),
            evaluation={"is_valid": valid},
            metadata=metadata,
        )
        db.admit(program)
        db.log(program)
        programs.append(program)
    return programs


def test_database_graph_and_stepping_stones(tmp_path):
    db = _db(tmp_path)
    programs = _populate(db)
    graph = db.phylogeny_graph()
    assert graph.issues == ()
    assert graph.path_to_root("E") == ("S", "A", "C", "E")
    assert graph.inspired("C") == ("F",)
    for program in db.all_programs():
        assert graph.node(program.id).resurfacing_eligible == is_resurfacing_eligible(program)
    resurfacer = SteppingStoneResurfacer(_policy(max_own_fitness=0.12))
    chosen, record = db.resurface_stepping_stones(resurfacer, current_generation=3, k=1)
    assert [p.id for p in chosen] == ["A"]
    assert record["selected_ids"] == ["A"]
    chosen[0].metadata["mutated"] = True  # a copy: the database is unchanged
    assert "mutated" not in db.logged_program("A").metadata
    # Sampling-ineligible programs never come back.
    with patch.object(ProgramDatabase, "sampling_ineligible_ids", return_value=frozenset({"A"})):
        chosen, _ = db.resurface_stepping_stones(
            SteppingStoneResurfacer(_policy(max_own_fitness=0.12)), current_generation=3
        )
    assert [p.id for p in chosen] == ["S"]
    assert len(programs) == len(db.all_programs())


def test_database_graph_derives_lineage_for_copies_without_records(tmp_path):
    db = _db(tmp_path)
    _populate(db)
    copies = []
    for program in db.all_programs():
        program.metadata.pop(PROPOSAL_LINEAGE_METADATA_KEY, None)
        copies.append(program)
    graph = PhylogenyGraph.from_programs(copies)
    assert {node.lineage_source for node in graph} == {LINEAGE_SOURCE_DERIVED}
    assert graph.edges == db.phylogeny_graph().edges


# Pinned parent and inspiration sampling for _db(seed=7) populated with
# SPEC: one sample_mixed(0.5) parent, then sample_diverse(2) inspirations,
# eight times. A disabled stepping-stone resurfacer must not move it.
GOLDEN_SAMPLES = [
    "B", "S,A", "E", "B,S", "S", "B,A", "E", "B,S",
    "E", "B,S", "E", "B,S", "C", "B,S", "E", "B,S",
]


def _sample_step(db: ProgramDatabase) -> list[str]:
    parent = db.sample_mixed(0.5).id
    inspirations = db.sample_diverse(2, exclude_ids={parent})
    return [parent, ",".join(program.id for program in inspirations)]


def test_disabled_resurfacing_keeps_selection_byte_identical(tmp_path):
    plain = _db(tmp_path / "plain")
    _populate(plain)
    baseline = [item for _ in range(8) for item in _sample_step(plain)]
    baseline_rng = plain._islands._rng.getstate()

    with_off = _db(tmp_path / "off")
    _populate(with_off)
    off = SteppingStoneResurfacer(SteppingStonePolicy.from_mapping(None))
    samples = []
    for _ in range(8):
        chosen, record = with_off.resurface_stepping_stones(off, current_generation=3)
        assert chosen == [] and record["reason"] == "disabled"
        samples.extend(_sample_step(with_off))
    assert samples == baseline
    assert with_off._islands._rng.getstate() == baseline_rng
    assert with_off.sampling_decisions() == plain.sampling_decisions()
    assert baseline == GOLDEN_SAMPLES


# -------------------------------------------------------------- offline run


GENERATIONS = 5


@pytest.fixture(scope="module")
def run_dir(tmp_path_factory) -> Path:
    tmp_path = tmp_path_factory.mktemp("phylogeny_run")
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


def _jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_offline_run_graph_matches_history(run_dir):
    history = _jsonl(run_dir / "history.jsonl")
    graph = read_phylogeny(run_dir)
    lineage = read_run_lineage(run_dir)
    assert graph.issues == ()
    assert graph.program_ids == tuple(row["id"] for row in history)
    assert len(graph) == GENERATIONS + 1
    inspiration_edges = 0
    for row in history:
        node = graph.node(row["id"])
        assert node.parent_id == row["parent_id"]
        assert node.generation == row["generation"]
        assert graph.path_to_root(row["id"]) == (*row["lineage"], row["id"])
        assert graph.depth(row["id"]) == len(row["lineage"])
        record = lineage.get(row["id"])
        assert node.inspiration_ids == record.inspiration_ids
        assert node.models == record.models and node.lanes == record.lanes
        inspiration_edges += len(record.inspiration_ids)
        if row["parent_id"] is not None:
            assert row["id"] in graph.children(row["parent_id"])
    assert any(node.models == ("scripted-model-1",) for node in graph)
    stats = graph.branching_statistics()
    assert stats["root_count"] == 1
    assert stats["parent_edge_count"] == GENERATIONS
    assert stats["inspiration_edge_count"] == inspiration_edges
    root = graph.roots()[0]
    assert set(graph.descendants(root)) == set(graph.program_ids) - {root}
    failures = run_dir / "failures.jsonl"
    if failures.exists():
        for row in _jsonl(failures):
            assert not graph.node(row["program_id"]).resurfacing_eligible


def test_offline_run_without_lineage_records_loads(run_dir, tmp_path):
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    rows = _jsonl(run_dir / "history.jsonl")
    for row in rows:
        row["metadata"].pop(PROPOSAL_LINEAGE_METADATA_KEY, None)
    (legacy / "history.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )
    old = read_phylogeny(legacy)
    new = read_phylogeny(run_dir)
    assert {node.lineage_source for node in old} == {LINEAGE_SOURCE_DERIVED}
    assert [e for e in old.edges if e.kind == EDGE_PARENT] == [
        e for e in new.edges if e.kind == EDGE_PARENT
    ]
