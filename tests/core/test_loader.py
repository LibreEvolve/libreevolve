import base64
import copy
import tempfile
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import pytest, yaml
from libreevolve.core.yaml_utils import safe_load_unique
from libreevolve.problems.loader import (
    load_problem,
    Problem,
    ProblemLoadError,
    ProblemLoadReason,
)

def _make(tmp):
    d = Path(tmp)
    (d / "task_description.txt").write_text("test task")
    (d / "metrics.yaml").write_text(yaml.dump({"metrics": [
        {"name": "score", "direction": "maximize", "primary": True, "bounds": [0.0, 1.0]}]}))
    (d / "validate.py").write_text("def evaluate(c): return {'score': 1.0, 'is_valid': True}")
    (d / "initial_programs").mkdir()
    (d / "initial_programs" / "seed.py").write_text("x = 1")
    return d


def _symlink_or_skip(link: Path, target: Path, *, target_is_directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")


def _junction_or_skip(link: Path, target: Path) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows junctions are only available on Windows")
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.skip(f"junction creation is unavailable: {result.stderr or result.stdout}")


def test_safe_load_unique_rejects_bare_yaml_alias():
    with pytest.raises(
        yaml.constructor.ConstructorError,
        match="YAML aliases are not supported",
    ):
        safe_load_unique("*missing_anchor\n")


def test_returns_problem():
    with tempfile.TemporaryDirectory() as t:
        assert isinstance(load_problem(_make(t)), Problem)

def test_reads_task_description():
    with tempfile.TemporaryDirectory() as t:
        assert load_problem(_make(t)).task_description == "test task"


def test_preserves_task_description_text_after_non_empty_validation():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        text = "  indented objective\n\nKeep this trailing blank line.\n\n"
        (d / "task_description.txt").write_text(text, encoding="utf-8")
        assert load_problem(d).task_description == text


def test_rejects_empty_task_description():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "task_description.txt").write_text("  \n\t")
        with pytest.raises(ValueError, match="non-empty task description"):
            load_problem(d)


def test_rejects_missing_task_description():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "task_description.txt").unlink()
        with pytest.raises(FileNotFoundError, match="task_description"):
            load_problem(d)


def test_rejects_task_description_directory_with_path():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "task_description.txt").unlink()
        (d / "task_description.txt").mkdir()
        with pytest.raises(ValueError, match=r"task_description\.txt.*regular file"):
            load_problem(d)


def test_rejects_invalid_task_description_encoding_with_path():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        path = d / "task_description.txt"
        path.write_bytes(b"task \xff\n")
        with pytest.raises(ValueError, match=r"task_description\.txt.*valid UTF-8"):
            load_problem(d)


def test_rejects_unreadable_task_description_with_redacted_diagnostic(monkeypatch):
    token = "sk-proj_taskreadsecret1234567890"
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        task_path = d / "task_description.txt"
        original_read_text = Path.read_text

        def fake_read_text(path, *args, **kwargs):
            if path == task_path:
                raise PermissionError(f"cannot read api_key={token}")
            return original_read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", fake_read_text)

        with pytest.raises(ValueError, match=r"task_description\.txt.*could not be read") as exc_info:
            load_problem(d)

        message = str(exc_info.value)
        assert token not in message
        assert "[REDACTED]" in message


def test_reads_primary_metric():
    with tempfile.TemporaryDirectory() as t:
        assert load_problem(_make(t)).primary_metric == "score"

def test_reads_seeds():
    with tempfile.TemporaryDirectory() as t:
        p = load_problem(_make(t))
        assert len(p.initial_programs) == 1 and "x = 1" in p.initial_programs[0]
        assert p.initial_workspaces[0].primary_file == "seed.py"
        assert p.initial_workspace_sources == [
            {
                "seed_index": 0,
                "seed_source_path": "initial_programs/seed.py",
                "seed_source_kind": "file",
                "primary_file": "seed.py",
                "file_count": 1,
                "files": ["seed.py"],
            }
        ]


def test_allows_missing_validate_py_for_embedded_only_problem_config():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "validate.py").unlink()
        (d / "config.yaml").write_text(
            "eval_stages:\n"
            "  - name: candidate_eval\n"
            "    mode: embedded_evaluate\n"
            "    eval_inputs:\n"
            "      score: 0.5\n",
            encoding="utf-8",
        )

        p = load_problem(d)

        assert p.validate_path == d / "validate.py"
        assert not p.validate_path.exists()
        assert len(p.initial_programs) == 1


def test_requires_validate_py_when_problem_config_has_external_stage():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "validate.py").unlink()
        (d / "config.yaml").write_text(
            "eval_stages:\n"
            "  - name: external_gate\n",
            encoding="utf-8",
        )

        with pytest.raises(FileNotFoundError, match="validate.py"):
            load_problem(d)


def test_rejects_secret_like_top_level_seed_file_path_without_leak():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        seed_root = d / "initial_programs"
        (seed_root / "seed.py").unlink()
        secret_name = "api_key=sk-proj_seedpathsecret1234567890.py"  # pragma: allowlist secret
        (seed_root / secret_name).write_text("x = 1\n", encoding="utf-8")

        # The load-time preflight rejects the path before any seed is read.
        with pytest.raises(ProblemLoadError) as excinfo:
            load_problem(d)

        assert excinfo.value.reason is ProblemLoadReason.NONCANONICAL_SEED_PATH
        assert "sk-proj_seedpathsecret" not in str(excinfo.value)
        assert "sk-proj_seedpathsecret" not in repr(excinfo.value)


def test_raises_on_missing_dir():
    with pytest.raises(FileNotFoundError):
        load_problem("/nonexistent/problem")


def test_rejects_symlinked_problem_root(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    _make(target)
    link = tmp_path / "linked_problem"
    _symlink_or_skip(link, target, target_is_directory=True)

    with pytest.raises(ValueError, match="Problem directory links are not supported"):
        load_problem(link)


def test_rejects_junction_problem_root(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    _make(target)
    link = tmp_path / "linked_problem"
    _junction_or_skip(link, target)

    with pytest.raises(ValueError, match="Problem directory links are not supported"):
        load_problem(link)


def test_allows_problem_path_under_non_windows_linked_ancestor(tmp_path):
    if os.name == "nt":
        pytest.skip("Windows linked ancestors are rejected")
    target_root = tmp_path / "target_root"
    problem = target_root / "problem"
    problem.mkdir(parents=True)
    _make(problem)
    linked_parent = tmp_path / "linked_parent"
    _symlink_or_skip(linked_parent, target_root, target_is_directory=True)

    assert load_problem(linked_parent / "problem").name == "problem"


def test_rejects_windows_junction_problem_ancestor(tmp_path):
    if os.name != "nt":
        pytest.skip("Windows junction test")
    target_root = tmp_path / "target_root"
    problem = target_root / "problem"
    problem.mkdir(parents=True)
    _make(problem)
    junction_parent = tmp_path / "junction_parent"
    _junction_or_skip(junction_parent, target_root)

    try:
        with pytest.raises(ValueError, match="Problem directory links are not supported"):
            load_problem(junction_parent / "problem")
    finally:
        if junction_parent.exists():
            junction_parent.rmdir()


def test_raises_on_no_seeds():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        for f in (d / "initial_programs").glob("*.py"): f.unlink()
        with pytest.raises(ValueError, match="No seed programs"):
            load_problem(d)


@pytest.mark.parametrize("filename", ["task_description.txt", "metrics.yaml", "validate.py"])
def test_rejects_symlinked_required_problem_files(tmp_path, filename):
    d = _make(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / filename
    target.write_text((d / filename).read_text(encoding="utf-8"), encoding="utf-8")
    (d / filename).unlink()
    _symlink_or_skip(d / filename, target)

    escaped = filename.replace(".", r"\.")
    with pytest.raises(ValueError, match=rf"{escaped} links are not supported"):
        load_problem(d)


@pytest.mark.parametrize("filename", ["task_description.txt", "metrics.yaml", "validate.py"])
def test_rejects_junction_backed_required_problem_file_paths(tmp_path, filename):
    d = _make(tmp_path)
    target = tmp_path / f"{filename}_junction_target"
    target.mkdir()
    (d / filename).unlink()
    _junction_or_skip(d / filename, target)

    escaped = filename.replace(".", r"\.")
    with pytest.raises(ValueError, match=rf"{escaped} links are not supported"):
        load_problem(d)


def test_rejects_validate_py_directory_with_path():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "validate.py").unlink()
        (d / "validate.py").mkdir()
        with pytest.raises(ValueError, match=r"validate\.py.*regular file"):
            load_problem(d)


def test_rejects_validate_py_stat_failure_with_redacted_diagnostic(monkeypatch):
    token = "sk-proj_validatestatsecret1234567890"
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        validate = d / "validate.py"
        original_is_file = Path.is_file

        def fake_is_file(path, *args, **kwargs):
            if path == validate:
                raise PermissionError(f"cannot stat api_key={token}")
            return original_is_file(path, *args, **kwargs)

        monkeypatch.setattr(Path, "is_file", fake_is_file)

        with pytest.raises(ValueError, match=r"validate\.py.*could not be inspected") as exc_info:
            load_problem(d)

        message = str(exc_info.value)
        assert token not in message
        assert "[REDACTED]" in message


def test_bin_packing_example_loads():
    examples = Path(__file__).parent.parent.parent / "libreevolve/problems/examples/bin_packing"
    p = load_problem(examples)
    assert p.name == "bin_packing" and len(p.initial_programs) >= 1


def test_circle_packing_example_loads():
    examples = Path(__file__).parent.parent.parent / "libreevolve/problems/examples/circle_packing"
    p = load_problem(examples)
    assert p.name == "circle_packing" and len(p.initial_programs) == 1
    assert p.primary_metric == "sum_radii"
    assert p.primary_bounds == (0.0, 3.0)
    assert "def solve(n: int = 26)" in p.initial_programs[0]
    assert "26 disjoint circles" in p.task_description
    assert p.validate_path.name == "validate.py"


def test_matrix_multiplication_example_loads():
    examples = (
        Path(__file__).parent.parent.parent / "libreevolve/problems/examples/matrix_multiplication"
    )
    p = load_problem(examples)
    assert p.name == "matrix_multiplication" and len(p.initial_programs) == 1
    assert p.primary_metric == "inverse_rank"
    assert p.primary_bounds == (0.0, 1.0)
    assert "def solve(n: int = 2)" in p.initial_programs[0]
    assert "matrix-multiplication tensor" in p.task_description
    assert p.validate_path.name == "validate.py"


@pytest.mark.parametrize(
    ("name", "metric", "entry", "phrase"),
    [
        ("sorting", "accuracy", "def sort_list(lst)", "ascending order"),
        ("sorting_network_8", "network_score", "def network(n: int = 8)", "8-input sorting network"),
        ("sorting_network_9", "network_score", "def network(n: int = 9)", "9-input sorting network"),
    ],
)
def test_sorting_examples_load(name, metric, entry, phrase):
    examples = Path(__file__).parent.parent.parent / "libreevolve/problems/examples" / name
    p = load_problem(examples)
    assert p.name == name and len(p.initial_programs) == 1
    assert p.primary_metric == metric
    assert p.primary_bounds == (0.0, 1.0)
    assert entry in p.initial_programs[0]
    assert phrase in p.task_description
    assert p.validate_path.name == "validate.py"


def test_primary_bounds_default_when_missing():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "metrics.yaml").write_text(yaml.dump({"metrics": [
            {"name": "score", "direction": "maximize", "primary": True}
        ]}))
        p = load_problem(d)
        assert p.primary_bounds == (0.0, 1.0)

def test_raises_on_malformed_metrics_yaml():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "metrics.yaml").write_text("not_metrics: true")
        with pytest.raises(ValueError, match="metrics"):
            load_problem(d)


