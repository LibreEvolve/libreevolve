from copy import deepcopy
import json
from pathlib import Path

import pytest

from libreevolve.core import curriculum, loop
from libreevolve.core.candidate import CandidateWorkspace, workspace_tree_sha256
from libreevolve.core.config import Config, ConfigError
from libreevolve.core.curriculum import CurriculumPhaseSpec, prepare_curriculum, run_curriculum
from libreevolve.core.evidence_partition import discover_held_out_partition
from libreevolve.core.seed_policy import InitialProgramValidityWarning
from libreevolve.problems.loader import pin_seed_workspaces
from tests.core.test_loop import _FakeLLM, _problem, _rows, _runtime


def test_prepare_exploration_then_refinement_without_side_effects(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    base = Config(explore_ratio=0.4, mutation_mode="full")
    before = deepcopy(base)
    phases = [
        CurriculumPhaseSpec("explore", {"explore_ratio": 0.7, "mutation_mode": "full"}),
        CurriculumPhaseSpec("refine", {"explore_ratio": 0.1, "mutation_mode": "diff"}, "top_k_archive"),
    ]
    prepared = prepare_curriculum(base, phases)
    assert [p.directory for p in prepared] == ["explore", "refine"]
    assert len({base.run_id, *(p.config.run_id for p in prepared)}) == 3
    assert [p.config.explore_ratio for p in prepared] == [0.7, 0.1]
    assert [p.config.mutation_mode for p in prepared] == ["full", "diff"]
    assert [p.handoff_mode for p in prepared] == ["best_program", "top_k_archive"]
    assert base == before
    assert list(tmp_path.iterdir()) == []


def test_mutable_options_are_isolated():
    base = Config(validator_env_allowlist=["BASE"])
    overrides = {"validator_env_allowlist": ["EXTRA"]}
    prepared = prepare_curriculum(base, [CurriculumPhaseSpec("one", overrides), CurriculumPhaseSpec("two", overrides), CurriculumPhaseSpec("three", handoff_mode="best_construction")])
    prepared[0].config.validator_env_allowlist.append("CHANGED")
    assert prepared[1].config.validator_env_allowlist == ["EXTRA"]
    assert prepared[2].config.validator_env_allowlist == ["BASE"]
    assert base.validator_env_allowlist == ["BASE"]
    assert overrides == {"validator_env_allowlist": ["EXTRA"]}


@pytest.mark.parametrize("override", [{"explore_ratio": 2}, {"mutation_mode": "wrong"}, {"unknown_option": 1}])
def test_invalid_later_phase_rejected_without_mutating_inputs(override):
    base = Config()
    before = deepcopy(base)
    phases = [CurriculumPhaseSpec("one", {"explore_ratio": 0.7}), CurriculumPhaseSpec("two", override)]
    with pytest.raises((ValueError, ConfigError)):
        prepare_curriculum(base, phases)
    assert base == before
    assert phases[0].config_overrides == {"explore_ratio": 0.7}


@pytest.mark.parametrize("name", ["", ".", "..", "../outside", "/absolute", "a/b", "a\\b", "C:drive", "bad.", "bad ", " train", "train\u00a0", "NUL.txt", "bad\x00name", "bad?name"])
def test_reject_unsafe_directory_names(name):
    with pytest.raises(ValueError):
        prepare_curriculum(Config(), [CurriculumPhaseSpec(name)])


@pytest.mark.parametrize("names", [("same", "same"), ("Phase", "phase"), ("é", "e\u0301"), ("ß\u0301", "sś")])
def test_reject_portable_directory_collisions(names):
    with pytest.raises(ValueError):
        prepare_curriculum(Config(), [CurriculumPhaseSpec(name) for name in names])


def test_reject_invalid_handoff_and_empty_curriculum():
    with pytest.raises(ValueError):
        prepare_curriculum(Config(), [CurriculumPhaseSpec("bad", handoff_mode="unknown")])
    with pytest.raises(ValueError):
        prepare_curriculum(Config(), [])


@pytest.fixture
def offline(monkeypatch):
    calls = []

    def build(config):
        response = "x=3\n" if config.mutation_mode == "full" else "<<<SEARCH\nx=3\n===\nx=2\n>>>REPLACE"
        llm = _FakeLLM([response])
        calls.append(llm)
        return llm

    monkeypatch.setattr(loop, "build_llm", build)
    return calls


def _phases():
    return [
        CurriculumPhaseSpec("explore", {"explore_ratio": 0.7, "mutation_mode": "full"}),
        CurriculumPhaseSpec("refine", {"explore_ratio": 0.1, "mutation_mode": "diff"}),
    ]


def test_best_program_curriculum_with_real_validator(tmp_path, offline):
    problem = _problem(tmp_path)
    original = CandidateWorkspace.from_code("x=1\n")
    problem.initial_workspaces = [original]
    problem.seed_pins = pin_seed_workspaces([original])
    partition = problem.problem_dir / "held_out"
    partition.mkdir()
    private = "private-only example result, not prompt or handoff material"
    (partition / "results.txt").write_text(private, encoding="utf-8")
    problem.held_out = discover_held_out_partition(problem.problem_dir)
    base = Config(seed=11, n_islands=1, max_generations=1, max_evaluations=2)
    before = deepcopy(base)
    root = tmp_path / "curriculum"
    phases = _phases()
    phases[1].config_overrides = {**phases[1].config_overrides, "run_id": "refinement-run"}
    result = run_curriculum(problem, phases, root, base_config=base)
    saved = (root / "curriculum_manifest.json").read_text(encoding="utf-8")
    assert result == json.loads(saved)
    assert result["status"] == "completed"
    assert base == before
    assert problem.initial_workspaces == [original]
    assert problem.seed_pins == pin_seed_workspaces([original])
    assert problem.initial_programs == ["x=1\n"]
    first, second = result["phases"]
    assert [first["manifest"], second["manifest"]] == ["explore/manifest.json", "refine/manifest.json"]
    assert [first["seed_from"], second["seed_from"]] == [None, "explore"]
    assert first["score_delta"] is None
    assert first["best_fitness"] == pytest.approx(0.6)
    assert second["best_fitness"] == pytest.approx(1.0)
    assert second["score_delta"] == pytest.approx(0.4)
    assert len(offline) == 2
    assert "x=3" in offline[1].prompts[0]
    assert private not in saved
    assert all(private not in prompt for llm in offline for prompt in llm.prompts)
    start, winner = _rows(root / "refine", "history.jsonl")
    assert start["generation"] == 0 and start["fitness"] == first["best_fitness"]
    assert workspace_tree_sha256(CandidateWorkspace(start["files"], start["primary_file"])) == first["workspace_tree_sha256"]
    assert winner["id"] == second["best_program_id"]
    assert winner["parent_id"] == start["id"]
    assert second["run_id"] == "refinement-run"
    for row, spec in zip(result["phases"], phases, strict=True):
        phase = json.loads((root / row["manifest"]).read_text(encoding="utf-8"))
        assert phase["config"]["run_id"] == row["run_id"]
        assert phase["config"]["explore_ratio"] == spec.config_overrides["explore_ratio"]
        assert phase["config"]["mutation_mode"] == spec.config_overrides["mutation_mode"]
        assert row["consumed"] == phase["runtime"]["consumed"]
    total = result["cumulative_consumed"]
    assert total["evaluations"] == 4
    assert total["candidate_evaluations"] == total["seed_evaluations"] == total["llm_calls"] == 2
    for key, value in total.items():
        a, b = first["consumed"][key], second["consumed"][key]
        if isinstance(value, dict):
            assert value == {role: a.get(role, 0) + b.get(role, 0) for role in a.keys() | b.keys()}
        else:
            assert value == a + b


def test_duplicate_explicit_run_ids_rejected_before_execution(tmp_path, offline):
    root = tmp_path / "curriculum"
    phases = [
        CurriculumPhaseSpec("explore", {"run_id": "repeated"}),
        CurriculumPhaseSpec("refine", {"run_id": "repeated"}),
    ]
    with pytest.raises(ValueError, match="duplicate phase run_id"):
        run_curriculum(_problem(tmp_path), phases, root, base_config=Config(max_generations=0))
    assert not root.exists()
    assert not offline


@pytest.mark.parametrize("damage", ["workspace", "binding", "budget", "run_id"])
def test_bad_saved_phase_never_starts_refinement(tmp_path, monkeypatch, offline, damage):
    root = tmp_path / "curriculum"

    def damaged(problem, config):
        best = loop.evolve(problem, config)
        directory = Path(config.log_dir) / config.problem_name
        if damage == "workspace":
            (directory / "best_workspace" / "main.py").write_text("x=2", encoding="utf-8")
        else:
            path = directory / "manifest.json"
            manifest = json.loads(path.read_text(encoding="utf-8"))
            runtime = manifest["runtime"]
            if damage == "run_id":
                manifest["config"]["run_id"] = "another-run"
            elif damage == "binding":
                runtime["best_artifact_export"]["validator_boundary_binding"] = {}
            else:
                runtime["consumed"]["evaluations"] = -1
            path.write_text(json.dumps(manifest), encoding="utf-8")
        return best

    monkeypatch.setattr(curriculum, "evolve", damaged)
    with pytest.raises(ValueError, match="best_workspace|binding|budget|mismatched completed phase manifest"):
        run_curriculum(_problem(tmp_path), _phases(), root, base_config=Config(max_generations=0))
    assert not (root / "refine").exists()
    partial = json.loads((root / "curriculum_manifest.json").read_text(encoding="utf-8"))
    assert partial == {"schema": "libreevolve.curriculum.v1", "status": "partial",
                       "phases": [], "cumulative_consumed": {}}
    assert not offline


@pytest.mark.parametrize("outcome", ["cancel", "failure", "no_winner"])
def test_first_phase_stop_records_empty_prefix(tmp_path, monkeypatch, outcome):
    root = tmp_path / "curriculum"
    error = KeyboardInterrupt() if outcome == "cancel" else RuntimeError("phase failed")

    def stop(problem, config):
        partial = json.loads((root / "curriculum_manifest.json").read_text(encoding="utf-8"))
        assert partial == {"schema": "libreevolve.curriculum.v1", "status": "partial",
                           "phases": [], "cumulative_consumed": {}}
        if outcome == "no_winner":
            return None
        raise error

    monkeypatch.setattr(curriculum, "evolve", stop)
    expected = ValueError if outcome == "no_winner" else type(error)
    with pytest.raises(expected) as caught:
        run_curriculum(_problem(tmp_path), _phases(), root, base_config=Config(max_generations=0))
    if outcome != "no_winner":
        assert caught.value is error
    partial = json.loads((root / "curriculum_manifest.json").read_text(encoding="utf-8"))
    assert partial == {"schema": "libreevolve.curriculum.v1", "status": "partial",
                       "phases": [], "cumulative_consumed": {}}
    assert not (root / "refine").exists()


def test_fresh_seed_validation_can_stop_refinement(tmp_path, monkeypatch, offline):
    root = tmp_path / "curriculum"
    problem = _problem(tmp_path)

    def change_validator(current, config):
        best = loop.evolve(current, config)
        if config.problem_name == "explore":
            current.validate_path.write_text(
                "def evaluate(code):\n    return {'score': 0.9, 'is_valid': False}\n",
                encoding="utf-8",
            )
        return best

    monkeypatch.setattr(curriculum, "evolve", change_validator)
    with pytest.warns(InitialProgramValidityWarning), pytest.raises(ValueError, match="no eligible winner"):
        run_curriculum(problem, _phases(), root, base_config=Config(max_generations=1))
    runtime = _runtime(root / "refine")
    assert runtime["consumed"]["seed_evaluations"] == 1
    assert runtime["consumed"]["llm_calls"] == 0
    assert not offline[-1].prompts
    assert not (root / "refine" / "best_workspace").exists()


def test_reject_held_out_objective_before_running(tmp_path, offline):
    problem = _problem(tmp_path)
    problem.metrics = [{"name": "held_out_score", "primary": True, "bounds": [0, 1]}]
    problem.primary_metric = "held_out_score"
    with pytest.raises(ValueError, match="held-out metrics"):
        run_curriculum(problem, _phases(), tmp_path / "runs")
    assert not offline
    assert not (tmp_path / "runs").exists()


def test_multifile_handoff_and_cancel_preserve_verified_prefix(tmp_path, monkeypatch, offline):
    problem = _problem(tmp_path)
    problem.initial_workspaces = [CandidateWorkspace(
        {"entry.py": "x=1\n", "util.py": "y=0\n", "data.bin": b"\x00\xff"}, "entry.py"
    )]
    root = tmp_path / "curriculum"
    cancelled = KeyboardInterrupt()

    def interrupt(current, config):
        if config.problem_name == "third":
            raise cancelled
        return loop.evolve(current, config)

    monkeypatch.setattr(curriculum, "evolve", interrupt)
    with pytest.raises(KeyboardInterrupt) as caught:
        run_curriculum(problem, [*_phases(), CurriculumPhaseSpec("third")], root,
                       base_config=Config(max_generations=0))
    assert caught.value is cancelled
    partial = json.loads((root / "curriculum_manifest.json").read_text(encoding="utf-8"))
    assert partial["status"] == "partial"
    assert partial["cumulative_consumed"]["evaluations"] == 2
    first, second = partial["phases"]
    assert first["best_program_id"] == second["best_program_id"]
    run_ids = [
        json.loads((root / row["manifest"]).read_text(encoding="utf-8"))["config"]["run_id"]
        for row in partial["phases"]
    ]
    assert run_ids[0] != run_ids[1]
    assert run_ids == [first["run_id"], second["run_id"]]
    seed, = _rows(root / "refine", "history.jsonl")
    assert seed["files"] == problem.initial_workspaces[0].files
    assert seed["primary_file"] == "entry.py"
    assert (root / "refine" / "best_workspace" / "data.bin").read_bytes() == b"\x00\xff"
    assert not offline


@pytest.mark.parametrize("later", [
    CurriculumPhaseSpec("refine", handoff_mode="top_k_archive"),
    CurriculumPhaseSpec("refine", handoff_mode="best_construction"),
    CurriculumPhaseSpec("refine", {"log_dir": "other"}),
    CurriculumPhaseSpec("refine", {"problem_name": "other"}),
    CurriculumPhaseSpec("refine", {"initial_program_validity_policy": "permissive_baseline"}),
    CurriculumPhaseSpec("refine", {"seed_idea_origins": ["simple_baseline", "researcher_hint"]}),
    CurriculumPhaseSpec("Curriculum_Manifest.json"),
])
def test_reject_unsupported_runner_plan_before_first_phase(tmp_path, offline, later):
    root = tmp_path / "curriculum"
    with pytest.raises(
        ValueError, match="only best_program|curriculum owns|collides|strict seed|only one seed"
    ):
        run_curriculum(_problem(tmp_path), [CurriculumPhaseSpec("one"), later], root)
    assert not root.exists()
    assert not offline


def test_refuse_existing_outputs_and_held_out_paths(tmp_path, offline):
    problem = _problem(tmp_path)
    previous = tmp_path / "curriculum_manifest.json"
    previous.write_text("unchanged", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        run_curriculum(problem, _phases(), tmp_path)
    assert previous.read_text(encoding="utf-8") == "unchanged"
    with pytest.raises(ValueError, match="held-out"):
        run_curriculum(problem, _phases(), problem.problem_dir / "held_out" / "runs")
    assert not offline
