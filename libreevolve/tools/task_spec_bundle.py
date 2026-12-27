"""Internal inventory of task specification inputs; no lock format is defined here.

The caller may compare inventories to detect additions, removals and byte drift.
Optional inputs are simply absent from the returned mapping. This is not a
snapshot of a concurrently modified directory; callers must keep inputs stable.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path


class InventoryError(ValueError):
    """A required input is missing or an input path is unsafe."""


_REQUIRED_FILES = ("task_description.txt", "metrics.yaml", "validate.py")
_OPTIONAL_FILES = ("config.yaml", "seed_policy.yaml", "abstraction.yaml", "codebase_integration.yaml")
_TREES = ("initial_programs", "context", "source_setup")
_EXCLUDED = {"held_out", "runs", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".git"}
_LOCK = "task_specification.lock.json"
_WINDOWS_RESERVED = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?$", re.I)


def _safe_name(name: str) -> bool:
    return (name not in {"", ".", ".."} and not name.endswith((".", " "))
            and not _WINDOWS_RESERVED.match(name)
            and not any(ord(c) < 32 or c in '<>:"/\\|?*' for c in name))


def collect_inventory(problem_dir: str | os.PathLike[str]) -> dict[str, str]:
    """Return sorted POSIX relative paths mapped to SHA-256 of exact file bytes.

    Required inputs are the description, metrics, validator and seed directory.
    Config, root seed policy, abstraction, context and codebase integration
    material are optional. Excluded trees and generated locks are never read.
    Links, special files and nonportable input names are rejected before any
    file contents are read.
    """
    if ".." in Path(problem_dir).parts:
        raise InventoryError("unsafe problem directory path")
    root = Path(os.path.abspath(problem_dir))
    for path in (*reversed(root.parents), root):
        try:
            info = path.lstat()
        except OSError as exc:
            raise InventoryError(f"cannot inspect problem directory: {path}") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise InventoryError(f"unsafe problem directory: {path}")

    files: list[tuple[str, Path]] = []

    def inspect(path: Path, relative: str, *, required: bool, directory: bool) -> None:
        try:
            info = path.lstat()
        except FileNotFoundError as exc:
            if required:
                raise InventoryError(f"missing required input: {relative}") from exc
            return
        except OSError as exc:
            raise InventoryError(f"cannot inspect input: {relative}") from exc
        if stat.S_ISLNK(info.st_mode):
            raise InventoryError(f"linked input: {relative}")
        if directory:
            if not stat.S_ISDIR(info.st_mode):
                raise InventoryError(f"expected directory: {relative}")
            try:
                entries = sorted(path.iterdir(), key=lambda entry: entry.name)
                for entry in entries:
                    if entry.name in _EXCLUDED or entry.name == _LOCK:
                        continue
                    if not _safe_name(entry.name):
                        raise InventoryError(f"unsafe input path: {relative}/{entry.name}")
                    child = f"{relative}/{entry.name}"
                    mode = entry.lstat().st_mode
                    inspect(entry, child, required=True, directory=stat.S_ISDIR(mode))
            except OSError as exc:
                raise InventoryError(f"cannot list input: {relative}") from exc
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise InventoryError(f"unsafe input file: {relative}")
            files.append((relative, path))

    for name in _REQUIRED_FILES:
        inspect(root / name, name, required=True, directory=False)
    for name in _OPTIONAL_FILES:
        inspect(root / name, name, required=False, directory=False)
    for name in _TREES:
        inspect(root / name, name, required=name == "initial_programs", directory=True)

    result: dict[str, str] = {}
    for relative, path in sorted(files):
        try:
            result[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            raise InventoryError(f"cannot read input: {relative}") from exc
    return result