def test_rejects_unsupported_top_level_metrics_yaml_keys_with_path():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "metrics.yaml").write_text(
            "metrics:\n"
            "  - name: score\n"
            "    direction: maximize\n"
            "    primary: true\n"
            "    bounds: [0, 1]\n"
            "metricz: []\n"
            "primary_metric: score\n",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match=r"unsupported top-level metrics\.yaml fields"):
            load_problem(d)


def test_rejects_non_string_top_level_metrics_yaml_keys_with_path():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "metrics.yaml").write_text(
            "metrics:\n"
            "  - name: score\n"
            "    direction: maximize\n"
            "    primary: true\n"
            "    bounds: [0, 1]\n"
            "1: bad\n",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match=r"top-level metrics\.yaml keys must be strings"):
            load_problem(d)


def test_rejects_invalid_metrics_yaml_syntax_with_path():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "metrics.yaml").write_text("metrics: [", encoding="utf-8")
        with pytest.raises(ValueError, match=r"metrics\.yaml.*invalid metrics\.yaml YAML"):
            load_problem(d)


def test_rejects_metrics_yaml_directory_with_path():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "metrics.yaml").unlink()
        (d / "metrics.yaml").mkdir()
        with pytest.raises(ValueError, match=r"metrics\.yaml.*regular file"):
            load_problem(d)


def test_rejects_invalid_metrics_encoding_with_path():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "metrics.yaml").write_bytes(b"metrics: \xff\n")
        with pytest.raises(ValueError, match=r"metrics\.yaml.*valid UTF-8"):
            load_problem(d)


def test_rejects_unreadable_metrics_yaml_with_redacted_diagnostic(monkeypatch):
    token = "sk-proj_metricsreadsecret1234567890"
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        metrics_path = d / "metrics.yaml"
        original_read_text = Path.read_text

        def fake_read_text(path, *args, **kwargs):
            if path == metrics_path:
                raise PermissionError(f"cannot read api_key={token}")
            return original_read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", fake_read_text)

        with pytest.raises(ValueError, match=r"metrics\.yaml.*could not be read") as exc_info:
            load_problem(d)

        message = str(exc_info.value)
        assert token not in message
        assert "[REDACTED]" in message


def test_rejects_duplicate_metrics_yaml_keys_with_path():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "metrics.yaml").write_text(
            "metrics:\n"
            "  - name: score\n"
            "    direction: maximize\n"
            "    primary: true\n"
            "    bounds: [0, 1]\n"
            "    bounds: [0, 10]\n",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match=r"duplicate key"):
            load_problem(d)


@pytest.mark.parametrize(
    ("yaml_text", "message"),
    [
        (
            "metrics: &metric_list\n"
            "  - name: score\n"
            "    direction: maximize\n"
            "    primary: true\n"
            "    bounds: [0, 1]\n",
            "YAML anchors are not supported",
        ),
        (
            "metric: &metric\n"
            "  name: score\n"
            "  direction: maximize\n"
            "  primary: true\n"
            "  bounds: [0, 1]\n"
            "metrics: [*metric]\n",
            "YAML anchors are not supported",
        ),
    ],
)
def test_rejects_metrics_yaml_anchors_and_aliases(yaml_text, message):
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "metrics.yaml").write_text(yaml_text, encoding="utf-8")

        with pytest.raises(ValueError) as excinfo:
            load_problem(d)
        error = str(excinfo.value)
        assert "invalid metrics.yaml YAML" in error
        assert message in error


def test_redacts_secret_like_duplicate_metrics_yaml_key():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        secret_key = "api_key=sk-proj_yamldiagsecret1234567890"  # pragma: allowlist secret
        (d / "metrics.yaml").write_text(
            f"{secret_key}: 1\n{secret_key}: 2\n",
            encoding="utf-8",
        )

        with pytest.raises(ValueError) as excinfo:
            load_problem(d)
        message = str(excinfo.value)
        assert "invalid metrics.yaml YAML" in message
        assert "duplicate key" in message
        assert secret_key not in message
        assert "api_key=[REDACTED]" in message


def test_rejects_non_string_metric_mapping_keys_with_path():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "metrics.yaml").write_text(
            "metrics:\n"
            "  - name: score\n"
            "    1: bad\n"
            "    unknown: bad\n",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match=r"metric #1 keys must be strings"):
            load_problem(d)


@pytest.mark.parametrize("value", [-1, True, "1.0", float("inf")])
def test_rejects_invalid_metric_weight(value):
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "metrics.yaml").write_text(
            yaml.dump({
                "metrics": [
                    {
                        "name": "score",
                        "direction": "maximize",
                        "primary": True,
                        "bounds": [0, 1],
                        "weight": value,
                    }
                ]
            }),
            encoding="utf-8",
        )

        with pytest.raises(ValueError, match="weight must be"):
            load_problem(d)


def test_accepts_metric_weight_in_schema():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "metrics.yaml").write_text(
            yaml.dump({
                "metrics": [
                    {
                        "name": "score",
                        "direction": "maximize",
                        "primary": True,
                        "bounds": [0, 1],
                        "weight": 2.5,
                    }
                ]
            }),
            encoding="utf-8",
        )

        problem = load_problem(d)

        assert problem.metrics[0]["weight"] == 2.5


def test_direct_problem_rejects_non_string_metric_mapping_keys():
    with tempfile.TemporaryDirectory() as t:
        d = Path(t)
        validate = d / "validate.py"
        validate.write_text("def evaluate(c): return {'score': 1.0, 'is_valid': True}")
        with pytest.raises(ValueError, match=r"metric #1 keys must be strings"):
            Problem(
                name="t",
                task_description="t",
                metrics=[{"name": "score", 1: "bad"}],
                primary_metric="score",
                primary_bounds=(0.0, 1.0),
                validate_path=validate,
                initial_programs=["x=1"],
                problem_dir=d,
            )


@pytest.mark.parametrize(
    ("metrics", "message"),
    [
        ([{"direction": "maximize", "primary": True}], "non-empty name"),
        (
            [
                {"name": "score", "direction": "maximize", "primary": True},
                {"name": "score", "direction": "maximize"},
            ],
            "duplicate metric name",
        ),
        ([{"name": "is_valid", "direction": "maximize", "primary": True}], "reserved"),
        ([{"name": "score\u202e", "direction": "maximize", "primary": True}], "format controls"),
        ([{"name": "score\u200d", "direction": "maximize", "primary": True}], "format controls"),
        ([{"name": "score\nsecret", "direction": "maximize", "primary": True}], "safe metric name"),
        ([{"name": " score", "direction": "maximize", "primary": True}], "safe metric name"),
        ([{"name": "score ", "direction": "maximize", "primary": True}], "safe metric name"),
        ([{"name": "score-secret", "direction": "maximize", "primary": True}], "safe metric name"),
        ([{"name": "1score", "direction": "maximize", "primary": True}], "safe metric name"),
        ([{"name": "cafe\u00e9", "direction": "maximize", "primary": True}], "safe metric name"),
        ([{"name": "score.", "direction": "maximize", "primary": True}], "safe metric name"),
        ([{"name": "score", "direction": "higher", "primary": True}], "direction"),
        (
            [{"name": "score", "direction": "maximize", "primary": True, "unit": "points"}],
            "unsupported fields",
        ),
        (
            [
                {"name": "score", "direction": "maximize", "primary": True},
                {"name": "speed", "direction": "maximize", "primary": True},
            ],
            "only one metric can be primary",
        ),
        ([{"name": "score", "direction": "maximize", "primary": "false"}], "primary must be boolean"),
        ([{"name": "score", "direction": "maximize", "primary": 1}], "primary must be boolean"),
        ([{"name": "score", "direction": "maximize", "bounds": [0.0]}], "bounds"),
        (
            [{"name": "score", "direction": "maximize", "bounds": [0.0, "nan"]}],
            "finite",
        ),
        ([{"name": "score", "direction": "maximize", "bounds": [False, True]}], "numeric"),
        ([{"name": "score", "direction": "maximize", "bounds": [1.0, 1.0]}], "strictly"),
        ([{"name": "score", "direction": "maximize", "bounds": [2.0, 1.0]}], "strictly"),
    ],
)
def test_validates_metric_schema(metrics, message):
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "metrics.yaml").write_text(yaml.dump({"metrics": metrics}))
        with pytest.raises(ValueError, match=message):
            load_problem(d)


def test_validates_secondary_metric_bounds():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "metrics.yaml").write_text(yaml.dump({"metrics": [
            {"name": "score", "direction": "maximize", "primary": True},
            {"name": "runtime", "direction": "minimize", "bounds": "fast"},
        ]}))
        with pytest.raises(ValueError, match="runtime.*bounds"):
            load_problem(d)


def test_objective_metric_helpers_require_declared_metrics():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "metrics.yaml").write_text(
            yaml.dump({
                "metrics": [
                    {"name": "score", "direction": "maximize", "primary": True},
                    {"name": "runtime", "direction": "minimize", "bounds": [0.0, 10.0]},
                ]
            })
        )
        problem = load_problem(d)

        assert problem.metric("score")["primary"] is True
        assert problem.metric_bounds("runtime") == (0.0, 10.0)
        assert problem.metric_direction("runtime") == "minimize"
        assert problem.normalize_metric("runtime", 2.0) == 0.8
        assert problem.normalize_metric("runtime", 8.0) == 0.2
        assert problem.normalize_metric("score", 0.2) < problem.normalize_metric("score", 0.8)
        with pytest.raises(KeyError, match="Unknown metric 'unknown'"):
            problem.metric("unknown")
        with pytest.raises(KeyError, match="Unknown metric 'unknown'"):
            problem.metric_bounds("unknown")
        with pytest.raises(KeyError, match="Unknown metric 'unknown'"):
            problem.metric_direction("unknown")
        with pytest.raises(KeyError, match="Unknown metric 'unknown'"):
            problem.normalize_metric("unknown", 0.25)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf"), True, "0.5", 10**400])
