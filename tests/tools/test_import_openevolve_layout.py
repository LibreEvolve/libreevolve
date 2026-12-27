from pathlib import Path

import pytest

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


@pytest.mark.parametrize("metrics", [{}, {"score": "unknown"}, {"is_valid": "maximize"}, {"": "maximize"}])
def test_metrics_must_be_explicit(layout, metrics):
    with pytest.raises(ValueError):
        inspect(layout, metrics)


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
