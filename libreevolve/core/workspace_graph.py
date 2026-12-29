"""Static, file-level import dependencies for candidate Python workspaces.

Edges point from importers to workspace providers. Imports in any scope are
potential dependencies, including conditional imports; dynamic imports and
runtime mutations cannot be inferred. No candidate code is executed. Syntax
errors propagate rather than producing an incomplete graph.
"""

from __future__ import annotations

import ast
import heapq
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.consistency_check import _index_paths, _module_bindings, _python_module_key


@dataclass(frozen=True, order=True)
class ImportRecord:
    """One local import binding, with its resolved provider path."""

    module: str
    name: str
    alias: str | None
    target: str
    line: int


class WorkspaceDependencyGraph:
    """Snapshot of statically identifiable imports and exported names.

    Paths are workspace-relative. ``exports`` uses a literal module-level
    ``__all__`` when available, otherwise non-private module bindings. A
    computed ``__all__`` and dynamic imports are necessarily approximate.
    ``cycles`` contains sorted strongly connected groups, including self loops.
    """

    def __init__(self, workspace: CandidateWorkspace):
        if not isinstance(workspace, CandidateWorkspace):
            raise TypeError('workspace must be a CandidateWorkspace')
        paths = sorted(path for path in workspace.files if path.endswith('.py'))
        index = _index_paths(paths)
        dependencies: dict[str, set[str]] = {path: set() for path in paths}
        imports: dict[str, list[ImportRecord]] = {path: [] for path in paths}
        exports: dict[str, tuple[str, ...]] = {}
        for path in paths:
            source = workspace.files[path]
            assert isinstance(source, str)
            tree = ast.parse(source, filename=path)
            bindings, _ = _module_bindings(tree)
            default_names = {name for name in bindings if not name.startswith('_')}
            names = default_names
            for statement in tree.body:
                if isinstance(statement, ast.Assign) and any(
                    isinstance(target, ast.Name) and target.id == '__all__'
                    for target in statement.targets
                ):
                    value = statement.value
                    if isinstance(value, (ast.List, ast.Tuple)) and all(
                        isinstance(item, ast.Constant) and isinstance(item.value, str)
                        for item in value.elts
                    ):
                        names = {item.value for item in value.elts}
                    else:
                        names = default_names
                elif isinstance(statement, ast.AugAssign) and isinstance(statement.target, ast.Name) and statement.target.id == '__all__':
                    names = default_names
            exports[path] = tuple(sorted(names))
            parsed = _python_module_key(path)
            assert parsed is not None
            key, is_package = parsed
            package = key if is_package else key[:-1]

            def add(target: tuple[str, ...], name: str, alias: str | None, line: int) -> None:
                info = index.modules.get(target)
                if info is not None:
                    dependencies[path].add(info.path)
                    imports[path].append(ImportRecord('.'.join(target), name, alias, info.path, line))

            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        add(tuple(alias.name.split('.')), '', alias.asname, node.lineno)
                elif isinstance(node, ast.ImportFrom):
                    if node.level:
                        if node.level - 1 > len(package):
                            continue
                        base = package[:len(package) - (node.level - 1)]
                    else:
                        base = ()
                    target = base + tuple(node.module.split('.')) if node.module else base
                    for alias in node.names:
                        add(target, alias.name, alias.asname, node.lineno)
                        if alias.name != '*':
                            add((*target, alias.name), alias.name, alias.asname, node.lineno)
        self.dependencies = {path: tuple(sorted(items)) for path, items in dependencies.items()}
        self.imports = {path: tuple(sorted(items, key=lambda item: (item.module, item.name, item.alias or '', item.target, item.line))) for path, items in imports.items()}
        self.exports = exports
        reverse: dict[str, set[str]] = {path: set() for path in paths}
        for path, targets in self.dependencies.items():
            for target in targets:
                reverse[target].add(path)
        self._reverse = {path: tuple(sorted(items)) for path, items in reverse.items()}
        self.cycles = self._find_cycles()

    def _find_cycles(self) -> tuple[tuple[str, ...], ...]:
        # Iterative Kosaraju traversal avoids recursion limits on large graphs.
        seen: set[str] = set()
        finish: list[str] = []
        for start in self.dependencies:
            if start in seen:
                continue
            seen.add(start)
            stack = [(start, iter(self.dependencies[start]))]
            while stack:
                node, children = stack[-1]
                child = next(children, None)
                if child is None:
                    finish.append(node)
                    stack.pop()
                elif child not in seen:
                    seen.add(child)
                    stack.append((child, iter(self.dependencies[child])))
        seen.clear()
        cycles = []
        for start in reversed(finish):
            if start in seen:
                continue
            seen.add(start)
            group = []
            pending = [start]
            while pending:
                node = pending.pop()
                group.append(node)
                for child in self._reverse[node]:
                    if child not in seen:
                        seen.add(child)
                        pending.append(child)
            if len(group) > 1 or start in self.dependencies[start]:
                cycles.append(tuple(sorted(group)))
        return tuple(sorted(cycles))

    def topological_order(self) -> tuple[str, ...]:
        """Return all Python paths with providers first, or raise on a cycle."""
        if self.cycles:
            raise ValueError(f'workspace dependency cycle: {self.cycles}')
        remaining = {path: len(targets) for path, targets in self.dependencies.items()}
        ready = [path for path, count in remaining.items() if not count]
        heapq.heapify(ready)
        order = []
        while ready:
            path = heapq.heappop(ready)
            order.append(path)
            for dependent in self._reverse[path]:
                remaining[dependent] -= 1
                if not remaining[dependent]:
                    heapq.heappush(ready, dependent)
        return tuple(order)

    def dependents(self, edited_paths: Iterable[str], hops: int = 1) -> tuple[str, ...]:
        """Return distinct reverse dependents within ``hops``, excluding edits."""
        if isinstance(hops, bool) or not isinstance(hops, int) or hops < 0:
            raise ValueError('hops must be a non-negative integer')
        seeds = set(edited_paths)
        for path in sorted(seeds):
            if path not in self.dependencies:
                raise KeyError(path)
        seen = set(seeds)
        queue = deque((path, 0) for path in sorted(seeds))
        while queue:
            path, distance = queue.popleft()
            if distance == hops:
                continue
            for dependent in self._reverse[path]:
                if dependent not in seen:
                    seen.add(dependent)
                    queue.append((dependent, distance + 1))
        return tuple(sorted(seen - seeds))
