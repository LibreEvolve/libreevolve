"""Offline tests for the typed ProblemSpec schema and its loader enforcement.

All tasks here are fictional; nothing in this module makes a model request.
"""

from dataclasses import FrozenInstanceError
from pathlib import Path

from click.testing import CliRunner
import pytest
import yaml

from libreevolve.problems.loader import Problem, load_problem
from libreevolve.problems.problem_spec import (
    EvaluatorKind,
    EvaluatorSpec,
    ObjectiveSpec,
    ProblemSpec,
    StageMode,
    StageSpec,
)


def _objective(name="score", direction="maximize", bounds=(0.0, 1.0), **kw):
    return ObjectiveSpec(name, direction, bounds, **kw)


def _make_problem(root: Path, *, metrics=None, config=None, validate=True) -> Path:
    (root / "task_description.txt").write_text("A fictional scalar task", encoding="utf-8")
    (root / "metrics.yaml").write_text(
        yaml.safe_dump(
            {
                "metrics": metrics
                or [{"name": "score", "direction": "maximize", "bounds": [0.0, 1.0]}]
            }
        ),
        encoding="utf-8",
    )
    if validate:
        (root / "validate.py").write_text(
            "def evaluate(c):\n    return {'score': 1.0, 'is_valid': True}\n",
            encoding="utf-8",
        )
    if config is not None:
        (root / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    (root / "initial_programs").mkdir()
    (root / "initial_programs" / "seed.py").write_text("x = 1\n", encoding="utf-8")
    return root


# --- ObjectiveSpec ---------------------------------------------------------


def test_objective_spec_is_immutable_and_normalizes_bounds():
    objective = _objective("loss", "minimize", (0, 10), source="evaluator", weight=2)
    assert objective.bounds == (0.0, 10.0)
    assert isinstance(objective.bounds[0], float)
    assert objective.weight == 2.0
    with pytest.raises(FrozenInstanceError):
        objective.name = "changed"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"name": "bad name"},
        {"name": "is_valid"},
        {"name": 3},
        {"direction": "sideways"},
        {"direction": "MAXIMIZE"},
        {"bounds": (0.0, float("nan"))},
        {"bounds": (float("-inf"), 1.0)},
        {"bounds": (True, 1)},
        {"bounds": (0, 10**1000)},
        {"bounds": (1.0, 1.0)},
        {"bounds": (2.0, 1.0)},
        {"bounds": [0.0, 1.0]},
        {"bounds": (0.0, "1")},
        {"bounds": (0.0, 1.0, 2.0)},
        {"source": "held_out"},
        {"weight": -1.0},
        {"weight": float("inf")},
        {"weight": True},
    ],
)
def test_invalid_objective_is_rejected(kwargs):
    values = {"name": "score", "direction": "maximize", "bounds": (0.0, 1.0)}
    values.update(kwargs)
    with pytest.raises(ValueError):
        ObjectiveSpec(**values)


@pytest.mark.parametrize("constructor", ["direct", "mapping"])
@pytest.mark.parametrize("field", ["direction", "source"])
@pytest.mark.parametrize("value", [[], {}, ["maximize"], {"value": "evaluator"}, None, 1, "invalid"])
def test_objective_rejects_invalid_direction_and_source(constructor, field, value):
    values = {"name": "score", "direction": "maximize", "bounds": (0, 1), "source": "evaluator"}
    values[field] = value
    expected = (
        "objective 'score' direction must be 'maximize' or 'minimize'"
        if field == "direction"
        else "objective 'score' source must be 'evaluator' or 'final_fitness'"
    )
    with pytest.raises(ValueError) as exc:
        if constructor == "direct":
            ObjectiveSpec(**values)
        else:
            ObjectiveSpec.from_mapping(values)
    assert str(exc.value) == expected


@pytest.mark.parametrize("direction", ["maximize", "minimize"])
@pytest.mark.parametrize("source", ["evaluator", "final_fitness"])
def test_objective_accepts_declared_vocabulary(direction, source):
    values = {"name": "score", "direction": direction, "source": source, "bounds": (0, 1)}
    assert ObjectiveSpec(**values) == ObjectiveSpec.from_mapping(values)