def test_objective_helpers_reject_invalid_values(value):
    with tempfile.TemporaryDirectory() as t:
        problem = load_problem(_make(t))
        with pytest.raises(ValueError, match="finite number"):
            problem.normalize_metric(problem.primary_metric, value)
        with pytest.raises(ValueError, match="finite number"):
            problem.fitness_from_metrics({problem.primary_metric: value})


def test_normalizes_minimize_metric():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "metrics.yaml").write_text(yaml.dump({"metrics": [
            {"name": "loss", "direction": "minimize", "primary": True, "bounds": [0.0, 10.0]}
        ]}))
        p = load_problem(d)
        assert p.fitness_from_metrics({"loss": 2.0}) == 0.8


def test_accepts_dotted_metric_namespaces():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "metrics.yaml").write_text(
            yaml.dump({
                "metrics": [
                    {
                        "name": "quality.score",
                        "direction": "maximize",
                        "primary": True,
                        "bounds": [0.0, 1.0],
                    },
                    {
                        "name": "runtime_ms",
                        "direction": "minimize",
                        "bounds": [0.0, 10.0],
                    },
                ]
            }),
            encoding="utf-8",
        )

        p = load_problem(d)

        assert [metric["name"] for metric in p.metrics] == ["quality.score", "runtime_ms"]
        assert p.primary_metric == "quality.score"


def test_direct_problem_rejects_duplicate_metric_schema():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        with pytest.raises(ValueError, match="duplicate metric name"):
            Problem(
                name="direct",
                task_description="task",
                metrics=[
                    {"name": "score", "direction": "maximize", "bounds": [0.0, 1.0]},
                    {"name": "score", "direction": "minimize", "bounds": [0.0, 10.0]},
                ],
                primary_metric="score",
                primary_bounds=(0.0, 1.0),
                validate_path=d / "validate.py",
                initial_programs=["x=1"],
                problem_dir=d,
            )


def test_direct_problem_rejects_missing_primary_metric():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        with pytest.raises(ValueError, match="primary_metric must reference"):
            Problem(
                name="direct",
                task_description="task",
                metrics=[{"name": "score", "direction": "maximize", "bounds": [0.0, 1.0]}],
                primary_metric="missing_score",
                primary_bounds=(0.0, 1.0),
                validate_path=d / "validate.py",
                initial_programs=["x=1"],
                problem_dir=d,
            )


def test_direct_problem_rejects_conflicting_primary_metric_flags():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        with pytest.raises(ValueError, match="conflicts with primary metric"):
            Problem(
                name="direct",
                task_description="task",
                metrics=[
                    {"name": "score", "direction": "maximize", "primary": True},
                    {"name": "runtime", "direction": "minimize"},
                ],
                primary_metric="runtime",
                primary_bounds=(0.0, 1.0),
                validate_path=d / "validate.py",
                initial_programs=["x=1"],
                problem_dir=d,
            )


def test_direct_problem_normalizes_effective_metric_schema():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        problem = Problem(
            name="direct",
            task_description="task",
            metrics=[
                {"name": "score", "direction": "maximize", "bounds": [0.0, 1.0]},
                {"name": "runtime", "direction": "minimize", "bounds": [0.0, 10.0]},
            ],
            primary_metric="runtime",
            primary_bounds=(0.0, 10.0),
            validate_path=d / "validate.py",
            initial_programs=["x=1"],
            problem_dir=d,
        )

        assert problem.primary_metric == "runtime"
        assert problem.primary_bounds == (0.0, 10.0)
        assert [metric["primary"] for metric in problem.metrics] == [False, True]
        assert problem.validate_path == d / "validate.py"


def test_effective_metric_schema_is_immutable_after_construction():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        source_metrics = [
            {"name": "score", "direction": "maximize", "bounds": [0.0, 1.0]},
            {"name": "runtime", "direction": "minimize", "bounds": [0.0, 10.0]},
        ]
        problem = Problem(
            name="direct",
            task_description="task",
            metrics=source_metrics,
            primary_metric="score",
            primary_bounds=(0.0, 1.0),
            validate_path=d / "validate.py",
            initial_programs=["x=1"],
            problem_dir=d,
        )

        source_metrics[0]["bounds"] = [False, True]
        source_metrics[0]["direction"] = "minimize"
        assert problem.metric_bounds("score") == (0.0, 1.0)
        assert problem.metric_direction("score") == "maximize"
        assert problem.normalize_metric("score", 0.25) == 0.25

        with pytest.raises(AttributeError):
            problem.metrics.append({"name": "bonus"})  # type: ignore[attr-defined]
        with pytest.raises(TypeError):
            problem.metrics[0]["direction"] = "minimize"  # type: ignore[index]
        with pytest.raises(TypeError):
            problem.metrics[0]["bounds"][0] = 999.0  # type: ignore[index]

        schema = problem.objective_schema()
        assert schema["metrics"][0]["bounds"] == [0.0, 1.0]
        schema["metrics"][0]["bounds"][0] = 999.0
        assert problem.metric_bounds("score") == (0.0, 1.0)


def test_problem_metric_schema_supports_non_evaluator_sourced_secondary_metrics():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        problem = Problem(
            name="direct",
            task_description="task",
            metrics=[
                {"name": "score", "primary": True, "bounds": [0.0, 1.0]},
                {
                    "name": "final_quality",
                    "bounds": [0.0, 1.0],
                    "source": "final_fitness",
                },
            ],
            primary_metric="score",
            primary_bounds=(0.0, 1.0),
            validate_path=d / "validate.py",
            initial_programs=["x=1"],
            problem_dir=d,
        )

        assert problem.metric("score")["source"] == "evaluator"
        assert problem.metric("final_quality")["source"] == "final_fitness"
        assert problem.objective_schema()["metrics"][1] == {
            "name": "final_quality",
            "direction": "maximize",
            "bounds": [0.0, 1.0],
            "source": "final_fitness",
            "weight": 1.0,
            "primary": False,
        }


@pytest.mark.parametrize(
    ("metric", "message"),
    [
        (
            {"name": "score", "primary": True, "bounds": [0.0, 1.0], "source": "feedback"},
            "source must be 'evaluator' or 'final_fitness'",
        ),
        (
            {"name": "score", "primary": True, "bounds": [0.0, 1.0], "source": "plugin"},
            "source must be 'evaluator' or 'final_fitness'",
        ),
        (
            {"name": "score", "primary": True, "bounds": [0.0, 1.0], "source": "final_fitness"},
            "primary metric .* source 'evaluator'",
        ),
        (
            {"name": "score", "primary": True, "bounds": [0.0, 1.0], "source": "grader"},
            "source must be 'evaluator' or 'final_fitness'",
        ),
        (
            {"name": "score", "primary": True, "bounds": [0.0, 1.0], "source": 7},
            "source must be 'evaluator' or 'final_fitness'",
        ),
    ],
)
def test_problem_metric_schema_rejects_invalid_metric_source(metric, message):
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        with pytest.raises(ValueError, match=message):
            Problem(
                name="direct",
                task_description="task",
                metrics=[metric],
                primary_metric="score",
                primary_bounds=(0.0, 1.0),
                validate_path=d / "validate.py",
                initial_programs=["x=1"],
                problem_dir=d,
            )


@pytest.mark.parametrize(
    ("primary_bounds", "message"),
    [
        ((999.0, 1000.0), "primary_bounds must match declared primary metric bounds"),
        ((float("nan"), 1.0), "primary_bounds must be numeric finite"),
        ((0.0, float("inf")), "primary_bounds must be numeric finite"),
        ("not-bounds", "primary_bounds must be numeric finite"),
        ([False, True], "primary_bounds must be numeric finite"),
        ((1.0, 0.0), "primary_bounds must be strictly increasing"),
    ],
)
def test_direct_problem_rejects_invalid_primary_bounds(primary_bounds, message):
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        with pytest.raises(ValueError, match=message):
            Problem(
                name="direct",
                task_description="task",
                metrics=[
                    {"name": "score", "direction": "maximize", "bounds": [0.0, 1.0]},
                ],
                primary_metric="score",
                primary_bounds=primary_bounds,
                validate_path=d / "validate.py",
                initial_programs=["x=1"],
                problem_dir=d,
            )


def test_direct_problem_rejects_boolean_metric_bounds():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        with pytest.raises(ValueError, match="Metric 'score' bounds must be numeric"):
            Problem(
                name="direct",
                task_description="task",
                metrics=[
                    {"name": "score", "direction": "maximize", "bounds": [False, True]},
                ],
                primary_metric="score",
                primary_bounds=(0.0, 1.0),
                validate_path=d / "validate.py",
                initial_programs=["x=1"],
                problem_dir=d,
            )


def test_reads_seed_directory_as_workspace():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        for f in (d / "initial_programs").glob("*.py"):
            f.unlink()
        seed = d / "initial_programs" / "seed_a"
        seed.mkdir()
        (seed / "main.py").write_text("from helper import value\n")
        (seed / "helper.py").write_text("value = 1\n")
        p = load_problem(d)
        assert p.initial_workspaces[0].primary_file == "main.py"
        assert sorted(p.initial_workspaces[0].files) == ["helper.py", "main.py"]
        assert p.initial_workspace_sources == [
            {
                "seed_index": 0,
                "seed_source_path": "initial_programs/seed_a",
                "seed_source_kind": "directory",
                "primary_file": "main.py",
                "file_count": 2,
                "files": ["helper.py", "main.py"],
            }
        ]


def test_skips_non_utf8_file_inside_seed_workspace_with_hash_provenance():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        for f in (d / "initial_programs").glob("*.py"):
            f.unlink()
        seed = d / "initial_programs" / "seed_a"
        seed.mkdir()
        payload = b"\xff\x00fixture"
        (seed / "main.py").write_text("x = 1\n", encoding="utf-8")
        (seed / "fixture.bin").write_bytes(payload)

        p = load_problem(d)

        assert p.initial_workspaces[0].files == {"main.py": "x = 1\n"}
        assert p.initial_workspaces[0].static_files == (
            {
                "path": "fixture.bin",
                "kind": "binary",
                "sha256": hashlib.sha256(payload).hexdigest(),
                "bytes": len(payload),
                "source_kind": "seed_workspace_file",
                "source_path": "initial_programs/seed_a/fixture.bin",
                "mutation_policy": "immutable",
                "content_b64": base64.b64encode(payload).decode("ascii"),
            },
        )
        assert p.initial_workspace_sources == [
            {
                "seed_index": 0,
                "seed_source_path": "initial_programs/seed_a",
                "seed_source_kind": "directory",
                "primary_file": "main.py",
                "file_count": 1,
                "files": ["main.py"],
                "static_file_count": 1,
                "static_files": ["fixture.bin"],
            }
        ]
        assert p.initial_workspace_skipped == [
            {
                "seed_source_path": "initial_programs/seed_a/fixture.bin",
                "reason": "non_utf8_seed_workspace_file",
                "entry_type": "file",
                "source_type": "bin",
                "bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
                "hash_scope": "file_bytes",
            }
        ]


