"""Conservative line states for JavaScript and TypeScript marker parsing.

The scanner is intentionally independent of grammar registration. JSX and
slash contexts that cannot be decided lexically are reported as ambiguous;
consumers must reject markers when the ambiguity flag is set. Unicode line
separators and HTML-like script comments are also treated conservatively.
"""

import re

# Keep non-ASCII identifier parts (including combining marks) and Unicode
# escapes together so a keyword suffix cannot change the slash context.
_WORD = re.compile(
    r"\d+(?:\.\d+)?|(?:[a-zA-Z0-9_$]|[^\x00-\x7f\s\ufeff]|\\u\{[\da-fA-F]+\})+"
)
_JSX_OPEN = re.compile(r"<(?:[a-zA-Z_$/>]|[^\x00-\x7f])")
# Contextual words may be identifiers, and void can end a TypeScript
# type assertion. A following slash could be division in either case.
_UNCERTAIN_WORDS = {"of", "yield", "await", "void"}
_EXPR_KEYWORDS = {
    "return", "throw", "case", "delete", "typeof", "instanceof",
    "in", "new", "else", "do", "default", "extends",
}


def _scan_js_ts(lines: list[str]) -> tuple[list[str], str, bool]:
    """Return the context at each physical line, final context and ambiguity.

    Interpolations remain string context even while scanning their expressions:
    marker-looking comments in a template cannot define an editable region.
    An unrecognized JSX-like opener quarantines the remainder of the file.
    """
    # Frames: code (brace depth, expression expected), template, quote,
    # block comment, regex (in character class), or unknown JSX.
    # expect is None when an expression may start here. In that case
    # quarantine spaced JSX, but never assume a slash opens a regex.
    stack: list[dict] = [{"kind": "code", "depth": 0, "expect": True}]
    states: list[str] = []
    ambiguous = False
    last_token_line = -1

    def public_state() -> str:
        if stack[-1]["kind"] == "comment":
            return "comment"
        if len(stack) > 1:
            return "string_literal"
        return "code"

    for index, line in enumerate(lines):
        states.append(public_state())
        body = line.removesuffix("\n").removesuffix("\r")
        # The caller's physical lines can contain JavaScript line terminators.
        # They affect comments, literals and escapes in different ways, so do
        # not trust any marker states in a file containing either separator.
        if "\u2028" in body or "\u2029" in body:
            ambiguous = True
        if index == 0 and body.startswith(("#!", "\ufeff#!")):
            continue
        i = 0
        while i < len(body):
            frame = stack[-1]
            kind = frame["kind"]
            char = body[i]
            if kind == "jsx":
                break
            if kind == "comment":
                if body.startswith("*/", i):
                    stack.pop()
                    i += 2
                else:
                    i += 1
                continue
            if kind in {"quote", "template", "regex"}:
                if char == "\\":
                    i += 2
                elif kind == "template" and body.startswith("${", i):
                    stack.append({"kind": "code", "depth": 1, "expect": True})
                    i += 2
                elif kind == "regex" and char == "[":
                    frame["class"] = True
                    i += 1
                elif kind == "regex" and char == "]":
                    frame["class"] = False
                    i += 1
                elif (kind == "template" and char == "`") or (
                    kind == "quote" and char == frame["quote"]
                ) or (kind == "regex" and char == "/" and not frame["class"]):
                    stack.pop()
                    i += 1
                    last_token_line = index
                    if kind == "regex":
                        stack[-1]["expect"] = False
                        while i < len(body) and body[i].isalpha():
                            i += 1
                else:
                    i += 1
                continue
            if char.isspace() or char == "\ufeff":
                i += 1
                continue
            elif body.startswith("//", i):
                break
            elif body.startswith("/*", i):
                stack.append({"kind": "comment"})
                i += 2
                continue

            # A line break, even inside a comment, may insert a semicolon
            # before JSX. Keep the slash context independent of this guess.
            after_break = last_token_line != index
            last_token_line = index

            # Whitespace and comments may separate a dot from its property.
            property_name = frame.pop("property", False)
            if body.startswith(("<!--", "-->"), i):
                # Their interpretation depends on script and line context.
                ambiguous = True
                stack.append({"kind": "jsx"})
                break
            elif char in "'\"`":
                frame["expect"] = False
                stack.append({"kind": "template"} if char == "`" else {"kind": "quote", "quote": char})
                i += 1
            elif body.startswith(("++", "--"), i):
                # A line break forbids postfix updates; uncertain preceding
                # context can also mean this update still needs an operand.
                if after_break or frame["expect"] is not False:
                    frame["expect"] = None
                i += 2
            elif body.startswith("=>", i):
                frame["expect"] = True
                i += 2
            elif body.startswith("...", i):
                frame["expect"] = True
                i += 3
            elif char == "/":
                if frame["expect"] is True:
                    stack.append({"kind": "regex", "class": False})
                else:
                    # Division versus a regex following a statement cannot in
                    # general be resolved from local token context alone.
                    ambiguous = True
                    frame["expect"] = True
                i += 1
            elif char == "<" and (
                _JSX_OPEN.match(body, i)
                or (
                    (after_break or frame["expect"] is not False)
                    and (i + 1 == len(body) or body[i + 1].isspace())
                )
            ):
                ambiguous = True
                stack.append({"kind": "jsx"})
                i += 1
            elif char in ".#":
                frame["property"] = True
                frame["expect"] = False
                i += 1
            elif char == "!":
                # A line break rules out a TypeScript postfix assertion.
                # The ! can start a new expression after a completed operand.
                if after_break and frame["expect"] is False:
                    frame["expect"] = None
                i += 1
            elif char == "{" and len(stack) > 1:
                frame["depth"] += 1
                frame["expect"] = True
                i += 1
            elif char == "}" and len(stack) > 1:
                frame["depth"] -= 1
                i += 1
                if frame["depth"] == 0:
                    stack.pop()
                else:
                    frame["expect"] = None
            elif char in ")}>":
                # A statement may follow a control header or block. A > may
                # close TypeScript type arguments or start a comparison RHS.
                frame["expect"] = None
                i += 1
            else:
                word = _WORD.match(body, i)
                if word:
                    if not property_name and word.group() in _UNCERTAIN_WORDS:
                        frame["expect"] = None
                    else:
                        frame["expect"] = not property_name and word.group() in _EXPR_KEYWORDS
                    i = word.end()
                else:
                    frame["expect"] = char != "]"
                    i += 1
        if line.endswith(("\r", "\n")):
            kind = stack[-1]["kind"]
            trailing_slashes = len(body) - len(body.rstrip("\\"))
            if kind == "regex" or (kind == "quote" and trailing_slashes % 2 == 0):
                ambiguous = True
    return states, public_state(), ambiguous
