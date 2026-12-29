"""Safe extraction and literal-only rewriting for EVOLVE-PARAM declarations."""

from __future__ import annotations

import ast
from bisect import bisect_right
from collections.abc import Mapping
from dataclasses import dataclass, replace
import io
import math
import re
import tokenize

from libreevolve.core.candidate import CandidateWorkspace, _lone_cr_as_lf, extract_evolve_blocks, validate_evolve_blocks
from libreevolve.core.text_edit_regions import PYTHON_GRAMMAR, comment_grammar_for_path


_DECLARATION_KEYWORD = re.compile(r"EVOLVE-PARAM\b")
_DECLARATION = re.compile(
    r"EVOLVE-PARAM[ \t]+([A-Za-z_][A-Za-z0-9_]*)=([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)"
    r"[ \t]+bounds=\(([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?),"
    r"[ \t]*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\)"
)


@dataclass(frozen=True)
class Parameter:
    """A validated parameter and the source location of its assignment literal."""

    name: str
    value: int | float
    lower: int | float
    upper: int | float
    path: str
    start: int
    end: int
    declaration_start: int
    declaration_end: int


def _finite_number(text: str, label: str) -> int | float:
    try:
        value = float(text) if any(c in text for c in ".eE") else int(text, 10)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{label} must be finite") from exc
    if isinstance(value, float) and not math.isfinite(value):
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
    # The normalized tokenizer view uses LF-delimited lines, unlike str.splitlines(),
    # which also splits on form feeds and Unicode separators in comments.
    start = offsets[row - 1]
    end = offsets[row] if row < len(offsets) else len(source)
    return start + _char_column(source[start:end], byte_column)


def _token_absolute(offsets: list[int], row: int, column: int) -> int:
    """Tokenize reports character columns; AST reports UTF-8 byte columns."""
    return offsets[row - 1] + column


def _numeric_assignment(node: ast.Assign, name: str) -> int | float | None:
    if len(node.targets) != 1:
        return None
    target = node.targets[0]
    if not isinstance(target, ast.Name) or target.id != name:
        return None
    value = node.value
    sign = 1
    numeric = value
    if isinstance(value, ast.UnaryOp) and isinstance(value.op, (ast.UAdd, ast.USub)):
        sign = -1 if isinstance(value.op, ast.USub) else 1
        numeric = value.operand
    if not isinstance(numeric, ast.Constant) or isinstance(numeric.value, bool) or not isinstance(numeric.value, (int, float)):
        return None
    if isinstance(value, ast.UnaryOp):
        # Reject spans containing parentheses, comments or whitespace: replacing
        # the whole unary expression would otherwise erase unrelated bytes.
        # Both signs occupy exactly one UTF-8 byte in AST columns.
        if (
            numeric.lineno != value.lineno
            or numeric.col_offset != value.col_offset + 1
            or numeric.end_lineno != value.end_lineno
            or numeric.end_col_offset != value.end_col_offset
        ):
            return None
    number = sign * numeric.value
    if isinstance(number, float) and not math.isfinite(number):
        return None
    return number


def _bindings(tree: ast.AST) -> dict[ast.AST, tuple[str, str]]:
    """Index both source and compiler binding names by their location."""
    bindings = {}
    pending = [(tree, "")]
    while pending:
        node, private = pending.pop()
        # A class name binds in the outer context. Its body establishes the
        # private prefix, also used in methods and their nested functions.
        for child in ast.iter_child_nodes(node):
            if isinstance(node, ast.ClassDef) and isinstance(child, ast.stmt):
                pending.append((child, node.name.lstrip("_")))
            else:
                pending.append((child, private))

        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            name = node.id
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = node.name
        elif isinstance(node, ast.arg):
            name = node.arg
        elif isinstance(node, ast.alias):
            name = node.asname or node.name.split(".")[0]
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            name = node.name
        elif isinstance(node, ast.MatchMapping) and node.rest:
            name = node.rest
        else:
            continue
        effective = name
        if private and name.startswith("__") and not name.endswith("__"):
            effective = "_" + private + name
        bindings[node] = (name, effective)
    return bindings


