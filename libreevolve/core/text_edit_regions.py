"""Pure-text fixed-skeleton validation for explicitly marked edit regions.

Marker lines are exactly ``# EVOLVE-BLOCK-START`` and ``# EVOLVE-BLOCK-END``,
optionally followed by a space and the same identifier on both lines. Markers
must occupy complete lines; nested, malformed, unmatched and duplicate named
regions are rejected. The marker lines and all text outside regions, including
line endings, must match exactly. This is independent of candidate parsing and
does not execute or assess the safety of the text inside regions.

The module also defines the language-aware marker grammars (see
``LANGUAGE_COMMENT_GRAMMARS``) used by ``libreevolve.core.candidate`` for
files other than Python.
"""

from collections.abc import Mapping
from dataclasses import dataclass
import re
from types import MappingProxyType

_MARKER = re.compile(r"# EVOLVE-BLOCK-(START|END)(?: ([A-Za-z0-9_.:-]+))?(?:\r\n|\n|\r)?\Z")
_TOKEN = "EVOLVE-BLOCK-"


def _skeleton(text: str) -> tuple[str, ...]:
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    segments = []
    fixed = []
    current = None
    seen = set()
    count = 0
    for line in text.splitlines(keepends=True):
        marker = _MARKER.fullmatch(line)
        if _TOKEN in line and marker is None:
            raise ValueError("malformed marker")
        if marker:
            kind, name = marker.groups()
            if kind == "START":
                if current is not None:
                    raise ValueError("nested region")
                if name is not None and name in seen:
                    raise ValueError("duplicate region name")
                if name is not None:
                    seen.add(name)
                fixed.append(line)
                segments.append("".join(fixed))
                fixed = []
                current = (name,)
                count += 1
            else:
                if current is None or current[0] != name:
                    raise ValueError("unmatched region end")
                current = None
                fixed.append(line)
        elif current is None:
            fixed.append(line)
    if current is not None or not count:
        raise ValueError("missing region or end marker")
    segments.append("".join(fixed))
    return tuple(segments)


def validate_edit_regions(original: str, candidate: str) -> None:
    """Raise ValueError unless only region interiors differ; otherwise return None."""
    if _skeleton(original) != _skeleton(candidate):
        raise ValueError("fixed skeleton differs")


# ---------------------------------------------------------------------------
# Language-aware EVOLVE-BLOCK marker grammars
# ---------------------------------------------------------------------------
#
# Python keeps its tokenizer-based grammar in ``libreevolve.core.candidate``;
# the table below only records that ``.py`` is supported. Every other language
# is parsed here at the text level: no compiler or toolchain is involved.
#
# A *marker line* is one whole line holding exactly one comment, written with
# the file's own comment syntax and a single space before the keyword::
#
#     // EVOLVE-BLOCK-START name        /* EVOLVE-BLOCK-START name */
#     -- EVOLVE-BLOCK-END               <!-- EVOLVE-BLOCK-END -->
#
# Leading and trailing spaces or tabs are allowed; the name is optional on
# START and forbidden on END. Lines end in ``\n``, ``\r\n`` or ``\r``.
#
# Any line that *looks like* a marker attempt (after optional indentation and
# an optional run of comment punctuation it begins with ``EVOLVE-BLOCK-START``
# or ``EVOLVE-BLOCK-END``) must be a well-formed marker in a code context;
# otherwise parsing fails closed:
#
# * ``malformed_marker``: wrong comment style, missing space, trailing text.
# * ``marker_in_comment``: the line begins inside a block comment (or a C
#   line comment continued with a trailing backslash).
# * ``marker_in_string_literal``: the line begins inside a multi-line string,
#   raw string or YAML block scalar.
# * ``marker_in_code_fence``: the line begins inside a Markdown code fence.
# * ``unterminated_comment_or_string``: markers are present but the file ends
#   inside a comment, string or fence, so the lexical context is unclear.
# * ``ambiguous_nested_block_comment``: markers are present and a SQL block
#   comment contains another ``/*``; dialects disagree on nesting.
#
# Mentions of the keyword elsewhere on a line (for example inside a string on
# a code line) are ordinary text, as they are for Python.

_LINE_PATTERN = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+\Z")
_MARKER_ATTEMPT = re.compile(r"\s*[/#*;<!-]*\s*EVOLVE-BLOCK-(?:START|END)")

_CODE = "code"
_COMMENT = "comment"
_STRING = "string_literal"
_FENCE = "code_fence"


