"""Offline attribution over fictional, already validated evidence."""
import copy
import json

import pytest

from libreevolve.tools.bidirectional_lineage import analyze_bidirectional_lineage
from libreevolve.core.proposal_lineage import RunLineage


def row(pid, parent, score, *, valid=True, mode=None, backend=None, inspirations=()):
    metadata = {
        "archive_admission": {"evaluation_is_valid": valid, "reason": "empty_cell" if valid else "invalid_evaluation"},
        "inspiration_selection": {"selected_program_ids": list(inspirations)},
    }
    if mode is not None:
        metadata["mutation_mode"] = mode
    if backend is not None:
        metadata["llm_calls"] = [{"role": "mutation", "backend_name": backend}]
    return {"id": pid, "generation": 1 if parent else 0, "parent_id": parent,
            "fitness": score, "evaluation": {"is_valid": valid}, "metadata": metadata}


def evidence():
    history = [row("root", None, 0.1), row("stone", "root", 0.2, mode="diff", backend="one"),
               row("strong", "root", 0.9, mode="rewrite", backend="two"),
               row("a", "stone", 0.4, mode="diff", backend="one", inspirations=("strong", "strong")),
               row("b", "stone", 0.6, mode="diff", backend="one"),
               row("c", "stone", 0.8, mode="diff", backend="one"),
               row("bad", "stone", 3.0, valid=False)]
    replay = {"schema": "libreevolve.archive_event_replay.v1", "status": "verified",
              "archive_state": {"archive_contents": {"islands": [
                  {"archive": {"elite_program_ids": ["strong", "b"]}},
                  {"archive": {"elite_program_ids": ["b", "c"]}},
              ]}}}
    return history, replay


def test_branching_attribution_and_final_elites():
    history, replay = evidence()
    saved = copy.deepcopy((history, replay))
    result = analyze_bidirectional_lineage(history, replay)
    nodes = {n["program_id"]: n for n in result["programs"]}
    assert nodes["stone"]["descendant_count"] == 4
    assert nodes["stone"]["elite_descendant_count"] == 2
    assert nodes["stone"]["max_progeny_gain"] == pytest.approx(0.6)
    assert nodes["strong"]["descendant_count"] == 0
    assert nodes["strong"]["inspired_count"] == 1
    assert nodes["root"]["elite_descendant_count"] == 3
    assert result["winning_path"] == ["root", "strong"]
    assert result["winner_id"] == "strong"
    assert [n["winning_path_credit"] for n in result["programs"] if n["program_id"] in ("root", "strong")] == [True, True]
    modes = {x["label"]: x for x in result["mutation_mode_yield"]}
    assert modes["diff"]["program_count"] == 4
    assert modes["diff"]["elite_count"] == 2
    assert modes[None]["program_count"] == 2
    backends = {x["label"]: x for x in result["backend_yield"]}
    assert backends["one"]["program_count"] == 4
    assert backends["one"]["elite_count"] == 2
    assert backends["one"]["elite_descendant_count"] == 2
    assert backends["one"]["max_progeny_gain"] == pytest.approx(0.6)
    assert backends["two"]["elite_count"] == 1
    assert backends[None]["program_count"] == 2
    assert json.dumps(result, allow_nan=False, sort_keys=True) == json.dumps(analyze_bidirectional_lineage(history, replay), allow_nan=False, sort_keys=True)
    assert (history, replay) == saved


@pytest.mark.parametrize("earlier_mutation", [False, True])
def test_roleless_last_producing_call_gets_backend_credit(earlier_mutation):
    calls = []
    if earlier_mutation:
        calls.append({"id": "first", "role": "mutation", "backend_idx": 0,
                      "backend_name": "A"})
    calls.extend([
        {"id": "producer", "backend_idx": 1, "backend_name": "B"},
        {"id": "later", "role": "review", "backend_idx": 2, "backend_name": "C"},
    ])
    child = row("child", "root", 0.8)
    child["lineage"] = ["root"]
    child["metadata"].update(backend_idx=1, llm_calls=calls)
    history = [row("root", None, 0.1), child]
    _, replay = evidence()
    replay["archive_state"]["archive_contents"]["islands"] = [
        {"archive": {"elite_program_ids": ["child"]}}
    ]

    assert RunLineage(history, calls).check() == []
    backends = {group["label"]: group for group in
                analyze_bidirectional_lineage(history, replay)["backend_yield"]}
    assert backends["B"]["program_count"] == 1
    assert backends["B"]["elite_count"] == 1
    assert "A" not in backends
    assert "C" not in backends


