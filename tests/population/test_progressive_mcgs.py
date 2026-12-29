import math
import json

import pytest

from libreevolve.core.config import Config
from libreevolve.core.loop import evolve, _metric_diverse_inspiration_record
from libreevolve.core.prompt import DEFAULT_TEMPLATE, PromptSampler
from libreevolve.core.prompt_context_snapshot import SnapshotProgram, build_prompt_context_snapshot
from libreevolve.core.proposal_lineage import _inspiration_refs
from libreevolve.llm.ensemble import LLMEnsemble
from libreevolve.plugins.mcgs_plugin import MCGSPlugin
from libreevolve.plugins.base import PluginBase
from libreevolve.population.mcgs import Edge, MCGSGraph, entropy_exploration
from libreevolve.population.program import Program
from libreevolve.problems.loader import Problem


def diamond():
    graph = MCGSGraph()
    for node in ("root", "left", "right", "shared"):
        graph.add_node(node)
    for source, target in (("root", "left"), ("root", "right"),
                           ("left", "shared"), ("right", "shared")):
        graph.add_expansion(source, target)
    graph.add_reference("left", "right", origin="sampled inspiration")
    return graph


def test_diamond_provenance_and_selected_path_updates():
    graph = diamond()
    assert {(edge.source, edge.kind, edge.origin) for edge in graph.incoming("right")} == {
        ("root", "expansion", None), ("left", "reference", "sampled inspiration")
    }
    assert {edge.source for edge in graph.incoming("shared")} == {"left", "right"}
    graph.backpropagate(["root", "left", "shared"], 0.8)
    graph.backpropagate(["root", "right", "shared"], 0.2)
    assert graph.stats("root").visits == 2
    assert graph.stats("root").mean_reward == pytest.approx(0.5)
    assert graph.stats("shared").visits == 2
    assert graph.stats("left").mean_reward == pytest.approx(0.8)
    assert graph.stats("right").mean_reward == pytest.approx(0.2)


def test_bare_string_path_is_rejected_without_crediting_substrings():
    graph = MCGSGraph()
    for node in ("a", "b", "ab"):
        graph.add_node(node)
    graph.add_expansion("a", "b")
    before = {node: graph.stats(node) for node in ("a", "b", "ab")}

    with pytest.raises(ValueError):
        graph.backpropagate("ab", 0.7)

    assert {node: graph.stats(node) for node in before} == before
    graph.backpropagate(["ab"], 0.7)
    assert graph.stats("ab").visits == 1
    assert graph.stats("ab").total_reward == pytest.approx(0.7)
    assert graph.stats("a") == before["a"]
    assert graph.stats("b") == before["b"]


def test_backpropagate_uses_one_path_snapshot():
    class ChangingPath:
        traversals = 0

        def __len__(self):
            return 3

        def __iter__(self):
            self.traversals += 1
            path = ("root", "left", "shared") if self.traversals == 1 else ("root", "right", "shared")
            return iter(path)

    graph = diamond()
    path = ChangingPath()

    graph.backpropagate(path, 0.6)

    assert path.traversals == 1
    assert graph.stats("root").visits == 1
    assert graph.stats("left").visits == 1
    assert graph.stats("right").visits == 0
    assert graph.stats("shared").visits == 1


def test_reference_only_middle_hop_rejection_preserves_graph_state():
    graph = diamond()
    before_edges = graph.edges
    before_incoming = {node: graph.incoming(node) for node in ("root", "left", "right", "shared")}
    before_stats = {node: graph.stats(node) for node in before_incoming}
    before_selection = graph.select_child("root", 0, 10)

    with pytest.raises(ValueError):
        graph.backpropagate(["root", "left", "right", "shared"], 0.9)

    assert graph.edges == before_edges
    assert {node: graph.incoming(node) for node in before_incoming} == before_incoming
    assert {node: graph.stats(node) for node in before_stats} == before_stats
    assert graph.select_child("root", 0, 10) == before_selection


@pytest.mark.parametrize("source,target,kind", [
    ("shared", "root", "reference"), ("shared", "root", "expansion"),
    ("left", "left", "reference"), ("missing", "left", "reference"),
    ("left", "missing", "expansion"), ("root", "left", "expansion"),
])
def test_rejected_edges_leave_graph_unchanged(source, target, kind):
    graph = diamond()
    before = graph.edges
    with pytest.raises(ValueError):
        if kind == "reference":
            graph.add_reference(source, target, origin="test")
        else:
            graph.add_expansion(source, target)
    assert graph.edges == before


