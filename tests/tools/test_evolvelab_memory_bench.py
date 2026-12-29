"""Offline, deterministic comparisons of scripted memory retrieval."""

import json

import pytest

from libreevolve.core.memory_system import MemoryConfig, RetrievalWeights, Trajectory
from libreevolve.tools import evolvelab_memory_bench as bench


def configs():
    return {
        "keyword": MemoryConfig(weights=RetrievalWeights(10000, 0, 0)),
        "recency": MemoryConfig(weights=RetrievalWeights(0, 0, 10000)),
    }


def test_comparison_has_matched_calls_transfer_and_deterministic_json():
    result = bench.compare(configs(), {"keyword": 2, "recency": 2, "no_memory": 2})
    assert json.loads(bench.to_json(result)) == result
    assert bench.to_json(result) == bench.to_json(bench.compare(configs(), {
        "keyword": 2, "recency": 2, "no_memory": 2,
    }))
    assert set(result["families"]) == {"packing", "routing"}
    for family in result["families"].values():
        control = family["no_memory"]
        assert control["calls"] == 2
        assert control["prompt_token_overhead"] == 0
        for name in configs():
            arm = family[name]
            assert arm["cold"]["calls"] == arm["transfer"]["calls"] == 2
            assert arm["cold"]["score"] == control["score"]
            assert arm["transfer_delta"] == arm["transfer"]["score"] - arm["cold"]["score"]
            assert arm["transfer"]["prompt_token_overhead"] > 0
        assert family["keyword"]["transfer_delta"] > 0


def test_budget_mismatch_rejected():
    with pytest.raises(ValueError, match="budget"):
        bench.compare(configs(), {"keyword": 2, "recency": 1, "no_memory": 2})
    with pytest.raises(ValueError, match="budget"):
        bench.compare(configs(), {"keyword": 2, "recency": 2})
    with pytest.raises(ValueError, match="budget"):
        bench.compare(configs(), {"keyword": 3, "recency": 3, "no_memory": 3})


@pytest.mark.parametrize("name", ["no_memory", "source_calls_per_arm"])
def test_accounting_names_cannot_be_used_as_config_names(name):
    with pytest.raises(ValueError, match="configs"):
        bench.compare({name: MemoryConfig()}, {name: 2, "no_memory": 2})


def test_transfer_recency_uses_steps_after_each_family_history(monkeypatch):
    sources = {
        "packing": (
            Trajectory("old", "success", 10, 0, 1, hypothesis="packing bestfit bins capacity"),
            Trajectory("new", "success", 110, 0, 1, hypothesis="packing unrelated"),
        ),
        "routing": (Trajectory("route", "success", 250, 0, 1, hypothesis="routing nearest"),),
    }
    steps = []
    original = bench.MemorySystem.render_prompt_section

    def render(self, query, *, now_step):
        steps.append((query, now_step))
        return original(self, query, now_step=now_step)

    monkeypatch.setattr(bench.MemorySystem, "render_prompt_section", render)
    arm = {"mixed": MemoryConfig(weights=RetrievalWeights(3000, 0, 7000), top_k=1)}
    result = bench.compare(arm, {"mixed": 2, "no_memory": 2}, sources=sources)
    assert result["families"]["packing"]["mixed"]["transfer_delta"] == 0
    assert [step for query, step in steps if query.startswith("packing")] == [111, 112, 111, 112]
    assert [step for query, step in steps if query.startswith("routing")] == [251, 252, 251, 252]


def test_empty_source_history_is_supported():
    result = bench.compare({"arm": MemoryConfig()}, {"arm": 2, "no_memory": 2},
                           sources={"packing": (), "routing": ()})
    for family in result["families"].values():
        assert family["source_calls_per_arm"] == 0
        assert family["arm"]["transfer"] == family["arm"]["cold"]


def test_irrelevant_transfer_does_not_improve_score():
    irrelevant = (Trajectory("other", "success", 0, 0, 1, hypothesis="unrelated gardening"),)
    result = bench.compare(configs(), {"keyword": 2, "recency": 2, "no_memory": 2},
                           sources={"packing": irrelevant, "routing": irrelevant})
    for family in result["families"].values():
        assert all(family[name]["transfer_delta"] == 0 for name in configs())


def test_arm_order_independent():
    budgets = {"keyword": 2, "recency": 2, "no_memory": 2}
    assert bench.to_json(bench.compare(configs(), budgets)) == bench.to_json(
        bench.compare(dict(reversed(list(configs().items()))), budgets)
    )


