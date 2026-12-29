"""Offline, hand-counted checks for the fixed AST projection."""

import dataclasses
import json
import math
import os
import subprocess
import sys

import pytest

from libreevolve.core.config import Config, ConfigError
from libreevolve.core.database import ProgramDatabase
from libreevolve.core.evolve_resume import evolve_run_fingerprint
from libreevolve.population.descriptors import AST_STRUCTURAL_AXES, ast_structural_descriptor
from libreevolve.population.islands import IslandModel
from libreevolve.population.map_elites import MAPElites
from libreevolve.population.program import Program


def test_empty_and_hand_counted_programs():
    assert ast_structural_descriptor("") == {
        "nesting": 0.0, "branches": 0.0, "loops": 0.0,
        "comprehensions": 0.0, "recursion": 0.0, "vocabulary": 0.0,
    }
    source = """\
def f(x):
    if x:
        for y in x:
            while y:
                f(y)
    return [z for z in x if z]
"""
    assert ast_structural_descriptor(source) == {
        "nesting": 3 / 8,
        "branches": 1 / 16,
        "loops": 2 / 16,
        "comprehensions": 1 / 8,
        "recursion": 1 / 8,
        # Identifiers f, x, y, z (argument x is already a name).
        "vocabulary": 4 / 64,
    }


def test_nested_scopes_and_direct_calls():
    source = """\
def outer():
    outer()
    def inner():
        outer()
        inner()
    def outer():
        outer()
    (lambda: outer())()
    class C:
        outer()
        def method(self):
            method()
            self.method()
"""
    assert ast_structural_descriptor(source)["recursion"] == 4 / 8


def test_comments_and_literals_do_not_become_code():
    assert ast_structural_descriptor('s = "if x: f()"\n# while y: f()\n') == (
        ast_structural_descriptor('s = "if x: f()"\n')
    )
    values = ast_structural_descriptor('s = "if x: f()"\n')
    assert values["branches"] == values["loops"] == values["recursion"] == 0
    assert values["vocabulary"] == 2 / 64


def test_operators_literals_and_arguments_are_distinct_vocabulary():
    # x, y, the literal 1, Add and Gt; repetitions do not add vocabulary.
    values = ast_structural_descriptor("def f(x, y):\n return x + y + 1 > 1\n")
    assert values["vocabulary"] == 6 / 64  # also function name f


def test_all_control_forms_and_saturation():
    source = """\
async def f(xs):
    async for x in xs:
        if x:
            pass
    while xs:
        pass
    return {x: x async for x in xs if x}, (x for x in xs)
"""
    result = ast_structural_descriptor(source)
    assert result["nesting"] == 2 / 8
    assert result["branches"] == 1 / 16
    assert result["loops"] == 2 / 16
    assert result["comprehensions"] == 2 / 8
    large = ast_structural_descriptor("\n".join(f"if x{i}: pass" for i in range(100)))
    assert large["branches"] == large["vocabulary"] == 1.0
    assert all(math.isfinite(v) and 0 <= v <= 1 for v in large.values())


def test_stability_across_other_inputs_and_hash_seeds():
    source = "def f(x):\n return f(x - 1) if x else 0\n"
    before = ast_structural_descriptor(source)
    ast_structural_descriptor("for a in b:\n print(a)\n")
    assert ast_structural_descriptor(source) == before
    script = ("import json; from libreevolve.population.descriptors import "
              "ast_structural_descriptor; print(json.dumps(ast_structural_descriptor(%r)))" % source)
    for seed in ("1", "78"):
        output = subprocess.check_output(
            [sys.executable, "-c", script], env={**os.environ, "PYTHONHASHSEED": seed}, text=True
        )
        assert json.loads(output) == before


def test_invalid_source_raises_syntax_error():
    with pytest.raises(SyntaxError):
        ast_structural_descriptor("def broken(:\n")


@pytest.mark.parametrize("source", [
    "return 1",
    "break",
    "continue",
    "def f(x, x): pass",
    "def f():\n    nonlocal missing\n",
    "await f()",
    "def f():\n    global x\n    x: int\n",
])
def test_contextual_syntax_errors_are_rejected(source):
    with pytest.raises(SyntaxError):
        ast_structural_descriptor(source)