def test_unverified_or_inconsistent_archive_is_rejected():
    history, replay = evidence()
    replay["status"] = "diagnostic"
    with pytest.raises(ValueError):
        analyze_bidirectional_lineage(history, replay)
    replay["status"] = "verified"
    replay["archive_state"]["archive_contents"]["islands"][0]["archive"]["elite_program_ids"].append("unknown")
    with pytest.raises(ValueError):
        analyze_bidirectional_lineage(history, replay)


def test_failed_ids_empty_history_ties_and_missing_score():
    history, replay = evidence()
    result = analyze_bidirectional_lineage(history, replay, failed_program_ids=["strong"])
    assert result["winner_id"] == "c"
    assert result["winning_path"] == ["root", "stone", "c"]
    assert next(n for n in result["programs"] if n["program_id"] == "root")["elite_descendant_count"] == 2
    replay["archive_state"]["archive_contents"]["islands"] = []
    assert analyze_bidirectional_lineage([], replay)["winner_id"] is None
    tied = [row("z", None, 1), row("a", None, 1), row("missing", None, None)]
    result = analyze_bidirectional_lineage(tied, replay)
    assert result["winner_id"] == "a"
    assert next(n for n in result["programs"] if n["program_id"] == "missing")["max_progeny_gain"] is None


def test_real_archive_replay_counts_only_retained_elites(tmp_path):
    from libreevolve.core.config import Config
    from libreevolve.core.database import ProgramDatabase
    from libreevolve.population.program import Program

    config = Config(log_dir=str(tmp_path), problem_name="attribution", n_islands=1,
                    elite_archive_size=1, map_elites_bins=1)
    schema = {"metrics": [{"name": "score", "direction": "maximize", "primary": True,
                            "bounds": [0.0, 1.0]}], "primary_metric": "score",
              "primary_bounds": [0.0, 1.0], "metric_count": 1}
    db = ProgramDatabase(config, objective_schema=schema)
    for pid, parent, fitness in [("seed", None, 0.1), ("old", "seed", 0.3),
                                 ("new", "old", 0.8)]:
        program = Program(id=pid, parent_id=parent, generation=0 if parent is None else 1,
                          code="x = 1", fitness=fitness, metrics={"score": fitness},
                          evaluation={"is_valid": True})
        db.admit(program)
        db.log(program)
    history_path = tmp_path / "attribution" / "history.jsonl"
    history = [json.loads(line) for line in history_path.read_text().splitlines()]
    replay = db.replay_archive_events()
    assert replay["status"] == "verified"
    nodes = {item["program_id"]: item for item in analyze_bidirectional_lineage(history, replay)["programs"]}
    assert nodes["seed"]["descendant_count"] == 2
    assert nodes["seed"]["elite_descendant_count"] == 1
    assert nodes["old"]["elite_descendant_count"] == 1


def test_gain_overflow_is_rejected():
    _, replay = evidence()
    replay["archive_state"]["archive_contents"]["islands"] = []
    with pytest.raises(ValueError, match="finite float range"):
        analyze_bidirectional_lineage([row("a", None, -1e308), row("b", "a", 1e308)], replay)


def test_backend_yields_keep_slots_and_legacy_names_distinct():
    history = [row("root", None, 0.1)]
    for pid, idx, name in [("first", 0, "model"), ("second", 1, "model"),
                           ("legacy1", None, "model"), ("legacy2", None, "model"),
                           ("unnamed", 2, None)]:
        child = row(pid, "root", 0.5)
        child["metadata"]["llm_calls"] = [
            {"role": "mutation", "backend_idx": idx, "backend_name": name},
            {"role": "review", "backend_idx": 9, "backend_name": "reviewer"},
        ]
        history.append(child)
    _, replay = evidence()
    replay["archive_state"]["archive_contents"]["islands"] = [
        {"archive": {"elite_program_ids": ["second"]}}
    ]
    result = analyze_bidirectional_lineage(history, replay)
    groups = {(group["backend_idx"], group["label"]): group
              for group in result["backend_yield"]}
    assert list(groups) == [(None, None), (None, "model"), (0, "model"),
                            (1, "model"), (2, None)]
    assert (groups[(0, "model")]["program_count"], groups[(0, "model")]["elite_count"]) == (1, 0)
    assert (groups[(1, "model")]["program_count"], groups[(1, "model")]["elite_count"]) == (1, 1)
    assert groups[(None, "model")]["program_count"] == 2
    assert groups[(2, None)]["program_count"] == 1
    assert all("backend_idx" not in group for group in result["mutation_mode_yield"])