def test_non_utf8_only_seed_workspace_does_not_count_as_seed():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        for f in (d / "initial_programs").glob("*.py"):
            f.unlink()
        seed = d / "initial_programs" / "binary_only"
        seed.mkdir()
        (seed / "fixture.bin").write_bytes(b"\xff\x00fixture")

        with pytest.raises(ValueError, match="skipped seed entries") as excinfo:
            load_problem(d)

        message = str(excinfo.value)
        assert "initial_programs/binary_only/fixture.bin:non_utf8_seed_workspace_file" in message
        assert "initial_programs/binary_only:all_seed_workspace_files_skipped" in message


def test_rejects_secret_like_seed_workspace_directory_path_without_leak():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        for f in (d / "initial_programs").glob("*.py"):
            f.unlink()
        seed = d / "initial_programs" / "api_key=sk-proj_seedworkspacepathsecret1234567890"  # pragma: allowlist secret
        seed.mkdir()
        (seed / "main.py").write_text("x = 1\n", encoding="utf-8")

        with pytest.raises(ProblemLoadError) as excinfo:
            load_problem(d)

        assert excinfo.value.reason is ProblemLoadReason.NONCANONICAL_SEED_PATH
        assert "sk-proj_seedworkspacepathsecret" not in str(excinfo.value)
        assert "sk-proj_seedworkspacepathsecret" not in repr(excinfo.value)


def test_skips_hidden_top_level_seed_file():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        seed_root = d / "initial_programs"
        (seed_root / "seed.py").unlink()
        (seed_root / ".secret.py").write_text("secret_seed = True\n", encoding="utf-8")
        (seed_root / "visible.py").write_text("visible_seed = True\n", encoding="utf-8")

        p = load_problem(d)

        assert len(p.initial_workspaces) == 1
        assert p.initial_workspaces[0].files == {"visible.py": "visible_seed = True\n"}
        assert p.initial_workspace_sources[0]["seed_source_path"] == "initial_programs/visible.py"
        assert p.initial_workspace_skipped == [
            {
                "seed_source_path": "initial_programs/.secret.py",
                "reason": "top_level_hidden_seed_entry",
                "entry_type": "file",
            }
        ]


def test_skips_hidden_and_cache_seed_directories():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        seed_root = d / "initial_programs"
        (seed_root / "seed.py").unlink()
        hidden = seed_root / ".secret_seed"
        hidden.mkdir()
        (hidden / "main.py").write_text("hidden_seed = True\n", encoding="utf-8")
        cache = seed_root / "__pycache__"
        cache.mkdir()
        (cache / "main.py").write_text("cache_seed = True\n", encoding="utf-8")
        visible = seed_root / "visible_seed"
        visible.mkdir()
        (visible / "main.py").write_text("visible_seed = True\n", encoding="utf-8")

        p = load_problem(d)

        assert len(p.initial_workspaces) == 1
        assert p.initial_workspaces[0].files == {"main.py": "visible_seed = True\n"}
        assert p.initial_workspace_sources[0]["seed_source_path"] == "initial_programs/visible_seed"
        assert p.initial_workspace_skipped == [
            {
                "seed_source_path": "initial_programs/.secret_seed",
                "reason": "top_level_hidden_seed_entry",
                "entry_type": "directory",
            },
            {
                "seed_source_path": "initial_programs/__pycache__",
                "reason": "top_level_seed_cache",
                "entry_type": "directory",
            },
        ]


def test_hidden_or_cache_only_seed_directories_do_not_count_as_seeds():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        seed_root = d / "initial_programs"
        (seed_root / "seed.py").unlink()
        hidden = seed_root / ".secret_seed"
        hidden.mkdir()
        (hidden / "main.py").write_text("hidden_seed = True\n", encoding="utf-8")
        cache = seed_root / "__pycache__"
        cache.mkdir()
        (cache / "main.py").write_text("cache_seed = True\n", encoding="utf-8")

        with pytest.raises(ValueError, match="skipped seed entries") as excinfo:
            load_problem(d)

        message = str(excinfo.value)
        assert "initial_programs/.secret_seed:top_level_hidden_seed_entry" in message
        assert "initial_programs/__pycache__:top_level_seed_cache" in message


def test_records_hidden_files_skipped_inside_visible_seed_workspace():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        seed_root = d / "initial_programs"
        (seed_root / "seed.py").unlink()
        seed = seed_root / "visible_seed"
        seed.mkdir()
        (seed / "main.py").write_text("visible_seed = True\n", encoding="utf-8")
        (seed / ".config.py").write_text("hidden_config = True\n", encoding="utf-8")
        cache = seed / "__pycache__"
        cache.mkdir()
        (cache / "cached.py").write_text("cached = True\n", encoding="utf-8")

        p = load_problem(d)

        assert p.initial_workspaces[0].files == {"main.py": "visible_seed = True\n"}
        assert p.initial_workspace_skipped == [
            {
                "seed_source_path": "initial_programs/visible_seed/.config.py",
                "reason": "hidden_seed_workspace_path",
                "entry_type": "file",
            },
            {
                "seed_source_path": "initial_programs/visible_seed/__pycache__",
                "reason": "seed_workspace_cache_path",
                "entry_type": "directory",
            },
            {
                "seed_source_path": "initial_programs/visible_seed/__pycache__/cached.py",
                "reason": "seed_workspace_cache_path",
                "entry_type": "file",
            },
        ]


def test_seed_policy_allows_explicit_hidden_workspace_file():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        seed_root = d / "initial_programs"
        (seed_root / "seed.py").unlink()
        (seed_root / "seed_policy.yaml").write_text(
            yaml.dump({"include": ["visible_seed/.config.py"]}),
            encoding="utf-8",
        )
        seed = seed_root / "visible_seed"
        seed.mkdir()
        (seed / "main.py").write_text("visible_seed = True\n", encoding="utf-8")
        (seed / ".config.py").write_text("hidden_config = True\n", encoding="utf-8")

        p = load_problem(d)

        workspace = p.initial_workspaces[0]
        assert workspace.files == {
            ".config.py": "hidden_config = True\n",
            "main.py": "visible_seed = True\n",
        }
        assert workspace.allowed_reserved_paths == frozenset({".config.py"})
        assert p.initial_workspace_sources == [
            {
                "seed_index": 0,
                "seed_source_path": "initial_programs/visible_seed",
                "seed_source_kind": "directory",
                "primary_file": "main.py",
                "file_count": 2,
                "files": [".config.py", "main.py"],
                "allowed_reserved_paths": [".config.py"],
            }
        ]
        assert p.initial_workspace_skipped == []
        assert p.initial_workspace_policy == {
            "policy": "skip_reserved_seed_paths_by_default",
            "reserved_components": ["dot-prefixed", "__pycache__"],
            "source": "seed_policy.yaml",
            "include": ["visible_seed/.config.py"],
            "exclude": [],
            "exclude_precedence": True,
        }


def test_seed_policy_selects_non_python_primary_file_for_workspace():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        seed_root = d / "initial_programs"
        (seed_root / "seed.py").unlink()
        (seed_root / "seed_policy.yaml").write_text(
            yaml.dump({"primary_file": "solution.expr"}),
            encoding="utf-8",
        )
        seed = seed_root / "expression_seed"
        seed.mkdir()
        (seed / "solution.expr").write_text("1 + 1\n", encoding="utf-8")
        (seed / "README.txt").write_text("expression fixture\n", encoding="utf-8")

        problem = load_problem(d)

        workspace = problem.initial_workspaces[0]
        assert workspace.primary_file == "solution.expr"
        assert workspace.code == "1 + 1\n"
        assert problem.initial_workspace_policy["primary_file"] == "solution.expr"


def test_seed_policy_rejects_missing_configured_primary_file():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        seed_root = d / "initial_programs"
        (seed_root / "seed.py").unlink()
        (seed_root / "seed_policy.yaml").write_text(
            yaml.dump({"primary_file": "solution.expr"}),
            encoding="utf-8",
        )
        seed = seed_root / "expression_seed"
        seed.mkdir()
        (seed / "other.txt").write_text("missing primary\n", encoding="utf-8")

        with pytest.raises(ValueError, match="primary_file is not present"):
            load_problem(d)


def test_seed_policy_allows_top_level_hidden_seed_file():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        seed_root = d / "initial_programs"
        (seed_root / "seed.py").unlink()
        (seed_root / "seed_policy.yaml").write_text(
            yaml.dump({"include": [".seed.py"]}),
            encoding="utf-8",
        )
        (seed_root / ".seed.py").write_text("hidden_seed = True\n", encoding="utf-8")

        p = load_problem(d)

        workspace = p.initial_workspaces[0]
        assert workspace.files == {".seed.py": "hidden_seed = True\n"}
        assert workspace.primary_file == ".seed.py"
        assert workspace.allowed_reserved_paths == frozenset({".seed.py"})
        assert p.initial_workspace_sources[0]["seed_source_path"] == "initial_programs/.seed.py"
        assert p.initial_workspace_sources[0]["allowed_reserved_paths"] == [".seed.py"]


def test_seed_policy_allows_explicit_cache_workspace_file():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        seed_root = d / "initial_programs"
        (seed_root / "seed.py").unlink()
        (seed_root / "seed_policy.yaml").write_text(
            yaml.dump({"include": ["visible_seed/__pycache__/cached.py"]}),
            encoding="utf-8",
        )
        seed = seed_root / "visible_seed"
        seed.mkdir()
        (seed / "main.py").write_text("visible_seed = True\n", encoding="utf-8")
        cache = seed / "__pycache__"
        cache.mkdir()
        (cache / "cached.py").write_text("cached = True\n", encoding="utf-8")

        p = load_problem(d)

        workspace = p.initial_workspaces[0]
        assert sorted(workspace.files) == ["__pycache__/cached.py", "main.py"]
        assert workspace.allowed_reserved_paths == frozenset({"__pycache__/cached.py"})
        assert p.initial_workspace_sources[0]["allowed_reserved_paths"] == [
            "__pycache__/cached.py"
        ]
        assert p.initial_workspace_skipped == [
            {
                "seed_source_path": "initial_programs/visible_seed/__pycache__",
                "reason": "seed_workspace_cache_path",
                "entry_type": "directory",
            }
        ]