def test_validation_does_not_execute_source():
    assert ast_structural_descriptor('raise RuntimeError("executed")')["vocabulary"] > 0


def test_headers_use_outer_scope_and_lambdas_interrupt_it():
    source = """\
def outer():
    @outer()
    def inner(x=outer()):
        return inner()
    return (lambda x=outer(): outer())
"""
    # Three calls in outer's headers/defaults, one in inner's body.
    assert ast_structural_descriptor(source)["recursion"] == 4 / 8


def test_match_conditional_expression_and_exception_handler():
    source = """\
try:
    match value:
        case 1:
            x = 1 if value else 0
except ValueError:
    pass
"""
    values = ast_structural_descriptor(source)
    assert values["branches"] == 3 / 16
    assert values["nesting"] == 2 / 8


def test_long_flat_expression_does_not_exhaust_visitor_stack():
    source = "+".join(["x"] * 400)
    compile(source, "<sum>", "exec")
    assert ast_structural_descriptor(source) == {
        "nesting": 0.0, "branches": 0.0, "loops": 0.0,
        "comprehensions": 0.0, "recursion": 0.0, "vocabulary": 2 / 64,
    }


def test_large_integer_literals_and_equal_values_in_different_bases():
    source = "0x" + "f" * 3600
    compile(source, "<hex>", "exec")
    assert ast_structural_descriptor(source)["vocabulary"] == 1 / 64
    # Equal integers share one token; bool remains a distinct literal type.
    assert ast_structural_descriptor("15; 0xf; 0b1111; True; 1")['vocabulary'] == 3 / 64


def test_deep_expression_keeps_scope_and_control_depth():
    expression = "+".join(["x"] * 400 + ["f()"])
    source = f"async def f(x):\n    if x:\n        return {expression}\n"
    result = ast_structural_descriptor(source)
    assert result == {
        "nesting": 1 / 8, "branches": 1 / 16, "loops": 0.0,
        "comprehensions": 0.0, "recursion": 1 / 8, "vocabulary": 3 / 64,
    }


def _program(source: str, fitness: float = 0.5) -> Program:
    return Program(code=source, fitness=fitness, evaluation={"is_valid": True})


def test_configured_islands_use_fixed_ast_coordinates_without_drift(monkeypatch):
    config = Config(n_islands=1, map_elites_bins=64, map_elites_descriptor_mode="ast_structural")
    config.validate()
    model = IslandModel(config)
    archive = model.islands[0]
    assert archive.insertion_order_independent and archive.fixed_descriptor_model
    monkeypatch.setattr(MAPElites, "_raw_diversity", lambda *_: pytest.fail("unexpected TF-IDF"))
    source = "def f(x):\n    if x:\n        return [f(y) for y in x]\n"
    first = model.add(_program(source))
    assert first["descriptors"] == {
        "ast_control_flow": 5 / 64,
        "ast_recursion_comprehensions": 1 / 8,
        "ast_vocabulary": 3 / 64,
    }
    assert first["cell"] == [5, 8, 3]
    for other in ("pass", "while x: pass", "\n".join(f"if x{i}: pass" for i in range(100))):
        event = model.add(_program(other))
        assert event["entered_cell"]
        assert all(math.isfinite(v) and 0 <= v <= 1 for v in event["descriptors"].values())
        assert tuple(event["cell"]) == archive.cell_for_descriptor_values(event["descriptors"])
    later = model.add(_program(source, fitness=0.9))
    assert later["cell_replaced"]
    fresh = IslandModel(config).add(_program(source, fitness=0.1))
    for key in ("cell", "descriptors"):
        assert first[key] == later[key] == fresh[key]


def test_ast_snapshot_is_fixed_and_restorable():
    config = Config(map_elites_descriptor_mode="ast_structural")
    archive = IslandModel(config).islands[0]
    program = _program("def f(x): return f(x) if x else 0")
    before = archive.state_snapshot()["descriptor_model"]
    event = archive.add(program)
    snapshot = archive.state_snapshot()
    assert snapshot["descriptor_model"] == before
    assert before["dynamic_diversity_reference"] is False
    assert before["diversity_reference_program_ids"] == []
    restored = IslandModel(config).islands[0]
    restored.restore_state_snapshot(snapshot, {program.id: program})
    assert restored.state_snapshot() == snapshot
    assert restored.add(_program(program.code))["descriptors"] == event["descriptors"]
    with pytest.raises(ValueError, match="descriptor_axes"):
        MAPElites().restore_state_snapshot(snapshot, {program.id: program})
    snapshot["descriptor_model"]["dynamic_diversity_reference"] = True
    with pytest.raises(ValueError, match="dynamic_diversity_reference"):
        restored.restore_state_snapshot(snapshot, {program.id: program})


