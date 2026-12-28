import json

import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.database import _validator_execution_policy
from libreevolve.core.evaluator import _validator_boundary_metadata
from libreevolve.core.export_validator_boundary import (
    ValidatorBoundaryBindingError, compute_validator_boundary_binding,
)
from libreevolve.core.mutation_operators import CROSSOVER_DECISION_SCHEMA
from libreevolve.core.prompt import CROSSOVER_PROMPT_CONTEXT_SCHEMA
from libreevolve.core.prompt_context_snapshot import PROMPT_CONTEXT_SNAPSHOT_SCHEMA
from libreevolve.core.proposal_lineage import PROPOSAL_LINEAGE_SCHEMA
from libreevolve.population.program import format_generated_candidate_id, format_seed_candidate_id
from libreevolve.problems.abstractions import workspace_sha256
from libreevolve.tools.lineage_diff_export import (
    LineageExportError,
    _delta,
    build_export,
    render_json,
    render_markdown,
    write_export,
)


def row(pid, parent, generation, files, fitness=1.0, metrics=None):
    return {"id": pid, "parent_id": parent, "generation": generation,
            "files": files, "fitness": fitness, "metrics": metrics or {},
            "metadata": {}, "evaluation": {"is_valid": True,
            "stages": [{"name": "validator", "passed": True}],
            "metadata": {"validator_boundary": _validator_boundary_metadata("host")}}}


def saved(tmp_path, rows, winner="win", *, seed_sources=None):
    policy = _validator_execution_policy("host")
    manifest = {"policies": {"validator_execution": policy},
                "runtime": {"best_artifact_export": {"status": "completed"}}}
    if seed_sources is not None:
        manifest["problem"] = {"seed_sources": seed_sources}
    path = tmp_path / "manifest.json"
    history = tmp_path / "history.jsonl"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    history.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    try:
        binding = compute_validator_boundary_binding(tmp_path, manifest, rows, winner)
    except ValidatorBoundaryBindingError:
        # Bad-chain tests still need a complete binding to reach chain checks.
        good = row(winner, None, 0, {"main.py": "pass"})
        history.write_text(json.dumps(good) + "\n", encoding="utf-8")
        binding = compute_validator_boundary_binding(tmp_path, manifest, [good], winner)
        history.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    manifest["runtime"]["best_artifact_export"]["validator_boundary_binding"] = binding
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return tmp_path


def test_seed_only_markdown(tmp_path):
    seed = row("seed", None, 0, {"a.py": "x = 1"})
    report = build_export(saved(tmp_path, [seed], winner="seed"))
    markdown = render_markdown(report)
    assert 'Winner: "seed"' in markdown
    assert 'Lineage: ["seed"]' in markdown
    assert "## Step" not in markdown


def test_branched_multifile_and_recorded_winner(tmp_path):
    rows = [row("seed", None, 0, {"a.py": "x = 1\n", "old.txt": "old\n"}, 1, {"speed": 2}),
            row("other", "seed", 1, {"a.py": "x = 99\n"}, 9),
            row("middle", "seed", 1, {"a.py": "x = 2\n", "new.txt": "new\n"}, 1, {"speed": 3}),
            row("win", "middle", 2, {"a.py": "x = 3\n", "new.txt": "new\n"}, 1, {"speed": 5})]
    report = build_export(saved(tmp_path, rows))
    assert report["lineage"] == ["seed", "middle", "win"]
    summary = render_markdown(report).split("## Step 1")[0]
    assert 'Winner: "win"' in summary
    assert 'Lineage: ["seed", "middle", "win"]' in summary
    first, second = report["steps"]
    assert [f["path"] for f in first["files"]] == ["a.py", "new.txt", "old.txt"]
    assert [f["change"] for f in first["files"]] == ["modified", "added", "deleted"]
    assert "+x = 2" in first["files"][0]["diff"]
    assert "--- /dev/null" in first["files"][1]["diff"]
    assert "+++ /dev/null" in first["files"][2]["diff"]
    assert first["fitness_delta"] == 0
    assert second["metric_deltas"] == {"speed": 2}
    assert first["classification"]["edit_class"]
    assert render_json(report) == render_json(build_export(tmp_path))
    assert "x = 99" not in render_json(report)


@pytest.mark.parametrize("rows, winner, message", [
    ([row("win", "missing", 1, {"x.py": "a"})], "win", "missing ancestor"),
    ([row("win", "a", 1, {"x.py": "a"}), row("a", "win", 1, {"x.py": "b"})], "win", "cycle"),
    ([row("win", None, 0, {"x.py": "a"}), row("win", None, 0, {"x.py": "b"})], "win", "duplicate"),
    ([row("win", None, 1, {"x.py": "a"})], "win", "seed"),
    ([row("win", None, 0, {}) | {"files": None, "code": None}], "win", "source"),
    ([row("seed", None, 0, {"x.py": "a"})], "win", "missing ancestor"),
])
def test_rejects_bad_chain_without_output(tmp_path, rows, winner, message):
    run = tmp_path / "run"
    run.mkdir()
    saved(run, rows, winner)
    out = tmp_path / "private"
    with pytest.raises(LineageExportError, match=message):
        write_export(run, out)
    assert not out.exists()


def test_missing_winner_is_not_guessed(tmp_path):
    saved(tmp_path, [row("seed", None, 0, {"x.py": "a"})])
    (tmp_path / "manifest.json").write_text('{}', encoding="utf-8")
    with pytest.raises(LineageExportError, match="winner"):
        build_export(tmp_path)