def test_seed_policy_exclude_takes_precedence_over_include():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        seed_root = d / "initial_programs"
        (seed_root / "seed.py").unlink()
        (seed_root / "seed_policy.yaml").write_text(
            yaml.dump(
                {
                    "include": ["visible_seed/.config.py"],
                    "exclude": ["visible_seed/.config.py"],
                }
            ),
            encoding="utf-8",
        )
        seed = seed_root / "visible_seed"
        seed.mkdir()
        (seed / "main.py").write_text("visible_seed = True\n", encoding="utf-8")
        (seed / ".config.py").write_text("hidden_config = True\n", encoding="utf-8")

        p = load_problem(d)

        assert p.initial_workspaces[0].files == {"main.py": "visible_seed = True\n"}
        assert p.initial_workspace_skipped == [
            {
                "seed_source_path": "initial_programs/visible_seed/.config.py",
                "reason": "seed_policy_excluded",
                "entry_type": "file",
            }
        ]


def test_seed_policy_broad_include_does_not_opt_into_reserved_paths():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        seed_root = d / "initial_programs"
        (seed_root / "seed.py").unlink()
        (seed_root / "seed_policy.yaml").write_text(
            yaml.dump({"include": ["visible_seed/**"]}),
            encoding="utf-8",
        )
        seed = seed_root / "visible_seed"
        seed.mkdir()
        (seed / "main.py").write_text("visible_seed = True\n", encoding="utf-8")
        (seed / ".config.py").write_text("hidden_config = True\n", encoding="utf-8")

        p = load_problem(d)

        assert p.initial_workspaces[0].files == {"main.py": "visible_seed = True\n"}
        assert p.initial_workspace_skipped == [
            {
                "seed_source_path": "initial_programs/visible_seed/.config.py",
                "reason": "hidden_seed_workspace_path",
                "entry_type": "file",
            }
        ]


def test_seed_policy_rejects_unsupported_fields():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        seed_root = d / "initial_programs"
        (seed_root / "seed_policy.yaml").write_text(
            yaml.dump({"include": ["seed.py"], "mode": "unsafe"}),
            encoding="utf-8",
        )

        with pytest.raises(ValueError, match="unsupported seed policy fields"):
            load_problem(d)


def test_records_empty_and_fully_skipped_visible_seed_directories():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        seed_root = d / "initial_programs"
        (seed_root / "seed.py").write_text("x = 1\n", encoding="utf-8")
        empty = seed_root / "empty_seed"
        empty.mkdir()
        hidden_only = seed_root / "hidden_only"
        hidden_only.mkdir()
        (hidden_only / ".config.py").write_text("hidden = True\n", encoding="utf-8")

        p = load_problem(d)

        skipped = {
            record["seed_source_path"]: record
            for record in p.initial_workspace_skipped
        }
        assert skipped["initial_programs/empty_seed"]["reason"] == (
            "empty_seed_workspace"
        )
        assert skipped["initial_programs/hidden_only/.config.py"]["reason"] == (
            "hidden_seed_workspace_path"
        )
        assert skipped["initial_programs/hidden_only"]["reason"] == (
            "all_seed_workspace_files_skipped"
        )
        assert skipped["initial_programs/hidden_only"]["skipped_file_count"] == 1


def test_records_unsupported_top_level_seed_files_and_no_seed_error():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        seed_root = d / "initial_programs"
        (seed_root / "seed.py").unlink()
        (seed_root / "notes.txt").write_text("not python\n", encoding="utf-8")

        with pytest.raises(ValueError, match="unsupported_top_level_seed_file") as excinfo:
            load_problem(d)

        assert "initial_programs/notes.txt:unsupported_top_level_seed_file" in str(
            excinfo.value
        )


def test_records_text_only_seed_workspace_without_python_primary():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        seed_root = d / "initial_programs"
        (seed_root / "seed.py").unlink()
        text_only = seed_root / "text_only"
        text_only.mkdir()
        (text_only / "README.md").write_text("# not python\n", encoding="utf-8")
        (text_only / "data.txt").write_text("data\n", encoding="utf-8")
        (seed_root / "visible.py").write_text("x = 1\n", encoding="utf-8")

        p = load_problem(d)

        assert len(p.initial_workspaces) == 1
        assert p.initial_workspaces[0].primary_file == "visible.py"
        assert p.initial_workspace_skipped == [
            {
                "seed_source_path": "initial_programs/text_only",
                "reason": "no_python_seed_primary",
                "entry_type": "directory",
                "file_count": 2,
            }
        ]


def test_no_python_seed_workspace_does_not_count_as_seed():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        seed_root = d / "initial_programs"
        (seed_root / "seed.py").unlink()
        text_only = seed_root / "text_only"
        text_only.mkdir()
        (text_only / "README.md").write_text("# not python\n", encoding="utf-8")
        (text_only / "data.txt").write_text("data\n", encoding="utf-8")

        with pytest.raises(ValueError, match="skipped seed entries") as excinfo:
            load_problem(d)

        message = str(excinfo.value)
        assert "initial_programs/text_only:no_python_seed_primary" in message


def test_rejects_unicode_equivalent_seed_workspace_paths():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        for f in (d / "initial_programs").glob("*.py"):
            f.unlink()
        seed = d / "initial_programs" / "seed_a"
        seed.mkdir()
        (seed / "café.py").write_text("value = 1\n", encoding="utf-8")
        (seed / "cafe\u0301.py").write_text("value = 2\n", encoding="utf-8")
        if len([p for p in seed.iterdir() if p.is_file()]) < 2:
            pytest.skip("filesystem normalizes Unicode filenames")

        # The decomposed spelling is not a canonical candidate path, so the
        # load-time preflight rejects it before duplicates are compared.
        with pytest.raises(ProblemLoadError) as excinfo:
            load_problem(d)
        assert excinfo.value.reason is ProblemLoadReason.NONCANONICAL_SEED_PATH


def test_rejects_malformed_top_level_seed_evolve_blocks():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        seed = d / "initial_programs" / "seed.py"
        seed.write_text("# EVOLVE-BLOCK-START core\nvalue = 1\n", encoding="utf-8")

        with pytest.raises(
            ValueError,
            match=r"seed\.py: malformed evolve-block markers: missing_end",
        ):
            load_problem(d)


def test_rejects_secret_like_seed_evolve_block_names():
    token = "sk-proj_seedblocksecret_1234567890"  # pragma: allowlist secret
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        seed = d / "initial_programs" / "seed.py"
        seed.write_text(
            f"# EVOLVE-BLOCK-START {token}\nvalue = 1\n# EVOLVE-BLOCK-END\n",
            encoding="utf-8",
        )

        with pytest.raises(
            ValueError,
            match=r"seed\.py: malformed evolve-block markers: unsafe_name",
        ):
            load_problem(d)


def test_rejects_invalid_top_level_seed_encoding_with_path():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        seed = d / "initial_programs" / "seed.py"
        seed.write_bytes(b"x = \xff\n")

        with pytest.raises(ValueError, match=r"seed\.py.*valid UTF-8"):
            load_problem(d)


def test_rejects_unreadable_top_level_seed_with_redacted_diagnostic(monkeypatch):
    token = "sk-proj_seedreadsecret1234567890"
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        seed = d / "initial_programs" / "seed.py"
        original_read_text = Path.read_text

        def fake_read_text(path, *args, **kwargs):
            if path == seed:
                raise PermissionError(f"cannot read api_key={token}")
            return original_read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", fake_read_text)

        with pytest.raises(ValueError, match=r"seed\.py.*could not be read") as exc_info:
            load_problem(d)

        message = str(exc_info.value)
        assert token not in message
        assert "[REDACTED]" in message


def test_rejects_malformed_workspace_seed_evolve_blocks():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        for seed in (d / "initial_programs").glob("*.py"):
            seed.unlink()
        workspace = d / "initial_programs" / "baseline"
        workspace.mkdir()
        (workspace / "main.py").write_text("value = 1\n", encoding="utf-8")
        (workspace / "helper.py").write_text("# EVOLVE-BLOCK-END\n", encoding="utf-8")

        with pytest.raises(
            ValueError,
            match=r"helper\.py: malformed evolve-block markers: orphan_end",
        ):
            load_problem(d)


def test_skips_invalid_workspace_seed_encoding_with_hash_provenance():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        for seed in (d / "initial_programs").glob("*.py"):
            seed.unlink()
        workspace = d / "initial_programs" / "baseline"
        workspace.mkdir()
        (workspace / "main.py").write_text("value = 1\n", encoding="utf-8")
        payload = b"value = \xff\n"
        (workspace / "helper.py").write_bytes(payload)

        p = load_problem(d)

        assert p.initial_workspaces[0].files == {"main.py": "value = 1\n"}
        assert p.initial_workspace_skipped == [
            {
                "seed_source_path": "initial_programs/baseline/helper.py",
                "reason": "non_utf8_seed_workspace_file",
                "entry_type": "file",
                "source_type": "py",
                "bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
                "hash_scope": "file_bytes",
            }
        ]


def test_rejects_unreadable_workspace_seed_file_with_redacted_diagnostic(monkeypatch):
    token = "sk-proj_seedworkspacereadsecret1234567890"
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        for seed in (d / "initial_programs").glob("*.py"):
            seed.unlink()
        workspace = d / "initial_programs" / "baseline"
        workspace.mkdir()
        main = workspace / "main.py"
        helper = workspace / "helper.py"
        main.write_text("from helper import value\n", encoding="utf-8")
        helper.write_text("value = 1\n", encoding="utf-8")
        original_read_text = Path.read_text

        def fake_read_text(path, *args, **kwargs):
            if path == main:
                raise PermissionError(f"cannot read api_key={token}")
            return original_read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", fake_read_text)

        with pytest.raises(ValueError, match=r"main\.py.*could not be read") as exc_info:
            load_problem(d)

        message = str(exc_info.value)
        assert token not in message
        assert "[REDACTED]" in message


def test_rejects_linked_initial_programs_root_before_seed_loading(tmp_path, monkeypatch):
    d = _make(tmp_path)
    seed_root = d / "initial_programs"

    def fake_is_link(path):
        return Path(path) == seed_root

    monkeypatch.setattr("libreevolve.problems.loader._is_link", fake_is_link)

    with pytest.raises(ProblemLoadError) as excinfo:
        load_problem(d)
    assert excinfo.value.reason is ProblemLoadReason.LINK
    assert excinfo.value.path == "initial_programs"


def test_rejects_unreadable_initial_programs_root_with_redacted_diagnostic(
    tmp_path,
    monkeypatch,
):
    token = "sk-proj_seedlistsecret1234567890"
    d = _make(tmp_path)
    seed_root = d / "initial_programs"
    original_iterdir = Path.iterdir

    def fake_iterdir(path):
        if path == seed_root:
            raise PermissionError(f"cannot list api_key={token}")
        return original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", fake_iterdir)

    with pytest.raises(
        ValueError,
        match=r"initial_programs.*could not be listed",
    ) as exc_info:
        load_problem(d)

    message = str(exc_info.value)
    assert token not in message
    assert "[REDACTED]" in message


