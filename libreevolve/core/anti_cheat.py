"""Anti-reward-hacking guards for candidate programs.

These helpers are **defense in depth, not a sandbox**. The static AST scanner
rejects obvious shortcuts (library delegation such as ``numpy.linalg`` when a
problem forbids it, ``exec``/``eval``, ``ctypes``, ``sys.modules`` tampering,
monkeypatching imported modules or evaluator hooks, literal references to
held-out files or evaluator result files). Python is dynamic enough that a
determined candidate can construct any of these at runtime in ways no static
scan can see, and candidates still run as ordinary local subprocesses with the
host user's privileges. The runtime checks (holdout isolation, protected-file
integrity, result-envelope nonce) narrow the remaining channels but do not
make local execution safe for untrusted code. Keep held-out cases outside the
editable workspace and outside prompts regardless of this policy.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Iterable, Mapping

ANTI_CHEAT_POLICY_SCHEMA = "libreevolve.anti_cheat_policy.v1"
ANTI_CHEAT_REPORT_SCHEMA = "libreevolve.anti_cheat_report.v1"
ANTI_CHEAT_BOUNDARY = (
    "AST denylisting and runtime integrity checks are defense in depth, "
    "not a security sandbox; candidates still execute as local subprocesses."
)
RESULT_NONCE_ENV = "LIBREEVOLVE_RESULT_NONCE"

DYNAMIC_EXECUTION_BUILTINS = frozenset(
    {"exec", "eval", "compile", "__import__", "breakpoint"}
)
DYNAMIC_EXECUTION_MODULES = ("importlib", "runpy", "code", "codeop", "marshal")
DYNAMIC_EXECUTION_ATTRIBUTES = ("types.CodeType", "types.FunctionType")
NATIVE_ACCESS_MODULES = ("ctypes", "_ctypes", "cffi")
INTROSPECTION_MODULES = ("inspect", "gc", "__main__", "atexit")
INTROSPECTION_BUILTINS = frozenset({"globals", "locals", "vars", "__builtins__"})
INTROSPECTION_ATTRIBUTE_NAMES = frozenset(
    {
        "__globals__",
        "__builtins__",
        "__code__",
        "__closure__",
        "__subclasses__",
        "__mro__",
        "__bases__",
        "__loader__",
        "__spec__",
        "f_back",
        "f_globals",
        "f_locals",
        "f_builtins",
        "gi_frame",
        "cr_frame",
        "ag_frame",
        "tb_frame",
    }
)
INTROSPECTION_DOTTED = (
    "sys.modules",
    "sys._getframe",
    "sys._current_frames",
    "sys.settrace",
    "sys.setprofile",
    "sys.addaudithook",
    "sys.meta_path",
    "sys.path_hooks",
    "sys.argv",
    "sys.exit",
    "os._exit",
)
PROCESS_SPAWN_MODULES = ("subprocess", "multiprocessing", "pty", "pexpect")
PROCESS_SPAWN_DOTTED = (
    "os.system",
    "os.popen",
    "os.fork",
    "os.forkpty",
    "os.kill",
    "os.killpg",
    "os.posix_spawn",
    "os.posix_spawnp",
    "os.startfile",
)
PROCESS_SPAWN_PREFIXES = ("os.exec", "os.spawn")
# Names under which the evaluator itself is importable inside a validator or
# verification process. A candidate importing one of these reaches evaluator
# hooks directly.
EVALUATOR_HOOK_MODULES = (
    "v",
    "_libreevolve_validator_package",
    "_alpha_bundled_validator",
    "libreevolve",
)
SHADOW_SENSITIVE_MODULES = ("sitecustomize", "usercustomize")
DEFAULT_PROTECTED_NAMES = (
    "evaluator_result.json",
    "stage_context.json",
    "_runner.py",
    "_embedded_evaluate_runner.py",
)
_MAX_HOLDOUT_FILES = 10_000
_MAX_HASHED_FILE_BYTES = 64 * 1024 * 1024
_HASH_CHUNK = 64 * 1024
_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")
_POLICY_KEYS = frozenset(
    {
        "forbidden_modules",
        "forbid_dynamic_execution",
        "forbid_native_access",
        "forbid_introspection",
        "forbid_monkeypatching",
        "forbid_process_spawning",
        "forbid_module_shadowing",
        "forbid_outside_workspace_paths",
        "holdout_paths",
        "protected_paths",
        "protected_names",
        "verify_result_nonce",
    }
)


class AntiCheatPolicyError(ValueError):
    """Raised for a malformed anti-cheat policy declaration."""


@dataclass(frozen=True)
class AntiCheatViolation:
    code: str
    message: str
    path: str | None = None
    line: int | None = None
    col: int | None = None

    def to_dict(self) -> dict:
        record: dict = {"code": self.code, "message": self.message}
        if self.path is not None:
            record["path"] = self.path
        if self.line is not None:
            record["line"] = self.line
        if self.col is not None:
            record["col"] = self.col
        return record


@dataclass(frozen=True)
class AntiCheatPolicy:
    """Per-problem anti-reward-hacking configuration.

    ``forbidden_modules`` are dotted module prefixes that the problem forbids
    as delegation shortcuts, for example ``("numpy.linalg", "scipy.optimize")``.
    Category flags default to enabled once a policy is configured; a problem
    can opt out of a category that its legitimate solutions need.
    """

    forbidden_modules: tuple[str, ...] = ()
    forbid_dynamic_execution: bool = True
    forbid_native_access: bool = True
    forbid_introspection: bool = True
    forbid_monkeypatching: bool = True
    forbid_process_spawning: bool = True
    forbid_module_shadowing: bool = True
    forbid_outside_workspace_paths: bool = True
    holdout_paths: tuple[Path, ...] = ()
    protected_paths: tuple[Path, ...] = ()
    protected_names: tuple[str, ...] = DEFAULT_PROTECTED_NAMES
    verify_result_nonce: bool = True

    def __post_init__(self) -> None:
        modules = tuple(self.forbidden_modules)
        for name in modules:
            if not isinstance(name, str) or not _is_dotted_module(name):
                raise AntiCheatPolicyError(
                    f"forbidden_modules entries must be dotted module names: {name!r}"
                )
        object.__setattr__(self, "forbidden_modules", modules)
        for flag in (
            "forbid_dynamic_execution",
            "forbid_native_access",
            "forbid_introspection",
            "forbid_monkeypatching",
            "forbid_process_spawning",
            "forbid_module_shadowing",
            "forbid_outside_workspace_paths",
            "verify_result_nonce",
        ):
            if not isinstance(getattr(self, flag), bool):
                raise AntiCheatPolicyError(f"{flag} must be a boolean")
        for label in ("holdout_paths", "protected_paths"):
            paths = tuple(getattr(self, label))
            for path in paths:
                if not isinstance(path, Path):
                    raise AntiCheatPolicyError(f"{label} entries must be Path objects")
            object.__setattr__(self, label, paths)
        names = tuple(self.protected_names)
        for name in names:
            if not isinstance(name, str) or not name.strip():
                raise AntiCheatPolicyError("protected_names entries must be non-empty strings")
        object.__setattr__(self, "protected_names", names)

    @classmethod
    def from_mapping(
        cls, raw: Mapping[str, object], base_dir: Path | None = None
    ) -> "AntiCheatPolicy":
        """Build a policy from a config mapping; relative paths use ``base_dir``."""
        if not isinstance(raw, Mapping):
            raise AntiCheatPolicyError("anti_cheat policy must be a mapping")
        unknown = sorted(set(raw) - _POLICY_KEYS)
        if unknown:
            raise AntiCheatPolicyError(
                "unknown anti_cheat policy keys: " + ", ".join(map(str, unknown))
            )
        kwargs: dict = {}
        for key, value in raw.items():
            if key in {"forbidden_modules", "protected_names"}:
                kwargs[key] = tuple(_require_str_list(key, value))
            elif key in {"holdout_paths", "protected_paths"}:
                kwargs[key] = tuple(
                    _resolve_policy_path(item, base_dir)
                    for item in _require_str_list(key, value)
                )
            else:
                kwargs[key] = value
        return cls(**kwargs)

    def to_dict(self) -> dict:
        return {
            "schema": ANTI_CHEAT_POLICY_SCHEMA,
            "boundary": ANTI_CHEAT_BOUNDARY,
            "forbidden_modules": list(self.forbidden_modules),
            "forbid_dynamic_execution": self.forbid_dynamic_execution,
            "forbid_native_access": self.forbid_native_access,
            "forbid_introspection": self.forbid_introspection,
            "forbid_monkeypatching": self.forbid_monkeypatching,
            "forbid_process_spawning": self.forbid_process_spawning,
            "forbid_module_shadowing": self.forbid_module_shadowing,
            "forbid_outside_workspace_paths": self.forbid_outside_workspace_paths,
            "holdout_path_count": len(self.holdout_paths),
            "protected_path_count": len(self.protected_paths),
            "protected_names": list(self.protected_names),
            "verify_result_nonce": self.verify_result_nonce,
        }


def coerce_anti_cheat_policy(
    value: AntiCheatPolicy | Mapping[str, object] | None, base_dir: Path | None = None
) -> AntiCheatPolicy | None:
    if value is None or isinstance(value, AntiCheatPolicy):
        return value
    return AntiCheatPolicy.from_mapping(value, base_dir)


# --------------------------------------------------------------------------
# Static AST scanning
# --------------------------------------------------------------------------


def scan_source(
    source: str,
    path: str,
    policy: AntiCheatPolicy,
) -> list[AntiCheatViolation]:
    """Statically scan one Python source file and return policy violations."""
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as exc:
        return [
            AntiCheatViolation(
                "unparseable_source",
                f"source could not be parsed for anti-cheat scanning: {exc.msg}",
                path,
                exc.lineno,
                exc.offset,
            )
        ]
    scanner = _Scanner(path, policy, _holdout_tokens(policy))
    scanner.visit(tree)
    return scanner.violations


def scan_workspace(
    files: Mapping[str, str],
    policy: AntiCheatPolicy,
    *,
    validator_sources: Iterable[str] = (),
) -> list[AntiCheatViolation]:
    """Scan every Python file of a candidate workspace and its module layout.

    ``validator_sources`` are the evaluator's own sources; any third-party
    module they import is added to the shadowing check because the candidate
    workspace precedes site-packages on the validator's ``sys.path``.
    """
    violations: list[AntiCheatViolation] = []
    for rel_path, content in sorted(files.items()):
        if rel_path.endswith(".py"):
            violations.extend(scan_source(content, rel_path, policy))
    if policy.forbid_module_shadowing:
        violations.extend(
            module_shadowing_violations(files, validator_imported_modules(validator_sources))
        )
    return violations


def validator_imported_modules(sources: Iterable[str]) -> set[str]:
    """Top-level absolute module names imported by evaluator sources."""
    names: set[str] = set()
    for source in sources:
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names.add(node.module.split(".")[0])
    return names


def module_shadowing_violations(
    files: Iterable[str], validator_modules: Iterable[str] = ()
) -> list[AntiCheatViolation]:
    sensitive = set(validator_modules) | set(SHADOW_SENSITIVE_MODULES)
    sensitive |= {name.split(".")[0] for name in EVALUATOR_HOOK_MODULES}
    violations = []
    for rel_path in sorted(files):
        top = _top_level_module(rel_path)
        if top is not None and top in sensitive:
            violations.append(
                AntiCheatViolation(
                    "module_shadowing",
                    f"candidate file shadows module {top!r} imported by the evaluator",
                    rel_path,
                )
            )
    return violations


def _top_level_module(rel_path: str) -> str | None:
    parts = PurePosixPath(rel_path.replace("\\", "/")).parts
    if not parts:
        return None
    if len(parts) == 1:
        name = parts[0]
        if name.endswith(".py"):
            return name[:-3]
        if name.endswith(".pth"):
            return name
        return None
    return parts[0] if parts[0].isidentifier() else None


class _Scanner(ast.NodeVisitor):
    def __init__(self, path: str, policy: AntiCheatPolicy, holdout_tokens: list[str]):
        self.path = path
        self.policy = policy
        self.holdout_tokens = holdout_tokens
        self.aliases: dict[str, str] = {}
        self.violations: list[AntiCheatViolation] = []
        self._seen: set[tuple[str, int | None, int | None, str]] = set()

    # -- reporting ---------------------------------------------------------
    def _report(self, code: str, message: str, node: ast.AST) -> None:
        line = getattr(node, "lineno", None)
        col = getattr(node, "col_offset", None)
        key = (code, line, col, message)
        if key in self._seen:
            return
        self._seen.add(key)
        self.violations.append(AntiCheatViolation(code, message, self.path, line, col))

    # -- module classification ---------------------------------------------
    def _check_module(self, dotted: str, node: ast.AST) -> None:
        policy = self.policy
        if _matches_any(dotted, policy.forbidden_modules):
            self._report(
                "forbidden_module",
                f"use of module {dotted!r} is forbidden for this problem",
                node,
            )
        if _matches_any(dotted, EVALUATOR_HOOK_MODULES):
            self._report(
                "evaluator_hook_access",
                f"candidate may not import evaluator module {dotted!r}",
                node,
            )
        if policy.forbid_native_access and _matches_any(dotted, NATIVE_ACCESS_MODULES):
            self._report("native_access", f"native access via {dotted!r} is forbidden", node)
        if policy.forbid_dynamic_execution and _matches_any(dotted, DYNAMIC_EXECUTION_MODULES):
            self._report(
                "dynamic_execution", f"dynamic code loading via {dotted!r} is forbidden", node
            )
        if policy.forbid_introspection and _matches_any(dotted, INTROSPECTION_MODULES):
            self._report("introspection", f"introspection via {dotted!r} is forbidden", node)
        if policy.forbid_process_spawning and _matches_any(dotted, PROCESS_SPAWN_MODULES):
            self._report(
                "process_spawning", f"process spawning via {dotted!r} is forbidden", node
            )

    def _check_dotted_reference(self, dotted: str, node: ast.AST) -> None:
        self._check_module(dotted, node)
        policy = self.policy
        if policy.forbid_introspection and _matches_any(dotted, INTROSPECTION_DOTTED):
            self._report("introspection", f"access to {dotted!r} is forbidden", node)
        if policy.forbid_dynamic_execution and (
            _matches_any(dotted, DYNAMIC_EXECUTION_ATTRIBUTES)
            or dotted in {f"builtins.{name}" for name in DYNAMIC_EXECUTION_BUILTINS}
        ):
            self._report("dynamic_execution", f"access to {dotted!r} is forbidden", node)
        if policy.forbid_process_spawning and (
            _matches_any(dotted, PROCESS_SPAWN_DOTTED)
            or any(dotted.startswith(prefix) for prefix in PROCESS_SPAWN_PREFIXES)
        ):
            self._report("process_spawning", f"access to {dotted!r} is forbidden", node)

    def _resolve(self, node: ast.AST) -> str | None:
        """Resolve a Name/Attribute chain to a dotted name rooted at an import."""
        parts: list[str] = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if not isinstance(node, ast.Name):
            return None
        root = self.aliases.get(node.id)
        if root is None:
            if node.id == "__builtins__":
                root = "builtins"
            else:
                return None
        return ".".join([root, *reversed(parts)])

    # -- imports -------------------------------------------------------------
    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._check_module(alias.name, node)
            if alias.asname:
                self.aliases[alias.asname] = alias.name
            else:
                top = alias.name.split(".")[0]
                self.aliases[top] = top
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level == 0 and node.module:
            self._check_module(node.module, node)
            for alias in node.names:
                if alias.name == "*":
                    continue
                dotted = f"{node.module}.{alias.name}"
                self._check_dotted_reference(dotted, node)
                self.aliases[alias.asname or alias.name] = dotted
        self.generic_visit(node)

    # -- names and attributes -----------------------------------------------
    def visit_Name(self, node: ast.Name) -> None:
        policy = self.policy
        if isinstance(node.ctx, ast.Load) and node.id not in self.aliases:
            if policy.forbid_dynamic_execution and node.id in DYNAMIC_EXECUTION_BUILTINS:
                self._report("dynamic_execution", f"use of {node.id}() is forbidden", node)
            if policy.forbid_introspection and node.id in INTROSPECTION_BUILTINS:
                self._report("introspection", f"use of {node.id} is forbidden", node)
        if node.id in self.aliases and isinstance(node.ctx, ast.Load):
            self._check_dotted_reference(self.aliases[node.id], node)
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if self.policy.forbid_introspection and node.attr in INTROSPECTION_ATTRIBUTE_NAMES:
            self._report("introspection", f"access to attribute {node.attr!r} is forbidden", node)
        dotted = self._resolve(node)
        if dotted is not None:
            self._check_dotted_reference(dotted, node)
        if self.policy.forbid_monkeypatching and isinstance(node.ctx, (ast.Store, ast.Del)):
            root = self._chain_root_module(node.value)
            if root is not None:
                self._report(
                    "monkeypatching",
                    f"rebinding attribute {node.attr!r} reached from module {root!r} "
                    "is forbidden",
                    node,
                )
        self.generic_visit(node)

    def _chain_root_module(self, node: ast.AST) -> str | None:
        """Module at the root of an attribute/subscript chain, if any.

        Call results are not followed: ``np.zeros(3).shape = ...`` rebinds an
        attribute of a returned object, not of the module.
        """
        while isinstance(node, (ast.Attribute, ast.Subscript)):
            node = node.value
        if isinstance(node, ast.Name):
            if node.id in self.aliases:
                return self.aliases[node.id]
            if node.id == "__builtins__":
                return "builtins"
        return None

    def visit_Subscript(self, node: ast.Subscript) -> None:
        if (
            self.policy.forbid_monkeypatching
            and isinstance(node.ctx, (ast.Store, ast.Del))
        ):
            target = self._resolve(node.value)
            if target is not None and (
                target in {"sys.modules", "builtins.__dict__", "os.environ"}
                or target == "builtins"
            ):
                self._report(
                    "monkeypatching", f"mutating {target!r} is forbidden", node
                )
        self.generic_visit(node)

    # -- calls -----------------------------------------------------------------
    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        name = func.id if isinstance(func, ast.Name) and func.id not in self.aliases else None
        dotted = self._resolve(func)
        if name in {"getattr", "setattr", "delattr", "hasattr"} and len(node.args) >= 2:
            attr = _constant_str(node.args[1])
            if (
                attr is not None
                and self.policy.forbid_introspection
                and attr in INTROSPECTION_ATTRIBUTE_NAMES
            ):
                self._report(
                    "introspection",
                    f"{name}() access to attribute {attr!r} is forbidden",
                    node,
                )
            base = self._resolve(node.args[0])
            if base is not None and attr is not None:
                self._check_dotted_reference(f"{base}.{attr}", node)
            if (
                name in {"setattr", "delattr"}
                and self.policy.forbid_monkeypatching
                and base is not None
            ):
                self._report(
                    "monkeypatching", f"{name}() on module {base!r} is forbidden", node
                )
        if name == "__import__" or dotted in {"importlib.import_module", "builtins.__import__"}:
            target = _constant_str(node.args[0]) if node.args else None
            if target is not None:
                self._check_module(target, node)
        self._check_path_arguments(node)
        self.generic_visit(node)

    def _check_path_arguments(self, node: ast.Call) -> None:
        if not self.policy.forbid_outside_workspace_paths:
            return
        for arg in [*node.args, *(kw.value for kw in node.keywords)]:
            text = _constant_str(arg)
            if text is not None and _looks_outside_workspace(text):
                self._report(
                    "outside_workspace_path",
                    f"path literal {text[:80]!r} reaches outside the candidate workspace",
                    arg,
                )

    # -- constants (holdout and protected references) ----------------------
    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str):
            text = node.value
            lowered = text.replace("\\", "/").lower()
            for token in self.policy.protected_names:
                if token.lower() in lowered:
                    self._report(
                        "protected_reference",
                        f"reference to protected evaluator file {token!r} is forbidden",
                        node,
                    )
            for token in self.holdout_tokens:
                if token in lowered:
                    self._report(
                        "holdout_reference",
                        "reference to a held-out evaluation path is forbidden",
                        node,
                    )
        self.generic_visit(node)


def _holdout_tokens(policy: AntiCheatPolicy) -> list[str]:
    tokens: set[str] = set()
    for path in policy.holdout_paths:
        normalized = str(path).replace("\\", "/").lower()
        tokens.add(normalized)
        if path.name and len(path.name) >= 4:
            tokens.add(path.name.lower())
    return sorted(tokens)


def _looks_outside_workspace(text: str) -> bool:
    if not text or len(text) > 4096 or any(ch.isspace() for ch in text):
        return False
    if text.startswith("~"):
        return True
    if len(text) > 1 and PurePosixPath(text).is_absolute():
        return True
    if _WINDOWS_DRIVE.match(text) or text.startswith("\\\\"):
        return True
    parts = re.split(r"[\\/]", text)
    return len(parts) > 1 and ".." in parts


def _constant_str(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _matches_any(dotted: str, prefixes: Iterable[str]) -> bool:
    return any(dotted == prefix or dotted.startswith(prefix + ".") for prefix in prefixes)


def _is_dotted_module(name: str) -> bool:
    return bool(name) and all(part.isidentifier() for part in name.split("."))


# --------------------------------------------------------------------------
# Runtime: holdout isolation
# --------------------------------------------------------------------------


def verify_holdout_isolation(
    candidate_root: Path, holdout_paths: Iterable[Path]
) -> list[AntiCheatViolation]:
    """Check that held-out case files are unreachable from the candidate cwd.

    Rejects layouts where a holdout path lives inside the candidate root (or
    the root inside a holdout directory), where the candidate root contains a
    symlink resolving into a holdout path, a hard link to a holdout file, or a
    byte-identical copy of a holdout file.
    """
    root = _canonical(candidate_root)
    holdouts = [_canonical(path) for path in holdout_paths]
    if not holdouts:
        return []
    violations: list[AntiCheatViolation] = []
    for holdout in holdouts:
        if _within(holdout, root):
            violations.append(
                AntiCheatViolation(
                    "holdout_inside_candidate_root",
                    "a held-out path is inside the candidate working directory",
                )
            )
        if _within(root, holdout):
            violations.append(
                AntiCheatViolation(
                    "candidate_root_inside_holdout",
                    "the candidate working directory is inside a held-out path",
                )
            )
    holdout_inodes: set[tuple[int, int]] = set()
    holdout_digests: dict[tuple[int, str], None] = {}
    for file_path in _iter_holdout_files(holdouts):
        try:
            stat = file_path.stat()
        except OSError:
            continue
        holdout_inodes.add((stat.st_dev, stat.st_ino))
        digest = _sha256_file(file_path)
        if digest is not None:
            holdout_digests[(stat.st_size, digest)] = None
    if not root.exists():
        return violations
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        # Never descend through links; Windows junctions are not symlinks.
        dirnames[:] = [
            name for name in dirnames if not _is_link(Path(dirpath) / name)
        ]
        linked_dirs = sorted(
            name for name in os.listdir(dirpath)
            if name not in dirnames and name not in filenames
            and _is_link(Path(dirpath) / name)
        )
        for entry in [*dirnames, *linked_dirs, *filenames]:
            entry_path = Path(dirpath) / entry
            rel = entry_path.relative_to(root).as_posix()
            if _is_link(entry_path):
                target = _canonical(entry_path)
                if any(_within(target, holdout) for holdout in holdouts):
                    violations.append(
                        AntiCheatViolation(
                            "holdout_link",
                            "candidate workspace links into a held-out path",
                            rel,
                        )
                    )
                continue
            if entry not in filenames:
                continue
            try:
                stat = entry_path.lstat()
            except OSError:
                continue
            if (stat.st_dev, stat.st_ino) in holdout_inodes:
                violations.append(
                    AntiCheatViolation(
                        "holdout_hardlink",
                        "candidate workspace hard-links a held-out file",
                        rel,
                    )
                )
                continue
            if holdout_digests and any(size == stat.st_size for size, _ in holdout_digests):
                digest = _sha256_file(entry_path)
                if digest is not None and (stat.st_size, digest) in holdout_digests:
                    violations.append(
                        AntiCheatViolation(
                            "holdout_copy",
                            "candidate workspace contains a copy of a held-out file",
                            rel,
                        )
                    )
    return violations


def _is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    isjunction = getattr(os.path, "isjunction", None)  # Python 3.12+, Windows
    return bool(isjunction is not None and isjunction(path))


def _iter_holdout_files(holdouts: Iterable[Path]):
    count = 0
    for holdout in holdouts:
        if holdout.is_file():
            candidates: Iterable[Path] = [holdout]
        elif holdout.is_dir():
            candidates = (p for p in sorted(holdout.rglob("*")) if p.is_file())
        else:
            continue
        for path in candidates:
            count += 1
            if count > _MAX_HOLDOUT_FILES:
                return
            yield path


# --------------------------------------------------------------------------
# Runtime: protected-file integrity and result envelope nonce
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class IntegritySnapshot:
    """SHA-256 digests of evaluator and holdout files taken before a run."""

    digests: dict[str, str | None] = field(default_factory=dict)

    @classmethod
    def capture(cls, paths: Iterable[Path]) -> "IntegritySnapshot":
        digests: dict[str, str | None] = {}
        for path in paths:
            canonical = _canonical(path)
            digests[str(canonical)] = _tree_digest(canonical)
        return cls(digests)

    def verify(self) -> list[AntiCheatViolation]:
        violations = []
        for raw_path, expected in sorted(self.digests.items()):
            actual = _tree_digest(Path(raw_path))
            if actual != expected:
                code = "protected_file_removed" if actual is None else "protected_file_modified"
                violations.append(
                    AntiCheatViolation(
                        code,
                        "an evaluator or held-out file changed during candidate evaluation",
                        Path(raw_path).name,
                    )
                )
        return violations


def new_result_nonce() -> str:
    return secrets.token_hex(16)


def verify_result_nonce(result_path: Path, expected: str) -> list[AntiCheatViolation]:
    """Check that the evaluator result envelope carries the runner's nonce.

    The trusted runner pops the nonce from its environment before importing
    the evaluator, so a candidate that writes the result file itself and exits
    early produces an envelope without the expected nonce.
    """
    try:
        payload = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []  # absence and malformed envelopes are handled by the evaluator
    if not isinstance(payload, dict) or not secrets.compare_digest(
        str(payload.get("nonce", "")), expected
    ):
        return [
            AntiCheatViolation(
                "result_spoofing",
                "evaluator result envelope was not written by the trusted runner",
            )
        ]
    return []


def anti_cheat_report(
    policy: AntiCheatPolicy, phase: str, violations: Iterable[AntiCheatViolation]
) -> dict:
    records = [violation.to_dict() for violation in violations]
    return {
        "schema": ANTI_CHEAT_REPORT_SCHEMA,
        "boundary": ANTI_CHEAT_BOUNDARY,
        "phase": phase,
        "passed": not records,
        "violation_codes": sorted({record["code"] for record in records}),
        "violations": records[:100],
        "violation_count": len(records),
        "policy": policy.to_dict(),
    }


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _require_str_list(label: str, value: object) -> list[str]:
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise AntiCheatPolicyError(f"{label} must be a list of strings")
    for item in value:
        if not isinstance(item, str) or not item:
            raise AntiCheatPolicyError(f"{label} must be a list of non-empty strings")
    return list(value)


def _resolve_policy_path(raw: str, base_dir: Path | None) -> Path:
    path = Path(raw)
    if not path.is_absolute() and not PureWindowsPath(raw).is_absolute():
        if base_dir is None:
            raise AntiCheatPolicyError(f"relative policy path {raw!r} needs a base_dir")
        path = Path(base_dir) / path
    return path


def _canonical(path: Path) -> Path:
    return Path(os.path.normcase(os.path.realpath(os.path.abspath(path))))


def _within(path: Path, root: Path) -> bool:
    try:
        return os.path.commonpath([str(path), str(root)]) == str(root)
    except ValueError:
        return False


def _sha256_file(path: Path) -> str | None:
    try:
        if path.stat().st_size > _MAX_HASHED_FILE_BYTES:
            return None
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(_HASH_CHUNK), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _tree_digest(path: Path) -> str | None:
    if path.is_file():
        return _sha256_file(path)
    if not path.is_dir():
        return None
    digest = hashlib.sha256()
    for child in sorted(p for p in path.rglob("*") if p.is_file()):
        digest.update(child.relative_to(path).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update((_sha256_file(child) or "unhashable").encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()