@pytest.mark.parametrize("key, value", [
    ("validator_boundary_verified", False),
    ("validator_boundary_verified", 1),
    ("validator_boundary_verified", None),
    ("schema", "unknown"),
    ("schema", None),
])
def test_requires_verified_winner_binding(tmp_path, key, value):
    run = tmp_path / "run"
    run.mkdir()
    saved(run, [row("win", None, 0, {"x": "a"})])
    path = run / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    binding = manifest["runtime"]["best_artifact_export"]["validator_boundary_binding"]
    if value is None:
        del binding[key]
    else:
        binding[key] = value
    path.write_text(json.dumps(manifest), encoding="utf-8")
    out = tmp_path / "private"
    with pytest.raises(LineageExportError, match="winner"):
        write_export(run, out)
    assert not out.exists()


@pytest.mark.parametrize("recorded", [False, True])
@pytest.mark.parametrize("source", ["prompt_context_snapshot", "crossover_context", "crossover_decision"])
def test_primary_parent_evidence(tmp_path, recorded, source):
    seed = row("seed", None, 0, {"x": "a"})
    sibling = row("other", "seed", 1, {"x": "b"})
    winner = row("win", "seed", 2, {"x": "c"})
    metadata = winner["metadata"]
    metadata["parent_selection"] = {"selected_program_id": "seed"}
    if recorded:
        metadata["proposal_lineage"] = {
            "schema": PROPOSAL_LINEAGE_SCHEMA, "program_id": "win",
            "generation": 2, "parent_id": "seed", "ancestor_ids": ["seed"],
        }
    programs = [{"role": "parent", "program_id": "seed"},
                {"role": "inspiration", "program_id": "other"}]
    diagnostics = metadata["prompt_diagnostics"] = {
        "prompt_context_snapshot": {"schema": PROMPT_CONTEXT_SNAPSHOT_SCHEMA, "programs": programs},
        "crossover_context": {"schema": CROSSOVER_PROMPT_CONTEXT_SCHEMA,
                              "primary_parent_id": "seed", "secondary_parent_id": "other"},
    }
    metadata["crossover_decision"] = {"schema": CROSSOVER_DECISION_SCHEMA,
                                      "primary_parent_id": "seed", "secondary_parent_id": "other"}
    run = tmp_path / "run"
    run.mkdir()
    rows = [seed, sibling, winner]
    assert build_export(saved(run, rows))["lineage"] == ["seed", "win"]
    if source == "prompt_context_snapshot":
        programs.append({"role": "parent", "program_id": "other", "included": False})
    else:
        container = metadata if source == "crossover_decision" else diagnostics
        container[source]["primary_parent_id"] = "other"
    out = tmp_path / "private"
    with pytest.raises(LineageExportError, match="parent"):
        write_export(saved(run, rows), out)
    assert not out.exists()


def test_seed_digest_evidence_is_optional_but_must_agree(tmp_path):
    workspace = CandidateWorkspace({"main.py": "a"})
    digest = workspace_sha256(workspace)
    seed = row("win", None, 0, workspace.files)
    proposal = seed["metadata"]["proposal_lineage"] = {
        "schema": PROPOSAL_LINEAGE_SCHEMA, "program_id": "win", "generation": 0,
        "candidate_type": "seed", "root_seed_id": "win", "seed_digest": digest,
    }
    run = tmp_path / "run"
    run.mkdir()
    assert build_export(saved(run, [seed]))["lineage"] == ["win"]
    seed["metadata"]["seed_validation"] = {"pinned_workspace_sha256": proposal.pop("seed_digest")}
    assert build_export(saved(run, [seed]))["lineage"] == ["win"]
    proposal["seed_digest"] = digest
    assert build_export(saved(run, [seed]))["lineage"] == ["win"]
    proposal["seed_digest"] = "b" * 64
    out = tmp_path / "private"
    with pytest.raises(LineageExportError, match="seed_digest"):
        write_export(saved(run, [seed]), out)
    assert not out.exists()


