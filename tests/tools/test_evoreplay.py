"""Offline counterfactual replay over fictional saved runs."""
import json

import pytest

from libreevolve.core.archive_event_replay import ArchiveEventReplayError
from libreevolve.core.config import Config
from libreevolve.core.database import ProgramDatabase
from libreevolve.population.program import Program
from libreevolve.tools.evoreplay import replay_run


def make_run(tmp_path):
    config = Config(log_dir=str(tmp_path), problem_name="fictional", n_islands=2,
                    migration_interval=1)
    db = ProgramDatabase(config, objective_schema={
        "metrics": [{"name": "score", "direction": "maximize", "primary": True,
                     "bounds": [0.0, 1.0]}],
        "primary_metric": "score", "primary_bounds": [0.0, 1.0], "metric_count": 1,
    })
    for index, score in enumerate((0.2, 0.5, 0.8)):
        p = Program(id=f"p{index}", code=f"x = {index}\n", fitness=score,
                    parent_id=f"p{index-1}" if index else None,
                    generation=index, evaluation={"is_valid": True}, metrics={"score": score})
        db.admit(p)
        db.log(p)
        if index == 1:
            db.maybe_migrate(1)
    db.update_manifest_runtime({"status": "completed", "history": {
        "archive_state": db.archive_state_snapshot(),
        "archive_admission_stream_commitment": db.admission_stream_commitment(),
    }})
    return config, tmp_path / "fictional"


def test_identity_replay_and_read_only(tmp_path):
    config, run = make_run(tmp_path)
    before = {p.name: p.read_bytes() for p in run.iterdir() if p.is_file()}
    report = replay_run(run, config, metric_order=["score"])
    assert report["first_changed_decision"] is None
    assert report["retention_changes"] == {"lost": [], "gained": []}
    assert report["final_best"]["recorded"] == report["final_best"]["counterfactual"]
    assert report["score_basis"] == "recorded scores; no hypothetical evaluations"
    assert before == {p.name: p.read_bytes() for p in run.iterdir() if p.is_file()}


def test_stricter_rule_and_parent_availability(tmp_path):
    config, run = make_run(tmp_path)
    report = replay_run(run, config, metric_order=["score"], acceptance_rule=lambda program, state: program.fitness >= 0.6)
    assert report["first_changed_decision"]["program_id"] == "p0"
    assert "p1" in report["unavailable_parent_proposals"]
    assert "p0" in report["retention_changes"]["lost"]
    assert report["final_best"]["counterfactual"]["program_id"] == "p2"


def test_migration_is_replayed_in_stream_order(tmp_path):
    config, run = make_run(tmp_path)
    report = replay_run(run, config, metric_order=["score"])
    kinds = [x["event_type"] for x in report["trace"]]
    assert kinds.index("migration") > kinds.index("admission")
    assert kinds[-1] == "admission"
    assert report["trace"][kinds.index("migration")]["recorded"] == report["trace"][kinds.index("migration")]["counterfactual"]


@pytest.mark.parametrize("tamper", ["status", "commitment", "state", "event"])
def test_rejects_inconsistent_evidence_before_policy(tmp_path, tamper):
    config, run = make_run(tmp_path)
    manifest_path = run / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    if tamper == "status":
        manifest["runtime"]["status"] = "aborted"
    elif tamper == "commitment":
        manifest["runtime"]["history"].pop("archive_admission_stream_commitment")
    elif tamper == "state":
        manifest["runtime"]["history"]["archive_state"]["next_island_id"] = 99
    else:
        path = run / "archive_events.jsonl"
        path.write_text(path.read_text().replace('"program_id": "p0"', '"program_id": "bad"', 1))
    manifest_path.write_text(json.dumps(manifest))
    calls = []
    with pytest.raises((ArchiveEventReplayError, ValueError)):
        replay_run(run, config, metric_order=["score"], acceptance_rule=lambda p, s: calls.append(p.id) or True)
    assert calls == []


def test_policy_gets_disposable_inputs_and_migration_changes(tmp_path):
    config, run = make_run(tmp_path)

    def rule(program, state):
        state.clear()
        score = program.fitness
        program.fitness = 0.0
        return score >= 0.6

    report = replay_run(run, config, metric_order=["score"], acceptance_rule=rule)
    migration = next(x for x in report["trace"] if x["event_type"] == "migration")
    assert migration["recorded"]
    assert migration["counterfactual"] == []
    assert report["final_best"]["counterfactual"]["recorded_score"] == 0.8


def test_policy_must_return_bool(tmp_path):
    config, run = make_run(tmp_path)
    with pytest.raises(ValueError, match="must return a bool"):
        replay_run(run, config, metric_order=["score"], acceptance_rule=lambda p, s: 1)
