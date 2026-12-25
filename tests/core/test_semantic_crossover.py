"""Offline tests for the CodeEvolve-style semantic crossover operator (#359).

No model requests, subprocesses or network calls are made. Programs are
small fictional fixtures.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import random

import pytest

from libreevolve.core.config import Config, ConfigError
from libreevolve.core.database import _program_history_record
from libreevolve.core.mutation_operators import (
    BASIS_POINTS,
    CROSSOVER_DECISION_METADATA_KEY,
    CROSSOVER_DECISION_SCHEMA,
    MUTATION_KIND_CROSSOVER,
    MUTATION_KIND_POINT,
    SECONDARY_PARENT_IDS_METADATA_KEY,
    SECONDARY_PARENT_ROLE,
    CrossoverError,
    CrossoverFallbackReason,
    CrossoverPolicy,
    MutationPlan,
    NicheLocation,
    SemanticCrossoverSampler,
    decision_seed,
    fitness_key,
    niche_distance,
    niche_location,
    probability_to_basis_points,
    secondary_parent_edges,
    secondary_parent_ids,
    secondary_parent_ids_from_record,
    structural_distance_bp,
    validate_secondary_parent_ids,
    with_secondary_parent_ids,
)
from libreevolve.core.prompt import (
    CROSSOVER_INSTRUCTIONS,
    CROSSOVER_PROMPT_CONTEXT_SCHEMA,
    PromptSampler,
    PromptTemplateError,
    render_crossover_section,
)
from libreevolve.population.lineage import EDGE_INSPIRATION, EDGE_PARENT, PhylogenyGraph
from libreevolve.population.program import Program
from libreevolve.tools.evotrace import analyze_history_rows
from tests.core.test_prompt_characterization import _GOLDEN, _problem


def _program(
    pid: str,
    code: str,
    *,
    fitness: float = 0.5,
    island: int | None = 0,
    cell: list[int] | None = None,
    valid: bool = True,
    parent_id: str | None = None,
    metadata: dict | None = None,
    sampling_eligible: bool | None = True,
) -> Program:
    meta = dict(metadata or {})
    if island is not None or cell is not None:
        admission: dict = {"island_id": island, "cell": cell}
        if sampling_eligible is not None:
            admission["sampling_eligible"] = sampling_eligible
        meta["archive_admission"] = admission
    return Program(
        id=pid,
        code=code,
        fitness=fitness,
        parent_id=parent_id,
        lineage=[parent_id] if parent_id else [],
        metadata=meta,
        metrics={"score": fitness},
        evaluation={"is_valid": valid},
    )


PRIMARY_CODE = "def solve(items):\n    return sorted(items)\n"


def _primary() -> Program:
    return _program("primary", PRIMARY_CODE, island=0, cell=[1, 1])


def _archive() -> list[Program]:
    return [
        _primary(),
        # Same island and cell: never niche-distinct.
        _program("same-cell", "def solve(items):\n    return list(reversed(items))\n",
                 island=0, cell=[1, 1]),
        # Different cell, one shared line with the primary.
        _program("near", "def solve(items):\n    out = sorted(items)\n    return out\n",
                 island=0, cell=[2, 1]),
        # Different island, completely different code.
        _program("far", "import heapq\n\ndef solve(items):\n    heapq.heapify(items)\n"
                 "    return [heapq.heappop(items) for _ in range(len(items))]\n",
                 island=1, cell=[1, 1]),
        # Invalid: must be ignored.
        _program("broken", "def solve(items):\n    raise RuntimeError\n",
                 island=2, cell=[3, 3], valid=False),
    ]


# ------------------------------------------------------------------ policy


def test_probability_converts_to_integer_basis_points():
    assert probability_to_basis_points(0.0) == 0
    assert probability_to_basis_points(0.25) == 2500
    assert probability_to_basis_points(1) == BASIS_POINTS
    for bad in (-0.01, 1.01, float("nan"), float("inf"), True, "0.5", None):
        with pytest.raises(CrossoverError):
            probability_to_basis_points(bad)


def test_config_default_disables_crossover_and_validates_range():
    config = Config()
    assert config.crossover_probability == 0.0
    assert not CrossoverPolicy.from_config(config).enabled
    assert CrossoverPolicy.from_config(object()).probability_bp == 0
    Config(crossover_probability=0.3).validate()
    with pytest.raises(ConfigError, match="crossover_probability"):
        Config(crossover_probability=1.5).validate()
    with pytest.raises(ConfigError, match="crossover_probability"):
        Config(crossover_probability=True).validate()


def test_policy_rejects_out_of_range_values():
    with pytest.raises(CrossoverError):
        CrossoverPolicy(probability_bp=BASIS_POINTS + 1)
    with pytest.raises(CrossoverError):
        CrossoverPolicy(probability_bp=1, min_structural_distance_bp=0)
    with pytest.raises(CrossoverError):
        CrossoverPolicy(probability_bp=1, tournament_size=0)
    with pytest.raises(CrossoverError):
        CrossoverPolicy(probability_bp=1.0)  # type: ignore[arg-type]
    record = CrossoverPolicy.from_probability(0.5).to_record()
    assert record["probability_bp"] == 5000
    assert all(not isinstance(v, float) for v in record.values())


# --------------------------------------------------------------- distances


def test_structural_distance_is_integer_jaccard_in_basis_points():
    a = _program("a", "x = 1\ny = 2\n")
    same = _program("b", "x  =  1\r\n\r\ny = 2\r\n")
    half = _program("c", "x = 1\nz = 3\n")
    other = _program("d", "w = 9\n")
    assert structural_distance_bp(a, same) == 0
    assert structural_distance_bp(a, other) == BASIS_POINTS
    # {x, y} vs {x, z}: union 3, shared 1 -> 2/3 of 10_000, floored.
    assert structural_distance_bp(a, half) == 6666
    assert isinstance(structural_distance_bp(a, half), int)
    assert structural_distance_bp(a, half) == structural_distance_bp(half, a)


def test_niche_distance_counts_cell_steps_and_island_changes():
    here = NicheLocation(island_id=0, cell=(1, 1))
    assert niche_distance(here, NicheLocation(0, (1, 1))) == (0, False, False)
    assert niche_distance(here, NicheLocation(0, (3, 0))) == (3, False, True)
    assert niche_distance(here, NicheLocation(2, (1, 1))) == (1, True, False)
    assert niche_distance(here, NicheLocation(None, None)) == (0, False, False)
    assert niche_distance(here, NicheLocation(0, (1, 1, 1))) == (3, False, True)


def test_niche_location_reads_admission_and_tolerates_malformed_values():
    program = _program("p", "x = 1\n", island=3, cell=[4, 5])
    assert niche_location(program) == NicheLocation(3, (4, 5))
    odd = Program(id="q", code="x = 1\n", metadata={"archive_admission": {"cell": ["a"]},
                                                     "island_id": 2})
    assert niche_location(odd) == NicheLocation(2, None)
    assert not niche_location(Program(id="r", code="x = 1\n")).known


def test_fitness_key_avoids_raw_float_comparison():
    assert fitness_key(0.1 + 0.2) == fitness_key(0.3)
    assert fitness_key(float("nan")) is None
    assert fitness_key(True) is None


# ----------------------------------------------------------------- sampler


def test_sampler_picks_the_most_distant_niche_distinct_partner():
    sampler = SemanticCrossoverSampler(
        CrossoverPolicy(probability_bp=BASIS_POINTS, tournament_size=10), seed=11
    )
    plan = sampler.plan(_primary(), _archive(), generation=3, proposal_index=0)
    assert plan.kind == MUTATION_KIND_CROSSOVER
    assert plan.secondary_parent_id == "far"
    assert plan.partner is not None and plan.partner.island_differs
    # "far" shares only the ``def solve(items):`` line with the primary.
    assert plan.partner.structural_distance_bp == 8000
    # "same-cell" and "broken" never qualify; "primary" is excluded.
    assert plan.candidate_count == 3
    assert plan.eligible_count == 2
    assert plan.tournament_ids == ("far", "near")


def test_sampler_is_deterministic_and_order_independent():
    policy = CrossoverPolicy(probability_bp=BASIS_POINTS, tournament_size=1)
    archive = _archive()
    first = SemanticCrossoverSampler(policy, seed=5).plan(
        _primary(), archive, generation=2, proposal_index=1
    )
    shuffled = list(archive)
    random.Random(99).shuffle(shuffled)
    state = random.getstate()
    second = SemanticCrossoverSampler(policy, seed=5).plan(
        _primary(), shuffled, generation=2, proposal_index=1
    )
    assert random.getstate() == state  # process-global RNG untouched
    assert first == second
    assert first.to_record() == second.to_record()
    assert decision_seed(5, 2, 1, "primary") == decision_seed(5, 2, 1, "primary")
    assert decision_seed(5, 2, 1, "primary") != decision_seed(6, 2, 1, "primary")


def test_tournament_seed_changes_choice_among_distinct_partners():
    policy = CrossoverPolicy(probability_bp=BASIS_POINTS, tournament_size=1)
    chosen = {
        SemanticCrossoverSampler(policy, seed=seed)
        .plan(_primary(), _archive(), generation=0)
        .secondary_parent_id
        for seed in range(40)
    }
    assert chosen == {"near", "far"}


def test_distinct_niche_requirement_can_be_relaxed():
    policy = CrossoverPolicy(
        probability_bp=BASIS_POINTS, tournament_size=10, require_distinct_niche=False
    )
    archive = [_primary(), _archive()[1]]
    plan = SemanticCrossoverSampler(policy, seed=1).plan(_primary(), archive, generation=0)
    assert plan.secondary_parent_id == "same-cell"


def test_ineligible_partners_are_skipped():
    archive = [
        _primary(),
        _program("hidden", "y = 2\n", island=4, sampling_eligible=False),
        _program("unplaced", "y = 3\n", island=None, cell=None),
    ]
    policy = CrossoverPolicy(probability_bp=BASIS_POINTS)
    plan = SemanticCrossoverSampler(policy, seed=1).plan(_primary(), archive, generation=0)
    assert plan.kind == MUTATION_KIND_POINT
    assert plan.reason is CrossoverFallbackReason.NO_DISTINCT_NICHE
    assert plan.candidate_count == 1


# ---------------------------------------------------------------- fallback


@pytest.mark.parametrize(
    "archive, reason",
    [
        ([], CrossoverFallbackReason.NO_CANDIDATES),
        ([_primary(), _archive()[4]], CrossoverFallbackReason.NO_CANDIDATES),
        ([_primary(), _archive()[1]], CrossoverFallbackReason.NO_DISTINCT_NICHE),
        (
            [_primary(), _program("clone", PRIMARY_CODE, island=5, cell=[9, 9])],
            CrossoverFallbackReason.NO_STRUCTURAL_DISTANCE,
        ),
    ],
)
def test_without_a_distinct_partner_falls_back_to_point_mutation(archive, reason):
    sampler = SemanticCrossoverSampler(CrossoverPolicy(probability_bp=BASIS_POINTS), seed=3)
    plan = sampler.plan(_primary(), archive, generation=1)
    assert plan.kind == MUTATION_KIND_POINT
    assert plan.reason is reason
    assert isinstance(plan.reason, CrossoverFallbackReason)
    assert plan.secondary_parent_ids == ()
    record = plan.to_record()
    assert record["schema"] == CROSSOVER_DECISION_SCHEMA
    assert record["fallback_reason"] == reason.value
    assert SECONDARY_PARENT_IDS_METADATA_KEY not in plan.lineage_metadata()
    assert plan.lineage_metadata()[CROSSOVER_DECISION_METADATA_KEY] == record


def test_disabled_policy_never_draws_and_adds_no_metadata():
    plan = SemanticCrossoverSampler(CrossoverPolicy(), seed=0).plan(
        _primary(), _archive(), generation=0
    )
    assert plan.reason is CrossoverFallbackReason.DISABLED
    assert plan.draw_bp is None
    assert plan.lineage_metadata() == {}


def test_low_probability_records_an_undrawn_decision():
    policy = CrossoverPolicy(probability_bp=1)
    plans = [
        SemanticCrossoverSampler(policy, seed=seed).plan(_primary(), _archive(), generation=0)
        for seed in range(20)
    ]
    undrawn = [p for p in plans if p.reason is CrossoverFallbackReason.NOT_DRAWN]
    assert undrawn
    assert all(isinstance(p.draw_bp, int) and p.draw_bp >= 1 for p in undrawn)
    assert all(p.candidate_count == 0 for p in undrawn)


def test_mutation_plan_rejects_inconsistent_states():
    policy = CrossoverPolicy(probability_bp=BASIS_POINTS)
    with pytest.raises(CrossoverError):
        MutationPlan(kind=MUTATION_KIND_POINT, primary_parent_id="p", policy=policy)
    with pytest.raises(CrossoverError):
        MutationPlan(kind=MUTATION_KIND_CROSSOVER, primary_parent_id="p", policy=policy)
    with pytest.raises(CrossoverError):
        MutationPlan(kind="splice", primary_parent_id="p", policy=policy,
                     reason=CrossoverFallbackReason.DISABLED)
    with pytest.raises(CrossoverError):
        SemanticCrossoverSampler(policy, seed=1).plan(_primary(), ["x"], generation=0)  # type: ignore[list-item]


# ----------------------------------------------------------------- lineage


def _crossover_child(plan: MutationPlan) -> Program:
    metadata = dict(plan.lineage_metadata())
    metadata["inspiration_selection"] = {"selected_program_ids": list(plan.secondary_parent_ids)}
    metadata["prompt_diagnostics"] = {
        "inspiration_provenance": {
            "selected_inspiration_roles": [
                {"program_id": pid, "role": SECONDARY_PARENT_ROLE}
                for pid in plan.secondary_parent_ids
            ]
        }
    }
    return Program(
        id="child",
        code="import heapq\n\ndef solve(items):\n    return sorted(items)\n",
        fitness=0.75,
        generation=1,
        parent_id=plan.primary_parent_id,
        lineage=[plan.primary_parent_id],
        metadata=metadata,
        metrics={"score": 0.75},
        evaluation={"is_valid": True},
    )


def _crossover_plan() -> MutationPlan:
    sampler = SemanticCrossoverSampler(
        CrossoverPolicy(probability_bp=BASIS_POINTS, tournament_size=10), seed=11
    )
    return sampler.plan(_primary(), _archive(), generation=1)


def test_secondary_parent_ids_round_trip_through_history_record():
    plan = _crossover_plan()
    child = _crossover_child(plan)
    assert secondary_parent_ids(child) == ("far",)
    row = json.loads(json.dumps(_program_history_record(child)))
    assert row["metadata"][SECONDARY_PARENT_IDS_METADATA_KEY] == ["far"]
    assert secondary_parent_ids_from_record(row) == ("far",)
    restored = Program(
        id=row["id"], code=row["code"], fitness=row["fitness"],
        generation=row["generation"], parent_id=row["parent_id"],
        lineage=row["lineage"], metadata=row["metadata"],
    )
    assert secondary_parent_ids(restored) == ("far",)


def test_point_mutation_history_record_is_byte_identical():
    plan = SemanticCrossoverSampler(CrossoverPolicy(), seed=0).plan(
        _primary(), _archive(), generation=1
    )
    plain = Program(id="child", code="x = 1\n", fitness=0.5, parent_id="primary",
                    lineage=["primary"], metadata={"k": 1})
    merged = Program(id="child", code="x = 1\n", fitness=0.5, parent_id="primary",
                     lineage=["primary"], metadata={"k": 1, **plan.lineage_metadata()})
    left = json.dumps(_program_history_record(plain), sort_keys=False)
    right = json.dumps(_program_history_record(merged), sort_keys=False)
    assert left == right
    assert secondary_parent_ids(plain) == ()
    assert "secondary_parent_ids" not in {f.name for f in dataclasses.fields(Program)}


def test_secondary_parent_id_validation():
    assert validate_secondary_parent_ids(["a", "b"], program_id="c", parent_id="d") == ("a", "b")
    for bad, kwargs in [
        ([], {}),
        ("a", {}),
        (["a", "a"], {}),
        (["c"], {"program_id": "c"}),
        (["d"], {"parent_id": "d"}),
        (["bad id"], {}),
        (["a", "b", "c", "d", "e"], {}),
    ]:
        with pytest.raises(CrossoverError):
            validate_secondary_parent_ids(bad, **kwargs)
    assert with_secondary_parent_ids({"k": 1}, []) == {"k": 1}
    assert with_secondary_parent_ids({"k": 1}, ["z"]) == {"k": 1, "secondary_parent_ids": ["z"]}
    with pytest.raises(CrossoverError):
        secondary_parent_ids_from_record(
            {"id": "c", "parent_id": "p", "metadata": {"secondary_parent_ids": ["p"]}}
        )


def test_phylogeny_graph_and_evotrace_accept_dual_parent_programs():
    plan = _crossover_plan()
    programs = [*_archive()[:4], _crossover_child(plan)]
    graph = PhylogenyGraph.from_programs(programs)
    assert graph.issues == ()
    incoming = graph.parents("child")
    assert [(e.source, e.kind) for e in incoming] == [
        ("primary", EDGE_PARENT),
        ("far", EDGE_INSPIRATION),
    ]
    assert incoming[1].role == SECONDARY_PARENT_ROLE
    assert secondary_parent_edges(programs) == (incoming[1],)
    assert set(graph.ancestors("child", include_inspirations=True)) >= {"primary", "far"}
    assert graph.path_to_root("child") == ("primary", "child")

    rows = [json.loads(json.dumps(_program_history_record(p))) for p in programs]
    assert PhylogenyGraph.from_history_rows(rows).issues == ()
    analysis = analyze_history_rows(rows)
    assert analysis.report["issues"] == []
    assert [edge["program_id"] for edge in analysis.edges] == ["child"]
    assert analysis.edges[0]["parent_id"] == "primary"


def test_phylogeny_tolerates_secondary_ids_without_inspiration_record():
    child = Program(
        id="child", code="y = 1\n", fitness=0.5, generation=1, parent_id="primary",
        lineage=["primary"], metadata={"secondary_parent_ids": ["far"]},
        evaluation={"is_valid": True},
    )
    programs = [*_archive()[:4], child]
    graph = PhylogenyGraph.from_programs(programs)
    assert graph.issues == ()
    assert [e.kind for e in graph.parents("child")] == [EDGE_PARENT]
    assert len(secondary_parent_edges(programs)) == 1
    assert secondary_parent_edges([child]) == ()


# ------------------------------------------------------------------ prompt


def _render(mode: str = "diff", partner: Program | None = None, **build_kwargs):
    sampler = PromptSampler(rng=random.Random(7))
    parent = Program(id="parent", code="def solve():\n    return 1\n", fitness=0.25,
                     metrics={"score": 0.25})
    inspiration = Program(id="i1", code="def solve():\n    return 2\n", fitness=0.5,
                          metrics={"score": 0.5})
    prompt = sampler.build(
        parent, [inspiration], _problem(), extra_context="Prefer small edits.",
        mutation_mode=mode, crossover_partner=partner, **build_kwargs,
    )
    return prompt, sampler


@pytest.mark.parametrize("mode", sorted(_GOLDEN))
def test_default_prompt_without_partner_matches_golden(mode):
    prompt, sampler = _render(mode)
    expected_chars, expected_sha = _GOLDEN[mode]
    assert len(prompt) == expected_chars
    assert hashlib.sha256(prompt.encode("utf-8")).hexdigest() == expected_sha
    assert "crossover_context" not in sampler.last_metadata
    assert "CROSSOVER PARTNER" not in prompt


_CROSSOVER_SECTION_GOLDEN = (
    "[CROSSOVER PARTNER - normalized fitness: 0.6000]\n"
    "This second parent comes from a different region of the archive than the "
    "current program.\n"
    "Identify the complementary mechanisms each parent contributes, keep what "
    "works in each, and combine them into one coherent program.\n"
    "Edit the current program; do not discard its working parts.\n"
    "Metrics: score=0.6 (primary, maximize, bounds=[0, 1], normalized=0.6000)\n"
    "[PROGRAM WORKSPACE]\n"
    "Primary file: main.py\n"
    "File count: 1\n"
    "--- FILE path=main.py role=primary chars=40 ---\n"
    "Content-JSON:\n"
    '"def solve():\\n    return 3  # heap trick\\n"\n'
)


def test_crossover_prompt_presents_both_parents():
    partner = Program(id="partner", code="def solve():\n    return 3  # heap trick\n",
                      fitness=0.6, metrics={"score": 0.6})
    prompt, sampler = _render("diff", partner)
    section = render_crossover_section(partner, _problem())
    assert section == _CROSSOVER_SECTION_GOLDEN
    assert "complementary mechanisms" in CROSSOVER_INSTRUCTIONS
    assert section in prompt
    assert "return 1" in prompt and "return 3  # heap trick" in prompt
    assert prompt.index("[CROSSOVER PARTNER") < prompt.index("Prefer small edits.")
    meta = sampler.last_metadata["crossover_context"]
    assert meta["schema"] == CROSSOVER_PROMPT_CONTEXT_SCHEMA
    assert meta["secondary_parent_id"] == "partner"
    assert meta["primary_parent_id"] == "parent"
    assert meta["rendered"] is True
    assert meta["section_sha256"] == hashlib.sha256(section.encode("utf-8")).hexdigest()
    again, _ = _render("diff", partner)
    assert again == prompt


def test_crossover_prompt_rejects_bad_partner():
    same = Program(id="parent", code="x = 1\n", fitness=0.1)
    with pytest.raises(PromptTemplateError, match="differ"):
        _render("diff", same)
    with pytest.raises(PromptTemplateError, match="Program"):
        _render("diff", "partner")  # type: ignore[arg-type]