def test_selection_unvisited_ties_and_budget():
    graph = MCGSGraph()
    for node in ("root", "b", "a"):
        graph.add_node(node)
    graph.add_expansion("root", "b")
    graph.add_expansion("root", "a")
    assert graph.select_child("root", 0, 10) == "a"
    graph.backpropagate(["root", "a"], 1.0)
    assert graph.select_child("root", 10, 10) == "b"
    graph.backpropagate(["root", "b"], 0.8)
    for _ in range(20):
        graph.backpropagate(["root", "a"], 1.0)
    assert graph.select_child("root", 0, 10) == "b"
    assert graph.select_child("root", 10, 10) == "a"
    assert entropy_exploration(0, 10) == pytest.approx(1)
    assert entropy_exploration(5, 10) == pytest.approx(-(0.25 * math.log2(0.25) + 0.75 * math.log2(0.75)))
    assert entropy_exploration(10, 10) == 0


@pytest.mark.parametrize("path,reward", [
    (["root", "left", "root"], 0.5), (["root", "shared"], 0.5),
    (["root", "missing"], 0.5), ([], 0.5), (["root"], float("nan")),
    (["root"], float("inf")), (["root"], -0.1), (["root"], 1.1),
])
def test_bad_updates_are_atomic(path, reward):
    graph = diamond()
    before = {node: graph.stats(node) for node in ("root", "left", "right", "shared")}
    with pytest.raises(ValueError):
        graph.backpropagate(path, reward)
    assert {node: graph.stats(node) for node in before} == before


def test_invalid_schedule_and_leaf():
    graph = MCGSGraph()
    graph.add_node("root")
    assert graph.select_child("root", 0, 1) is None
    for spent, budget in ((-1, 10), (11, 10), (0, 0), (float("nan"), 1)):
        with pytest.raises(ValueError):
            entropy_exploration(spent, budget)


def test_mcgs_plugin_observes_real_loop_without_steering_it(tmp_path, monkeypatch):
    class OfflineBackend:
        name = "offline"

        def generate(self, prompt, **kwargs):
            return "<<<SEARCH\nx=1\n===\nx=2\n>>>REPLACE"

    monkeypatch.setattr(
        "libreevolve.core.loop.build_llm", lambda *args, **kwargs: LLMEnsemble([OfflineBackend()])
    )
    validator = tmp_path / "validate.py"
    validator.write_text(
        "def evaluate(code):\n"
        "    return {'score': 0.8 if 'x=2' in code else 0.2, 'is_valid': True}\n",
        encoding="utf-8",
    )
    problem = Problem(
        name="mcgs", task_description="Improve x.", problem_dir=tmp_path,
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score", primary_bounds=(0.0, 1.0), validate_path=validator,
        initial_programs=["x=1\n", "x=1\ny=3\n"],
    )
    config = Config(
        max_generations=1, seed=11, n_islands=2, num_inspirations=1,
        mutation_mode="diff", log_dir=str(tmp_path / "runs"), problem_name="mcgs",
    )
    plugin = MCGSPlugin()
    best = evolve(problem, config, plugins=[plugin])

    assert best.fitness == pytest.approx(0.8)
    assert best.metadata["plugin_scores"]["final_score"] == best.fitness
    assert best.metadata["plugin_context"][0]["included"] is False
    selection = best.metadata["inspiration_selection"]
    inspiration, = selection["metric_diversity"]["visible_program_ids"]
    assert inspiration != best.parent_id
    graph = plugin.graph
    assert graph.incoming(best.id) == (
        Edge(best.parent_id, best.id, "expansion"),
        Edge(inspiration, best.id, "reference", "inspiration_selection.metric_diversity.visible_program_ids"),
    )
    assert graph.stats(best.parent_id).visits == 2
    assert graph.stats(best.parent_id).mean_reward == pytest.approx(0.5)
    assert graph.stats(best.id).visits == 1
    assert graph.stats(best.id).mean_reward == best.fitness
    assert graph.stats(inspiration).visits == 1
    assert graph.stats(inspiration).mean_reward == pytest.approx(0.2)
    assert graph.select_child(inspiration, 0, 1) is None
    assert graph.select_child(best.parent_id, 0, 1) == best.id

    plugin.on_run_start(None)
    assert plugin.graph.edges == ()
    with pytest.raises(KeyError):
        plugin.graph.stats(best.id)


