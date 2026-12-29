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
code. An empty program yields all zeros. Invalid Python raises SyntaxError
during compilation; the source is never imported or executed.
"""

from __future__ import annotations

import ast

DEFAULT_DESCRIPTOR_AXES = ("performance", "complexity", "diversity")
AST_STRUCTURAL_AXES = ("ast_control_flow", "ast_recursion_comprehensions", "ast_vocabulary")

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


class _StructuralVisitor:
    def __init__(self) -> None:
        self.counts = dict.fromkeys(_CAPS, 0)
        self.vocabulary: set[tuple[str, ...]] = set()

    def visit(self, root: ast.AST) -> None:
        # Carry context per node so deeply nested expressions need no Python
        # call stack and sibling scopes cannot affect one another.
        stack: list[tuple[ast.AST, int, str | None]] = [(root, 0, None)]
        while stack:
            node, depth, function = stack.pop()
            if isinstance(node, _BRANCHES + _LOOPS):
                depth += 1
                self.counts["nesting"] = max(self.counts["nesting"], depth)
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
                value = node.value
                representation = hex(value) if type(value) is int else repr(value)
                self.vocabulary.add(("literal", type(value).__name__, representation))
            elif isinstance(node, _OPERATORS):
                self.vocabulary.add(("operator", type(node).__name__))
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == function):
                self.counts["recursion"] += 1

            for field, value in ast.iter_fields(node):
                child_function = function
                if field == "body":
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        child_function = node.name
                    elif isinstance(node, (ast.ClassDef, ast.Lambda)):
                        child_function = None
                if isinstance(value, ast.AST):
                    stack.append((value, depth, child_function))
                elif isinstance(value, list):
                    stack.extend(
                        (item, depth, child_function)
                        for item in value if isinstance(item, ast.AST)
                    )


def ast_structural_descriptor(source: str) -> dict[str, float]:
    """Parse *source* and return the six fixed, unit-interval coordinates."""
    # Parsing alone skips contextual checks such as return outside a function.
    compile(source, "<descriptor>", "exec", dont_inherit=True)
    visitor = _StructuralVisitor()
    visitor.visit(ast.parse(source))
    visitor.counts["vocabulary"] = len(visitor.vocabulary)
    return {name: min(visitor.counts[name], cap) / cap for name, cap in _CAPS.items()}


def ast_structural_coordinates(source: str) -> dict[str, float]:
    """Project all six features onto the three fixed MAP-Elites axes.

    Control flow balances depth against mean branch/loop frequency. The
    second axis averages recursion and comprehensions; vocabulary stands
    alone. All weights and caps are powers of two, so the sums are exact.
    """
    features = ast_structural_descriptor(source)
    control, expressions, vocabulary = AST_STRUCTURAL_AXES
    return {
        control: features["nesting"] / 2 + (features["branches"] + features["loops"]) / 4,
        expressions: (features["recursion"] + features["comprehensions"]) / 2,
        vocabulary: features["vocabulary"],
    }