def test_mapped_objective_copies_bounds_and_can_be_non_first_primary():
    bounds = [0, 10]
    objective = ObjectiveSpec.from_mapping({"name": "cost", "direction": "minimize", "bounds": bounds})
    bounds[:] = [100, 200]
    assert objective.bounds == (0.0, 10.0)
    assert objective.source == "evaluator"
    assert objective.weight == 1.0
    with pytest.raises(FrozenInstanceError):
        objective.bounds = (1, 2)
    spec = ProblemSpec("task", (_objective(), objective), "cost")
    assert spec.primary is objective
    assert ObjectiveSpec.from_mapping({"name": "default"}).direction == "maximize"
    assert ObjectiveSpec.from_mapping({"name": "default"}).bounds == (0.0, 1.0)


# --- StageSpec -------------------------------------------------------------


def test_stage_spec_from_mapping_defaults_to_external_validator():
    stage = StageSpec.from_mapping(0, {"name": "gate"})
    assert stage.mode is StageMode.EXTERNAL_VALIDATOR
    assert stage.needs_validate_script
    embedded = StageSpec.from_mapping(1, {"mode": "embedded_evaluate", "eval_inputs": {}})
    assert embedded.mode is StageMode.EMBEDDED_EVALUATE
    assert embedded.name is None
    assert not embedded.needs_validate_script


@pytest.mark.parametrize(
    "record,match",
    [
        ("not a mapping", "must be a mapping"),
        ({1: "x"}, "keys must be strings"),
        ({"mode": "candidate_runner"}, "language_runner is required"),
        ({"mode": "candidate_runner", "language_runner": ""}, "language_runner is required"),
        ({"mode": "candidate_runner", "language_runner": 7}, "language_runner is required"),
        ({"mode": "candidate_runner", "language_runner": "bad id"}, "manifest-safe identifier"),
        (
            {"mode": "candidate_runner", "language_runner": "py", "build_system": ""},
            "build_system must be a non-empty identifier",
        ),
        (
            {"mode": "candidate_runner", "language_runner": "py", "build_system": "a/b"},
            "manifest-safe identifier",
        ),
        (
            {"mode": "candidate_runner", "language_runner": "py", "eval_inputs": {}},
            "requires mode='embedded_evaluate'",
        ),
        ({"language_runner": "py"}, "require mode='candidate_runner'"),
        ({"mode": "embedded_evaluate", "build_system": "make"}, "require mode='candidate_runner'"),
        ({"mode": "oci_runner"}, "mode must be one of"),
        ({"mode": None}, "mode must be one of"),
        ({"name": "validate"}, "reserved"),
        ({"name": "bad name"}, "manifest-safe"),
        ({"name": 7}, "manifest-safe"),
        ({"mode": "embedded_evaluate", "validate_path": "v.py"}, "validate_path"),
        ({"eval_inputs": {"x": 1}}, "requires mode='embedded_evaluate'"),
    ],
)
def test_invalid_stage_definition_is_rejected(record, match):
    with pytest.raises(ValueError, match=match):
        StageSpec.from_mapping(0, record)


def test_stage_spec_from_mapping_accepts_candidate_runner_stage():
    stage = StageSpec.from_mapping(
        2,
        {
            "name": "run_c",
            "mode": "candidate_runner",
            "language_runner": "Expression",
            "build_system": "C_Compiler",
            "timeout_sec": 30,
        },
    )
    assert stage.mode is StageMode.CANDIDATE_RUNNER
    assert StageMode("candidate_runner") is StageMode.CANDIDATE_RUNNER
    # Ids are lower-cased like the normalized runner/build declarations.
    assert (stage.language_runner, stage.build_system) == ("expression", "c_compiler")
    # The built candidate is scored by the problem's validate.py.
    assert stage.needs_validate_script
    host_only = StageSpec.from_mapping(0, {"mode": "candidate_runner", "language_runner": "py"})
    assert host_only.build_system is None
    with pytest.raises(FrozenInstanceError):
        stage.language_runner = "other"  # type: ignore[misc]