def test_ast_restore_rejects_misplaced_cell_before_changing_state():
    archive = MAPElites(bins=64, descriptor_axes=AST_STRUCTURAL_AXES)
    winner = _program("pass", 0.9)
    assert archive.add(winner)["cell"] == [0, 0, 0]
    snapshot = archive.state_snapshot()
    programs = {winner.id: winner}
    target = MAPElites(bins=64, descriptor_axes=AST_STRUCTURAL_AXES)
    target.restore_state_snapshot(snapshot, programs)
    assert target.state_snapshot() == snapshot

    target.add(_program("if x: pass"))
    before = target.state_snapshot()
    snapshot["cells"][0]["cell"] = [0, 0, 1]
    with pytest.raises(ValueError, match="conflicting AST cell"):
        target.restore_state_snapshot(snapshot, programs)
    assert target.state_snapshot() == before
    assert not target.add(_program("pass", 0.1))["entered_cell"]
    assert target.cell_front((0, 0, 0)) == [winner]


@pytest.mark.parametrize("damage", ["metric", "front"])
def test_ast_restore_checks_cached_cell_in_secondary_archives(damage):
    archive = MAPElites(
        bins=64, descriptor_axes=AST_STRUCTURAL_AXES,
        metric_order=["score"], archive_replacement_policy="pareto_front",
    )
    programs = {}
    for source in ("pass", "x"):
        program = _program(source)
        program.metadata["normalized_metrics"] = {"score": 0.5}
        programs[program.id] = program
        archive.add(program)
    snapshot = archive.state_snapshot()
    archive.restore_state_snapshot(snapshot, programs)
    assert archive.state_snapshot() == snapshot
    before = archive.state_snapshot()
    if damage == "metric":
        snapshot["metric_cell_archives"][0]["cells"][0]["cell"] = [0, 0, 2]
    else:
        first, second = snapshot["cell_pareto_fronts"]
        first["members"].append(second["members"][0])
    with pytest.raises(ValueError, match="conflicting AST cell"):
        archive.restore_state_snapshot(snapshot, programs)
    assert archive.state_snapshot() == before


@pytest.mark.parametrize("damage", ["omitted", "empty_vector"])
def test_ast_restore_requires_descriptors_for_elite_only_programs(damage):
    config = Config(n_islands=1, map_elites_descriptor_mode="ast_structural")
    model = IslandModel(config)
    winner, other = _program("pass", 0.9), _program("pass", 0.1)
    assert model.add(winner)["entered_cell"]
    event = model.add(other)
    assert event["entered_elite"] and not event["entered_cell"]
    snapshot = model.state_snapshot()
    archive = snapshot["archive_contents"]["islands"][0]["archive"]
    if damage == "omitted":
        del archive["elite_descriptor_records"]
    else:
        archive["elite_descriptor_records"][1]["descriptors"] = {}
    with pytest.raises(ValueError, match="elite_descriptor_records"):
        IslandModel(config).restore_archive_state(snapshot, {p.id: p for p in (winner, other)})