def test_missing_initial_programs_root_preserves_no_seed_diagnostic(tmp_path):
    d = _make(tmp_path)
    seed_root = d / "initial_programs"
    for seed in seed_root.glob("*.py"):
        seed.unlink()
    seed_root.rmdir()

    with pytest.raises(ValueError, match="No seed programs"):
        load_problem(d)


def test_rejects_initial_programs_directory_symlink_root(tmp_path):
    d = _make(tmp_path)
    seed_root = d / "initial_programs"
    for seed in seed_root.glob("*.py"):
        seed.unlink()
    seed_root.rmdir()
    outside = tmp_path / "outside_seeds"
    outside.mkdir()
    (outside / "seed.py").write_text("outside_seed = True\n", encoding="utf-8")
    try:
        seed_root.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlink creation is unavailable: {exc}")

    with pytest.raises(ProblemLoadError) as excinfo:
        load_problem(d)
    assert excinfo.value.reason is ProblemLoadReason.LINK
    assert excinfo.value.path == "initial_programs"


def test_allows_marker_like_literals_in_workspace_seed_files():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        for seed in (d / "initial_programs").glob("*.py"):
            seed.unlink()
        workspace = d / "initial_programs" / "baseline"
        workspace.mkdir()
        (workspace / "main.py").write_text(
            'template = """\n'
            "# EVOLVE-BLOCK-START literal\n"
            "string body\n"
            "# EVOLVE-BLOCK-END\n"
            '"""\n'
            "value = 1\n",
            encoding="utf-8",
        )

        p = load_problem(d)

        assert p.initial_workspaces[0].files["main.py"].endswith("value = 1\n")


def test_rejects_seed_workspace_file_symlink_escape(tmp_path):
    d = _make(tmp_path)
    for f in (d / "initial_programs").glob("*.py"):
        f.unlink()
    seed = d / "initial_programs" / "seed_a"
    seed.mkdir()
    (seed / "main.py").write_text("value = 1\n", encoding="utf-8")
    outside = tmp_path / "outside.py"
    outside.write_text("secret = True\n", encoding="utf-8")
    link = seed / "outside.py"
    try:
        link.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"file symlink creation is unavailable: {exc}")

    with pytest.raises(ProblemLoadError) as excinfo:
        load_problem(d)
    assert excinfo.value.reason is ProblemLoadReason.LINK


def test_embedded_only_validator_exemption_requires_every_stage_to_be_embedded():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "validate.py").unlink()
        (d / "config.yaml").write_text(
            "eval_stages:\n"
            "  - name: embedded_gate\n"
            "    mode: embedded_evaluate\n"
            "  - name: external_gate\n"
            "    mode: candidate_runner\n",
            encoding="utf-8",
        )

        with pytest.raises(FileNotFoundError, match="validate.py"):
            load_problem(d)


def test_required_file_error_precedence_keeps_task_description_first():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "task_description.txt").unlink()
        (d / "metrics.yaml").unlink()

        with pytest.raises(FileNotFoundError, match="task_description.txt"):
            load_problem(d)


def _problem_tree_snapshot(root: Path) -> dict[str, tuple[str, bytes | None]]:
    snapshot = {}
    for path in root.rglob("*"):
        relative = path.relative_to(root).as_posix()
        if path.is_dir():
            snapshot[relative] = ("directory", None)
        elif path.is_file():
            snapshot[relative] = ("file", path.read_bytes())
        else:
            snapshot[relative] = ("other", None)
    return snapshot


def test_failed_load_has_no_problem_tree_write_side_effects():
    with tempfile.TemporaryDirectory() as t:
        d = _make(t)
        (d / "metrics.yaml").write_text("broken: [", encoding="utf-8")
        before = _problem_tree_snapshot(d)

        with pytest.raises(ValueError, match="metrics.yaml"):
            load_problem(d)

        assert _problem_tree_snapshot(d) == before


def test_rejects_windows_junction_in_seed_workspace(tmp_path):
    if sys.platform != "win32":
        pytest.skip("Windows junction test")

    d = _make(tmp_path)
    for f in (d / "initial_programs").glob("*.py"):
        f.unlink()
    seed = d / "initial_programs" / "seed_a"
    seed.mkdir()
    (seed / "main.py").write_text("value = 1\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.py").write_text("secret = True\n", encoding="utf-8")
    link = seed / "linked"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.skip(f"junction creation is unavailable: {result.stderr or result.stdout}")

    with pytest.raises(ProblemLoadError) as excinfo:
        load_problem(d)
    assert excinfo.value.reason is ProblemLoadReason.LINK


# ---------------------------------------------------------------------------
# Problem-local context (libreevolve.problems.context_loader)
# ---------------------------------------------------------------------------

from libreevolve.core.candidate_runner import CandidateRunnerConfigError
from libreevolve.core.config import Config
from libreevolve.core.database import validate_context_policy, validate_context_sources
from libreevolve.core.evidence_partition import HeldOutIsolationError
from libreevolve.core.prompt import validate_direct_context_files
from libreevolve.problems.context_loader import (
    CONTEXT_POLICY_SCHEMA,
    MAX_CONTEXT_CHARS_PER_SOURCE,
    ContextLoadError,
    ContextLoadFailure,
    load_context_files,
)

_EXAMPLES_ROOT = Path(__file__).resolve().parents[2] / "libreevolve" / "problems" / "examples"


_RUNNER_EXAMPLES = frozenset({
    "candidate_runner_c",
    "candidate_runner_cpp",
    "candidate_runner_rust",
    "candidate_runner_expression",
    "candidate_runner_python_oci",
})


def _example_problem_dirs() -> list[Path]:
    return sorted(
        path for path in _EXAMPLES_ROOT.iterdir()
        if path.is_dir() and (path / "task_description.txt").is_file()
    )


def _context(problem: Path) -> Path:
    context = problem / "context"
    context.mkdir(exist_ok=True)
    return context


def _write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _context_error(problem: Path) -> ContextLoadError:
    with pytest.raises(ContextLoadError) as info:
        load_context_files(problem)
    return info.value


def test_every_bundled_example_loads_byte_identically():
    examples = _example_problem_dirs()
    assert examples, "expected bundled problem examples"
    for problem_dir in examples:
        first = load_problem(problem_dir)
        second = load_problem(problem_dir)
        assert first.prompt_material() == second.prompt_material()
        assert first.task_description == (problem_dir / "task_description.txt").read_text(
            encoding="utf-8"
        )
        seed_root = problem_dir / "initial_programs"
        for workspace, source in zip(first.initial_workspaces, first.initial_workspace_sources):
            # Seed text is the file's text (line endings aside: checkouts may use CRLF).
            seed_file = problem_dir / source["seed_source_path"]
            if seed_file.is_file():
                on_disk = seed_file.read_bytes().decode("utf-8").replace("\r\n", "\n")
                assert workspace.code.replace("\r\n", "\n") == on_disk
        assert seed_root.is_dir()
        assert [pin.to_record() for pin in first.seed_pins] == [
            pin.to_record() for pin in second.seed_pins
        ]
        # No context/ directory: the pre-context representation is unchanged.
        assert (first.context_files, first.context_sources, first.context_policy) == (
            {}, [], {},
        )
        if problem_dir.name in _RUNNER_EXAMPLES:
            # The candidate_runner examples are the only ones that declare runners.
            (stage,) = first.spec.candidate_runner_stages
            assert [r["language"] for r in first.candidate_language_runners] == [
                stage.language_runner
            ]
            assert [b["name"] for b in first.candidate_build_systems] == [stage.build_system]
            assert first.candidate_language_runners == second.candidate_language_runners
            assert first.candidate_build_systems == second.candidate_build_systems
        else:
            assert first.candidate_language_runners == []
            assert first.candidate_build_systems == []
    assert _RUNNER_EXAMPLES <= {path.name for path in examples}


def test_missing_context_directory_is_empty(tmp_path):
    problem = _make(tmp_path)
    assert load_context_files(problem) == ({}, [], {})


def test_context_text_sources_load_sorted_with_provenance(tmp_path):
    problem = _make(tmp_path)
    context = _context(problem)
    _write_bytes(context / "notes.md", b"# Notes\r\nline two\r\n")
    _write_bytes(context / "ref" / "helper.py", b"def helper():\n    return 1\n")
    _write_bytes(context / "a.txt", "caf\u00e9 \u2264 1\n".encode("utf-8"))
    _write_bytes(context / "paper.pdf", b"%PDF-1.4 not parsed")
    _write_bytes(context / ".hidden.md", b"hidden")
    _write_bytes(context / "__pycache__" / "x.py", b"cache")
    _write_bytes(context / "context.yaml", b"include: ['**']\n")

    files, sources, policy = load_context_files(problem)

    assert list(files) == ["a.txt", "notes.md", "ref/helper.py"]
    assert files["notes.md"] == "# Notes\nline two\n"
    assert files["a.txt"] == "caf\u00e9 \u2264 1\n"
    by_path = {source["path"]: source for source in sources}
    assert by_path["notes.md"]["sha256"] == hashlib.sha256(
        b"# Notes\r\nline two\r\n"
    ).hexdigest()
    assert by_path["notes.md"]["bytes"] == len(b"# Notes\r\nline two\r\n")
    assert by_path["ref/helper.py"]["source_type"] == "py"
    assert not any(source["redacted"] or source["truncated"] for source in sources)
    reasons = {item["path"]: item["reason"] for item in policy["skipped"]}
    assert reasons == {
        ".hidden.md": "hidden",
        "__pycache__": "ignored",
        "paper.pdf": "unsupported_type",
    }
    assert policy["schema"] == CONTEXT_POLICY_SCHEMA
    assert policy["manifest"] == "context.yaml"
    assert policy["selected_count"] == 3
    # Provenance passes the run manifest's strict validators and prompt layer.
    assert validate_context_sources(sources) == sources
    assert validate_context_policy(policy) == policy
    assert validate_direct_context_files(files) == files


def test_load_problem_exposes_context_to_prompts(tmp_path):
    problem = _make(tmp_path)
    _write_bytes(_context(problem) / "hint.md", b"Pack the largest items first.\n")
    loaded = load_problem(problem)
    assert loaded.context_files == {"hint.md": "Pack the largest items first.\n"}
    assert loaded.context_sources[0]["path"] == "hint.md"
    assert loaded.context_policy["enabled"] is True
    assert loaded.prompt_material()["context file 'hint.md'"] == loaded.context_files["hint.md"]