@pytest.mark.parametrize("placeholder,visible", [
    ("{inspirations:.0s}", False),
    ("{inspirations!r}", False),
    ("{inspirations:.0s}{inspirations}", True),
])
def test_real_loop_template_formatting_controls_reference_evidence(tmp_path, monkeypatch, placeholder, visible):
    prompts = []

    class OfflineBackend:
        name = "offline"
        def generate(self, prompt, **kwargs):
            prompts.append(prompt)
            return "<<<SEARCH\nx=1\n===\nx=2\n>>>REPLACE"

    monkeypatch.setattr("libreevolve.core.loop.build_llm", lambda *a, **k: LLMEnsemble([OfflineBackend()]))
    validator = tmp_path / "validate.py"
    validator.write_text("def evaluate(code):\n    return {'score': 0.8 if 'x=2' in code else 0.2, 'is_valid': True}\n")
    problem = Problem(name="formatted", task_description="Improve x.", problem_dir=tmp_path,
                      metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
                      primary_metric="score", primary_bounds=(0.0, 1.0),
                      validate_path=validator, initial_programs=["x=1\n", "x=1\ny=3\n"])
    config = Config(max_generations=1, seed=11, n_islands=2, num_inspirations=1,
                    mutation_mode="diff", log_dir=str(tmp_path / "runs"),
                    problem_name="formatted",
                    prompt_variants=[DEFAULT_TEMPLATE.replace("{inspirations}", placeholder)])
    plugin = MCGSPlugin()
    best = evolve(problem, config, plugins=[plugin])
    rows = [json.loads(line) for line in (tmp_path / "runs" / "formatted" / "history.jsonl").read_text().splitlines()]
    metadata = next(row["metadata"] for row in rows if row["id"] == best.id)
    refs = metadata["proposal_lineage"]["inspirations"]
    assert refs and (refs[0]["prompt_visible"] is True) == visible
    edges = [edge for edge in plugin.graph.incoming(best.id) if edge.kind == "reference"]
    assert bool(edges) == visible
    if placeholder == "{inspirations:.0s}":
        assert "--- Inspiration 1 (" not in prompts[0]


def test_mcgs_observes_seed_without_children(tmp_path):
    class ExistingPlugin(PluginBase):
        calls = 0
        def on_candidate_evaluated(self, program, score):
            self.calls += 1
            return score * 0.5

    validator = tmp_path / "validate.py"
    validator.write_text("def evaluate(code):\n    return {'score': 0.2, 'is_valid': True}\n")
    problem = Problem(name="seed", task_description="Improve x.", problem_dir=tmp_path,
                      metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
                      primary_metric="score", primary_bounds=(0.0, 1.0),
                      validate_path=validator, initial_programs=["x=1\n"])
    plugin = MCGSPlugin()
    existing = ExistingPlugin()
    best = evolve(problem, Config(max_generations=0, log_dir=str(tmp_path / "runs"),
                                  problem_name="seed"), plugins=[existing, plugin])
    assert plugin.graph.stats(best.id).visits == 1
    assert plugin.graph.stats(best.id).mean_reward == pytest.approx(0.2)
    assert existing.calls == 0
    assert best.fitness == pytest.approx(0.2)


def test_final_truncation_snapshot_and_lineage_fail_closed():
    inspiration = Program(id="inspiration", code="x=2", fitness=0.3)
    snapshot = build_prompt_context_snapshot(
        template_fields={"inspirations"}, channel_names={"inspirations"},
        render_values={"inspirations": "--- Inspiration 1 (fitness: 0.3)\nx=2"},
        candidates=[SnapshotProgram.from_program(inspiration, "inspiration", 0)],
        visible_inspiration_count=1, holdout_guard_active=False, score_scan_ran=False,
        final_truncated=True,
    )
    assert snapshot["programs"][0]["included"] is None
    assert snapshot["included_program_ids"] == snapshot["omitted_program_ids"] == []
    assert snapshot["channel_evidence_scope"] == "before_final_truncation"
    selection = {"selected_program_ids": ["inspiration"]}
    assert _inspiration_refs(selection, {"truncated": True, "prompt_context_snapshot": snapshot})[0].prompt_visible is None
    # Old snapshots can still claim inclusion after the final cap.
    snapshot["programs"][0]["included"] = True
    assert _inspiration_refs(selection, {"truncated": True, "prompt_context_snapshot": snapshot})[0].prompt_visible is None


@pytest.mark.parametrize("with_plugin", [False, True])
def test_real_final_truncation_persists_consistent_provenance(tmp_path, monkeypatch, with_plugin):
    class OfflineBackend:
        name = "offline"
        def generate(self, prompt, **kwargs):
            return "<<<SEARCH\nx=1\n===\nx=2\n>>>REPLACE"

    monkeypatch.setattr("libreevolve.core.loop.build_llm", lambda *a, **k: LLMEnsemble([OfflineBackend()]))
    validator = tmp_path / "validate.py"
    validator.write_text("def evaluate(code):\n    return {'score': 0.8 if 'x=2' in code else 0.2, 'is_valid': True}\n")
    problem = Problem(name="truncated", task_description="Improve x.", problem_dir=tmp_path,
                      metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
                      primary_metric="score", primary_bounds=(0.0, 1.0), validate_path=validator,
                      initial_programs=["x=1\n", "x=1\ny=3\n"])
    config = Config(max_generations=1, seed=11, n_islands=2, num_inspirations=1,
                    mutation_mode="diff", prompt_max_chars=300, log_dir=str(tmp_path / "runs"),
                    problem_name="truncated")
    plugin = MCGSPlugin()
    best = evolve(problem, config, plugins=[plugin] if with_plugin else [])
    rows = [json.loads(line) for line in (tmp_path / "runs" / "truncated" / "history.jsonl").read_text().splitlines()]
    row = next(row for row in rows if row["id"] == best.id)
    metadata = row["metadata"]
    diagnostics = metadata["prompt_diagnostics"]
    assert diagnostics["truncated"] is True
    assert diagnostics["prompt_context_snapshot"]["channel_evidence_scope"] == "before_final_truncation"
    assert metadata["inspiration_selection"]["metric_diversity"]["visible_program_ids"] == []
    refs = metadata["proposal_lineage"]["inspirations"]
    assert refs and all(ref["prompt_visible"] is not True for ref in refs)
    if with_plugin:
        assert not [edge for edge in plugin.graph.incoming(best.id) if edge.kind == "reference"]


