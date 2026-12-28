"""Bounded, offline size measurements for editable Python workspace text.

A result of ``None`` means unavailable and must not be treated as zero or as a
winning size. These measurements do not change archive or evaluator behavior.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
import io
import tokenize
import warnings

from libreevolve.population.program import Program

# Bounds apply to the aggregate of all editable Python files in a workspace.
MAX_SOURCE_CHARS = 1_000_000
MAX_AST_NODES = 100_000


@dataclass(frozen=True)
class ProgramSize:
    ast_nodes: int
    effective_lines: int


def measure_program_size(program: Program) -> ProgramSize | None:
    """Count raw AST nodes and nonblank, non-comment physical lines.

    Each Python file contributes its own module node. Multiline string content
    counts as code except for blank physical lines. Only editable ``.py`` text
    is measured; static files and non-Python text are ignored. Missing code,
    invalid Python, or a resource limit yields no measurement for the candidate.
    """
    if not isinstance(program, Program) or not isinstance(program.files, dict):
        return None
    if any(not isinstance(path, str) for path in program.files):
        return None
    paths = sorted(path for path in program.files if path.endswith(".py"))
    if not paths:
        return None
    sources = [program.files[path] for path in paths]
    if any(not isinstance(source, str) for source in sources):
        return None
    if sum(len(source) for source in sources) > MAX_SOURCE_CHARS:
        return None

    nodes = lines = 0
    try:
        for source in sources:
            source = source.replace("\r\n", "\n").replace("\r", "\n")
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                tree = ast.parse(source)
                for _ in ast.walk(tree):
                    nodes += 1
                    if nodes > MAX_AST_NODES:
                        return None
                compile(tree, "<workspace>", "exec", dont_inherit=True)
            physical_lines = source.split("\n")
            comment_only = set()
            for token in tokenize.generate_tokens(io.StringIO(source).readline):
                if token.type == tokenize.COMMENT:
                    row, col = token.start
                    if not physical_lines[row - 1][:col].strip():
                        comment_only.add(row)
            lines += sum(
                bool(line.strip()) and row not in comment_only
                for row, line in enumerate(physical_lines, 1)
            )
    except (SyntaxError, ValueError, tokenize.TokenError, IndentationError, RecursionError, MemoryError, OverflowError):
        return None
    if lines == 0:
        return None
    return ProgramSize(ast_nodes=nodes, effective_lines=lines)