@pytest.mark.parametrize("evidence", ["validation", "pin", "observed", "proposal", "source", "manifest"])
def test_seed_workspace_digest_without_cache_or_inventory(tmp_path, evidence):
    workspace = CandidateWorkspace({"app.py": "import helper", "helper.py": "# café",
                                    "data.bin": b"fixture"}, primary_file="app.py")
    digest = workspace_sha256(workspace)
    seed = row("seed", None, 0, dict(workspace.files))
    seed.update(primary_file=workspace.primary_file, static_files=list(workspace.static_files))
    metadata = seed["metadata"]
    sources = None
    if evidence == "validation":
        metadata["seed_validation"] = {"code": "seed_valid", "pinned_workspace_sha256": digest,
                                       "observed_workspace_sha256": digest}
    elif evidence in ("pin", "observed"):
        field = "pinned_workspace_sha256" if evidence == "pin" else "observed_workspace_sha256"
        metadata["seed_validation"] = {field: digest}
    elif evidence == "proposal":
        metadata["proposal_lineage"] = {
            "schema": PROPOSAL_LINEAGE_SCHEMA, "program_id": "seed", "generation": 0,
            "seed_digest": digest,
        }
    elif evidence == "source":
        metadata["seed_sha256"] = digest
    else:
        metadata["seed_index"] = 1
        sources = [{"seed_index": 0, "seed_sha256": "0" * 64},
                   {"seed_index": 1, "seed_sha256": digest}]

    run = tmp_path / "run"
    run.mkdir()
    rows = [seed, row("win", "seed", 1, workspace.files)]
    saved(run, rows, seed_sources=sources)
    assert build_export(run)["steps"][0]["files"] == []
    del seed["files"]["helper.py"]
    (run / "history.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    out = tmp_path / "private"
    with pytest.raises(LineageExportError, match="workspace"):
        write_export(run, out)
    assert not out.exists()


@pytest.mark.parametrize("location", ["metadata", "validation", "manifest"])
def test_seed_pin_requires_consistent_index(tmp_path, location):
    workspace = CandidateWorkspace({"main.py": "x = 1"})
    seed = row("win", None, 0, workspace.files)
    source = {"seed_index": 0, "seed_sha256": workspace_sha256(workspace)}
    validation = {"seed_index": 0}
    seed["metadata"]["seed_validation"] = validation
    assert build_export(saved(tmp_path, [seed], seed_sources=[source]))["winner_id"] == "win"
    records = {"metadata": seed["metadata"], "validation": validation, "manifest": source}
    seed["metadata"]["seed_index"] = 0
    records[location]["seed_index"] = 1
    with pytest.raises(LineageExportError, match="seed index"):
        build_export(saved(tmp_path, [seed], seed_sources=[source]))


def test_null_seed_index_cannot_hide_manifest_pin(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    original = CandidateWorkspace({"main.py": "x = 1"})
    source = {"seed_index": 0, "seed_sha256": workspace_sha256(original)}
    seed = row("seed", None, 0, {"main.py": "x = 2"})
    seed["metadata"]["seed_validation"] = {"seed_index": 0}
    rows = [seed, row("win", "seed", 1, original.files)]
    out = tmp_path / "private"
    with pytest.raises(LineageExportError, match="workspace"):
        write_export(saved(run, rows, seed_sources=[source]), out)
    seed["metadata"]["seed_index"] = None
    with pytest.raises(LineageExportError, match="seed index"):
        write_export(saved(run, rows, seed_sources=[source]), out)
    assert not out.exists()


@pytest.mark.parametrize("metadata", [
    {"seed_index": None},
    {"seed_validation": {"seed_index": None}},
    {"seed_index": -1},
    {"seed_index": False, "seed_validation": {"seed_index": 0}},
    {"seed_index": 0, "seed_validation": {"seed_index": 0.0}},
    {"seed_index": 0, "seed_validation": {"seed_index": 1}},
])
def test_seed_indices_must_agree_even_without_manifest_sources(tmp_path, metadata):
    seed = row("win", None, 0, {"main.py": "ok"})
    seed["metadata"] = metadata
    with pytest.raises(LineageExportError, match="seed index"):
        build_export(saved(tmp_path, [seed]))


@pytest.mark.parametrize("sources", [{"seed_index": 0}, [], [None], ["invalid"]])
def test_invalid_indexed_seed_source(tmp_path, sources):
    seed = row("win", None, 0, {"main.py": "ok"})
    seed["metadata"]["seed_index"] = 0
    with pytest.raises(LineageExportError, match="seed (source|index)"):
        build_export(saved(tmp_path, [seed], seed_sources=sources))


@pytest.mark.parametrize("damage", [
    "source", "missing_observation", "same_pin", "unmarked", "cache", "conflicting_pin", "malformed_pin",
])
def test_mutated_seed_uses_observed_workspace(tmp_path, damage):
    from libreevolve.problems.loader import SeedPin, classify_seed

    original = CandidateWorkspace({"main.py": "x = 1"})
    changed = CandidateWorkspace({"main.py": "x = 2"})
    pin = SeedPin.from_workspace(0, original)
    seed = row("win", None, 0, dict(changed.files))
    validation = classify_seed(pin, workspaces_after=[changed], evaluation=seed["evaluation"],
                               metrics={}, fitness=1, declared_metrics=[], valid_threshold=0).to_record()
    proposal = {"schema": PROPOSAL_LINEAGE_SCHEMA, "program_id": "win", "generation": 0,
                "seed_digest": pin.sha256}
    seed["metadata"].update(seed_validation=validation, proposal_lineage=proposal, seed_sha256=pin.sha256)
    run = tmp_path / "run"
    run.mkdir()
    assert build_export(saved(run, [seed]))["lineage"] == ["win"]

    if damage == "source":
        seed["files"] = original.files
    elif damage == "missing_observation":
        del validation["observed_workspace_sha256"]
    elif damage == "same_pin":
        seed["files"] = original.files
        validation["observed_workspace_sha256"] = pin.sha256
    elif damage == "unmarked":
        validation["code"] = "seed_valid"
    elif damage == "conflicting_pin":
        seed["metadata"]["seed_sha256"] = "0" * 64
    elif damage == "malformed_pin":
        validation["pinned_workspace_sha256"] = "bad"
        proposal["seed_digest"] = "bad"
        seed["metadata"]["seed_sha256"] = "bad"
    else:
        seed["metadata"]["evaluation_cache"] = {
            "schema": "libreevolve.evaluation_cache_record.v1", "workspace_sha256": pin.sha256,
        }
    out = tmp_path / "private"
    with pytest.raises(LineageExportError, match="workspace"):
        write_export(saved(run, [seed]), out)
    assert not out.exists()


def test_fences_and_no_trailing_newline(tmp_path):
    rows = [row("seed", None, 0, {"x.txt": "before"}),
            row("win", "seed", 1, {"x.txt": "```\n````\n"})]
    report = build_export(saved(tmp_path, rows))
    diff = report["steps"][0]["files"][0]["diff"]
    assert "\\ No newline at end of file" in diff
    md = render_markdown(report)
    assert "`````diff\n" in md
    assert "`````\n" in md


def test_output_is_new_and_does_not_modify_run(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    saved(run, [row("seed", None, 0, {"x.py": "x=1\n"}),
                row("win", "seed", 1, {"x.py": "x=2\n"})])
    out = tmp_path / "private"
    write_export(run, out)
    assert json.loads((out / "lineage_diff.json").read_text())["lineage"] == ["seed", "win"]
    assert (out / "lineage_diff.md").exists()
    with pytest.raises(LineageExportError, match="exists"):
        write_export(run, out)
    with pytest.raises(LineageExportError, match="outside"):
        write_export(run, run / "export")


def test_legacy_code_and_uncomparable_metrics(tmp_path):
    seed = row("seed", None, 0, {}, metrics={"known": 3, "bool": True, "missing": 1})
    seed.update(code="v = 1\n", primary_file="main.py")
    winner = row("win", "seed", 1, {"main.py": "v = 2\n"},
                 metrics={"known": 4, "bool": 2, "new": 5})
    step = build_export(saved(tmp_path, [seed, winner]))["steps"][0]
    assert step["metric_deltas"] == {"known": 1}
    assert step["classification"]["edit_class"] == "hyperparameter_tweak"


def test_conflicting_lineage_and_partial_sources_are_rejected(tmp_path):
    seed = row("seed", None, 0, {"main.py": "x=1\n"})
    winner = row("win", "seed", 1, {"main.py": "x=2\n"})
    winner["metadata"] = {"proposal_lineage": {"program_id": "another"}}
    saved(tmp_path, [seed, winner])
    with pytest.raises(LineageExportError, match="ambiguous"):
        build_export(tmp_path)
    winner["metadata"] = {}
    winner["primary_file"] = "missing.py"
    saved(tmp_path, [seed, winner])
    with pytest.raises(LineageExportError, match="source"):
        build_export(tmp_path)


def test_failed_write_removes_output(tmp_path, monkeypatch):
    run = tmp_path / "run"
    run.mkdir()
    saved(run, [row("seed", None, 0, {"x.py": "a\n"}),
                row("win", "seed", 1, {"x.py": "b\n"})])
    from pathlib import Path
    original = Path.write_text

    def fail_markdown(path, *args, **kwargs):
        if path.name == "lineage_diff.md":
            raise OSError("disk full")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_markdown)
    out = tmp_path / "private"
    with pytest.raises(OSError, match="disk full"):
        write_export(run, out)
    assert not out.exists()


def test_reversion_ignores_inspiration_and_does_not_execute(tmp_path):
    marker = tmp_path / "executed"
    code = f"open({str(marker)!r}, 'w').write('bad')\nx = 1\n"
    seed = row("seed", None, 0, {"x.py": code})
    middle = row("middle", "seed", 1, {"x.py": code.replace("x = 1", "x = 2")})
    winner = row("win", "middle", 2, {"x.py": code})
    winner["metadata"] = {"inspiration_ids": ["unrelated"]}
    report = build_export(saved(tmp_path, [seed, middle, winner]))
    assert report["steps"][1]["classification"]["edit_class"] == "reversion"
    assert not marker.exists()


def test_destination_creation_race_is_refused(tmp_path, monkeypatch):
    from pathlib import Path
    run = tmp_path / "run"
    run.mkdir()
    saved(run, [row("win", None, 0, {"x.py": "a"})])
    original = Path.mkdir
    out = tmp_path / "private"

    def race(path, *args, **kwargs):
        if path == out:
            original(path)
            (path / "existing").write_text("keep")
            raise FileExistsError("raced")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", race)
    with pytest.raises(LineageExportError, match="exists"):
        write_export(run, out)
    assert (out / "existing").read_text() == "keep"


@pytest.mark.parametrize("location, key, value", [
    ("row", "lineage", ["other", "middle"]),
    ("stored", "ancestor_ids", ["other", "middle"]),
    ("stored", "ancestor_ids", []),
    ("stored", "root_seed_id", "other"),
    ("stored", "candidate_type", "seed"),
    ("metadata", "candidate_type", "seed"),
    ("metadata", "prompt_diagnostics", {"prompt_context_snapshot": {
        "schema": PROMPT_CONTEXT_SNAPSHOT_SCHEMA, "programs": {}}}),
    ("metadata", "prompt_diagnostics", {"prompt_context_snapshot": {
        "schema": PROMPT_CONTEXT_SNAPSHOT_SCHEMA, "programs": [None]}}),
    ("metadata", "archive_admission", {"program_id": "other"}),
    ("metadata", "archive_admission", {"program_id": None}),
    ("root", "archive_admission", []),
    ("root", "candidate_type", "mutation"),
    ("root_stored", "candidate_type", "mutation"),
    ("root_stored", "parent_id", 42),
    ("metadata", "parent_selection", {"selected_program_id": "other"}),
    ("metadata", "causal_reward_baseline", {"parent_id": "other"}),
    ("metadata", "parent_selection", []),
    ("metadata", "causal_reward_baseline", "middle"),
    ("duplicate", "attempt", None),
    ("attempt", "program_id", "other"),
    ("attempt", "parent_id", "other"),
    ("attempt", "lineage", ["seed", "other"]),
    ("attempt", "generation", 2.0),
    ("attempt", "generation", 1),
])
def test_checks_each_lineage_copy_against_chain(tmp_path, location, key, value):
    from libreevolve.core.database import DUPLICATE_WORK_LINEAGE_SCHEMA

    seed = row("seed", None, 0, {"a": "a"})
    middle = row("middle", "seed", 1, {"a": "b"})
    winner = row("win", "middle", 2, {"a": "c"})
    winner["lineage"] = ["seed", "middle"]
    for item in (seed, winner):
        item["metadata"]["proposal_lineage"] = {
            "schema": PROPOSAL_LINEAGE_SCHEMA, "program_id": item["id"],
            "generation": item["generation"], "parent_id": item["parent_id"],
            "ancestor_ids": item.get("lineage", []), "root_seed_id": "seed",
            "candidate_type": "seed" if item is seed else "mutation",
        }
    attempt = {"program_id": "win", "generation": 2, "parent_id": "middle",
               "lineage": ["seed", "middle"]}
    duplicate = {"schema": DUPLICATE_WORK_LINEAGE_SCHEMA, "attempt": attempt,
                 "original_evaluation": {"parent_id": "other", "lineage": ["seed", "other"]}}
    winner["metadata"].update(archive_admission={"program_id": "win", "admitted": True},
                              parent_selection={"selected_program_id": "middle"},
                              causal_reward_baseline={"parent_id": "middle"},
                              duplicate_work_lineage=duplicate)
    rows = [seed, middle, winner]
    run = tmp_path / "run"
    run.mkdir()
    assert build_export(saved(run, rows))["lineage"] == ["seed", "middle", "win"]
    targets = {"attempt": attempt, "duplicate": duplicate,
               "row": winner, "metadata": winner["metadata"],
               "stored": winner["metadata"]["proposal_lineage"],
               "root": seed["metadata"], "root_stored": seed["metadata"]["proposal_lineage"]}
    targets[location][key] = value
    out = tmp_path / "private"
    with pytest.raises(LineageExportError):
        write_export(saved(run, rows), out)
    assert not out.exists()


@pytest.mark.parametrize("damage", ["missing", "empty", "null", "no_primary", "null_primary"])
def test_versioned_workspace_requires_files_and_primary(tmp_path, damage):
    from libreevolve.core.artifact_schema import HISTORY_RECORD_SCHEMA, versioned_record

    seed = row("seed", None, 0, {"main.py": "1", "helper.py": "2"})
    winner = versioned_record(HISTORY_RECORD_SCHEMA, row("win", "seed", 1, seed["files"]))
    winner.update(primary_file="main.py", code="1")
    assert build_export(saved(tmp_path, [seed, winner]))["steps"][0]["files"] == []
    if damage == "missing":
        del winner["files"]
    elif damage == "no_primary":
        del winner["primary_file"]
    elif damage == "null_primary":
        winner["primary_file"] = None
    else:
        winner["files"] = {} if damage == "empty" else None
    with pytest.raises(LineageExportError, match="source"):
        build_export(saved(tmp_path, [seed, winner]))


@pytest.mark.parametrize("tail", ["\rnext\r", "\fnext\n", "\u2028next\n"])
def test_diff_only_splits_at_lf(tmp_path, tail):
    rows = [row("seed", None, 0, {"x": "a" + tail}),
            row("win", "seed", 1, {"x": "b" + tail})]
    diff = build_export(saved(tmp_path, rows))["steps"][0]["files"][0]["diff"]
    marker = "" if tail.endswith("\n") else "\n\\ No newline at end of file\n"
    assert diff == f"--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a{tail}{marker}+b{tail}{marker}"


def test_exact_integer_deltas(tmp_path):
    n = 2**53
    rows = [row("seed", None, 0, {"x": "a"}, n + 1, {"count": n, "flag": False}),
            row("win", "seed", 1, {"x": "b"}, n, {"count": n + 1, "flag": 1})]
    report = build_export(saved(tmp_path, rows))
    step = json.loads(render_json(report))["steps"][0]
    assert step["metric_deltas"] == {"count": 1}
    assert step["fitness_delta"] == -1
    assert 'Metric deltas: {"count": 1}' in render_markdown(report)


def test_markdown_fences_all_record_text(tmp_path):
    image = "![plot](https://example.org/plot.png)\n````"
    rows = [row(image, None, 0, {image: "a"}, metrics={image: 1}),
            row("win", image, 1, {image: "b"}, metrics={image: 2})]
    markdown = render_markdown(build_export(saved(tmp_path, rows)))
    assert "![plot]" in markdown
    fence = None
    for line in markdown.splitlines():
        if fence is None:
            assert "![plot]" not in line
            if line.startswith("```"):
                fence = line.removesuffix("diff")
                assert len(fence) >= 5
        elif line == fence:
            fence = None
    assert fence is None


def test_mixed_numeric_deltas(tmp_path):
    n = 2**53
    rows = [row("seed", None, 0, {"x": "a"}, n + 1,
                {"down": n + 1, "up": float(n), "fraction": 1}),
            row("win", "seed", 1, {"x": "b"}, float(n),
                {"down": float(n), "up": n + 1, "fraction": 1.1234567894})]
    report = build_export(saved(tmp_path, rows))
    step = json.loads(render_json(report))["steps"][0]
    expected = {"down": -1, "fraction": 0.123456789, "up": 1}
    assert step["metric_deltas"] == expected
    assert step["fitness_delta"] == -1
    markdown = render_markdown(report)
    assert f'Metric deltas: {json.dumps(step["metric_deltas"])}' in markdown
    assert f'Fitness delta: {step["fitness_delta"]}' in markdown


@pytest.mark.parametrize("damage", [
    "missing_helper", "wrong_path", "duplicate", "count", "boolean_count",
    "primary", "legacy_code",
])
def test_seed_inventory_must_match_saved_source(tmp_path, damage):
    run = tmp_path / "run"
    run.mkdir()
    out = tmp_path / "private"
    files = {"main.py": "import helper", "helper.py": "x = 1"}
    seed = row("seed", None, 0, dict(files))
    seed.update(primary_file="main.py", code=files["main.py"])
    metadata = seed["metadata"]
    metadata.update(files=list(files), file_count=2, primary_file="main.py")
    rows = [seed, row("win", "seed", 1, files)]
    assert build_export(saved(run, rows))["steps"][0]["files"] == []

    if damage == "missing_helper":
        del seed["files"]["helper.py"]
    elif damage == "wrong_path":
        metadata["files"][1] = "other.py"
    elif damage == "duplicate":
        metadata["files"].append("main.py")
    elif damage == "count":
        metadata["file_count"] = 1
    elif damage == "boolean_count":
        del seed["files"]["helper.py"]
        seed["metadata"] = {"file_count": True}
    elif damage == "primary":
        metadata["primary_file"] = "helper.py"
    else:
        del seed["files"]
        del metadata["file_count"]

    with pytest.raises(LineageExportError, match="source"):
        write_export(saved(run, rows), out)
    assert not out.exists()


@pytest.mark.parametrize("damage", ["missing_helper", "paths", "count", "primary", "legacy_primary"])
def test_manifest_seed_inventory_must_match_saved_source(tmp_path, damage):
    run = tmp_path / "run"
    run.mkdir()
    files = {"main.py": "import helper", "helper.py": "x = 1"}
    seed = row("seed", None, 0, dict(files))
    seed["metadata"]["seed_index"] = 1
    seed["primary_file"] = "main.py"
    source = {"seed_index": 1, "files": sorted(files), "file_count": 2, "primary_file": "main.py"}
    sources = [{"seed_index": 0, "files": ["other.py"]}, source]
    rows = [seed, row("win", "seed", 1, files)]
    assert build_export(saved(run, rows, seed_sources=sources))["steps"][0]["files"] == []

    if damage == "missing_helper":
        del seed["files"]["helper.py"]
    elif damage == "paths":
        source["files"] = ["main.py", "other.py"]
    elif damage == "count":
        source["file_count"] = 1
    else:
        source["primary_file"] = "helper.py"
        if damage == "legacy_primary":
            del seed["primary_file"]
            seed["metadata"]["primary_file"] = "main.py"

    out = tmp_path / "private"
    with pytest.raises(LineageExportError, match="source"):
        write_export(saved(run, rows, seed_sources=sources), out)
    assert not out.exists()


@pytest.mark.parametrize("location", ["metadata", "manifest"])
def test_legacy_seed_digest_uses_inventory_primary(tmp_path, location):
    files = {"main.py": "x = 1", "app.py": "x = 2"}
    seed = row("win", None, 0, files)
    seed["metadata"]["seed_index"] = 0
    source = {"seed_index": 0}
    inventory = source if location == "manifest" else seed["metadata"]
    inventory["primary_file"] = "app.py"
    source["seed_sha256"] = workspace_sha256(CandidateWorkspace(files, primary_file="main.py"))
    with pytest.raises(LineageExportError, match="workspace"):
        build_export(saved(tmp_path, [seed], seed_sources=[source]))
    source["seed_sha256"] = workspace_sha256(CandidateWorkspace(files, primary_file="app.py"))
    assert build_export(saved(tmp_path, [seed], seed_sources=[source]))["lineage"] == ["win"]


@pytest.mark.parametrize("before, after", [(0.5, 10**310), (10**310, 0.5)], ids=["up", "down"])
@pytest.mark.parametrize("field", ["metric", "fitness"])
def test_overflowing_fractional_delta_stops_export(tmp_path, before, after, field):
    run = tmp_path / "run"
    run.mkdir()
    seed = row("seed", None, 0, {"x": "a"})
    middle = row("middle", "seed", 1, {"x": "b"})
    if field == "metric":
        seed["metrics"]["score"] = before
        middle["metrics"]["score"] = after
    else:
        seed["fitness"] = before
        middle["fitness"] = after
    rows = [seed, middle, row("win", "middle", 2, {"x": "c"})]
    out = tmp_path / "private"
    with pytest.raises(LineageExportError, match="fractional delta"):
        write_export(saved(run, rows), out)
    assert not out.exists()


@pytest.mark.parametrize("end", [1e308, -1e308])
def test_overflowing_float_deltas(tmp_path, end):
    rows = [row("seed", None, 0, {"x": "a"}, max(0, -end), {"score": -end}),
            row("win", "seed", 1, {"x": "b"}, max(0, end), {"score": end})]
    report = build_export(saved(tmp_path, rows))
    expected = 2 * int(end)
    assert _delta(-end, end) == expected
    step = json.loads(render_json(report))["steps"][0]
    assert step["metric_deltas"] == {"score": expected}
    fitness_delta = int(end)
    assert step["fitness_delta"] == fitness_delta
    markdown = render_markdown(report)
    assert f'Metric deltas: {{"score": {expected}}}' in markdown
    assert f"Fitness delta: {fitness_delta}" in markdown


@pytest.mark.parametrize("damage", ["truncated", "policy", "boundary", "evaluator", "result", "history"])
def test_binding_must_match_run_evidence(tmp_path, damage):
    run = tmp_path / "run"
    run.mkdir()
    saved(run, [row("win", None, 0, {"main.py": "ok"})])
    path = run / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    binding = manifest["runtime"]["best_artifact_export"]["validator_boundary_binding"]
    assert build_export(run)["winner_id"] == "win"
    if damage == "truncated":
        for key in list(binding):
            if key not in ("schema", "validator_boundary_verified", "best_program_id"):
                del binding[key]
    elif damage == "history":
        history = run / "history.jsonl"
        entry = json.loads(history.read_text(encoding="utf-8"))
        entry["evaluation"]["stages"][0]["passed"] = False
        history.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    elif damage == "result":
        binding["result"]["stages"] = ["other"]
    else:
        key = {"policy": "validator_execution_policy_sha256", "boundary": "validator_boundary_sha256", "evaluator": "evaluator_bundle_sha256"}[damage]
        binding[key] = "incorrect"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    out = tmp_path / "private"
    with pytest.raises(LineageExportError, match="binding"):
        write_export(run, out)
    assert not out.exists()


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("code", ["conflict", None, 123])
def test_primary_source_copies_must_agree(tmp_path, index, code):
    run = tmp_path / "run"
    run.mkdir()
    rows = [row("seed", None, 0, {"main.py": "a"}),
            row("win", "seed", 1, {"main.py": "b"})]
    for item in rows:
        item["primary_file"] = "main.py"
        item["code"] = item["files"]["main.py"]
    assert build_export(saved(run, rows))["lineage"] == ["seed", "win"]
    rows[index]["code"] = code
    out = tmp_path / "private"
    with pytest.raises(LineageExportError, match="source"):
        write_export(saved(run, rows), out)
    assert not out.exists()


def test_legacy_primary_defaults_to_main_when_code_and_files_are_saved(tmp_path):
    item = row("win", None, 0, {"main.py": "ok"})
    item["code"] = "ok"
    assert build_export(saved(tmp_path, [item]))["winner_id"] == "win"
    item["files"] = {"other.py": "ok"}
    with pytest.raises(LineageExportError, match="source"):
        build_export(saved(tmp_path, [item]))


@pytest.mark.parametrize("evidence, index, damage", [
    ("metadata", 1, "helper"),
    ("evaluation", 1, "helper"),
    ("attempt", 1, "helper"),
    ("metadata", 0, "static"),
    ("evaluation", 2, "content"),
    ("metadata", 1, "digest"),
])
def test_current_workspace_digest(tmp_path, evidence, index, damage):
    from libreevolve.core.database import DUPLICATE_WORK_LINEAGE_SCHEMA
    from libreevolve.core.loop import _workspace_sha256

    workspace = CandidateWorkspace({"main.py": "import helper", "helper.py": "# café",
                                    "data.bin": b"\x00\xff"})
    rows = [row("seed", None, 0, dict(workspace.files)),
            row("middle", "seed", 1, dict(workspace.files)),
            row("win", "middle", 2, dict(workspace.files))]
    item = rows[index]
    item.update(primary_file="main.py", code="import helper",
                static_files=list(workspace.static_files))
    digest = _workspace_sha256(workspace)
    cache = {"schema": "libreevolve.evaluation_cache_record.v1",
             "workspace_sha256": digest, "cache_hit": True,
             "stored_workspace_sha256": "0" * 64}
    if evidence == "attempt":
        item["metadata"]["duplicate_work_lineage"] = {
            "schema": DUPLICATE_WORK_LINEAGE_SCHEMA,
            "attempt": {"workspace_sha256": digest},
            "original_evaluation": {"workspace_sha256": "0" * 64},
        }
    else:
        container = item if evidence == "metadata" else item["evaluation"]
        container["metadata"]["evaluation_cache"] = cache
    run = tmp_path / "run"
    run.mkdir()
    assert all(not step["files"] for step in build_export(saved(run, rows))["steps"])
    if damage == "helper":
        del item["files"]["helper.py"]
    elif damage == "static":
        del item["static_files"]
    elif damage == "content":
        item["files"]["helper.py"] = "changed"
    else:
        item["evaluation"]["metadata"]["evaluation_cache"] = dict(cache, workspace_sha256=None)
    (run / "history.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    out = tmp_path / "private"
    with pytest.raises(LineageExportError, match="workspace"):
        write_export(run, out)
    assert not out.exists()


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("field", ["fitness", "speed", "flag"])
def test_evaluation_copies_after_binding(tmp_path, index, field):
    rows = [row("seed", None, 0, {"x": "a"}, 0.5, {"speed": 2, "flag": True}),
            row("win", "seed", 1, {"x": "b"}, 0.6, {"speed": 3, "flag": True})]
    for i, item in enumerate(rows):
        item["evaluation"].update(fitness=item["fitness"], metrics=dict(item["metrics"]))
        item["metrics"]["derived"] = i
    run = tmp_path / "run"
    run.mkdir()
    step = build_export(saved(run, rows))["steps"][0]
    assert step["fitness_delta"] == 0.1
    assert step["metric_deltas"] == {"speed": 1, "derived": 1}
    if field == "fitness":
        rows[index]["fitness"] = 0.9
    else:
        rows[index]["metrics"][field] = 1
    (run / "history.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    out = tmp_path / "private"
    with pytest.raises(LineageExportError, match="conflicting"):
        write_export(run, out)
    assert not out.exists()


def test_legacy_seed_inventory_uses_code_primary(tmp_path):
    seed = row("win", None, 0, {"main.py": "ok", "helper.py": "other"})
    seed["code"] = "ok"
    seed["metadata"]["primary_file"] = "helper.py"
    run = tmp_path / "run"
    run.mkdir()
    out = tmp_path / "private"
    with pytest.raises(LineageExportError, match="primary"):
        write_export(saved(run, [seed]), out)
    assert not out.exists()


@pytest.mark.parametrize("damage", ["missing_helper", "digest", "metadata_index", "validation_index"])
def test_deterministic_seed_id_checks_inventory_and_workspace(tmp_path, damage):
    files = {"main.py": "import helper", "helper.py": "x = 1"}
    digest = workspace_sha256(CandidateWorkspace(files))
    seed_id = format_seed_candidate_id(0, digest)
    seed = row(seed_id, None, 0, dict(files))
    rows = [seed, row("win", seed_id, 1, dict(files))]
    sources = [{"seed_index": 0, "files": sorted(files)}]
    run = tmp_path / "run"
    run.mkdir()
    assert not build_export(saved(run, rows, seed_sources=sources))["steps"][0]["files"]
    if damage == "missing_helper":
        del seed["files"]["helper.py"]
    elif damage == "digest":
        seed["files"]["helper.py"] = "changed"
    elif damage == "metadata_index":
        seed["metadata"]["seed_index"] = 1
    else:
        seed["metadata"]["seed_validation"] = {"seed_index": 1}
    out = tmp_path / "private"
    with pytest.raises(LineageExportError):
        write_export(saved(run, rows, seed_sources=sources), out)
    assert not out.exists()


@pytest.mark.parametrize("damage", ["pin", "missing_pin", "observation"])
def test_deterministic_mutated_seed_id_checks_original_pin(tmp_path, damage):
    from libreevolve.problems.loader import SeedPin, classify_seed

    original = CandidateWorkspace({"main.py": "before"})
    changed = CandidateWorkspace({"main.py": "after"})
    pin = SeedPin.from_workspace(0, original)
    seed_id = format_seed_candidate_id(0, pin.sha256)
    seed = row(seed_id, None, 0, dict(changed.files))
    validation = classify_seed(pin, workspaces_after=[changed], evaluation=seed["evaluation"],
                               metrics={}, fitness=1, declared_metrics=[], valid_threshold=0).to_record()
    seed["metadata"]["seed_validation"] = validation
    rows = [seed, row("win", seed_id, 1, dict(changed.files))]
    run = tmp_path / "run"
    run.mkdir()
    assert not build_export(saved(run, rows))["steps"][0]["files"]
    if damage == "pin":
        validation["pinned_workspace_sha256"] = "0" * 64
    elif damage == "missing_pin":
        del validation["pinned_workspace_sha256"]
    else:
        seed["files"]["main.py"] = "lost"
    out = tmp_path / "private"
    with pytest.raises(LineageExportError, match="workspace"):
        write_export(saved(run, rows), out)
    assert not out.exists()


@pytest.mark.parametrize("score", [0.8, True, None])
def test_parent_baseline_score_conflict_stops_export(tmp_path, score):
    seed = row("seed", None, 0, {"x": "a"}, 0.8)
    child = row("win", "seed", 1, {"x": "b"}, 0.6)
    baseline = {"source": "parent_program", "parent_id": "seed", "score": 0.8}
    child["metadata"]["causal_reward_baseline"] = baseline
    run = tmp_path / "run"
    run.mkdir()
    assert build_export(saved(run, [seed, child]))["steps"][0]["fitness_delta"] == -0.2
    seed["fitness"] = 0.2
    baseline["score"] = score
    out = tmp_path / "private"
    with pytest.raises(LineageExportError, match="baseline score"):
        write_export(saved(run, [seed, child]), out)
    assert not out.exists()


@pytest.mark.parametrize("case", ["generated_root", "seed_child", "generation"])
def test_candidate_id_must_agree_with_chain(tmp_path, case):
    generated = format_generated_candidate_id(
        generation=3, loop_generation_index=7, proposal_index=1, payload_sha256="a" * 64,
    )
    seed = row("seed", None, 0, {"x": "a"})
    middle = row(generated, "seed", 3, {"x": "b"})
    child = row("win", generated, 4, {"x": "c"})
    run = tmp_path / "run"
    run.mkdir()
    rows = [seed, middle, child]
    assert build_export(saved(run, rows))["lineage"] == ["seed", generated, "win"]
    if case == "generated_root":
        rows = [row(generated, None, 0, {"x": "a"})]
    elif case == "seed_child":
        middle["id"] = child["parent_id"] = format_seed_candidate_id(0, "b" * 64)
    else:
        middle["generation"] = 2
    out = tmp_path / "private"
    with pytest.raises(LineageExportError, match="candidate id"):
        write_export(saved(run, rows, winner=rows[-1]["id"]), out)
    assert not out.exists()


@pytest.mark.parametrize("evidence", ["snapshot", "raw_improvement", "rounded_improvement"])
def test_parent_fitness_evidence_without_baseline(tmp_path, evidence):
    seed = row("seed", None, 0, {"x": "a"}, 0.8)
    child = row("win", "seed", 1, {"x": "b"}, 0.6)
    if evidence == "snapshot":
        child["metadata"]["prompt_diagnostics"] = {"prompt_context_snapshot": {
            "schema": PROMPT_CONTEXT_SNAPSHOT_SCHEMA,
            "programs": [{"role": "inspiration", "fitness": 0.3},
                         {"role": "parent", "program_id": "seed", "fitness": 0.8}],
        }}
    else:
        child["metadata"]["backend_reward"] = {"raw_improvement": 0.6 - 0.8, "reward": 0.0}
    run = tmp_path / "run"
    run.mkdir()
    assert build_export(saved(run, [seed, child]))["steps"][0]["fitness_delta"] == -0.2
    if evidence == "rounded_improvement":
        child["metadata"]["backend_reward"]["raw_improvement"] = -0.2
    else:
        seed["fitness"] = 0.2
    out = tmp_path / "private"
    with pytest.raises(LineageExportError, match="parent fitness|raw_improvement"):
        write_export(saved(run, [seed, child]), out)
    assert not out.exists()
