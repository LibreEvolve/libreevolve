"""Safe extraction and literal-only rewriting for EVOLVE-PARAM declarations."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from dataclasses import dataclass
import io
import math
import re
import tokenize

from libreevolve.core.candidate import CandidateWorkspace, extract_evolve_blocks


_DECLARATION = re.compile(
    r"EVOLVE-PARAM[ \t]+([A-Za-z_][A-Za-z0-9_]*)=([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)"
    r"[ \t]+bounds=\(([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?),"
    r"[ \t]*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\)"
)


@dataclass(frozen=True)
class Parameter:
    """A validated parameter and the source location of its assignment literal."""

    name: str
    value: float
    lower: float
    upper: float
    path: str
    start: int
    end: int
    declaration_start: int
    declaration_end: int


def _finite_number(text: str, label: str) -> float:
    try:
        value = float(text)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{label} must be finite") from exc
    if not math.isfinite(value):
        raise ValueError(f"{label} must be finite")
    return value


def _line_offsets(source: str) -> list[int]:
    offsets = [0]
    for match in re.finditer("\n", source):
        offsets.append(match.end())
    return offsets


def _char_column(line: str, byte_column: int) -> int:
    try:
        return len(line.encode("utf-8")[:byte_column].decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise ValueError("invalid Python source column") from exc


def _absolute(source: str, offsets: list[int], row: int, byte_column: int) -> int:
    line = source.splitlines(keepends=True)[row - 1]
    return offsets[row - 1] + _char_column(line, byte_column)


def _token_absolute(offsets: list[int], row: int, column: int) -> int:
    """Tokenize reports character columns; AST reports UTF-8 byte columns."""
    return offsets[row - 1] + column


def _numeric_assignment(node: ast.stmt, source: str) -> tuple[str, int, int, float] | None:
    if not isinstance(node, ast.Assign) or len(node.targets) != 1:
        return None
    target = node.targets[0]
    if not isinstance(target, ast.Name):
        return None
    value = node.value
    sign = 1.0
    numeric = value
    if isinstance(value, ast.UnaryOp) and isinstance(value.op, (ast.UAdd, ast.USub)):
        sign = -1.0 if isinstance(value.op, ast.USub) else 1.0
        numeric = value.operand
    if not isinstance(numeric, ast.Constant) or isinstance(numeric.value, bool) or not isinstance(numeric.value, (int, float)):
        return None
    try:
        number = sign * float(numeric.value)
    except OverflowError:
        return None
    if not math.isfinite(number):
        return None
    return target.id, value.lineno, value.col_offset, number


def _scan_file(path: str, source: str) -> list[Parameter]:
    try:
        tree = ast.parse(source, filename=path)
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
        blocks = extract_evolve_blocks(source, path=path)
    except (SyntaxError, tokenize.TokenError, IndentationError, ValueError) as exc:
        raise ValueError(f"cannot safely parse {path}: {exc}") from exc
    offsets = _line_offsets(source)
    assignments: list[tuple[ast.stmt, str, int, int, float]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.stmt):
            found = _numeric_assignment(node, source)
            if found is not None:
                assignments.append((node, *found))
    result: list[Parameter] = []
    for token in tokens:
        if token.type != tokenize.COMMENT or "EVOLVE-PARAM" not in token.string:
            continue
        match = _DECLARATION.fullmatch(token.string[1:].strip())
        if match is None:
            raise ValueError(f"malformed EVOLVE-PARAM comment in {path}")
        name, raw_value, raw_lower, raw_upper = match.groups()
        declared = _finite_number(raw_value, "initial value")
        lower = _finite_number(raw_lower, "lower bound")
        upper = _finite_number(raw_upper, "upper bound")
        if lower > upper or not lower <= declared <= upper:
            raise ValueError(f"invalid bounds or initial value for {name}")
        comment_start = _token_absolute(offsets, token.start[0], token.start[1])
        declaration_start = comment_start + token.string.find(raw_value)
        declaration_end = declaration_start + len(raw_value)
        containing = next((b for b in blocks if b.content_start <= comment_start < b.end_marker_start), None)
        if containing is None:
            raise ValueError(f"EVOLVE-PARAM {name} is outside an editable block")
        candidates = []
        for node, assigned_name, row, col, value in assignments:
            if assigned_name != name:
                continue
            start = _absolute(source, offsets, node.value.lineno, node.value.col_offset)
            end = _absolute(source, offsets, node.value.end_lineno, node.value.end_col_offset)
            if containing.content_start <= start < end <= containing.end_marker_start:
                # An annotation is paired only with the assignment on its line or
                # the first following nonblank source line.
                row_delta = node.lineno - token.end[0]
                if row_delta == 0:
                    candidates.append((node, value, start, end))
                elif row_delta == 1:
                    candidates.append((node, value, start, end))
        if len(candidates) != 1:
            raise ValueError(f"EVOLVE-PARAM {name} has no unambiguous assignment")
        node, actual, start, end = candidates[0]
        matching_in_block = [
            item
            for item in assignments
            if item[1] == name
            and containing.content_start
            <= _absolute(source, offsets, item[0].value.lineno, item[0].value.col_offset)
            < containing.end_marker_start
        ]
        if len(matching_in_block) != 1:
            raise ValueError(f"EVOLVE-PARAM {name} has no unambiguous assignment")
        if node.lineno == token.end[0] and node.col_offset < token.end[1]:
            raise ValueError(f"EVOLVE-PARAM {name} assignment precedes its comment")
        if not math.isclose(actual, declared, rel_tol=0.0, abs_tol=0.0):
            raise ValueError(f"EVOLVE-PARAM {name} declaration and assignment mismatch")
        result.append(
            Parameter(
                name,
                actual,
                lower,
                upper,
                path,
                start,
                end,
                declaration_start,
                declaration_end,
            )
        )
    return result


def extract_parameters(workspace: CandidateWorkspace) -> tuple[Parameter, ...]:
    """Return all valid declarations in Python workspace files."""
    if not isinstance(workspace, CandidateWorkspace):
        raise TypeError("workspace must be a CandidateWorkspace")
    parameters: list[Parameter] = []
    for path, source in workspace.files.items():
        if not path.endswith(".py"):
            continue
        parameters.extend(_scan_file(path, source))
    names = [parameter.name for parameter in parameters]
    if len(names) != len(set(names)):
        raise ValueError("duplicate EVOLVE-PARAM name")
    return tuple(parameters)


def _masked_tree(source: str, spans: list[tuple[int, int]], path: str) -> str:
    masked = source
    for start, end in sorted(spans, reverse=True):
        masked = masked[:start] + "0" + masked[end:]
    return ast.dump(ast.parse(masked, filename=path), include_attributes=False)


def rewrite_parameters(
    workspace: CandidateWorkspace, values: Mapping[str, int | float]
) -> CandidateWorkspace:
    """Return a child workspace with only declared numeric literals replaced."""
    parameters = extract_parameters(workspace)
    if not isinstance(values, Mapping):
        raise TypeError("values must be a mapping")
    by_name = {parameter.name: parameter for parameter in parameters}
    if set(values) - set(by_name):
        raise ValueError("unknown parameter name")
    replacements: dict[str, list[tuple[int, int, str]]] = {}
    for name, raw in values.items():
        try:
            numeric = float(raw) if not isinstance(raw, bool) and isinstance(raw, (int, float)) else math.nan
        except OverflowError:
            numeric = math.nan
        if not math.isfinite(numeric):
            raise ValueError(f"updated value for {name} must be finite numeric")
        parameter = by_name[name]
        value = numeric
        if not parameter.lower <= value <= parameter.upper:
            raise ValueError(f"updated value for {name} is outside bounds")
        # repr(float) is a safe Python numeric literal and retains adequate precision.
        rendered = repr(value)
        replacements.setdefault(parameter.path, []).extend(
            [
                (parameter.start, parameter.end, rendered),
                (parameter.declaration_start, parameter.declaration_end, rendered),
            ]
        )
    files = dict(workspace.files)
    for path, edits in replacements.items():
        original = workspace.files[path]
        file_parameters = [p for p in parameters if p.path == path]
        masked_before = _masked_tree(
            original,
            [span for p in file_parameters for span in ((p.start, p.end), (p.declaration_start, p.declaration_end))],
            path,
        )
        changed = original
        for start, end, replacement in sorted(edits, reverse=True):
            changed = changed[:start] + replacement + changed[end:]
        rewritten_parameters = _scan_file(path, changed)
        adjusted_spans = [
            span
            for parameter in rewritten_parameters
            for span in ((parameter.start, parameter.end), (parameter.declaration_start, parameter.declaration_end))
        ]
        masked_after = _masked_tree(changed, adjusted_spans, path)
        if masked_before != masked_after:
            raise ValueError(f"rewritten syntax tree changed outside parameter literals in {path}")
        files[path] = changed
    return CandidateWorkspace(
        files=files,
        primary_file=workspace.primary_file,
        allowed_reserved_paths=workspace.allowed_reserved_paths,
        static_files=workspace.static_files,
    )