def _scan_file(path: str, source: str) -> list[Parameter]:
    # Match the block parser's same-length view so all offsets still address
    # the original bytes, including for mixed and lone-CR line endings.
    view = _lone_cr_as_lf(source)
    offsets = _line_offsets(view)
    declarations = []
    name_ends = []
    try:
        tree = ast.parse(view, filename=path)
        for token in tokenize.generate_tokens(io.StringIO(view).readline):
            if token.type == tokenize.COMMENT and _DECLARATION_KEYWORD.match(token.string[1:].lstrip()):
                declarations.append(token)
            elif token.type == tokenize.NAME:
                name_ends.append(_token_absolute(offsets, *token.end))
        error = validate_evolve_blocks(source, path=path)
        if error is not None:
            raise ValueError(f"malformed_evolve_blocks:{error}")
        if not declarations:
            return []
        blocks = extract_evolve_blocks(source, path=path)
    except (SyntaxError, tokenize.TokenError, IndentationError, ValueError) as exc:
        raise ValueError(f"cannot safely parse {path}: {exc}") from exc
    bindings = _bindings(tree)
    # Only the declaration line and the next line can supply an assignment.
    assignments: dict[int, list[ast.Assign]] = {
        row: [] for token in declarations for row in (token.end[0], token.end[0] + 1)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and node.lineno in assignments:
            assignments[node.lineno].append(node)
    result: list[Parameter] = []
    for token in declarations:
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
        body = token.string[1:]
        declaration_start = comment_start + 1 + len(body) - len(body.lstrip()) + match.start(2)
        declaration_end = declaration_start + len(raw_value)
        containing = next((b for b in blocks if b.content_start <= comment_start < b.end_marker_start), None)
        if containing is None:
            raise ValueError(f"EVOLVE-PARAM {name} is outside an editable block")
        candidates = []
        for row in (token.end[0], token.end[0] + 1):
            for node in assignments[row]:
                value = _numeric_assignment(node, name)
                if value is None:
                    continue
                start = _absolute(view, offsets, node.value.lineno, node.value.col_offset)
                end = _absolute(view, offsets, node.value.end_lineno, node.value.end_col_offset)
                if containing.content_start <= start < end <= containing.end_marker_start:
                    candidates.append((node, value, start, end))
        if len(candidates) != 1:
            raise ValueError(f"EVOLVE-PARAM {name} has no unambiguous assignment")
        node, actual, start, end = candidates[0]
        target = node.targets[0]
        _, effective = bindings[target]
        for binding, (raw_name, bound_name) in bindings.items():
            if binding is target or (raw_name not in (name, "*") and bound_name != effective):
                continue
            position = _absolute(view, offsets, binding.lineno, binding.col_offset)
            # Aliases and captures can straddle a marker before the
            # bound name. Count any overlap with the binding syntax.
            stop = position + 1
            if isinstance(binding, (ast.alias, ast.MatchAs, ast.MatchStar, ast.MatchMapping)):
                stop = _absolute(view, offsets, binding.end_lineno, binding.end_col_offset)
            elif isinstance(binding, ast.ExceptHandler):
                # The AST span includes the suite. The last name before
                # its first statement is the exception target.
                first = binding.body[0]
                suite = _absolute(view, offsets, first.lineno, first.col_offset)
                stop = name_ends[bisect_right(name_ends, suite) - 1]
            if position < containing.end_marker_start and stop > containing.content_start:
                raise ValueError(f"EVOLVE-PARAM {name} has no unambiguous assignment")
        # A comment consumes the rest of its line.
        if node.lineno == token.end[0]:
            raise ValueError(f"EVOLVE-PARAM {name} assignment precedes its comment")
        if actual != declared:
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
        if comment_grammar_for_path(path) is not PYTHON_GRAMMAR:
            continue
        parameters.extend(_scan_file(path, str.__str__(source)))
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
    if not isinstance(workspace, CandidateWorkspace):
        raise TypeError("workspace must be a CandidateWorkspace")
    # Iterating values can mutate the caller's workspace. Keep the scanned
    # offsets tied to the same validated source throughout the rewrite.
    snapshot = CandidateWorkspace(
        files=workspace.files,
        primary_file=workspace.primary_file,
        allowed_reserved_paths=workspace.allowed_reserved_paths,
        static_files=workspace.static_files,
    )
    # Workspace validation retains str subclasses. Use plain text so overridden
    # slicing cannot change comments invisible to the AST check.
    snapshot.files = {path: str.__str__(source) for path, source in snapshot.files.items()}
    parameters = extract_parameters(snapshot)
    if not isinstance(values, Mapping):
        raise TypeError("values must be a mapping")
    by_name = {parameter.name: parameter for parameter in parameters}
    replacements: dict[str, list[tuple[int, int, str]]] = {}
    requested: dict[str, int | float] = {}
    for key, raw in values.items():
        parameter = by_name.get(str.__str__(key)) if isinstance(key, str) else None
        if parameter is None:
            raise ValueError("unknown parameter name")
        name = parameter.name
        # Each edit uses original offsets, so applying a span twice can erase adjacent text.
        if name in requested:
            raise ValueError(f"duplicate update for {name}")
        if (type(raw) is not int and type(raw) is not float) or (
            type(raw) is float and not math.isfinite(raw)
        ):
            raise ValueError(f"updated value for {name} must be finite numeric")
        value = raw
        if not parameter.lower <= value <= parameter.upper:
            raise ValueError(f"updated value for {name} is outside bounds")
        # Preserve exact integer values and use Python's round-tripping float representation.
        rendered = repr(value)
        requested[name] = value
        replacements.setdefault(parameter.path, []).extend(
            [
                (parameter.start, parameter.end, rendered),
                (parameter.declaration_start, parameter.declaration_end, rendered),
            ]
        )
    files = dict(snapshot.files)
    for path, edits in replacements.items():
        original = snapshot.files[path]
        file_parameters = [p for p in parameters if p.path == path]
        masked_before = _masked_tree(
            original,
            [span for p in file_parameters for span in ((p.start, p.end), (p.declaration_start, p.declaration_end))],
            path,
        )
        changed = original
        for start, end, replacement in sorted(edits, reverse=True):
            changed = changed[:start] + replacement + changed[end:]
        try:
            # Materialization writes UTF-8. A different coding cookie can
            # silently change the text even when the bytes compile.
            data = changed.encode("utf-8")
            compile(data, path, "exec", dont_inherit=True)
            lines = io.BytesIO(_lone_cr_as_lf(changed).encode("utf-8"))
            encoding, _ = tokenize.detect_encoding(lines.readline)
            if data.decode(encoding) != changed:
                raise ValueError(f"cannot compile {path}: incompatible source encoding")
        except (SyntaxError, UnicodeError, LookupError) as exc:
            raise ValueError(f"cannot compile {path}: {exc}") from exc
        rewritten_parameters = _scan_file(path, changed)
        rescanned = {parameter.name: parameter.value for parameter in rewritten_parameters}
        if any(rescanned.get(p.name) != requested[p.name] for p in file_parameters if p.name in requested):
            raise ValueError(f"rewritten parameter value mismatch in {path}")
        adjusted_spans = [
            span
            for parameter in rewritten_parameters
            for span in ((parameter.start, parameter.end), (parameter.declaration_start, parameter.declaration_end))
        ]
        masked_after = _masked_tree(changed, adjusted_spans, path)
        if masked_before != masked_after:
            raise ValueError(f"rewritten syntax tree changed outside parameter literals in {path}")
        files[path] = changed
    return replace(snapshot, files=files)