def test_context_secret_content_is_redacted_before_excerpting(tmp_path):
    problem = _make(tmp_path)
    token = "sk-" + "Z" * 24
    _write_bytes(
        _context(problem) / "setup.md",
        f"Use api_key = 'hunter2hunter2' and {token} here.\n".encode("utf-8"),  # pragma: allowlist secret
    )
    files, sources, _ = load_context_files(problem)
    assert "hunter2hunter2" not in files["setup.md"]
    assert token not in files["setup.md"]
    assert "[REDACTED]" in files["setup.md"]
    assert sources[0]["redacted"] is True


def test_context_secret_like_path_is_rejected(tmp_path):
    problem = _make(tmp_path)
    _write_bytes(_context(problem) / "token=abcdef.txt", b"x")
    error = _context_error(problem)
    assert error.code is ContextLoadFailure.SECRET_PATH
    assert "abcdef" not in str(error)


def test_context_truncates_long_sources_within_prompt_bound(tmp_path):
    problem = _make(tmp_path)
    _write_bytes(_context(problem) / "long.txt", b"x" * 20_000)
    files, sources, _ = load_context_files(problem)
    rendered = files["long.txt"]
    assert len(rendered) <= MAX_CONTEXT_CHARS_PER_SOURCE
    assert "context truncated" in rendered
    assert sources[0]["truncated"] is True
    assert sources[0]["chars_original"] == 20_000
    assert sources[0]["omitted_chars"] == 20_000 - rendered.index("\n...")
    validate_direct_context_files(files)


def test_context_manifest_limits_truncation(tmp_path):
    problem = _make(tmp_path)
    context = _context(problem)
    _write_bytes(context / "context.yml", b"max_chars_per_source: 100\n")
    _write_bytes(context / "long.md", b"y" * 500)
    files, _, policy = load_context_files(problem)
    assert len(files["long.md"]) <= 100
    assert policy["max_chars_per_source"] == 100


def test_context_include_and_exclude_patterns(tmp_path):
    problem = _make(tmp_path)
    context = _context(problem)
    _write_bytes(
        context / "context.yaml",
        b"include: ['docs/**', 'top.md']\nexclude: ['docs/drafts']\n",
    )
    _write_bytes(context / "top.md", b"top")
    _write_bytes(context / "other.md", b"other")
    _write_bytes(context / "docs" / "a.md", b"a")
    _write_bytes(context / "docs" / "deep" / "b.txt", b"b")
    _write_bytes(context / "docs" / "drafts" / "c.md", b"c")
    files, _, policy = load_context_files(problem)
    assert list(files) == ["docs/a.md", "docs/deep/b.txt", "top.md"]
    reasons = {item["path"]: item["reason"] for item in policy["skipped"]}
    assert reasons == {"docs/drafts": "excluded", "other.md": "not_included"}


@pytest.mark.parametrize("pattern", ["../task_description.txt", "/etc/passwd", "a/../../b",
                                     "C:/x", "a\\b"])
def test_context_manifest_patterns_cannot_escape(tmp_path, pattern):
    problem = _make(tmp_path)
    (_context(problem) / "context.yaml").write_text(
        yaml.safe_dump({"include": [pattern]}), encoding="utf-8"
    )
    assert _context_error(problem).code is ContextLoadFailure.PATH_TRAVERSAL


@pytest.mark.parametrize(("manifest", "fragment"), [
    ("surprise: 1\n", "unsupported context manifest fields"),
    ("on_source_failure: ignore\n", "on_source_failure"),
    ("max_bytes_per_source: 0\n", "max_bytes_per_source"),
    ("max_chars_per_source: 999999\n", "max_chars_per_source"),
    ("max_context_depth: true\n", "max_context_depth"),
    ("include: 3\n", "include must be"),
    ("- not a mapping\n", "must be a mapping"),
    ("include: [a\n", "context.yaml"),
])
def test_context_manifest_is_strict(tmp_path, manifest, fragment):
    problem = _make(tmp_path)
    (_context(problem) / "context.yaml").write_text(manifest, encoding="utf-8")
    error = _context_error(problem)
    assert error.code is ContextLoadFailure.MANIFEST_INVALID
    assert fragment in str(error)


def test_context_rejects_two_manifests(tmp_path):
    problem = _make(tmp_path)
    context = _context(problem)
    _write_bytes(context / "context.yaml", b"{}\n")
    _write_bytes(context / "context.yml", b"{}\n")
    assert _context_error(problem).code is ContextLoadFailure.MANIFEST_INVALID


def test_context_rejects_oversized_binary_and_non_utf8_sources(tmp_path):
    problem = _make(tmp_path)
    context = _context(problem)
    _write_bytes(context / "context.yaml", b"max_bytes_per_source: 16\n")
    _write_bytes(context / "big.txt", b"z" * 17)
    assert _context_error(problem).code is ContextLoadFailure.OVERSIZED
    (context / "big.txt").unlink()
    _write_bytes(context / "blob.txt", b"ab\x00cd")
    assert _context_error(problem).code is ContextLoadFailure.BINARY
    (context / "blob.txt").unlink()
    _write_bytes(context / "latin.txt", b"caf\xe9")
    assert _context_error(problem).code is ContextLoadFailure.NOT_UTF8


def test_context_skip_policy_records_bounded_diagnostics(tmp_path):
    problem = _make(tmp_path)
    context = _context(problem)
    _write_bytes(
        context / "context.yaml",
        b"max_bytes_per_source: 16\non_source_failure: skip\n",
    )
    _write_bytes(context / "big.txt", b"z" * 17)
    _write_bytes(context / "blob.md", b"\x00")
    _write_bytes(context / "latin.py", b"\xff")
    _write_bytes(context / "ok.md", b"fine")
    files, _, policy = load_context_files(problem)
    assert files == {"ok.md": "fine"}
    reasons = {item["path"]: item["reason"] for item in policy["skipped"]}
    assert reasons == {
        "big.txt": ContextLoadFailure.OVERSIZED.value,
        "blob.md": ContextLoadFailure.BINARY.value,
        "latin.py": ContextLoadFailure.NOT_UTF8.value,
    }


def test_context_total_bytes_are_bounded(tmp_path):
    problem = _make(tmp_path)
    context = _context(problem)
    _write_bytes(context / "context.yaml", b"max_total_bytes: 10\n")
    _write_bytes(context / "a.txt", b"123456")
    _write_bytes(context / "b.txt", b"123456")
    assert _context_error(problem).code is ContextLoadFailure.TOTAL_OVERSIZED


def test_context_entry_and_depth_bombs_fail_closed(tmp_path):
    problem = _make(tmp_path)
    context = _context(problem)
    _write_bytes(context / "context.yaml", b"max_context_entries: 3\n")
    for index in range(4):
        _write_bytes(context / f"f{index}.txt", b"x")
    assert _context_error(problem).code is ContextLoadFailure.TOO_MANY_ENTRIES

    (tmp_path / "deep").mkdir()
    deep_problem = _make(tmp_path / "deep")
    deep = _context(deep_problem)
    _write_bytes(deep / "context.yaml", b"max_context_depth: 2\n")
    _write_bytes(deep / "a" / "b" / "c.txt", b"x")
    assert _context_error(deep_problem).code is ContextLoadFailure.TOO_DEEP