class MarkerSyntaxError(ValueError):
    """Raised with a stable error code when language markers are invalid."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class CommentGrammar:
    """How EVOLVE-BLOCK markers are written in one language family.

    ``lexer`` selects the text-level scanner used to tell code context from
    comments and string literals; ``python`` is handled by the candidate
    module's tokenizer instead of this module.
    """

    language: str
    lexer: str
    line_comments: tuple[str, ...] = ()
    block_comments: tuple[tuple[str, str], ...] = ()

    def marker_pattern(self) -> re.Pattern[str]:
        forms = [
            re.escape(prefix) + r" EVOLVE-BLOCK-(START|END)(?:[ \t]+(\S+))?"
            for prefix in self.line_comments
        ]
        forms.extend(
            re.escape(opener)
            + r" EVOLVE-BLOCK-(START|END)(?:[ \t]+(\S+?))?[ \t]*"
            + re.escape(closer)
            for opener, closer in self.block_comments
        )
        alternatives = "|".join(f"(?:{form})" for form in forms)
        return re.compile(rf"[ \t]*(?:{alternatives})[ \t]*(?:\r\n|\r|\n)?")


PYTHON_GRAMMAR = CommentGrammar("python", "python", line_comments=("#",))
C_GRAMMAR = CommentGrammar("c", "c", ("//",), (("/*", "*/"),))
CPP_GRAMMAR = CommentGrammar("cpp", "cpp", ("//",), (("/*", "*/"),))
CUDA_GRAMMAR = CommentGrammar("cuda", "cpp", ("//",), (("/*", "*/"),))
RUST_GRAMMAR = CommentGrammar("rust", "rust", ("//",), (("/*", "*/"),))
VERILOG_GRAMMAR = CommentGrammar("verilog", "verilog", ("//",), (("/*", "*/"),))
SQL_GRAMMAR = CommentGrammar("sql", "sql", ("--",), (("/*", "*/"),))
YAML_GRAMMAR = CommentGrammar("yaml", "yaml", line_comments=("#",))
MARKDOWN_GRAMMAR = CommentGrammar("markdown", "markdown", block_comments=(("<!--", "-->"),))

# Triton kernels are Python files and use the Python grammar.
LANGUAGE_COMMENT_GRAMMARS: Mapping[str, CommentGrammar] = MappingProxyType(
    {
        ".py": PYTHON_GRAMMAR,
        ".c": C_GRAMMAR,
        ".h": C_GRAMMAR,
        ".cpp": CPP_GRAMMAR,
        ".hpp": CPP_GRAMMAR,
        ".cu": CUDA_GRAMMAR,
        ".rs": RUST_GRAMMAR,
        ".v": VERILOG_GRAMMAR,
        ".sv": VERILOG_GRAMMAR,
        ".sql": SQL_GRAMMAR,
        ".yaml": YAML_GRAMMAR,
        ".yml": YAML_GRAMMAR,
        ".md": MARKDOWN_GRAMMAR,
    }
)


def comment_grammar_for_path(path: str) -> CommentGrammar | None:
    """Return the marker grammar for ``path``'s extension, or None if unsupported."""
    if not isinstance(path, str):
        raise TypeError("path must be a string")
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    dot = name.rfind(".")
    if dot <= 0:
        return None
    return LANGUAGE_COMMENT_GRAMMARS.get(name[dot:].lower())


@dataclass(frozen=True)
class LanguageMarker:
    """One validated marker line: kind, optional name and its line offsets."""

    kind: str
    name: str | None
    line_start: int
    line_end: int


def split_text_lines(text: str) -> list[str]:
    """Split on ``\\r\\n``, ``\\r`` and ``\\n`` only, keeping line endings."""
    return _LINE_PATTERN.findall(text)


def is_marker_attempt(line: str) -> bool:
    """Return True when ``line`` looks like an EVOLVE-BLOCK marker in any syntax.

    That is: optional whitespace, an optional run of comment punctuation
    (``/ # * - ; < !``, covering ``//``, ``///``, ``/*``, ``--``, ``<!--``),
    optional whitespace, then ``EVOLVE-BLOCK-START`` or ``EVOLVE-BLOCK-END``.
    """
    return _MARKER_ATTEMPT.match(line) is not None


def find_language_markers(text: str, grammar: CommentGrammar) -> list[LanguageMarker]:
    """Return the marker lines of ``text`` in order, or raise MarkerSyntaxError."""
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    if grammar.lexer == "python":
        raise ValueError("python markers are parsed by the candidate tokenizer")
    lines = split_text_lines(text)
    states, final_state, ambiguous = _scan_line_states(text, lines, grammar.lexer)
    pattern = grammar.marker_pattern()
    markers: list[LanguageMarker] = []
    offset = 0
    for line, state in zip(lines, states):
        line_start = offset
        offset += len(line)
        if not is_marker_attempt(line):
            continue
        if state != _CODE:
            raise MarkerSyntaxError(f"marker_in_{state}")
        match = pattern.fullmatch(line)
        if match is None:
            raise MarkerSyntaxError("malformed_marker")
        groups = match.groups()
        kind = next(group for group in groups[0::2] if group is not None)
        name = next((group for group in groups[1::2] if group is not None), None)
        markers.append(LanguageMarker(kind, name, line_start, offset))
    if markers and final_state != _CODE:
        raise MarkerSyntaxError("unterminated_comment_or_string")
    if markers and ambiguous:
        raise MarkerSyntaxError("ambiguous_nested_block_comment")
    return markers


