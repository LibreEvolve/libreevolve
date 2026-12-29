"""Static, deterministic API sketches for Python prompt context."""

from __future__ import annotations

import ast

_DOCSTRING_LIMIT = 240


def summarize_python(source: str) -> str | None:
    """Return a bounded-docstring API sketch, or None for invalid source.

    Parsing and unparsing never execute the candidate. Function bodies and
    assignment values are discarded; expressions in signatures remain visible.
    """
    try:
        tree = ast.parse(source)

        def doc(body: list[ast.stmt]) -> list[ast.stmt]:
            value = ast.get_docstring(ast.Module(body=body, type_ignores=[]), clean=False)
            if value is None:
                return []
            if len(value) > _DOCSTRING_LIMIT:
                value = value[:_DOCSTRING_LIMIT] + "..."
            return [ast.Expr(value=ast.Constant(value=value))]

        def outline(body: list[ast.stmt]) -> list[ast.stmt]:
            result = doc(body)
            for node in body:
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    result.append(node)
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    node.body = doc(node.body) + [ast.Pass()]
                    result.append(node)
                elif isinstance(node, ast.ClassDef):
                    node.body = outline(node.body) or [ast.Pass()]
                    result.append(node)
                elif isinstance(node, ast.AnnAssign) and node.simple:
                    node.value = None
                    result.append(node)
            return result

        tree.body = outline(tree.body)
        return '# AST summary (function bodies omitted)\n' + ast.unparse(ast.fix_missing_locations(tree)) + '\n'
    except (SyntaxError, ValueError, TypeError, RecursionError, MemoryError):
        return None