def test_mcgs_plugin_credits_only_lineage_and_visible_references_are_not_rewards():
    plugin = MCGSPlugin()
    plugin.on_run_start(None)
    left = Program(id="left", parent_id="seed", evaluation={"is_valid": True})
    right = Program(id="right", parent_id="seed", evaluation={"is_valid": True})
    child = Program(
        id="child", parent_id="left", lineage=["seed", "left"], evaluation={"is_valid": True},
        metadata={"inspiration_selection": {
            "selected_program_ids": ["right", "hidden"],
            "metric_diversity": {"visible_program_ids": ["right"]},
        }},
    )
    for program, score in ((left, 0.2), (right, 0.4), (child, 0.8)):
        assert plugin.on_candidate_evaluated(program, score) == score
    graph = plugin.graph
    assert graph.stats("seed").visits == 3
    assert graph.stats("left").mean_reward == pytest.approx(0.5)
    assert graph.stats("right").visits == 1
    assert {edge.source for edge in graph.incoming("child")} == {"left", "right"}
    assert graph.select_child("right", 0, 1) is None


@pytest.mark.parametrize("case", ["disabled", "packed", "section_truncated", "final_truncated", "missing"])
def test_mcgs_references_follow_final_prompt_evidence(tmp_path, case):
    parent = Program(id="parent", code="x=1\n", fitness=0.2)
    inspirations = [Program(id=f"inspiration-{i}", code="x=0\n" + "# padding\n" * 400,
                            fitness=0.3) for i in range(2)]
    problem = Problem(name="p", task_description="Improve x", problem_dir=tmp_path,
                      metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
                      primary_metric="score", primary_bounds=(0.0, 1.0),
                      validate_path=tmp_path / "validate.py", initial_programs=["x=1\n"])
    sampler = PromptSampler(max_prompt_chars=len(DEFAULT_TEMPLATE) + 2500 if case == "packed" else None)
    sampler.build(parent, inspirations, problem, "", context_policy=(
        {"disabled_sections": ["inspirations"]} if case == "disabled" else None))
    metadata = sampler.last_metadata
    if case == "section_truncated":
        metadata["prompt_context_snapshot"] = build_prompt_context_snapshot(
            template_fields={"inspirations"}, channel_names={"inspirations"},
            render_values={"inspirations": "--- Inspiration 1 (fitness: 0.3)\ncode"},
            candidates=[SnapshotProgram.from_program(p, "inspiration", i)
                        for i, p in enumerate(inspirations)],
            visible_inspiration_count=2, holdout_guard_active=False, score_scan_ran=False)
    elif case == "final_truncated":
        metadata["truncated"] = True
    elif case == "missing":
        del metadata["prompt_context_snapshot"]
    record = _metric_diverse_inspiration_record(inspirations, {}, metadata, {})
    expected = ["inspiration-0"] if case == "section_truncated" else []
    assert record["visible_program_ids"] == expected
    assert record["visible_count"] == len(expected)
    plugin = MCGSPlugin()
    child = Program(id="child", parent_id="parent", evaluation={"is_valid": True},
                    metadata={"inspiration_selection": {"metric_diversity": record}})
    plugin.on_candidate_evaluated(child, 0.5)
    assert [edge.source for edge in plugin.graph.incoming("child") if edge.kind == "reference"] == expected


@pytest.mark.parametrize("valid,score", [(False, 0.5), (True, -0.2), (True, 1.1)])
def test_mcgs_plugin_leaves_invalid_or_out_of_domain_scores_alone(valid, score):
    plugin = MCGSPlugin()
    program = Program(id="child", parent_id="seed", evaluation={"is_valid": valid})
    assert plugin.on_candidate_evaluated(program, score) == score
    assert plugin.graph.edges == ()
