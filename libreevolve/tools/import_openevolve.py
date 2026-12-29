"""Internal, read-only inspection of a narrow OpenEvolve Python layout.

This produces a proposal only: it never imports source, transfers config values,
creates a destination, or infers metric semantics. The caller supplies directions.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml

from libreevolve.core.candidate import extract_evolve_skeleton
from libreevolve.core.yaml_utils import safe_load_unique
from libreevolve.problems.problem_spec import ObjectiveSpec


@dataclass(frozen=True)
class ConversionPlan:
    """Relative source paths and changes requiring a future converter."""

    seed: Path
    evaluator: Path
    config: Path
    expects_candidate_path: bool
    marker_action: str
    metrics: tuple[tuple[str, str], ...]


def _read(root: Path, name: str) -> str:
    path = root / name
    # Reject all links, including links that happen to point inside the root.
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{name} must be a regular file, not a link")
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"cannot read {name} as UTF-8") from exc


def _parse_python(source: str, name: str) -> ast.Module:
    try:
        tree = ast.parse(source, filename=name)
        compile(tree, name, "exec", dont_inherit=True)
        return tree
    except (SyntaxError, ValueError) as exc:
        raise ValueError(f"invalid Python in {name}") from exc


def _expects_path(tree: ast.Module) -> bool:
    entries = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "evaluate"]
    if len(entries) != 1 or not isinstance(entries[0], ast.FunctionDef):
        raise ValueError("expected one synchronous top-level evaluate function")
    entry = entries[0]
    args = entry.args
    positional = [*args.posonlyargs, *args.args]
    if (entry.decorator_list or len(positional) > 1 or args.defaults or args.kwonlyargs
            or args.vararg or args.kwarg):
        raise ValueError("unsupported evaluate signature")
    # A generator is not a synchronous evaluator returning a result.
    if any(isinstance(node, (ast.Yield, ast.YieldFrom)) for node in ast.walk(entry)):
        raise ValueError("generator evaluate is unsupported")
    # Rebindings make the statically identified entry point ambiguous.
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "evaluate" and isinstance(node.ctx, (ast.Store, ast.Del)):
            raise ValueError("ambiguous evaluate binding")
        if (isinstance(node, (ast.MatchAs, ast.MatchStar, ast.ExceptHandler)) and node.name == "evaluate"
                or isinstance(node, ast.MatchMapping) and node.rest == "evaluate"):
            raise ValueError("ambiguous evaluate binding")
        if node is not entry and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == "evaluate":
            raise ValueError("ambiguous evaluate binding")
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if any((alias.asname or alias.name.split(".")[0]) in ("evaluate", "*") for alias in node.names):
                raise ValueError("ambiguous evaluate binding")
    return bool(positional)


def inspect_layout(root: str | Path, *, metrics: Mapping[str, str]) -> ConversionPlan:
    """Inspect source without executing it and validate explicit metric mappings.

    Only a single top-level initial_program*.py, evaluator.py and config.yaml
    are recognized. Config is validated then discarded, including credentials.
    """
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("input root must be a directory, not a link")
    if not isinstance(metrics, Mapping) or not metrics:
        raise ValueError("explicit metric mappings are required")
    metric_items = tuple(metrics.items())
    try:
        for name, direction in metric_items:
            ObjectiveSpec.from_mapping({"name": name, "direction": direction})
    except ValueError:
        raise ValueError("invalid metric mapping") from None
    seeds = sorted(root.glob("initial_program*.py"))
    if len(seeds) != 1:
        raise ValueError("expected exactly one initial_program*.py")
    seed_name = seeds[0].name
    seed = _read(root, seed_name)
    _parse_python(seed, seed_name)
    skeleton = extract_evolve_skeleton(seed, path=seed_name)
    evaluator = _parse_python(_read(root, "evaluator.py"), "evaluator.py")
    expects_path = _expects_path(evaluator)
    config_text = _read(root, "config.yaml")
    try:
        config = safe_load_unique(config_text)
    except (yaml.YAMLError, ValueError, OverflowError):
        raise ValueError("invalid config.yaml") from None
    if not isinstance(config, dict) or not all(isinstance(key, str) for key in config):
        raise ValueError("config.yaml must contain a string-keyed mapping")
    return ConversionPlan(
        seed=Path(seed_name), evaluator=Path("evaluator.py"), config=Path("config.yaml"),
        expects_candidate_path=expects_path,
        marker_action="preserve" if skeleton else "add",
        metrics=metric_items,
    )
