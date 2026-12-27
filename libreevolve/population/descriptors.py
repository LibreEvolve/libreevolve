"""Fixed, single-program Python structural features.

``ast_structural_descriptor`` returns an insertion-ordered mapping of six
coordinates. Counts are divided by the fixed caps below and clipped at one;
no corpus, archive state, or hash iteration order influences the result.

* nesting: maximum syntactic nesting of branch and loop nodes, cap 8;
* branches: If, IfExp, Match and ExceptHandler nodes, cap 16;
* loops: For, AsyncFor and While nodes, cap 16;
* comprehensions: list, set, dict and generator expressions, cap 8;
* recursion: direct call sites in a function body whose bare callee name
  equals the nearest enclosing function's name, cap 8;
* vocabulary: distinct identifiers, literal values and operator kinds, cap 64.

Nesting follows the AST even across function and class boundaries. A
comprehension counts once regardless of its generators or filters; its filters
are not branches. Recursion is syntactic, not name resolution: attributes,
mutual recursion and aliases are not recognized. Nested functions have their
own name; classes and lambdas interrupt the enclosing function scope. Function
headers are visited in the enclosing scope. The vocabulary includes Name,
argument, function/class and attribute identifiers, Constant values (distinguished
by type and representation), and arithmetic, boolean, unary and comparison
operator kinds. Comments are ignored and literal contents are never parsed as
code. An empty program yields all zeros. Malformed Python raises SyntaxError
from ``ast.parse``; the source is never imported or executed.
"""

from __future__ import annotations

import ast

_BRANCHES = (ast.If, ast.IfExp, ast.Match, ast.ExceptHandler)
_LOOPS = (ast.For, ast.AsyncFor, ast.While)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_OPERATORS = (ast.operator, ast.boolop, ast.unaryop, ast.cmpop)
_CAPS = {
    "nesting": 8,
    "branches": 16,
    "loops": 16,
    "comprehensions": 8,
    "recursion": 8,
    "vocabulary": 64,
}


class _StructuralVisitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self.counts = dict.fromkeys(_CAPS, 0)
        self.depth = 0
        self.function: str | None = None
        self.vocabulary: set[tuple[str, ...]] = set()

    def visit(self, node: ast.AST) -> None:
        control = isinstance(node, _BRANCHES + _LOOPS)
        if control:
            self.depth += 1
            self.counts["nesting"] = max(self.counts["nesting"], self.depth)
        if isinstance(node, _BRANCHES):
            self.counts["branches"] += 1
        if isinstance(node, _LOOPS):
            self.counts["loops"] += 1
        if isinstance(node, _COMPREHENSIONS):
            self.counts["comprehensions"] += 1
        if isinstance(node, ast.Name):
            self.vocabulary.add(("identifier", node.id))
        elif isinstance(node, ast.arg):
            self.vocabulary.add(("identifier", node.arg))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            self.vocabulary.add(("identifier", node.name))
        elif isinstance(node, ast.Attribute):
            self.vocabulary.add(("identifier", node.attr))
        elif isinstance(node, ast.Constant):
            self.vocabulary.add(("literal", type(node.value).__name__, repr(node.value)))
        elif isinstance(node, _OPERATORS):
            self.vocabulary.add(("operator", type(node).__name__))
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == self.function):
            self.counts["recursion"] += 1
        super().visit(node)
        if control:
            self.depth -= 1

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        # Arguments, defaults, decorators and annotations belong to the outer scope.
        for field, value in ast.iter_fields(node):
            if field != "body":
                if isinstance(value, ast.AST):
                    self.visit(value)
                elif isinstance(value, list):
                    for item in value:
                        if isinstance(item, ast.AST):
                            self.visit(item)
        previous = self.function
        self.function = node.name
        for statement in node.body:
            self.visit(statement)
        self.function = previous

    visit_FunctionDef = _visit_function
    visit_AsyncFunctionDef = _visit_function

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self.visit(node.args)
        previous = self.function
        self.function = None
        self.visit(node.body)
        self.function = previous

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        for base in node.bases:
            self.visit(base)
        for keyword in node.keywords:
            self.visit(keyword)
        for param in getattr(node, "type_params", ()):
            self.visit(param)
        previous = self.function
        self.function = None
        for statement in node.body:
            self.visit(statement)
        self.function = previous


def ast_structural_descriptor(source: str) -> dict[str, float]:
    """Parse *source* and return the six fixed, unit-interval coordinates."""
    visitor = _StructuralVisitor()
    visitor.visit(ast.parse(source))
    visitor.counts["vocabulary"] = len(visitor.vocabulary)
    return {name: min(visitor.counts[name], cap) / cap for name, cap in _CAPS.items()}
