from pathlib import Path
import traceback

import pytest

from libreevolve.problems.loader import Problem
from libreevolve.tools.import_openevolve import inspect_layout


@pytest.fixture
def layout(tmp_path):
    (tmp_path / "initial_program.py").write_text(
        "# EVOLVE-BLOCK-START\ndef solve():\n    return 1\n# EVOLVE-BLOCK-END\n"
    )
    (tmp_path / "evaluator.py").write_text("def evaluate(candidate_path):\n    return {}\n")
    (tmp_path / "config.yaml").write_text("iterations: 5\n")
    return tmp_path


def inspect(root, metrics=None):
    return inspect_layout(root, metrics={"score": "maximize"} if metrics is None else metrics)


def test_plan_and_inert_evaluator(layout):
    sentinel = layout / "sentinel"
    (layout / "evaluator.py").write_text(
        f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('executed')\n"
        "def evaluate(candidate_path):\n    return {}\n"
    )
    plan = inspect(layout)
    assert plan.seed == Path("initial_program.py")
    assert plan.evaluator == Path("evaluator.py")
    assert plan.config == Path("config.yaml")
    assert plan.expects_candidate_path is True
    assert plan.marker_action == "preserve"
    assert plan.metrics == (("score", "maximize"),)
    assert not sentinel.exists()


def test_no_argument_and_unmarked_seed(layout):
    (layout / "evaluator.py").write_text("def evaluate():\n    pass\n")
    (layout / "initial_program.py").write_text("x = 1\n")
    plan = inspect(layout, {"loss": "minimize"})
    assert not plan.expects_candidate_path
    assert plan.marker_action == "add"


@pytest.mark.parametrize("source", [
    "def evaluate(a, b): pass", "async def evaluate(a): pass",
    "def evaluate(*args): pass", "def evaluate(*, x): pass",
    "def evaluate(a=1): pass", "def evaluate(a): pass\ndef evaluate(): pass",
    "def other(): pass", "@decorator\ndef evaluate(a): pass",
])
def test_unsupported_entry_points(layout, source):
    (layout / "evaluator.py").write_text(source)
    with pytest.raises(ValueError):
        inspect(layout)


@pytest.mark.parametrize("seed", [
    "# EVOLVE-BLOCK-START\nx=1\n", "# EVOLVE-BLOCK-END\n",
    "# EVOLVE-BLOCK-START\n# EVOLVE-BLOCK-START\n# EVOLVE-BLOCK-END\n",
    "def broken(:\n pass\n",
])
def test_bad_seeds(layout, seed):
    (layout / "initial_program.py").write_text(seed)
    with pytest.raises(ValueError):
        inspect(layout)


def test_ambiguous_seed(layout):
    (layout / "initial_program_extra.py").write_text("x=1\n")
    with pytest.raises(ValueError):
        inspect(layout)


@pytest.mark.parametrize("config", ["x: 1\nx: 2\n", "x: &a 1\ny: *a\n", "!!python/object:builtins.object {}", "- one\n"])
def test_unsafe_yaml(layout, config):
    (layout / "config.yaml").write_text(config)
    with pytest.raises(ValueError):
        inspect(layout)


@pytest.mark.parametrize("metrics", [{}, {"score": "unknown"}])
def test_metrics_must_be_explicit(layout, metrics):
    with pytest.raises(ValueError):
        inspect(layout, metrics)


@pytest.mark.parametrize(
    "name",
    [
        "",
        "score with spaces",
        "score ",
        "score-rate",
        ".score",
        "score.",
        "quality..score",
        "a.b.c.d.e.f.g.h.i",
        "is_valid",
    ],
)
def test_invalid_metric_names_are_rejected(layout, name):
    before = {path.name: path.read_bytes() for path in layout.iterdir()}

    with pytest.raises(ValueError, match="metric"):
        inspect_layout(layout, metrics={name: "maximize"})

    assert {path.name: path.read_bytes() for path in layout.iterdir()} == before


def test_planned_metrics_keep_order_and_directions_in_problem(layout):
    expected = (
        ("runtime.Total_ms", "minimize"),
        ("accuracy", "maximize"),
        ("a.b.c.d.e.f.g.h", "maximize"),
    )
    plan = inspect_layout(layout, metrics=dict(expected))

    assert plan.metrics == expected
    problem = Problem(
        name="layout",
        task_description="Check planned metric declarations",
        metrics=[{"name": name, "direction": direction} for name, direction in plan.metrics],
        primary_metric=None,
        primary_bounds=(0.0, 1.0),
        validate_path=layout / plan.evaluator,
        initial_programs=[],
        problem_dir=layout,
    )

    assert tuple((metric["name"], metric["direction"]) for metric in problem.metrics) == expected
    assert problem.primary_metric == "runtime.Total_ms"


@pytest.mark.parametrize("name", ["initial_program.py", "config.yaml", "evaluator.py"])
def test_links_escaping_root(layout, tmp_path, name):
    outside = tmp_path.parent / (name + ".outside")
    outside.write_text((layout / name).read_text())
    (layout / name).unlink()
    (layout / name).symlink_to(outside)
    with pytest.raises(ValueError):
        inspect(layout)


def test_config_values_are_not_exposed(layout):
    (layout / "config.yaml").write_text("api_key: fictional-secret-value\n")
    assert "fictional-secret-value" not in repr(inspect(layout))


def test_rejected_inspection_does_not_modify_files(layout):
    (layout / "config.yaml").write_text("duplicate: 1\nduplicate: 2\n")
    before = {p.name: p.read_bytes() for p in layout.iterdir()}
    with pytest.raises(ValueError):
        inspect(layout)
    assert {p.name: p.read_bytes() for p in layout.iterdir()} == before


@pytest.mark.parametrize("source", [
    "def evaluate(a): pass\nif True:\n    def evaluate(): pass\n",
    "def evaluate(a): pass\nfrom somewhere import evaluate\n",
    "def evaluate(a): pass\nclass evaluate: pass\n",
])
def test_ambiguous_bindings(layout, source):
    (layout / "evaluator.py").write_text(source)
    with pytest.raises(ValueError):
        inspect(layout)


@pytest.mark.parametrize(("name", "source"), [
    ("initial_program.py", "return 1\n"),
    ("evaluator.py", "def evaluate(path):\n    break\n"),
])
def test_rejects_compile_errors(layout, name, source):
    (layout / name).write_text(source)
    with pytest.raises(ValueError, match="invalid Python"):
        inspect(layout)


@pytest.mark.parametrize("binding", [
    "match 0:\n    case evaluate: pass\n",
    "match [0]:\n    case [*evaluate]: pass\n",
    "match {}:\n    case {**evaluate}: pass\n",
    "try:\n    raise Exception()\nexcept Exception as evaluate:\n    pass\n",
])
def test_rejects_string_stored_bindings(layout, binding):
    (layout / "evaluator.py").write_text("def evaluate(path): pass\n" + binding)
    with pytest.raises(ValueError, match="ambiguous evaluate binding"):
        inspect(layout)


@pytest.mark.parametrize("config", [
    "api_key: secret-sentinel-one\napi_key: secret-sentinel-two\n",
    "number: !!int secret-sentinel\n",
])
def test_invalid_config_traceback_hides_values(layout, config):
    (layout / "config.yaml").write_text(config)
    with pytest.raises(ValueError, match="invalid config.yaml") as error:
        inspect(layout)
    assert "secret-sentinel" not in "".join(traceback.format_exception(error.value))