def test_all_target_choices_precede_scoring(monkeypatch):
    choices = []
    original_choose, original_score = bench._choose, bench._score

    def choose(*args):
        result = original_choose(*args)
        choices.append(result)
        return result

    def score(*args):
        assert len(choices) == 2
        choices.clear()
        return original_score(*args)

    monkeypatch.setattr(bench, "_choose", choose)
    monkeypatch.setattr(bench, "_score", score)
    bench.compare(configs(), {"keyword": 2, "recency": 2, "no_memory": 2})


def test_retrieval_ranking_changes_scripted_outcome_and_overhead():
    arms = {
        "keyword": MemoryConfig(weights=RetrievalWeights(10000, 0, 0), top_k=1),
        "recency": MemoryConfig(weights=RetrievalWeights(0, 0, 10000), top_k=1),
    }
    result = bench.compare(arms, {"keyword": 2, "recency": 2, "no_memory": 2})
    for family in result["families"].values():
        assert family["keyword"]["transfer_delta"] == 1.0
        assert family["recency"]["transfer_delta"] == 0.0
        assert family["recency"]["transfer"]["prompt_token_overhead"] > 0


def test_target_replay_applies_age_management_per_step_and_is_order_independent():
    sources = {
        "packing": (Trajectory("packing-source", "success", 0, 0, 1,
                                hypothesis="packing bestfit"),),
        "routing": (Trajectory("routing-source", "success", 0, 0, 1,
                                hypothesis="routing nearest"),),
    }
    limited = MemoryConfig(max_age_steps=1, weights=RetrievalWeights(10000, 0, 0), top_k=1)
    unlimited = MemoryConfig(weights=RetrievalWeights(10000, 0, 0), top_k=1)
    arms = {"limited": limited, "unlimited": unlimited}
    budgets = {"limited": 2, "unlimited": 2, "no_memory": 2}

    result = bench.compare(arms, budgets, sources=sources)
    reversed_result = bench.compare(dict(reversed(list(arms.items()))), budgets, sources=sources)
    assert bench.to_json(result) == bench.to_json(reversed_result)

    for family in ("packing", "routing"):
        rows = result["families"][family]
        limited_transfer = rows["limited"]["transfer"]
        unlimited_transfer = rows["unlimited"]["transfer"]
        assert limited_transfer["calls"] == unlimited_transfer["calls"] == 2
        assert rows["limited"]["transfer_delta"] == 0.5
        assert rows["unlimited"]["transfer_delta"] == 1.0

        system = bench.MemorySystem(limited)
        system.observe(sources[family][0])
        one_section_tokens = len(bench._TOKEN.findall(
            system.render_prompt_section(bench._QUERIES[family], now_step=1)
        ))
        assert limited_transfer["prompt_token_overhead"] == one_section_tokens
        assert unlimited_transfer["prompt_token_overhead"] == 2 * one_section_tokens
        assert rows["limited"]["cold"]["score"] == rows["no_memory"]["score"]
        assert rows["limited"]["cold"]["prompt_token_overhead"] == 0
        assert rows["no_memory"]["calls"] == 2
        assert rows["no_memory"]["prompt_token_overhead"] == 0


def test_target_replay_drops_hints_expired_before_first_target_step():
    expired_sources = {
        family: (
            Trajectory(f"{family}-hint", "success", 0, 0, 1, hypothesis=hint),
            Trajectory(f"{family}-later", "success", 2, 0, 1, hypothesis="unrelated gardening"),
        )
        for family, hint in (("packing", "packing bestfit"), ("routing", "routing nearest"))
    }
    config = MemoryConfig(max_age_steps=1, weights=RetrievalWeights(10000, 0, 0), top_k=1)
    result = bench.compare({"limited": config}, {"limited": 2, "no_memory": 2},
                           sources=expired_sources)
    for family in result["families"].values():
        arm = family["limited"]
        assert arm["transfer"] == arm["cold"]
        assert arm["transfer_delta"] == 0
        assert family["no_memory"]["calls"] == 2


def test_token_count_counts_only_rendered_memory_section():
    system = bench.MemorySystem(MemoryConfig())
    system.observe(Trajectory("source", "success", 0, 0, 1, hypothesis="packing bestfit"))
    section = system.render_prompt_section("packing bins capacity", now_step=2)
    count = len(bench._TOKEN.findall(section))
    result = bench._evaluate("packing", system, 2)
    assert result["prompt_token_overhead"] == 2 * count
    assert result["calls"] == 2
    assert len(system.store.records()) == 1