def test_context_file_symlink_escaping_problem_is_rejected(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("private", encoding="utf-8")
    (tmp_path / "problem").mkdir()
    problem = _make(tmp_path / "problem")
    _symlink_or_skip(_context(problem) / "leak.txt", outside)
    error = _context_error(problem)
    assert error.code is ContextLoadFailure.LINK
    with pytest.raises(ProblemLoadError) as excinfo:
        load_problem(problem)
    assert excinfo.value.reason is ProblemLoadReason.LINK
    assert excinfo.value.path == "context/leak.txt"


def test_context_directory_symlinks_are_rejected(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.md").write_text("private", encoding="utf-8")
    (tmp_path / "problem").mkdir()
    problem = _make(tmp_path / "problem")
    _symlink_or_skip(problem / "context", outside, target_is_directory=True)
    assert _context_error(problem).code is ContextLoadFailure.LINK

    (tmp_path / "nested").mkdir()
    nested = _make(tmp_path / "nested")
    _symlink_or_skip(_context(nested) / "sub", outside, target_is_directory=True)
    assert _context_error(nested).code is ContextLoadFailure.LINK


def test_context_must_be_a_directory(tmp_path):
    problem = _make(tmp_path)
    (problem / "context").write_text("not a directory", encoding="utf-8")
    assert _context_error(problem).code is ContextLoadFailure.NOT_A_DIRECTORY


def test_context_rejects_unicode_duplicate_labels(tmp_path):
    problem = _make(tmp_path)
    context = _context(problem)
    _write_bytes(context / "caf\u00e9.md", b"composed")
    try:
        _write_bytes(context / "cafe\u0301.md", b"decomposed")
    except OSError as exc:
        pytest.skip(f"filesystem cannot hold both spellings: {exc}")
    if len(os.listdir(context)) < 2:
        pytest.skip("filesystem normalizes Unicode file names")
    assert _context_error(problem).code is ContextLoadFailure.DUPLICATE_PATH


def test_context_never_admits_held_out_copies(tmp_path):
    problem = _make(tmp_path)
    secret_case = b"held-out case 17: 3 5 8 13 21 34\n"
    _write_bytes(problem / "held_out" / "case.txt", secret_case)
    _write_bytes(_context(problem) / "copy.txt", secret_case.replace(b"\n", b"\r\n"))
    with pytest.raises(ContextLoadError) as info:
        load_problem(problem)
    assert info.value.code is ContextLoadFailure.HELD_OUT_COPY


def test_context_never_embeds_held_out_text(tmp_path):
    problem = _make(tmp_path)
    _write_bytes(problem / "held_out" / "case.txt", b"held-out case 17: 3 5 8 13 21 34\n")
    _write_bytes(
        _context(problem) / "notes.md",
        b"Background.\nheld-out case 17: 3 5 8 13 21 34\nMore.\n",
    )
    with pytest.raises(HeldOutIsolationError, match="held_out_prompt_leak|held-out"):
        load_problem(problem)


# ---------------------------------------------------------------------------
# candidate_runner declarations and multi-file seed workspaces
# ---------------------------------------------------------------------------

_LOADER_RUNNER = {
    "language": "Expression",
    "file_patterns": ["solution.expr"],
    "runner_command": ["{python}", "-I", "{workspace}/run.py", "{primary}"],
    "execution_status": "executable_local_subprocess",
}
_LOADER_BUILD = {
    "name": "C_Compiler",
    "build_files": ["solution.c", "toolchain.lock"],
    "build_command": ["{toolchain}", "-O2", "solution.c", "-o", "program.exe"],
    "artifact_patterns": ["program.exe"],
    "toolchain_candidates": ["clang", "gcc", "cc"],
    "dependency_lock_sha256": {"toolchain.lock": "a" * 64},
    "execution_status": "executable_local_subprocess",
}


def _write_runner_config(problem: Path, **overrides) -> dict:
    raw = {
        "candidate_language_runners": [dict(_LOADER_RUNNER)],
        "candidate_build_systems": [dict(_LOADER_BUILD)],
    }
    raw.update(overrides)
    (problem / "config.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
    return raw


def test_loader_produces_candidate_runner_definitions_config_accepts(tmp_path):
    problem = _make(tmp_path)
    raw = _write_runner_config(problem)
    loaded = load_problem(problem)
    assert [item["language"] for item in loaded.candidate_language_runners] == ["expression"]
    assert [item["name"] for item in loaded.candidate_build_systems] == ["c_compiler"]
    # The definitions are exactly what the strict Config validation produces.
    config = Config(
        candidate_language_runners=raw["candidate_language_runners"],
        candidate_build_systems=raw["candidate_build_systems"],
    )
    assert loaded.candidate_language_runners == config.candidate_language_runners
    assert loaded.candidate_build_systems == config.candidate_build_systems
    # Normalized declarations validate again unchanged, and a run-level
    # candidate_runner stage can bind to them under Config's strict checks.
    again = Config(
        candidate_language_runners=loaded.candidate_language_runners,
        candidate_build_systems=loaded.candidate_build_systems,
        eval_stages=[{"name": "run_c", "mode": "candidate_runner",
                      "language_runner": "EXPRESSION", "build_system": "C_Compiler"}],
    )
    assert again.candidate_language_runners == loaded.candidate_language_runners
    assert again.candidate_build_systems == loaded.candidate_build_systems


@pytest.mark.parametrize(("overrides", "fragment"), [
    ({"candidate_language_runners": [copy.deepcopy(_LOADER_RUNNER) for _ in range(2)]},
     "duplicate candidate language runner"),
    ({"candidate_build_systems": [{**_LOADER_BUILD, "toolchain_candidates": []}]},
     "no toolchain_candidates"),
    ({"candidate_language_runners": [{**_LOADER_RUNNER, "runner_command": ["{cwd}/x"]}]},
     "unknown placeholder"),
    ({"candidate_build_systems": "make"}, "must be a list"),
])
def test_loader_rejects_invalid_candidate_runner_definitions(tmp_path, overrides, fragment):
    problem = _make(tmp_path)
    _write_runner_config(problem, **overrides)
    with pytest.raises(CandidateRunnerConfigError, match=fragment) as info:
        load_problem(problem)
    assert "config.yaml" in str(info.value)


def test_loader_without_runner_declarations_keeps_empty_definitions(tmp_path):
    problem = _make(tmp_path)
    (problem / "config.yaml").write_text("population_size: 4\n", encoding="utf-8")
    loaded = load_problem(problem)
    assert loaded.candidate_language_runners == []
    assert loaded.candidate_build_systems == []


def test_loader_multi_file_workspace_with_seed_policy(tmp_path):
    problem = _make(tmp_path)
    seeds = problem / "initial_programs"
    (seeds / "seed.py").unlink()
    workspace = seeds / "solver"
    (workspace / "pkg").mkdir(parents=True)
    (workspace / "main.py").write_text("from pkg import util\n", encoding="utf-8")
    (workspace / "pkg" / "util.py").write_text("VALUE = 2\n", encoding="utf-8")
    (workspace / "helper.py").write_text("SCRATCH = 1\n", encoding="utf-8")
    (seeds / "seed_policy.yaml").write_text(
        "primary_file: main.py\nexclude: ['solver/helper.py']\n", encoding="utf-8"
    )
    loaded = load_problem(problem)
    assert len(loaded.initial_workspaces) == 1
    seed = loaded.initial_workspaces[0]
    assert seed.primary_file == "main.py"
    assert set(seed.files) == {"main.py", "pkg/util.py"}
    assert loaded.initial_programs == ["from pkg import util\n"]
    assert loaded.initial_workspace_policy


# Problem-level ``mode: candidate_runner`` stages (#594)
# ---------------------------------------------------------------------------

_PY_RUNNER = {
    "language": "Python_Text",
    "file_patterns": ["solution.py"],
    "runner_command": ["{python}", "-I", "-B", "{primary}"],
    "execution_status": "executable_local_subprocess",
}
_PY_RUNNER_STAGE = {
    "name": "run_python",
    "mode": "candidate_runner",
    "language_runner": "PYTHON_TEXT",
    "timeout_sec": 30,
}
_RUNNER_SCORER = (
    "def evaluate(code, workspace, stage):\n"
    "    record = stage.get('candidate_runner') or {}\n"
    "    runner = record.get('runner') or {}\n"
    "    if record.get('status') != 'completed' or runner.get('returncode') != 0:\n"
    "        return {'score': 0.0, 'is_valid': False}\n"
    "    value = float(str(runner.get('stdout', '')).strip())\n"
    "    return {'score': 1.0 / (1.0 + abs(value - 42.0)), 'is_valid': True}\n"
)


def _write_runner_stage_problem(tmp_path: Path, **config) -> Path:
    problem = _make(tmp_path)
    seeds = problem / "initial_programs"
    (seeds / "seed.py").unlink()
    (seeds / "solution.py").write_text("print(6 * 7)\n", encoding="utf-8")
    (problem / "validate.py").write_text(_RUNNER_SCORER, encoding="utf-8")
    raw = {
        "candidate_language_runners": [dict(_PY_RUNNER)],
        "eval_stages": [dict(_PY_RUNNER_STAGE)],
    }
    raw.update(config)
    (problem / "config.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
    return problem


def test_loader_accepts_problem_level_candidate_runner_stage(tmp_path):
    from libreevolve.problems.problem_spec import StageMode

    problem = _write_runner_stage_problem(tmp_path)
    before = _problem_tree_snapshot(problem)
    loaded = load_problem(problem)
    assert loaded.spec is not None
    (stage,) = loaded.spec.stages
    assert stage.mode is StageMode.CANDIDATE_RUNNER
    assert (stage.name, stage.language_runner, stage.build_system) == (
        "run_python", "python_text", None,
    )
    assert loaded.spec.candidate_runner_stages == (stage,)
    assert [item["language"] for item in loaded.candidate_language_runners] == [
        "python_text"
    ]
    # Bindings are checked on a copy: config.yaml and the tree stay as written.
    assert _problem_tree_snapshot(problem) == before


@pytest.mark.parametrize(("stage", "config", "exc", "fragment"), [
    ({"language_runner": "cobol"}, {}, CandidateRunnerConfigError,
     "references unknown candidate language runner 'cobol'"),
    ({"build_system": "make"}, {}, CandidateRunnerConfigError,
     "references unknown candidate build system 'make'"),
    ({"language_runner": None}, {}, ValueError,
     r"eval_stages\[0\]\.language_runner is required"),
    ({}, {"candidate_language_runners": None}, CandidateRunnerConfigError,
     "references unknown candidate language runner"),
    ({}, {"candidate_language_runners": [
        {**_PY_RUNNER, "execution_status": "declared_metadata_only"}]},
     CandidateRunnerConfigError, "must reference an 'executable_local_subprocess'"),
    ({}, {"validator_network_policy": "deny"}, CandidateRunnerConfigError,
     "requires validator_network_policy='host'"),
    ({"eval_inputs": {"x": 1}}, {}, ValueError, "requires mode='embedded_evaluate'"),
])
def test_loader_rejects_invalid_problem_level_runner_stage(
    tmp_path, stage, config, exc, fragment
):
    merged = {**_PY_RUNNER_STAGE, **stage}
    merged = {key: value for key, value in merged.items() if value is not None}
    problem = _write_runner_stage_problem(tmp_path, eval_stages=[merged], **config)
    before = _problem_tree_snapshot(problem)
    with pytest.raises(exc, match=fragment):
        load_problem(problem)
    assert _problem_tree_snapshot(problem) == before


def test_loader_rejects_oci_runner_build_without_digest_pin(tmp_path):
    build = {
        "name": "oci_python",
        "build_files": ["solution.py"],
        "build_command": ["python3", "-c", "pass"],
        "execution_environment": {
            "type": "oci_container_v1",
            "image": "docker.io/library/python:3.12",
        },
        "execution_status": "executable_local_subprocess",
    }
    runner = {**_PY_RUNNER, "runner_command": ["python3", "{primary}"]}
    problem = _write_runner_stage_problem(
        tmp_path,
        candidate_language_runners=[runner],
        candidate_build_systems=[build],
        eval_stages=[{**_PY_RUNNER_STAGE, "build_system": "oci_python"}],
    )
    with pytest.raises(CandidateRunnerConfigError, match="pinned with") as info:
        load_problem(problem)
    assert "config.yaml" in str(info.value)


def test_loader_runner_stage_without_validate_py_fails_closed(tmp_path):
    problem = _write_runner_stage_problem(tmp_path)
    (problem / "validate.py").unlink()
    with pytest.raises(FileNotFoundError, match="validate.py"):
        load_problem(problem)


def test_problem_rejects_spec_runner_stage_without_declaration(tmp_path):
    loaded = load_problem(_write_runner_stage_problem(tmp_path))
    fields = {
        "name": loaded.name,
        "task_description": loaded.task_description,
        "metrics": [dict(metric) for metric in loaded.metrics],
        "primary_metric": loaded.primary_metric,
        "primary_bounds": loaded.primary_bounds,
        "validate_path": loaded.validate_path,
        "initial_programs": loaded.initial_programs,
        "problem_dir": loaded.problem_dir,
        "spec": loaded.spec,
    }
    with pytest.raises(ValueError, match="not a declared candidate language runner"):
        Problem(**fields)
    rebuilt = Problem(
        **fields, candidate_language_runners=loaded.candidate_language_runners
    )
    assert rebuilt.spec is loaded.spec


def test_loaded_runner_stage_problem_evaluates_offline(tmp_path):
    """A host_subprocess_v1 Python runner stage loads and the evaluator runs it."""
    from libreevolve import cli
    from libreevolve.core.evaluator import CascadeEvaluator

    problem = load_problem(_write_runner_stage_problem(tmp_path))
    config = cli._build_config(problem)
    evaluator = CascadeEvaluator(
        problem,
        stages=config.eval_stages,
        candidate_language_runners=config.candidate_language_runners,
        candidate_build_systems=config.candidate_build_systems,
        external_command_policy=config.external_command_policy,
    )
    workspace = problem.initial_workspaces[0]
    assert workspace.primary_file == "solution.py"
    result = evaluator.evaluate(workspace, None)
    assert result.is_valid is True, result.error
    assert result.fitness == 1.0
    record = result.metadata["candidate_runner"]
    assert record["execution_environment"]["type"] == "host_subprocess_v1"
    assert record["status"] == "completed"
    assert record["build"] is None
    assert record["runner"]["stdout"].strip() == "42"