def _line_body(line: str) -> str:
    if line.endswith("\r\n"):
        return line[:-2]
    if line.endswith(("\n", "\r")):
        return line[:-1]
    return line


def _scan_line_states(
    source: str, lines: list[str], lexer: str,
) -> tuple[list[str], str, bool]:
    if lexer in {"c", "cpp", "rust", "verilog", "sql"}:
        return _scan_c_like(source, lines, lexer)
    if lexer == "yaml":
        return _scan_yaml(lines)
    if lexer == "markdown":
        return _scan_markdown(lines)
    raise ValueError(f"unknown marker lexer: {lexer}")


_CPP_RAW_STRING = re.compile(r'(?:u8|[uUL])?R"([^()\\ \t\v\f]{0,16})\(')
# Match through line splices without removing characters from the physical source.
# C++23 allows non-newline whitespace after the backslash.
_CPP_SPLICE_SPACE = " \t\v\f"
_CPP_SPLICE = rf"\\[{_CPP_SPLICE_SPACE}]*(?:\r\n?|\n)"
_CPP_PP_NUMBER = re.compile(
    rf"\.?[0-9](?:[eEpP](?:{_CPP_SPLICE})*[+-]|[\w.]"
    rf"|'(?:{_CPP_SPLICE})*[A-Za-z_0-9]|{_CPP_SPLICE})*"
)
_RUST_RAW_STRING = re.compile(r'b?r(#*)"')
_RUST_CHAR_LITERAL = re.compile(
    r"'(?:\\(?:x[0-9a-fA-F]{2}|u\{[0-9a-fA-F]{1,6}\}|.)|[^\\'\r\n])'"
)


def _is_ident_char(char: str) -> bool:
    return char.isalnum() or char == "_"


def _cpp_previous_logical_char(source: str, offset: int) -> str:
    """Find the character before offset after removing preceding line splices."""
    pos = offset
    while pos:
        end = pos
        if source[pos - 1] == "\n":
            pos -= 1
            if pos and source[pos - 1] == "\r":
                pos -= 1
        elif source[pos - 1] == "\r":
            pos -= 1
        else:
            break
        while pos and source[pos - 1] in _CPP_SPLICE_SPACE:
            pos -= 1
        if not pos or source[pos - 1] != "\\":
            pos = end
            break
        pos -= 1
    return source[pos - 1] if pos else ""


def _scan_c_like(
    source: str, lines: list[str], lexer: str,
) -> tuple[list[str], str, bool]:
    """Track block comments and string literals for C-family and SQL text.

    State is one of: ``None`` (code), ``("comment", depth)``,
    ``("line_comment",)`` for a C line comment continued by a backslash,
    ``("string", quote)`` and ``("raw", terminator)``.
    """
    line_comment = "--" if lexer == "sql" else "//"
    nested = lexer == "rust"
    quotes = {"c": "\"'", "cpp": "\"'", "rust": '"', "verilog": '"', "sql": "'\""}[lexer]
    escapes = lexer != "sql"
    multiline_strings = lexer in {"rust", "sql"}
    states: list[str] = []
    state: tuple | None = None
    ambiguous = False
    offset = number_end = 0
    for line in lines:
        line_start = offset
        offset += len(line)
        states.append(_public_state(state))
        body = _line_body(line)
        tail = body.rstrip(_CPP_SPLICE_SPACE) if lexer == "cpp" else body
        continued = tail.endswith("\\")
        if state is not None and state[0] == "line_comment":
            state = ("line_comment",) if continued else None
            continue
        # A preprocessing number may already cover part or all of this line.
        i = max(0, number_end - line_start)
        n = len(body)
        while i < n:
            if state is not None and state[0] == "comment":
                if body.startswith("/*", i):
                    if nested:
                        state = ("comment", state[1] + 1)
                    elif lexer == "sql":
                        ambiguous = True
                    i += 2
                elif body.startswith("*/", i):
                    state = None if state[1] == 1 else ("comment", state[1] - 1)
                    i += 2
                else:
                    i += 1
                continue
            if state is not None and state[0] == "string":
                char = body[i]
                if escapes and char == "\\":
                    i += 2
                elif char == state[1]:
                    state = None
                    i += 1
                else:
                    i += 1
                continue
            if state is not None and state[0] == "raw":
                terminator = state[1]
                end = body.find(terminator, i)
                if end < 0:
                    i = n
                else:
                    state = None
                    i = end + len(terminator)
                continue
            if body.startswith(line_comment, i):
                if lexer in {"c", "cpp"} and continued:
                    state = ("line_comment",)
                break
            if body.startswith("/*", i):
                state = ("comment", 1)
                i += 2
                continue
            previous = body[i - 1] if i else ""
            if lexer == "cpp" and not _is_ident_char(previous):
                raw = _CPP_RAW_STRING.match(body, i)
                if raw is not None:
                    state = ("raw", ")" + raw.group(1) + '"')
                    i = raw.end()
                    continue
                logical_previous = _cpp_previous_logical_char(source, line_start + i)
                number = (
                    _CPP_PP_NUMBER.match(source, line_start + i)
                    if not _is_ident_char(logical_previous) else None
                )
                if number is not None:
                    number_end = number.end()
                    i = number_end - line_start
                    continue
            if lexer == "rust" and not _is_ident_char(previous):
                raw = _RUST_RAW_STRING.match(body, i)
                if raw is not None:
                    state = ("raw", '"' + raw.group(1))
                    i = raw.end()
                    continue
            char = body[i]
            if lexer == "verilog" and char == "\\":
                # Comment punctuation can be part of an escaped identifier.
                i += 1
                while i < n and not body[i].isspace():
                    i += 1
                continue
            if lexer == "rust" and char == "'":
                literal = _RUST_CHAR_LITERAL.match(body, i)
                i = literal.end() if literal is not None else i + 1
                continue
            if char in quotes:
                state = ("string", char)
            i += 1
        if state is not None and state[0] == "string" and not multiline_strings:
            if not (escapes and continued):
                state = None
    return states, _public_state(state), ambiguous


