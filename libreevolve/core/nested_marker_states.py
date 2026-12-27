"""Line-start lexical states for Julia and Lean nested comments.

The result has the same shape as text_edit_regions._scan_line_states. This
module is independent of suffix registration and can be wired into the edit
region parser when those language grammars are added.
"""

import re

_LEAN_CHAR = re.compile(r"'(?:\\(?:u\{[0-9a-fA-F]+\}|x[0-9a-fA-F]{2}|.)|[^\\'\r\n])'")


def _scan_nested_line_states(lines: list[str], lexer: str) -> tuple[list[str], str, bool]:
    """Return line-start states, terminal state, and nesting ambiguity.

    Both languages specify nesting, so nested block comments are unambiguous.
    Incomplete comments and literals remain visible in the terminal state.
    """
    if lexer not in {"julia", "lean"}:
        raise ValueError(f"unknown marker lexer: {lexer}")
    opening, closing, line_comment = (
        ("#=", "=#", "#") if lexer == "julia" else ("/-", "-/", "--")
    )
    states: list[str] = []
    depth = 0
    literal: str | None = None
    for line in lines:
        states.append("comment" if depth else "string_literal" if literal else "code")
        body = line.removesuffix("\n").removesuffix("\r")
        i = 0
        while i < len(body):
            if depth:
                if body.startswith(opening, i):
                    depth += 1
                    i += len(opening)
                elif body.startswith(closing, i):
                    depth -= 1
                    i += len(closing)
                else:
                    i += 1
            elif literal:
                if body[i] == "\\":
                    i += 2
                elif body.startswith(literal, i):
                    i += len(literal)
                    literal = None
                else:
                    i += 1
            elif body.startswith(opening, i):
                depth = 1
                i += len(opening)
            elif body.startswith(line_comment, i):
                break
            elif lexer == "julia" and body.startswith('"""', i):
                literal = '"""'
                i += 3
            elif body[i] == '"' or (lexer == "julia" and body[i] == "`"):
                literal = body[i]
                i += 1
            elif body[i] == "'":
                if lexer == "lean":
                    previous = body[i - 1] if i else ""
                    match = (
                        _LEAN_CHAR.match(body, i)
                        if not previous or not (previous.isalnum() or previous in "_'")
                        else None
                    )
                    i = match.end() if match else i + 1
                else:
                    previous = body[i - 1] if i else ""
                    if previous and (previous.isalnum() or previous in "_)]}'\""):
                        i += 1  # Julia postfix adjoint
                    else:
                        literal = "'"
                        i += 1
            else:
                i += 1
    final = "comment" if depth else "string_literal" if literal else "code"
    return states, final, False
