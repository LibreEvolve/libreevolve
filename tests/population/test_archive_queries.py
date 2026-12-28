"""Characterize the database's read-only views over logged programs."""

import random

import pytest

from libreevolve.core.config import Config
from libreevolve.core.database import ProgramDatabase
from libreevolve.population.program import Program


def _database(tmp_path):
    rng = random.Random(7)
    db = ProgramDatabase(
        Config(log_dir=str(tmp_path), problem_name="t", n_islands=1,
               map_elites_bins=1, elite_archive_size=1,
               sampling_eligibility_scope="cell_occupants"),
        objective_schema={
            "metrics": [{"name": "score", "direction": "maximize", "primary": True, "bounds": [0.0, 1.0]}],
            "primary_metric": "score", "primary_bounds": [0.0, 1.0], "metric_count": 1,
        },
        rng=rng,
    )
    for pid, score, fitness, valid, lineage in [
        ("root", 0.5, 0.5, True, []),
        ("a", 0.8, 0.8, True, ["root"]),
        ("b", 0.8, 0.8, True, ["root"]),
        ("weak", 0.3, 0.3, True, ["root"]),
        ("invalid", 1.0, 1.0, False, ["root"]),
        ("below", 1.0, -0.1, True, ["root"]),
    ]:
        program = Program(
            id=pid, code="x = " + repr(pid), fitness=fitness,
            generation=len(lineage), parent_id=lineage[-1] if lineage else None,
            lineage=lineage, metrics={"score": score},
            metadata={"normalized_metrics": {"score": score}, "selection_score": fitness},
            evaluation={"is_valid": valid, "metadata": {"llm_feedback": [
                {"name": "style", "normalized_score": score}
            ]}},
        )
        admission = db.admit(program)
        if not valid or fitness < 0:
            db.log_failure(program, db.logged_program("root"), "mutation", None, admission)
        db.log(program)
    return db, rng


def _ids(programs):
    return [program.id for program in programs]


def test_logged_queries_filter_rank_copy_and_include_nonretained(tmp_path):
    db, _ = _database(tmp_path)
    archive = db.archive_state_snapshot()["archive_contents"]["islands"][0]["archive"]
    assert [cell["program_id"] for cell in archive["cells"]] == ["a"]
    assert db.candidate_status("a").admission_reason == "cell_replaced"
    assert db.candidate_status("b").admission_reason == "not_improving_cell"
    assert not db.candidate_status("b").sampling_eligible
    assert _ids(db.resurface_by_metric("score", 10)) == ["a", "b", "root", "weak"]
    assert _ids(db.resurface_by_metric("score", 10, {"a"})) == ["b", "root", "weak"]
    assert _ids(db.resurface_by_lineage("root", 10)) == ["a", "b", "root", "weak"]
    assert _ids(db.resurface_by_feedback("style", 10)) == ["a", "b", "root", "weak"]
    assert _ids(db.resurface_by_novelty(10, {"a"})) == _ids(
        db.resurface_by_descriptor("diversity", 10, {"a"})
    )
    assert db.resurface_by_feedback("missing", 10) == []
    assert db.resurface_by_lineage("missing", 10) == []
    assert db.resurface_by_descriptor("missing", 10) == []
    assert db.resurface_by_metric("score", 0) == []
    for query in [lambda k: db.resurface_by_metric("score", k),
                  lambda k: db.resurface_by_lineage("root", k),
                  lambda k: db.resurface_by_descriptor("diversity", k),
                  lambda k: db.resurface_by_novelty(k),
                  lambda k: db.resurface_by_feedback("style", k)]:
        for k in (-1, True, 257):
            with pytest.raises(ValueError):
                query(k)
    graph = db.phylogeny_graph()
    assert {node.program_id for node in graph} == {"root", "a", "b", "weak", "invalid", "below"}
    assert not graph.node("invalid").resurfacing_eligible
    result = db.resurface_by_metric("score", 1)[0]
    result.metadata["changed"] = True
    result.lineage.append("changed")
    assert "changed" not in db.resurface_by_metric("score", 1)[0].metadata
    assert "changed" not in db.resurface_by_metric("score", 1)[0].lineage


def test_queries_do_not_change_sampling_or_archive(tmp_path):
    db, rng = _database(tmp_path / "query")
    control, _ = _database(tmp_path / "control")
    before_rng = rng.getstate()
    before_archive = db.archive_state_snapshot()
    before_decisions = db.sampling_decisions()
    db.resurface_by_metric("score", 10)
    db.resurface_by_lineage("root", 10)
    db.resurface_by_descriptor("diversity", 10)
    db.resurface_by_novelty(10)
    db.resurface_by_feedback("style", 10)
    db.phylogeny_graph()
    assert rng.getstate() == before_rng
    assert db.archive_state_snapshot() == before_archive
    assert db.sampling_decisions() == before_decisions
    assert db.sample_mixed(0.5).id == control.sample_mixed(0.5).id
    assert db.last_sampling_decision() == control.last_sampling_decision()
