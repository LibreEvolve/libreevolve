"""Line-start lexical states for Julia and Lean nested comments.

The result has the same shape as text_edit_regions._scan_line_states. This
module is independent of suffix registration and can be wired into the edit
region parser when those language grammars are added.
"""

import re
import unicodedata

_LEAN_RAW = re.compile(r'r(#+)"')

# Julia's jl_id_start_char admits selected symbols outside the usual
# letter, currency and other-symbol categories, but excludes arrow operators.
_JULIA_EXTRA_START = re.compile(
    r"[⁺-⁾₊-₎℘⅀-⅄∂∅∆∇∎-∑∞-∢∫-∳∿⊤⊥⊾⊿⋀-⋃◸-◿♯⟀⟁⟘⟙⦛-⦴"
    r"⨀-⨆⨉-⨖⨛⨜゛゜𝛁𝛛𝛻𝜕𝜵𝝏𝝯𝞉𝞩𝟃𝟎-𝟡]"
)


def _julia_identifier_start(char: str) -> bool:
    if char == "_" or char.isalpha():
        return True
    if ord(char) < 0xA1 or 0x2190 <= ord(char) <= 0x21FF:
        return False
    return (
        unicodedata.category(char) in {"Nl", "Sc", "So"}
        or bool(_JULIA_EXTRA_START.fullmatch(char))
    )


def _identifier_continue(char: str, lexer: str) -> bool:
    if not char:
        return False
    if char.isalnum() or unicodedata.category(char).startswith("M"):
        return True
    if lexer == "lean":
        return char in "_'!?"
    return (
        char in "!′″‴‵‶‷⁗"
        or (ord(char) >= 0xA1 and unicodedata.category(char) in {"Pc", "Sk"})
        or _julia_identifier_start(char)
    )


def _julia_identifier_before(body: str, end: int) -> bool:
    # Stop at the first valid start so unary ! stays outside the name,
    # while trailing ! and other identifier suffixes remain attached.
    while end and _identifier_continue(body[end - 1], "julia"):
        end -= 1
        if _julia_identifier_start(body[end]):
            return True
    return False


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
    # Each frame is code (optionally an interpolation expression), a literal,
    # or a nested block comment. Interpolation can itself contain all three.
    stack = [{"kind": "code", "depth": 0, "delimiter": ""}]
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
                quote = frame.get("command_quote")
                if quote == "'" and body.startswith("\\'", i):
                    # A backslash inside single quotes leaves the apostrophe visible.
                    i += 1
                elif frame["escape"] and body[i] == "\\":
                    i += 2
                elif body.startswith(frame["end"], i):
                    i += len(frame["end"])
                    stack.pop()
                elif quote is not None and body[i] in "'\"":
                    if not quote or quote == body[i]:
                        frame["command_quote"] = "" if quote else body[i]
                    i += 1
                elif frame["interpolate"] == "julia" and quote != "'" and body.startswith("$(", i):
                    stack.append({"kind": "code", "depth": 1, "delimiter": "("})
                    i += 2
                elif frame["interpolate"] == "lean" and body.startswith("{{", i):
                    i += 2
                elif frame["interpolate"] == "lean" and body[i] == "{":
                    stack.append({"kind": "code", "depth": 1, "delimiter": "{"})
                    i += 1
                else:
                    i += 1
            elif body.startswith(opening, i):
                stack.append({"kind": "comment", "depth": 1})
                i += len(opening)
            elif body.startswith(line_comment, i):
                break
            elif body[i].isspace():
                i += 1
            else:
                # Only whitespace and comments may separate a prefix from its string.
                pending = frame.pop("lean_prefix", False)
                raw = _LEAN_RAW.match(body, i) if lexer == "lean" else None
                if frame["depth"] and body[i] in (frame["delimiter"], ")" if frame["delimiter"] == "(" else "}"):
                    frame["depth"] += 1 if body[i] == frame["delimiter"] else -1
                    i += 1
                    if not frame["depth"]:
                        stack.pop()
                elif raw:
                    stack.append({"kind": "literal", "end": '"' + raw.group(1), "escape": False, "interpolate": False})
                    i = raw.end()
                elif lexer == "lean" and body[i] == "«":
                    stack.append({"kind": "literal", "end": "»", "escape": False, "interpolate": False})
                    i += 1
                elif pending and body[i] == '"':
                    stack.append({"kind": "literal", "end": '"', "escape": True, "interpolate": "lean"})
                    i += 1
                elif lexer == "lean" and (body[i] == "_" or body[i].isalpha()):
                    # Consume suffix punctuation only as part of a name. A
                    # standalone ! leaves the next literal prefix visible.
                    start = i
                    i += 1
                    while i < len(body) and _identifier_continue(body[i], lexer):
                        i += 1
                    if body[start:i] in ("s!", "m!", "f!") and not (start and body[start - 1] == "."):
                        frame["lean_prefix"] = True
                elif body[i] == '"' or (lexer == "julia" and body[i] == "`"):
                    end = body[i]
                    if lexer == "julia" and body.startswith(end * 3, i):
                        end *= 3
                    interpolate = lexer == "julia" and not _julia_identifier_before(body, i)
                    stack.append({
                        "kind": "literal", "end": end, "escape": True,
                        "interpolate": "julia" if interpolate else False,
                    })
                    if interpolate and body[i] == "`":
                        stack[-1]["command_quote"] = ""
                    i += len(end)
                elif body[i] == "'":
                    previous = body[i - 1] if i else ""
                    identifier = lexer == "julia" and _identifier_continue(previous, lexer)
                    if lexer == "julia" and previous == "!":
                        identifier = _julia_identifier_before(body, i)
                    if identifier or (lexer == "julia" and previous in "`)]}'\"" and previous):
                        i += 1
                    else:
                        stack.append({"kind": "literal", "end": "'", "escape": True, "interpolate": False})
                        i += 1
                else:
                    i += 1
    terminal = "string_literal" if stack[-1]["kind"] == "code" and len(stack) > 1 else state()
    return states, terminal, False