def test_stage_spec_constructor_validates_runner_fields():
    with pytest.raises(ValueError, match="language_runner is required"):
        StageSpec(0, StageMode.CANDIDATE_RUNNER)
    with pytest.raises(ValueError, match="require mode='candidate_runner'"):
        StageSpec(0, StageMode.EXTERNAL_VALIDATOR, language_runner="py")
    with pytest.raises(ValueError, match="manifest-safe identifier"):
        StageSpec(0, StageMode.CANDIDATE_RUNNER, language_runner=["py"])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="manifest-safe identifier"):
        StageSpec(0, StageMode.CANDIDATE_RUNNER, language_runner="py", build_system="x y")


def test_stage_spec_rejects_untyped_mode_and_negative_index():
    with pytest.raises(ValueError):
        StageSpec(0, "external_validator")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        StageSpec(-1)


# --- EvaluatorSpec and ProblemSpec ----------------------------------------


def test_evaluator_spec_requires_consistent_script():
    assert EvaluatorSpec(EvaluatorKind.VALIDATE_SCRIPT).validate_script == "validate.py"
    with pytest.raises(ValueError):
        EvaluatorSpec(EvaluatorKind.VALIDATE_SCRIPT, None)
    with pytest.raises(ValueError):
        EvaluatorSpec(EvaluatorKind.EMBEDDED_ONLY, "validate.py")
    with pytest.raises(ValueError):
        EvaluatorSpec("validate_script")  # type: ignore[arg-type]


def test_problem_spec_positive_multi_objective():
    spec = ProblemSpec(
        "A fictional task",
        (_objective("score"), _objective("cost", "minimize", (0.0, 5.0), weight=0.5)),
        "score",
        stages=(StageSpec(0, name="quick"), StageSpec(1, StageMode.EXTERNAL_VALIDATOR)),
    )
    assert spec.primary.name == "score"
    assert spec.objective("cost").direction == "minimize"
    assert spec.evaluator.kind is EvaluatorKind.VALIDATE_SCRIPT
    with pytest.raises(KeyError):
        spec.objective("missing")
    with pytest.raises(FrozenInstanceError):
        spec.task = "changed"


def test_embedded_only_problem_spec_requires_all_embedded_stages():
    embedded = EvaluatorSpec(EvaluatorKind.EMBEDDED_ONLY, None)
    ok = ProblemSpec(
        "task", (_objective(),), "score", embedded,
        (StageSpec(0, StageMode.EMBEDDED_EVALUATE),),
    )
    assert ok.evaluator.validate_script is None
    with pytest.raises(ValueError, match="at least one embedded_evaluate"):
        ProblemSpec("task", (_objective(),), "score", embedded, ())
    with pytest.raises(ValueError, match=r"eval_stages\[1\] uses external_validator"):
        ProblemSpec(
            "task", (_objective(),), "score", embedded,
            (StageSpec(0, StageMode.EMBEDDED_EVALUATE), StageSpec(1)),
        )


def test_problem_spec_lists_candidate_runner_stages_and_refuses_embedded_only():
    runner = StageSpec(1, StageMode.CANDIDATE_RUNNER, name="run", language_runner="py")
    spec = ProblemSpec("task", (_objective(),), "score", stages=(StageSpec(0), runner))
    assert spec.candidate_runner_stages == (runner,)
    embedded = EvaluatorSpec(EvaluatorKind.EMBEDDED_ONLY, None)
    with pytest.raises(ValueError, match=r"eval_stages\[1\] uses candidate_runner"):
        ProblemSpec(
            "task", (_objective(),), "score", embedded,
            (StageSpec(0, StageMode.EMBEDDED_EVALUATE), runner),
        )


@pytest.mark.parametrize(
    "task,objectives,primary,stages",
    [
        (" ", (_objective(),), "score", ()),
        ("task", (), "score", ()),
        ("task", [_objective()], "score", ()),
        ("task", ("score",), "score", ()),
        ("task", (_objective(), _objective()), "score", ()),
        ("task", (_objective(),), "missing", ()),
        ("task", (_objective(source="final_fitness"),), "score", ()),
        ("task", (_objective(),), "score", [StageSpec(0)]),
        ("task", (_objective(),), "score", (StageSpec(1),)),
        ("task", (_objective(),), "score", (StageSpec(0, name="a"), StageSpec(1, name="a"))),
        ("task", (_objective(),), "score", ({"mode": "external_validator"},)),
    ],
)
def test_invalid_problem_spec_is_rejected(task, objectives, primary, stages):
    with pytest.raises(ValueError):
        ProblemSpec(task, objectives, primary, stages=stages)


