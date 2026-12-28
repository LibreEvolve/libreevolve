"""Create a small offline Python problem that can be adapted to a real task.

The destination must not exist and its parent must already exist. A template is
loaded before the destination is reserved; concurrent creators cannot overwrite
one another. Local candidate execution has the same permissions as the user.
"""

from contextlib import suppress
from pathlib import Path
import tempfile

from libreevolve.problems.loader import load_problem


_TASK = """Improve solve(value) to return the absolute value of an integer.
The independent validator checks several positive, negative and zero inputs.
Replace this example and its validation cases with your own problem.
"""
_SEED = '''"""Seed implementation for the example problem."""

# EVOLVE-BLOCK-START solve
def solve(value):
    return abs(value)
# EVOLVE-BLOCK-END
'''
_VALIDATOR = '''"""Independent example cases; replace these when adapting the task."""


def evaluate(code):
    cases = ((-7, 7), (-1, 1), (0, 0), (2, 2), (9, 9))
    namespace = {}
    try:
        exec(compile(code, "candidate.py", "exec"), namespace)
        solve = namespace["solve"]
    except Exception:
        solve = None
    correct = 0
    if solve is not None:
        for value, expected in cases:
            try:
                if solve(value) == expected:
                    correct += 1
            except Exception:
                pass
    errors = len(cases) - correct
    return {"is_valid": errors == 0, "accuracy": correct / len(cases) COST}
'''
_TEST = '''"""Starting point for extending the validator's offline cases."""
from contextlib import suppress
from pathlib import Path
import importlib.util


def test_seed_passes():
    root = Path(__file__).parent
    spec = importlib.util.spec_from_file_location("problem_validator", root / "validate.py")
    validator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(validator)
    seed = (root / "initial_programs" / "seed.py").read_text(encoding="utf-8")
    assert validator.evaluate(seed)["is_valid"]
    assert not validator.evaluate(seed.replace("return abs(value)", "return 0"))["is_valid"]
'''


def create_problem(destination: str | Path, *, multi_objective: bool = False) -> Path:
    """Generate a Python problem at a new path and return that path.

    With ``multi_objective``, mean aggregation combines maximized accuracy and
    minimized error rate. Both metrics are independently computed by the validator.
    """
    destination = Path(destination)
    metrics = """metrics:
  - name: accuracy
    direction: maximize
    primary: true
    bounds: [0.0, 1.0]
"""
    if multi_objective:
        metrics += """  - name: error_rate
    direction: minimize
    bounds: [0.0, 1.0]
fitness_aggregation: mean
"""
    files = {
        "task_description.txt": _TASK,
        "metrics.yaml": metrics,
        "validate.py": _VALIDATOR.replace(
            " COST", ', "error_rate": errors / len(cases)' if multi_objective else ""
        ),
        "initial_programs/seed.py": _SEED,
        "config.yaml": "{}\n",
        "test_template.py": _TEST,
    }
    # Stage beside the destination, so failed validation never publishes a
    # partial problem or touches an existing destination.
    with tempfile.TemporaryDirectory(prefix=".problem-scaffold-", dir=destination.parent) as tmp:
        staging = Path(tmp) / "problem"
        staging.mkdir()
        for name, content in files.items():
            path = staging / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        load_problem(staging)
        # mkdir is an exclusive reservation, including against dangling links.
        destination.mkdir()
        created_files: list[Path] = []
        created_dirs: list[Path] = []
        try:
            for name in files:
                target = destination / name
                if target.parent != destination and target.parent not in created_dirs:
                    target.parent.mkdir()
                    created_dirs.append(target.parent)
                with target.open("x", encoding="utf-8") as output:
                    created_files.append(target)
                    output.write((staging / name).read_text(encoding="utf-8"))
        except BaseException:
            for path in reversed(created_files):
                with suppress(OSError):
                    path.unlink(missing_ok=True)
            for path in reversed(created_dirs):
                with suppress(OSError):
                    path.rmdir()
            with suppress(OSError):
                destination.rmdir()
            raise
    return destination
