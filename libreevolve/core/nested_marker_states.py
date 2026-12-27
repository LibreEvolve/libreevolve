"""Line-start lexical states for Julia and Lean nested comments.

The result has the same shape as text_edit_regions._scan_line_states. This
module is independent of suffix registration and can be wired into the edit
region parser when those language grammars are added.
"""

import re
import unicodedata

_CLOSING = {"(": ")", "{": "}", "[": "]"}
_LEAN_RAW = re.compile(r'r(#+)"')

# Number of arguments before Lean's interpolatedStr(term) parser runs.
_LEAN_MESSAGES = {
    "s!": 0, "m!": 0, "f!": 0, "throwError": 0, "dbg_trace": 0,
    "throwErrorAt": 1, "throwNamedError": 1, "throwNamedErrorAt": 2,
    "logNamedError": 1, "logNamedErrorAt": 2,
    "logNamedWarning": 1, "logNamedWarningAt": 2,
}

# Julia's jl_op_suffix_char includes marks plus these primes and scripts.
_JULIA_OPERATOR_SUFFIXES = (
    "′″‴‵‶‷⁗₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎²³¹ʰʲʳʷʸˡˢˣ˱˲ᴬᴮᴰᴱᴳᴴᴵᴶᴷᴸᴹᴺᴼᴾᴿᵀᵁᵂ"
    "ᵃᵅᵇᵈᵉᵋᵍᵏᵐᵒᵖᵗᵘᵛᵝᵞᵟᵠᵡᶲᵢᵣᵤᵥᵦᵧᵨᵩᵪᶜᶠᶥᶦᶫᶰᶸᶻᶿ⁰ⁱ⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿ"
    "ₐₑₒₓₔₕₖₗₘₙₚₛₜ₝₞₟ⱼⱽꜛꜜꜝ𝿐"
)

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


def _julia_operand_end(body: str, end: int) -> int:
    # A suffix can belong to an operator (x+̂) or a name (Â). Some
    # superscripts can also start names when there is no adjacent operator.
    base = end
    while base and (
        body[base - 1] in _JULIA_OPERATOR_SUFFIXES
        or unicodedata.category(body[base - 1]).startswith("M")
    ):
        base -= 1
    if base and body[base - 1] not in "([{,;=" and not body[base - 1].isspace():
        return base
    return end


def _julia_identifier_before(body: str, end: int) -> bool:
    # Stop at the first valid start so unary ! stays outside the name,
    # while trailing ! and other identifier suffixes remain attached.
    end = _julia_operand_end(body, end)
    while end and _identifier_continue(body[end - 1], "julia"):
        end -= 1
        if _julia_identifier_start(body[end]):
            return True
    return False


def _julia_postfix_apostrophe(body: str, i: int) -> bool:
    # Both ' and .' need an adjacent operand. After .. a character can start.
    if i and body[i - 1] == ".":
        i -= 1
    end = _julia_operand_end(body, i)
    if not end:
        return False
    previous = body[end - 1]
    if previous == "!":
        return _julia_identifier_before(body, i)
    return _identifier_continue(previous, "julia") or previous in "`)]}'\""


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

    def finish_component(body: str, i: int, pending: int) -> int:
        # A dotted name counts once, even when it mixes both kinds of component.
        while i + 1 < len(body) and body[i] == ".":
            if not _identifier_continue(body[i + 1], "lean"):
                break
            i += 2
            while i < len(body) and _identifier_continue(body[i], "lean"):
                i += 1
        if body.startswith(".«", i):
            # Let the literal scanner handle even multiline escaped components.
            stack[-1]["lean_args"] = pending
            return i + 1
        stack[-1]["lean_args"] = pending - 1
        return i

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
                    if frame.get("lean_args"):
                        i = finish_component(body, i, frame["lean_args"])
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
                # Whitespace and comments leave pending message arguments intact.
                pending = frame.pop("lean_args", None)
                raw = _LEAN_RAW.match(body, i) if lexer == "lean" else None
                if pending and body[i] in _CLOSING:
                    # Scan grouped references and trace categories independently.
                    frame["lean_args"] = pending - 1
                    stack.append({"kind": "code", "depth": 1, "delimiter": body[i]})
                    i += 1
                elif frame["depth"] and body[i] in (
                    frame["delimiter"], _CLOSING[frame["delimiter"]]
                ):
                    frame["depth"] += 1 if body[i] == frame["delimiter"] else -1
                    i += 1
                    if not frame["depth"]:
                        stack.pop()
                elif raw:
                    stack.append({"kind": "literal", "end": '"' + raw.group(1), "escape": False, "interpolate": False})
                    i = raw.end()
                elif lexer == "lean" and body[i] == "«":
                    stack.append({
                        "kind": "literal", "end": "»", "escape": False,
                        "interpolate": False, "lean_args": pending,
                    })
                    i += 1
                elif pending == 0 and body[i] == '"':
                    stack.append({"kind": "literal", "end": '"', "escape": True, "interpolate": "lean"})
                    i += 1
                elif lexer == "lean" and (body[i] == "_" or body[i].isalpha()):
                    # Consume suffix punctuation only as part of a name. A
                    # standalone ! leaves the next literal prefix visible.
                    start = i
                    i += 1
                    while i < len(body) and _identifier_continue(body[i], lexer):
                        i += 1
                    name = body[start:i]
                    if pending:
                        i = finish_component(body, i, pending)
                    elif not start or body[start - 1] != ".":
                        if name in _LEAN_MESSAGES:
                            frame["lean_args"] = _LEAN_MESSAGES[name]
                        elif name == "trace" and body.startswith("[", i):
                            frame["lean_args"] = 1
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
                    if lexer != "julia" or not _julia_postfix_apostrophe(body, i):
                        stack.append({"kind": "literal", "end": "'", "escape": True, "interpolate": False})
                    i += 1
                else:
                    i += 1
    in_literal = any(frame["kind"] == "literal" for frame in stack)
    terminal = "string_literal" if state() == "code" and in_literal else state()
    return states, terminal, False
