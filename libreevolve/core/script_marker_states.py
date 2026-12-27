"""Conservative line states for JavaScript and TypeScript marker parsing.

The scanner is intentionally independent of grammar registration. JSX and
slash contexts that cannot be decided lexically are reported as ambiguous;
consumers must reject markers when the ambiguity flag is set. Unicode line
separators and HTML-like script comments are also treated conservatively.
"""

import re

_WORD = re.compile(r"[A-Za-z_$][\w$]*|\d+(?:\.\d+)?")
_EXPR_KEYWORDS = {
    "return", "throw", "case", "delete", "void", "typeof", "instanceof",
    "in", "of", "new", "yield", "await", "else", "do",
}


def _scan_js_ts(lines: list[str]) -> tuple[list[str], str, bool]:
    """Return the context at each physical line, final context and ambiguity.

    Interpolations remain string context even while scanning their expressions:
    marker-looking comments in a template cannot define an editable region.
    An unrecognized JSX-like opener quarantines the remainder of the file.
    """
    # Frames: code (brace depth, expression expected), template, quote,
    # block comment, regex (in character class), or unknown JSX.
    stack: list[dict] = [{"kind": "code", "depth": 0, "expect": True}]
    states: list[str] = []
    ambiguous = False

    def public_state() -> str:
        if stack[-1]["kind"] == "comment":
            return "comment"
        if len(stack) > 1:
            return "string_literal"
        return "code"

    for line in lines:
        states.append(public_state())
        body = line.removesuffix("\n").removesuffix("\r")
        # The caller's physical lines can contain JavaScript line terminators.
        # They affect comments, literals and escapes in different ways, so do
        # not trust any marker states in a file containing either separator.
        if "\u2028" in body or "\u2029" in body:
            ambiguous = True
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
                    if kind == "regex":
                        while i < len(body) and body[i].isalpha():
                            i += 1
                else:
                    i += 1
                continue
            if char.isspace():
                i += 1
            elif body.startswith("//", i):
                break
            elif body.startswith("/*", i):
                stack.append({"kind": "comment"})
                i += 2
            elif body.startswith(("<!--", "-->"), i):
                # Their interpretation depends on script and line context.
                ambiguous = True
                stack.append({"kind": "jsx"})
                break
            elif char in "'\"`":
                frame["expect"] = False
                stack.append({"kind": "template"} if char == "`" else {"kind": "quote", "quote": char})
                i += 1
            elif body.startswith(("++", "--"), i):
                # Prefix/postfix interpretation depends on the preceding token.
                frame["expect"] = False
                i += 2
            elif char == "/":
                if frame["expect"]:
                    stack.append({"kind": "regex", "class": False})
                else:
                    # Division versus a regex following a statement cannot in
                    # general be resolved from local token context alone.
                    ambiguous = True
                    frame["expect"] = True
                i += 1
            elif char == "<" and i + 1 < len(body) and (
                body[i + 1].isalpha() or body[i + 1] in "/>"
            ):
                ambiguous = True
                stack.append({"kind": "jsx"})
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
                    frame["expect"] = False
            else:
                word = _WORD.match(body, i)
                if word:
                    frame["expect"] = word.group() in _EXPR_KEYWORDS
                    i = word.end()
                else:
                    frame["expect"] = char not in ")]}."
                    i += 1
        if line.endswith(("\r", "\n")):
            kind = stack[-1]["kind"]
            trailing_slashes = len(body) - len(body.rstrip("\\"))
            if kind == "regex" or (kind == "quote" and trailing_slashes % 2 == 0):
                ambiguous = True
    return states, public_state(), ambiguous