# --- loader enforcement ----------------------------------------------------


def test_load_problem_attaches_matching_spec(tmp_path):
    d = _make_problem(
        tmp_path,
        metrics=[
            {"name": "score", "direction": "maximize", "bounds": [0, 2]},
            {"name": "cost", "direction": "minimize", "primary": False, "weight": 0},
        ],
        config={"eval_stages": [{"name": "gate"}]},
    )
    problem = load_problem(d)
    assert isinstance(problem.spec, ProblemSpec)
    assert problem.spec.task == problem.task_description
    assert problem.spec.primary_objective == problem.primary_metric == "score"
    assert problem.spec.primary.bounds == problem.primary_bounds == (0.0, 2.0)
    assert [o.name for o in problem.spec.objectives] == ["score", "cost"]
    assert problem.spec.objective("cost").weight == 0.0
    assert problem.spec.stages == (StageSpec(0, StageMode.EXTERNAL_VALIDATOR, "gate"),)
    assert problem.spec.evaluator.kind is EvaluatorKind.VALIDATE_SCRIPT


def test_load_problem_builds_embedded_only_spec_without_validate_py(tmp_path):
    d = _make_problem(
        tmp_path,
        validate=False,
        config={"eval_stages": [{"mode": "embedded_evaluate", "eval_inputs": {"x": 1}}]},
    )
    spec = load_problem(d).spec
    assert spec is not None
    assert spec.evaluator == EvaluatorSpec(EvaluatorKind.EMBEDDED_ONLY, None)
    assert spec.stages[0].mode is StageMode.EMBEDDED_EVALUATE


def test_load_problem_requires_evaluator(tmp_path):
    d = _make_problem(tmp_path, validate=False)
    with pytest.raises(FileNotFoundError, match="validate.py"):
        load_problem(d)


@pytest.mark.parametrize(
    "stages,match",
    [
        ([{"mode": "candidate_runner"}], r"eval_stages\[0\]\.language_runner is required"),
        ([{"mode": "remote_runner"}], r"eval_stages\[0\]\.mode must be one of"),
        ([{"name": "gate", "build_system": "make"}], "require mode='candidate_runner'"),
        ([{"name": "syntax"}], "reserved"),
        ([{"name": "a"}, {"name": "a"}], "stage names must be unique"),
        ([{"eval_inputs": {"x": 1}}], "requires mode='embedded_evaluate'"),
        (["not-a-mapping"], "must be a mapping"),
        ({"name": "gate"}, "eval_stages must be a list"),
    ],
)
def test_load_problem_rejects_invalid_stage_definitions(tmp_path, stages, match):
    d = _make_problem(tmp_path, config={"eval_stages": stages})
    with pytest.raises(ValueError, match=match):
        load_problem(d)


def test_problem_rejects_spec_that_disagrees_with_metrics(tmp_path):
    problem = load_problem(_make_problem(tmp_path))
    mismatched = ProblemSpec(
        problem.task_description, (_objective("score", "minimize"),), "score"
    )
    with pytest.raises(ValueError, match="objectives must match"):
        Problem(
            name=problem.name,
            task_description=problem.task_description,
            metrics=[dict(m) for m in problem.metrics],
            primary_metric=problem.primary_metric,
            primary_bounds=problem.primary_bounds,
            validate_path=problem.validate_path,
            initial_programs=problem.initial_programs,
            problem_dir=problem.problem_dir,
            spec=mismatched,
        )


def test_cli_run_fails_on_invalid_spec_before_any_llm_preflight(tmp_path, monkeypatch):
    from libreevolve import cli

    def _unexpected(*args, **kwargs):
        raise AssertionError("LLM preflight must not run for an invalid problem spec")

    monkeypatch.setattr(cli, "_preflight_llm_backends_if_needed", _unexpected)
    monkeypatch.setattr(cli, "evolve", _unexpected, raising=False)
    d = _make_problem(tmp_path, config={"eval_stages": [{"mode": "candidate_runner"}]})
    result = CliRunner().invoke(cli.cli, ["run", str(d)])
    assert result.exit_code != 0
    assert "invalid problem spec" in result.output
    assert "AssertionError" not in repr(result.exception)
