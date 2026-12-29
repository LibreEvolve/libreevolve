"""Materialize a small, explicitly supported subset of the audited math catalog."""
from __future__ import annotations

from contextlib import suppress
from importlib.resources import files
from pathlib import Path
import shutil
import tempfile
from typing import Mapping

from libreevolve.problems.loader import load_problem
from .combinatorial_geometry import baseline_spherical_code
from .math_67_registry import load_registry


_CIRCLE_ID = "ae-math-36"
_SPHERICAL_ID = "ae-math-34"
_CIRCLE_PARAMETERS = {"n": 26}
_SPHERICAL_PARAMETERS = {"n": 12, "dimension": 3}


def _spherical_seed(n: int, dimension: int) -> str:
    points = baseline_spherical_code(n, dimension)
    rows = [
        "    (" + ", ".join(f"Fraction({value.numerator}, {value.denominator})" for value in point) + "),"
        for point in points
    ]
    return (
        '"""Rational baseline for the bounded spherical-code instance."""\n'
        "from fractions import Fraction\n\n"
        "# EVOLVE-BLOCK-START solve\n"
        "def solve():\n"
        "    return [\n"
        + "\n".join(rows)
        + "\n    ]\n"
        "# EVOLVE-BLOCK-END\n"
    )


def _spherical_validator(n: int, dimension: int) -> str:
    return f'''"""Validator for the fixed rational spherical-code instance."""
n = {n}
dimension = {dimension}

def evaluate(code: str) -> dict:
    namespace = {{"__name__": "_math_67_candidate"}}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)
        solve = namespace.get("solve")
        if not callable(solve):
            return {{"is_valid": False, "max_signed_squared_cosine": 0.0}}
        points = solve()
        from libreevolve.problems.benchmarks.combinatorial_geometry import verify_spherical_code
        verdict = verify_spherical_code(points, dimension=dimension, n=n)
        value = float(verdict.exact_value) if verdict.exact_value is not None else 0.0
        return {{"is_valid": verdict.valid, "max_signed_squared_cosine": value}}
    except BaseException:
        return {{"is_valid": False, "max_signed_squared_cosine": 0.0}}
'''


def _problem_files(problem_id: str, parameters: Mapping[str, int]) -> dict[str, str]:
    if problem_id == _CIRCLE_ID:
        if dict(parameters) != _CIRCLE_PARAMETERS:
            raise ValueError(f"{problem_id} requires parameters {_CIRCLE_PARAMETERS}")
        resources = files("libreevolve.problems.examples.circle_packing")
        return {
            "task_description.txt": resources.joinpath("task_description.txt").read_text(encoding="utf-8"),
            "metrics.yaml": resources.joinpath("metrics.yaml").read_text(encoding="utf-8"),
            "validate.py": resources.joinpath("validate.py").read_text(encoding="utf-8"),
            "initial_programs/seed.py": resources.joinpath("initial_programs/seed.py").read_text(encoding="utf-8"),
            "config.yaml": "{}\n",
        }
    if problem_id == _SPHERICAL_ID:
        if dict(parameters) != _SPHERICAL_PARAMETERS:
            raise ValueError(f"{problem_id} requires parameters {_SPHERICAL_PARAMETERS}")
        n, dimension = _SPHERICAL_PARAMETERS["n"], _SPHERICAL_PARAMETERS["dimension"]
        return {
            "task_description.txt": (
                f"Place exactly {n} points on the unit sphere in R^{dimension}. "
                "Improve the minimum angular separation. The validator minimizes "
                "the maximum signed squared cosine over all point pairs. "
                "Implement solve() returning the point coordinates.\n"
            ),
            "metrics.yaml": """metrics:
  - name: max_signed_squared_cosine
    direction: minimize
    primary: true
    bounds: [-1.0, 1.0]
""",
            "validate.py": _spherical_validator(n, dimension),
            "initial_programs/seed.py": _spherical_seed(n, dimension),
            "config.yaml": "{}\n",
        }
    # Validate the ID against the catalog for a stable error and to ensure this
    # builder never treats arbitrary source records as executable instructions.
    load_registry().lookup(problem_id)
    raise ValueError(f"no local problem builder for {problem_id}")


def build_problem(
    problem_id: str,
    destination: str | Path,
    *,
    parameters: Mapping[str, int],
) -> Path:
    """Build one supported audited instance at a fresh destination.

    Files are staged and loaded before an exclusive destination reservation.
    A failed copy removes every file created by this call.
    """
    if not isinstance(problem_id, str):
        raise TypeError("problem_id must be a string")
    if not isinstance(parameters, Mapping) or any(type(v) is not int for v in parameters.values()):
        raise TypeError("parameters must map names to integer values")
    destination = Path(destination)
    if not destination.parent.is_dir():
        raise FileNotFoundError(f"destination parent does not exist: {destination.parent}")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    files_to_write = _problem_files(problem_id, parameters)

    with tempfile.TemporaryDirectory(prefix=".math-67-build-", dir=destination.parent) as temp:
        staging = Path(temp) / "problem"
        staging.mkdir()
        for relative, content in files_to_write.items():
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        load_problem(staging)

        destination.mkdir()
        created_files: list[Path] = []
        created_dirs: list[Path] = []
        try:
            for relative in files_to_write:
                source = staging / relative
                target = destination / relative
                if target.parent != destination and target.parent not in created_dirs:
                    target.parent.mkdir()
                    created_dirs.append(target.parent)
                with source.open("rb") as input_file, target.open("xb") as output:
                    created_files.append(target)
                    shutil.copyfileobj(input_file, output)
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


__all__ = ["build_problem"]