def test_ast_restore_rejects_conflicting_elite_vector_before_changing_state():
    config = Config(n_islands=1, map_elites_bins=64, map_elites_descriptor_mode="ast_structural")
    model = IslandModel(config)
    first, second, outlier = _program("pass", 0.9), _program("pass", 0.8), _program("x", 0.5)
    programs = {p.id: p for p in (first, second, outlier)}
    for program in programs.values():
        model.add(program)
    assert model.sample("novelty") is outlier
    snapshot = model.state_snapshot()
    restored = IslandModel(config)
    restored.restore_archive_state(snapshot, programs)
    assert restored.state_snapshot() == snapshot
    assert restored.sample("novelty") is outlier

    archive = snapshot["archive_contents"]["islands"][0]["archive"]
    cell = archive["cells"][0]
    elite = archive["elite_descriptor_records"][0]
    assert cell["program_id"] == elite["program_id"] == first.id
    assert cell["cell"] == [0, 0, 0]
    assert cell["descriptors"]["ast_vocabulary"] == elite["descriptors"]["ast_vocabulary"] == 0
    elite["descriptors"]["ast_vocabulary"] = 1.0
    target = IslandModel(config)
    before = target.state_snapshot()
    with pytest.raises(ValueError, match="conflicting AST descriptors"):
        target.restore_archive_state(snapshot, programs)
    assert target.state_snapshot() == before


def test_ast_restore_rejects_conflicting_migrated_elite_before_changing_state():
    config = Config(
        n_islands=3, migration_topology="ring", migration_ratio=1.0,
        elite_archive_size=10, map_elites_bins=64, map_elites_descriptor_mode="ast_structural",
    )
    model = IslandModel(config)
    winner, outlier, migrant = _program("pass", 0.9), _program("x", 0.5), _program("pass", 0.8)
    programs = {p.id: p for p in (winner, outlier, migrant)}
    for program in programs.values():
        model.add(program)
    model.migrate()
    snapshot = model.state_snapshot()
    restored = IslandModel(config)
    restored.restore_archive_state(snapshot, programs)
    assert restored.sample("novelty") is outlier

    islands = snapshot["archive_contents"]["islands"]
    origin = islands[2]["archive"]
    destination = islands[0]["archive"]
    cell = next(c for c in origin["cells"] if c["program_id"] == migrant.id)
    elite = next(e for e in destination["elite_descriptor_records"] if e["program_id"] == migrant.id)
    assert all(c["program_id"] != migrant.id for c in destination["cells"])
    assert cell["descriptors"]["ast_vocabulary"] == elite["descriptors"]["ast_vocabulary"] == 0
    elite["descriptors"]["ast_vocabulary"] = 1.0

    target = IslandModel(config)
    target.add(_program("sentinel"))
    before = target.state_snapshot()
    with pytest.raises(ValueError, match="conflicting AST descriptors"):
        target.restore_archive_state(snapshot, programs)
    assert target.state_snapshot() == before


def test_ast_novelty_ties_preserve_archive_order_after_restore():
    config = Config(n_islands=1, map_elites_bins=64, map_elites_descriptor_mode="ast_structural")
    model = IslandModel(config)
    first, second = _program("x"), _program("pass")
    programs = {p.id: p for p in (first, second)}
    for program in programs.values():
        assert model.add(program)["entered_cell"]
    restored = IslandModel(config)
    restored.restore_archive_state(model.state_snapshot(), programs)
    for archive in (model, restored):
        assert archive.sample("novelty") is first
        for strategy in ("novelty", "mixed"):
            assert archive.sample_diverse(2, strategy=strategy) == [first, second]


def test_ast_admission_uses_current_primary_file_not_cached_code():
    archive = IslandModel(Config(map_elites_descriptor_mode="ast_structural")).islands[0]
    program = _program("pass")
    program.files[program.primary_file] = "def broken(:"
    before = archive.state_snapshot()
    assert archive.add(program)["reason"] == "missing_fixed_descriptor"
    assert archive.state_snapshot() == before
    program.files[program.primary_file] = "x"
    assert archive.add(program)["descriptors"]["ast_vocabulary"] == 1 / 64


def test_unparseable_primary_source_is_not_binned_or_executed():
    archive = IslandModel(Config(map_elites_descriptor_mode="ast_structural")).islands[0]
    before = archive.state_snapshot()
    event = archive.add(_program("def broken(:"))
    assert event["reason"] == "missing_fixed_descriptor"
    assert event["cell"] is None and not event["admitted"]
    assert archive.state_snapshot() == before
    assert archive.add(_program("raise RuntimeError('not executed')"))["entered_cell"]


