"""Line-start lexical states for Julia and Lean nested comments.

The result has the same shape as text_edit_regions._scan_line_states. This
module is independent of suffix registration and can be wired into the edit
region parser when those language grammars are added.
"""

import re
import unicodedata

_LEAN_RAW = re.compile(r'r(#+)"')


def _identifier_continue(char: str) -> bool:
    return bool(char) and (char.isalnum() or char in "_'" or unicodedata.category(char).startswith("M"))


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
    # Each frame is code (optionally interpolation parentheses), a literal,
    # or a nested block comment. Interpolation can itself contain all three.
    stack = [{"kind": "code", "parens": 0}]
    states: list[str] = []

    def state():
        kind = stack[-1]["kind"]
        return {"code": "code", "literal": "string_literal", "comment": "comment"}[kind]

    for line in lines:
        states.append(state())
        body = line.removesuffix("\n").removesuffix("\r")
        i = 0
        while i < len(body):
            frame = stack[-1]
            if frame["kind"] == "comment":
                if body.startswith(opening, i):
                    frame["depth"] += 1
                    i += len(opening)
                elif body.startswith(closing, i):
                    frame["depth"] -= 1
                    i += len(closing)
                    if not frame["depth"]:
                        stack.pop()
                else:
                    i += 1
            elif frame["kind"] == "literal":
                if frame["escape"] and body[i] == "\\":
                    i += 2
                elif body.startswith(frame["end"], i):
                    i += len(frame["end"])
                    stack.pop()
                elif frame["interpolate"] and body.startswith("$(", i):
                    stack.append({"kind": "code", "parens": 1})
                    i += 2
                else:
                    i += 1
            elif body.startswith(opening, i):
                stack.append({"kind": "comment", "depth": 1})
                i += len(opening)
            elif body.startswith(line_comment, i):
                break
            elif frame["parens"] and body[i] in "()":
                frame["parens"] += 1 if body[i] == "(" else -1
                i += 1
                if not frame["parens"]:
                    stack.pop()
            else:
                previous = body[i - 1] if i else ""
                raw = (_LEAN_RAW.match(body, i) if lexer == "lean" and not _identifier_continue(previous) else None)
                if raw:
                    stack.append({"kind": "literal", "end": '"' + raw.group(1), "escape": False, "interpolate": False})
                    i = raw.end()
                elif lexer == "julia" and body.startswith('"""', i):
                    stack.append({"kind": "literal", "end": '"""', "escape": True, "interpolate": True})
                    i += 3
                elif body[i] == '"' or (lexer == "julia" and body[i] == "`"):
                    stack.append({"kind": "literal", "end": body[i], "escape": True, "interpolate": lexer == "julia"})
                    i += 1
                elif body[i] == "'":
                    if _identifier_continue(previous) or (lexer == "julia" and previous in ")]}'\"" and previous):
                        i += 1
                    else:
                        stack.append({"kind": "literal", "end": "'", "escape": True, "interpolate": False})
                        i += 1
                else:
                    i += 1
    return states, state(), False
