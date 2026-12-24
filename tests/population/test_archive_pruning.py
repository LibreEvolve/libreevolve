"""Offline tests for bounded candidate workspace retention (issue #455).

Every test builds a real temporary run directory. No model requests are made:
end-to-end runs use the characterization fake LLM.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

import libreevolve.core.loop as loop
from libreevolve.core import workspace_retention as wr
from libreevolve.core.best_artifacts import export_best_artifacts
from libreevolve.core.candidate import materialized_tree_digests, tree_sha256_from_digests
from libreevolve.core.config import Config, ConfigError
from libreevolve.core.database import ProgramDatabase
from libreevolve.core.run_inspection import inspect_run
from libreevolve.distributed.admission_reducer import (
    AdmissionReducer,
    AdmissionTarget,
    CompletionMessage,
)
from libreevolve.population.program import Program
from tests.core.test_loop_characterization import _FakeLLM, _config, _problem, _rows


OBJECTIVE_SCHEMA = {
    "metrics": [
        {"name": "score", "direction": "maximize", "primary": True, "bounds": [0.0, 1.0]}
    ],
    "primary_metric": "score",
    "primary_bounds": [0.0, 1.0],
    "metric_count": 1,
}
RESPONSES = [
    "<<<SEARCH\nx=1\n===\nx=2\n>>>REPLACE",  # gen 1: x=2 scores 1.0 (elite)
    "<<<SEARCH\nx=2\n===\nx=3\n>>>REPLACE",  # gen 2: rejected child of the elite
    "<<<SEARCH\nx=2\n===\ny=4\n>>>REPLACE",  # gen 3: rejected child of the elite
]


# ----------------------------------------------------------------- helpers


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _evolved_run(tmp_path: Path, policy: str, name: str = "gc"):
    """Run three offline generations and return (database, run_dir)."""

    captured: list[ProgramDatabase] = []

    class CapturingDatabase(loop.ProgramDatabase):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            captured.append(self)

    config = _config(
        tmp_path,
        name,
        max_generations=3,
        max_evaluations=10,
        max_llm_calls=5,
        max_llm_provider_attempts=5,
        n_islands=1,
        map_elites_bins=1,
        elite_archive_size=1,
        retain_candidate_workspaces=True,
        workspace_retention_policy=policy,
    )
    with patch.object(loop, "build_llm", lambda cfg: _FakeLLM(RESPONSES)), patch.object(
        loop, "ProgramDatabase", CapturingDatabase
    ):
        loop.evolve(_problem(tmp_path), config)
    return captured[0], tmp_path / "runs" / name


def _ids_by_code(run_dir: Path) -> dict[str, str]:
    return {row["code"].strip(): row["id"] for row in _rows(run_dir, "history.jsonl")}


def _db(tmp_path: Path, policy: str = "elites_and_ancestors", **overrides) -> ProgramDatabase:
    values = dict(
        log_dir=str(tmp_path / "runs"),
        problem_name="unit",
        n_islands=1,
        map_elites_bins=1,
        elite_archive_size=1,
        retain_candidate_workspaces=True,
        workspace_retention_policy=policy,
    )
    values.update(overrides)
    return ProgramDatabase(Config(**values), objective_schema=OBJECTIVE_SCHEMA)


def _linear_chain(db: ProgramDatabase, fitnesses=(0.1, 0.5, 0.3, 0.9, 0.2)) -> list[Program]:
    """Admit and log a single lineage; returns programs in order.

    With one cell the admitted ones are 0, 1, 3; 2 and 4 are rejected as
    ``not_improving_cell``. Only 3 stays an elite.
    """

    programs: list[Program] = []
    lineage: list[str] = []
    for index, fitness in enumerate(fitnesses):
        program = Program(
            id=f"prog-{index}",
            code=f"x = {index}\n",
            fitness=fitness,
            generation=index,
            parent_id=lineage[-1] if lineage else None,
            lineage=list(lineage),
            metrics={"score": fitness},
            evaluation={"is_valid": True},
        )
        db.admit(program)
        db.log(program)
        programs.append(program)
        lineage.append(program.id)
    return programs


def _store(db_or_run) -> Path:
    run_dir = db_or_run._run_dir if isinstance(db_or_run, ProgramDatabase) else db_or_run
    return run_dir / wr.CANDIDATE_WORKSPACE_STORE


def _listing(store: Path) -> list[str]:
    return sorted(child.name for child in store.iterdir())


def _symlink_or_skip(link: Path, target: Path, *, directory: bool) -> None:
    try:
        os.symlink(target, link, target_is_directory=directory)
    except (OSError, NotImplementedError) as exc:  # Windows without privilege
        pytest.skip(f"symlinks unavailable: {exc}")


# ------------------------------------------------------------------ config


def test_config_defaults_keep_everything_and_store_nothing():
    config = Config()
    assert config.workspace_retention_policy == "all"
    assert config.retain_candidate_workspaces is False


@pytest.mark.parametrize("policy", ["all", "elites_and_ancestors", "elites_only"])
def test_config_accepts_each_retention_policy(policy):
    config = Config(retain_candidate_workspaces=True, workspace_retention_policy=policy)
    assert config.workspace_retention_policy == policy


def test_config_rejects_unknown_policy_and_pruning_without_a_store():
    with pytest.raises(ConfigError, match="workspace_retention_policy"):
        Config(retain_candidate_workspaces=True, workspace_retention_policy="latest")
    with pytest.raises(ConfigError, match="requires retain_candidate_workspaces"):
        Config(workspace_retention_policy="elites_only")
    with pytest.raises(ConfigError, match="retain_candidate_workspaces"):
        Config(retain_candidate_workspaces="yes")


def test_manifest_records_retention_configuration(tmp_path):
    db = _db(tmp_path, "elites_only")
    manifest = json.loads((db._run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["config"]["retain_candidate_workspaces"] is True
    assert manifest["config"]["workspace_retention_policy"] == "elites_only"


def test_store_is_not_written_unless_enabled(tmp_path):
    db = ProgramDatabase(
        Config(log_dir=str(tmp_path / "runs"), problem_name="off"),
        objective_schema=OBJECTIVE_SCHEMA,
    )
    _linear_chain(db)
    assert not _store(db).exists()
    assert db.collect_workspace_garbage().deleted_ids == ()


# ------------------------------------------------------------------- store


def test_logging_stores_a_verified_copy_per_candidate(tmp_path):
    db = _db(tmp_path)
    programs = _linear_chain(db)
    store = _store(db)
    assert wr.stored_candidate_workspace_ids(db._run_dir) == sorted(p.id for p in programs)
    for program in programs:
        entry = wr.load_candidate_workspace_entry(db._run_dir, program.id)
        assert entry["parent_id"] == program.parent_id
        assert (store / program.id / "tree" / "main.py").read_text(encoding="utf-8") == program.code
    # Re-storing the same tree is a no-op; a different tree is refused.
    assert wr.store_candidate_workspace(db._run_dir, programs[0])["tree_sha256"] == (
        wr.load_candidate_workspace_entry(db._run_dir, programs[0].id)["tree_sha256"]
    )
    clash = Program(id=programs[0].id, code="different = 1\n", fitness=0.1)
    with pytest.raises(wr.WorkspaceRetentionError, match="different tree"):
        wr.store_candidate_workspace(db._run_dir, clash)


def test_tampered_store_entry_fails_digest_verification(tmp_path):
    db = _db(tmp_path)
    programs = _linear_chain(db)
    target = _store(db) / programs[0].id / "tree" / "main.py"
    target.write_text("tampered = True\n", encoding="utf-8")
    with pytest.raises(wr.WorkspaceRetentionError, match="recorded digests"):
        wr.load_candidate_workspace_entry(db._run_dir, programs[0].id)


def test_stale_store_follows_run_collision_policy(tmp_path):
    (tmp_path / "runs" / "unit" / wr.CANDIDATE_WORKSPACE_STORE / "old").mkdir(parents=True)
    with pytest.raises(FileExistsError, match="candidate_workspaces"):
        _db(tmp_path)
    db = _db(tmp_path, run_collision_policy="overwrite")
    assert not _store(db).exists()
    _linear_chain(db)
    assert "old" not in _listing(_store(db))


# ---------------------------------------------------------------- policies


def test_elites_and_ancestors_keeps_lineage_and_prunes_rejected_leaf(tmp_path):
    db = _db(tmp_path, "elites_and_ancestors")
    _linear_chain(db)
    assert db.workspace_retention_roots().elite_ids == {"prog-3"}

    report = db.collect_workspace_garbage()

    assert report.deleted_ids == ("prog-4",)
    # prog-2 was rejected (not_improving_cell) but is an ancestor of the elite.
    assert report.retained_ids == ("prog-0", "prog-1", "prog-2", "prog-3")
    assert wr.stored_candidate_workspace_ids(db._run_dir) == list(report.retained_ids)


def test_elites_only_prunes_non_elite_ancestors_but_history_rebuilds_them(tmp_path):
    db = _db(tmp_path, "elites_only")
    programs = _linear_chain(db)
    before = {
        p.id: wr.load_candidate_workspace_entry(db._run_dir, p.id)["tree_sha256"]
        for p in programs
    }
    history_sha = _sha(db._run_dir / "history.jsonl")

    report = db.collect_workspace_garbage()

    assert report.deleted_ids == ("prog-0", "prog-1", "prog-2", "prog-4")
    assert wr.stored_candidate_workspace_ids(db._run_dir) == ["prog-3"]
    assert _sha(db._run_dir / "history.jsonl") == history_sha
    for program_id in report.deleted_ids:
        rebuilt = wr.rebuild_candidate_workspace_from_history(
            db._run_dir, program_id, tmp_path / "rebuilt" / program_id
        )
        assert tree_sha256_from_digests(materialized_tree_digests(rebuilt)) == before[program_id]


def test_policy_all_never_deletes(tmp_path):
    db = _db(tmp_path, "all")
    _linear_chain(db)
    report = db.collect_workspace_garbage()
    assert report.deleted_ids == ()
    assert len(wr.stored_candidate_workspace_ids(db._run_dir)) == 5
    assert not (_store(db) / wr.GC_JOURNAL_NAME).exists()


def test_pareto_frontier_members_are_roots(tmp_path):
    schema = {
        "metrics": [
            {"name": "a", "direction": "maximize", "primary": True, "bounds": [0.0, 1.0]},
            {"name": "b", "direction": "maximize", "bounds": [0.0, 1.0]},
        ],
        "primary_metric": "a",
        "primary_bounds": [0.0, 1.0],
        "metric_count": 2,
    }
    db = ProgramDatabase(
        Config(
            log_dir=str(tmp_path / "runs"),
            problem_name="pareto",
            n_islands=1,
            map_elites_bins=1,
            elite_archive_size=1,
            archive_replacement_policy="pareto_front",
            retain_candidate_workspaces=True,
            workspace_retention_policy="elites_only",
        ),
        objective_schema=schema,
    )
    points = {"p-a": (0.9, 0.1), "p-b": (0.1, 0.9), "p-dominated": (0.05, 0.05)}
    for index, (program_id, (a, b)) in enumerate(points.items()):
        program = Program(
            id=program_id,
            code=f"v = {index}\n",
            fitness=a,
            metrics={"a": a, "b": b},
            metadata={"selection_score": a, "normalized_metrics": {"a": a, "b": b}},
            evaluation={"is_valid": True},
        )
        db.admit(program)
        db.log(program)
    roots = db.workspace_retention_roots()
    assert {"p-a", "p-b"} <= roots.elite_ids
    report = db.collect_workspace_garbage()
    assert {"p-a", "p-b"} <= set(report.retained_ids)
    assert report.deleted_ids == ("p-dominated",)


# ------------------------------------------------------------------ pins


def test_explicit_pins_and_admission_ledger_are_never_pruned(tmp_path):
    db = _db(tmp_path, "elites_only")
    programs = _linear_chain(db)
    ledger = tmp_path / "admission_ledger.jsonl"
    reducer = AdmissionReducer(
        AdmissionTarget(admit=lambda program: {"admitted": False}), ledger_path=ledger
    )
    reducer.deliver(CompletionMessage.from_program("completion-0", 0, programs[4]))

    report = db.collect_workspace_garbage(
        extra_pinned_ids=["prog-1"], ledger_paths=[ledger]
    )

    assert report.deleted_ids == ("prog-0", "prog-2")
    assert set(report.retained_ids) == {"prog-1", "prog-3", "prog-4"}


def test_missing_or_malformed_ledger_refuses_to_collect(tmp_path):
    db = _db(tmp_path, "elites_only")
    _linear_chain(db)
    listing = _listing(_store(db))
    with pytest.raises(wr.WorkspaceRetentionError, match="does not exist"):
        db.collect_workspace_garbage(ledger_paths=[tmp_path / "absent.jsonl"])
    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"program": 7}\n', encoding="utf-8")
    with pytest.raises(wr.WorkspaceRetentionError, match="admission ledger"):
        db.collect_workspace_garbage(ledger_paths=[bad])
    assert _listing(_store(db)) == listing


def test_sampling_decision_inputs_are_pinned(tmp_path):
    db = _db(tmp_path, "elites_only")
    _linear_chain(db)
    parent = db.sample()
    assert parent is not None
    decision = db.last_sampling_decision()
    pinned = db.workspace_retention_roots().pinned_ids
    assert set(decision["selected_program_ids"]) <= pinned
    assert set(decision["candidate_pool_ids"]) <= pinned


# ---------------------------------------------------------------- dry run


def test_dry_run_reports_without_touching_disk(tmp_path):
    db = _db(tmp_path, "elites_only")
    _linear_chain(db)
    store = _store(db)
    (store / ".staging-prog-9-abc").mkdir()
    before = {name: _tree_bytes(store / name) for name in _listing(store)}

    report = db.collect_workspace_garbage(dry_run=True)

    assert report.dry_run is True
    assert report.deleted_ids == ("prog-0", "prog-1", "prog-2", "prog-4")
    assert report.removed_staging == (".staging-prog-9-abc",)
    assert report.reclaimed_bytes > 0
    assert report.to_record()["schema"] == wr.WORKSPACE_GC_REPORT_SCHEMA
    assert {name: _tree_bytes(store / name) for name in _listing(store)} == before
    assert not (store / wr.GC_JOURNAL_NAME).exists()


# ------------------------------------------------------------ crash safety


def test_journal_records_mark_then_commit(tmp_path):
    db = _db(tmp_path, "elites_only")
    _linear_chain(db)
    report = db.collect_workspace_garbage()
    journal = wr.read_workspace_gc_journal(db._run_dir)
    assert [record["op"] for record in journal] == ["mark", "commit"]
    assert journal[0]["gc_id"] == journal[1]["gc_id"] == report.gc_id
    assert journal[0]["victims"] == list(report.deleted_ids)
    assert journal[1]["deleted"] == list(report.deleted_ids)
    assert not [name for name in _listing(_store(db)) if name.startswith(".trash-")]


def _crash_during_sweep(monkeypatch, db: ProgramDatabase) -> None:
    real_remove = wr.remove_tree_refusing_links
    calls = {"n": 0}

    def crash_after_first(path, *, missing_ok):
        if Path(path).name.startswith(".trash-"):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("simulated crash during sweep")
        return real_remove(path, missing_ok=missing_ok)

    monkeypatch.setattr(wr, "remove_tree_refusing_links", crash_after_first)
    with pytest.raises(OSError, match="simulated crash"):
        db.collect_workspace_garbage()
    monkeypatch.setattr(wr, "remove_tree_refusing_links", real_remove)


def test_crash_mid_sweep_is_rolled_forward_by_next_collection(tmp_path, monkeypatch):
    db = _db(tmp_path, "elites_only")
    _linear_chain(db)
    _crash_during_sweep(monkeypatch, db)
    journal = wr.read_workspace_gc_journal(db._run_dir)
    assert [record["op"] for record in journal] == ["mark"]
    assert [n for n in _listing(_store(db)) if n.startswith(".trash-")]

    report = db.collect_workspace_garbage()

    assert report.recovered and report.recovered[0]["gc_id"] == journal[0]["gc_id"]
    assert wr.stored_candidate_workspace_ids(db._run_dir) == ["prog-3"]
    assert not [n for n in _listing(_store(db)) if n.startswith(".trash-")]
    ops = [(record["op"], record.get("recovered")) for record in wr.read_workspace_gc_journal(db._run_dir)]
    assert ops == [("mark", None), ("commit", True)]


def test_recovery_restores_a_victim_that_became_reachable(tmp_path, monkeypatch):
    db = _db(tmp_path, "elites_only")
    _linear_chain(db)
    _crash_during_sweep(monkeypatch, db)
    # prog-0 was the first victim and is gone; the rest are still in trash.
    assert "prog-0" not in wr.stored_candidate_workspace_ids(db._run_dir)

    report = db.collect_workspace_garbage(extra_pinned_ids=["prog-2"])

    assert report.recovered[0]["restored"] == ["prog-2"]
    assert wr.stored_candidate_workspace_ids(db._run_dir) == ["prog-2", "prog-3"]
    wr.load_candidate_workspace_entry(db._run_dir, "prog-2")  # digests still verify


def test_dry_run_reports_pending_transaction_without_recovering(tmp_path, monkeypatch):
    db = _db(tmp_path, "elites_only")
    _linear_chain(db)
    _crash_during_sweep(monkeypatch, db)
    listing = _listing(_store(db))
    report = db.collect_workspace_garbage(dry_run=True)
    assert report.recovered and "pending_victims" in report.recovered[0]
    assert _listing(_store(db)) == listing


def test_crash_before_mark_is_durable_deletes_nothing(tmp_path, monkeypatch):
    db = _db(tmp_path, "elites_only")
    _linear_chain(db)
    listing = _listing(_store(db))

    def torn_append(journal, record):
        with open(journal, "a", encoding="utf-8") as handle:
            handle.write('{"schema": "torn')  # no newline: never durable
        raise OSError("simulated crash while writing mark")

    monkeypatch.setattr(wr, "_append_journal", torn_append)
    with pytest.raises(OSError, match="simulated crash"):
        db.collect_workspace_garbage()
    monkeypatch.undo()
    assert [n for n in _listing(_store(db)) if n != wr.GC_JOURNAL_NAME] == listing
    assert wr.read_workspace_gc_journal(db._run_dir) == []

    report = db.collect_workspace_garbage()
    assert report.deleted_ids == ("prog-0", "prog-1", "prog-2", "prog-4")
    assert [record["op"] for record in wr.read_workspace_gc_journal(db._run_dir)] == [
        "mark",
        "commit",
    ]


def test_malformed_journal_refuses_to_collect(tmp_path):
    db = _db(tmp_path, "elites_only")
    _linear_chain(db)
    (_store(db) / wr.GC_JOURNAL_NAME).write_text("not json\n", encoding="utf-8")
    with pytest.raises(wr.WorkspaceRetentionError, match="malformed"):
        db.collect_workspace_garbage()
    assert len(wr.stored_candidate_workspace_ids(db._run_dir)) == 5


def test_staging_leftovers_are_swept_and_unindexed_entries_kept(tmp_path):
    db = _db(tmp_path, "elites_only")
    _linear_chain(db)
    store = _store(db)
    (store / ".staging-prog-7-xyz" / "tree").mkdir(parents=True)
    (store / "orphan-candidate" / "tree").mkdir(parents=True)
    (store / "notes.txt").write_text("keep me\n", encoding="utf-8")

    report = db.collect_workspace_garbage()

    assert report.removed_staging == (".staging-prog-7-xyz",)
    assert report.unindexed_ids == ("orphan-candidate",)
    assert "orphan-candidate" in report.retained_ids
    assert {"entry": "notes.txt", "reason": "unrecognized"} in report.refused
    assert (store / "orphan-candidate").is_dir()
    assert (store / "notes.txt").read_text(encoding="utf-8") == "keep me\n"
    assert not (store / ".staging-prog-7-xyz").exists()


def test_failure_memory_state_and_snapshots_survive_collection(tmp_path):
    db = _db(tmp_path, "elites_only")
    programs = _linear_chain(db)
    failed = Program(
        id="prog-failed",
        code="x = (\n",
        fitness=-1.0,
        generation=5,
        parent_id=programs[-1].id,
        lineage=[p.id for p in programs],
        evaluation={"is_valid": False, "error": "SyntaxError: '(' was never closed"},
    )
    db.log_failure(failed, programs[-1], "<<<SEARCH\nx = 4\n===\nx = (\n>>>REPLACE", None)
    run_dir = db._run_dir
    snapshot = db.failure_memory.export_state()
    assert snapshot["entries"]
    # Snapshots a caller saves in the run directory, outside the store and in it.
    outside = run_dir / "failure_memory_snapshot.json"
    outside.write_text(json.dumps(snapshot, sort_keys=True), encoding="utf-8")
    inside = _store(db) / "failure_memory_snapshot.json"
    inside.write_text(json.dumps(snapshot, sort_keys=True), encoding="utf-8")
    protected = {
        path: _sha(path)
        for path in (outside, inside, run_dir / "failure_history.jsonl", run_dir / "history.jsonl")
    }

    report = db.collect_workspace_garbage()

    assert report.deleted_ids
    assert {"entry": "failure_memory_snapshot.json", "reason": "unrecognized"} in report.refused
    assert {path: _sha(path) for path in protected} == protected
    assert db.failure_memory.export_state() == snapshot
    rebuilt = type(db.failure_memory).from_failure_history(run_dir / "failure_history.jsonl")
    assert rebuilt.export_state()["entries"] == snapshot["entries"]


# ------------------------------------------------------------------ links


def test_linked_store_root_is_refused(tmp_path):
    db = _db(tmp_path, "elites_only")
    _linear_chain(db)
    store = _store(db)
    elsewhere = tmp_path / "elsewhere"
    store.rename(elsewhere)
    _symlink_or_skip(store, elsewhere, directory=True)
    with pytest.raises(wr.WorkspaceRetentionError, match="is a link"):
        db.collect_workspace_garbage()
    assert len([p for p in elsewhere.iterdir() if not p.name.startswith(".")]) == 5


def test_linked_entries_are_refused_and_never_followed(tmp_path):
    db = _db(tmp_path, "elites_only")
    _linear_chain(db)
    store = _store(db)
    outside = tmp_path / "outside"
    (outside / "tree").mkdir(parents=True)
    (outside / "tree" / "precious.txt").write_text("do not delete\n", encoding="utf-8")
    # A victim (prog-4) whose tree contains a link, and a top-level linked entry.
    _symlink_or_skip(store / "prog-4" / "tree" / "escape", outside, directory=True)
    _symlink_or_skip(store / "linked-entry", outside, directory=True)

    report = db.collect_workspace_garbage()

    assert {"entry": "prog-4", "reason": "contains_link"} in report.refused
    assert {"entry": "linked-entry", "reason": "link"} in report.refused
    assert "prog-4" not in report.deleted_ids
    assert (store / "prog-4").is_dir()
    assert (outside / "tree" / "precious.txt").read_text(encoding="utf-8") == "do not delete\n"


# ------------------------------------------------------------- end to end


def test_end_to_end_pruning_preserves_inspection_and_best_workspace(tmp_path):
    db, run_dir = _evolved_run(tmp_path, "elites_only")
    ids = _ids_by_code(run_dir)
    assert set(ids) == {"x=1", "x=2", "x=3", "y=4"}
    assert wr.stored_candidate_workspace_ids(run_dir) == sorted(ids.values())
    history_sha = _sha(run_dir / "history.jsonl")
    best_workspace = _tree_bytes(run_dir / "best_workspace")
    best_py = (run_dir / "best.py").read_bytes()
    inspected = inspect_run(run_dir)
    trees = {
        pid: wr.load_candidate_workspace_entry(run_dir, pid)["tree_sha256"]
        for pid in ids.values()
    }

    dry = db.collect_workspace_garbage(dry_run=True)
    assert set(dry.deleted_ids) == {ids["x=3"], ids["y=4"]}
    assert wr.stored_candidate_workspace_ids(run_dir) == sorted(ids.values())

    report = db.collect_workspace_garbage()

    assert report.deleted_ids == dry.deleted_ids
    # The elite and the seed (pinned by the sampling decisions) remain.
    assert wr.stored_candidate_workspace_ids(run_dir) == sorted([ids["x=1"], ids["x=2"]])
    assert _sha(run_dir / "history.jsonl") == history_sha
    assert _tree_bytes(run_dir / "best_workspace") == best_workspace
    assert (run_dir / "best.py").read_bytes() == best_py
    after = inspect_run(run_dir)
    assert after.best == inspected.best
    assert after.total == inspected.total == 4
    assert after.workspace == inspected.workspace
    assert after.best["code"].strip() == "x=2"
    # Best workspace export still works from the live archive after pruning.
    export_best_artifacts(db.best(), run_dir)
    assert _tree_bytes(run_dir / "best_workspace") == best_workspace
    # Every pruned candidate stays fully inspectable from history.
    for pid in report.deleted_ids:
        rebuilt = wr.rebuild_candidate_workspace_from_history(
            run_dir, pid, tmp_path / "rebuilt" / pid
        )
        assert tree_sha256_from_digests(materialized_tree_digests(rebuilt)) == trees[pid]


def test_end_to_end_elites_and_ancestors_keeps_the_elite_parent(tmp_path):
    db, run_dir = _evolved_run(tmp_path, "elites_and_ancestors", name="anc")
    ids = _ids_by_code(run_dir)
    report = db.collect_workspace_garbage(extra_pinned_ids=())
    assert ids["x=1"] in report.retained_ids and ids["x=2"] in report.retained_ids
    assert set(report.deleted_ids) == {ids["x=3"], ids["y=4"]}