def test_default_descriptor_mode_and_config_conflicts():
    default = IslandModel(Config()).islands[0]
    assert default.state_snapshot() == MAPElites().state_snapshot()
    assert list(default.add(_program("x = 1"))["descriptors"]) == [
        "performance", "complexity", "diversity"
    ]
    with pytest.raises(ConfigError, match="map_elites_descriptor_mode"):
        Config(map_elites_descriptor_mode="unknown")
    with pytest.raises(ConfigError, match="map_elites_descriptor_axes"):
        Config(
            map_elites_descriptor_mode="ast_structural",
            map_elites_descriptor_axes=["performance", "complexity", "metric:score"],
        )


def test_resume_fingerprint_keeps_legacy_default_but_binds_ast_mode_and_axes():
    def fingerprint(config):
        return evolve_run_fingerprint(
            config, seed_workspace_sha256=["a" * 64], evaluation_cache_contract_sha256="b" * 64
        )

    default = Config()
    names = [f.name for f in dataclasses.fields(default) if f.name != "map_elites_descriptor_mode"]
    legacy = dataclasses.make_dataclass("LegacyConfig", names)

    def without_mode(config):
        return legacy(**{name: getattr(config, name) for name in names})

    assert fingerprint(default) == fingerprint(without_mode(default))
    custom = Config(map_elites_descriptor_axes=["performance", "complexity", "metric:score"])
    assert fingerprint(custom) == fingerprint(without_mode(custom)) != fingerprint(default)
    structural = Config(map_elites_descriptor_mode="ast_structural")
    assert fingerprint(structural) != fingerprint(without_mode(structural))
    assert fingerprint(structural) != fingerprint(default)
    # Both opt-ins must remain part of the identity when used together.
    selected = Config(resurface_feedback_name="clarity")
    both = Config(map_elites_descriptor_mode="ast_structural", resurface_feedback_name="clarity")
    assert fingerprint(selected) != fingerprint(default)
    assert fingerprint(both) != fingerprint(selected)
    assert fingerprint(both) != fingerprint(structural)


def _database(tmp_path, mode):
    config = Config(
        log_dir=str(tmp_path), problem_name=mode, n_islands=2, map_elites_bins=64,
        map_elites_descriptor_mode=mode,
    )
    schema = {
        "metrics": [
            {"name": "score", "direction": "maximize", "primary": True, "bounds": [0.0, 1.0]}
        ],
        "primary_metric": "score",
        "primary_bounds": [0.0, 1.0],
        "metric_count": 1,
    }
    return ProgramDatabase(config, objective_schema=schema)


def test_manifest_records_resolved_ast_preset_only_when_enabled(tmp_path):
    def saved_config(mode):
        _database(tmp_path, mode)
        path = tmp_path / mode / "manifest.json"
        return json.loads(path.read_text(encoding="utf-8"))["config"]

    assert "map_elites_descriptor_mode" not in saved_config("default")
    saved = saved_config("ast_structural")
    assert saved["map_elites_descriptor_mode"] == "ast_structural"
    assert saved["map_elites_descriptor_axes"] == list(AST_STRUCTURAL_AXES)
    Config(
        map_elites_descriptor_mode=saved["map_elites_descriptor_mode"],
        map_elites_descriptor_axes=saved["map_elites_descriptor_axes"],
    )


def test_ast_novelty_ranks_eligible_neighbors_and_records_distances(tmp_path):
    db = _database(tmp_path, "ast_structural")
    # Only vocabulary varies: 0, 1/64 and 1. The outlier has the worst fitness.
    best = _program("pass", 0.9)
    near = _program("x", 0.8)
    outlier = _program("\n".join(f"x{i}" for i in range(64)), 0.1)
    for program in (best, near, outlier):
        assert db.admit(program)["entered_cell"]
    before = db.archive_state_snapshot()
    assert db.sample("novelty").id == outlier.id
    decision = db.last_sampling_decision()
    assert {row["program_id"]: row["novelty_descriptor"] for row in decision["candidates"]} == {
        best.id: 65 / 128, near.id: 0.5, outlier.id: 127 / 128,
    }
    for strategy in ("novelty", "mixed"):
        assert db.sample_diverse(1, strategy=strategy)[0].id == outlier.id
        # With just two neighbors remaining their scores tie; fitness breaks the tie.
        assert db.sample_diverse(1, {near.id}, strategy=strategy)[0].id == best.id
    assert db.archive_state_snapshot() == before