def _public_state(state: tuple | None) -> str:
    if state is None:
        return _CODE
    if state[0] in {"comment", "line_comment"}:
        return _COMMENT
    return _STRING


_YAML_BLOCK_SCALAR = re.compile(r"(?:^|[\s:?-])[|>][0-9+-]{0,2}\Z")


def _scan_yaml(lines: list[str]) -> tuple[list[str], str, bool]:
    """Track quoted scalars and block scalars (``|``/``>``) in YAML text."""
    states: list[str] = []
    quote: str | None = None
    block_parent: int | None = None
    for line in lines:
        body = _line_body(line)
        indent = len(body) - len(body.lstrip(" \t"))
        if block_parent is not None:
            if not body.strip() or indent > block_parent:
                states.append(_STRING)
                continue
            block_parent = None
        states.append(_STRING if quote is not None else _CODE)
        code_end = len(body)
        i = 0
        while i < len(body):
            char = body[i]
            if quote is not None:
                if quote == '"' and char == "\\":
                    i += 2
                    continue
                if char == quote:
                    quote = None
                i += 1
                continue
            if char == "#" and (i == 0 or body[i - 1] in " \t"):
                code_end = i
                break
            if char in "'\"":
                before = body[:i].rstrip(" \t")
                if (not before or before[-1] in ":-[{,?") and (
                    i == 0 or body[i - 1] in " \t[{,"
                ):
                    quote = char
            i += 1
        if quote is None and _YAML_BLOCK_SCALAR.search(body[:code_end].rstrip()):
            block_parent = indent
    if quote is not None:
        return states, _STRING, False
    return states, _CODE, False


_MD_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")


def _scan_markdown(lines: list[str]) -> tuple[list[str], str, bool]:
    """Track ``<!-- -->`` comments and fenced code blocks in Markdown text."""
    states: list[str] = []
    in_comment = False
    fence: str | None = None
    for line in lines:
        body = _line_body(line)
        if fence is not None:
            states.append(_FENCE)
            closing = _MD_FENCE.match(body)
            if (
                closing is not None
                and closing.group(1)[0] == fence[0]
                and len(closing.group(1)) >= len(fence)
                and not body[closing.end() :].strip()
            ):
                fence = None
            continue
        states.append(_COMMENT if in_comment else _CODE)
        if not in_comment:
            opening = _MD_FENCE.match(body)
            if opening is not None:
                fence = opening.group(1)
                continue
        i = 0
        while i < len(body):
            if in_comment:
                end = body.find("-->", i)
                if end < 0:
                    break
                in_comment = False
                i = end + 3
                continue
            if body[i] == "`":
                run = len(body[i:]) - len(body[i:].lstrip("`"))
                close = body.find("`" * run, i + run)
                i = i + run if close < 0 else close + run
                continue
            if body.startswith("<!--", i):
                in_comment = True
                i += 4
                continue
            i += 1
    if fence is not None:
        return states, _FENCE, False
    return states, (_COMMENT if in_comment else _CODE), False
