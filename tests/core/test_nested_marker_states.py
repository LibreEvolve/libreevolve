import pytest

from libreevolve.core.nested_marker_states import _scan_nested_line_states
from libreevolve.core.text_edit_regions import split_text_lines


def scan(text, lexer):
    return _scan_nested_line_states(split_text_lines(text), lexer)


@pytest.mark.parametrize("newline", ["\n", "\r", "\r\n"])
@pytest.mark.parametrize(
    ("lexer", "opening", "closing", "marker"),
    [("julia", "#=", "=#", "#"), ("lean", "/-", "-/", "--")],
)
def test_nested_comments_and_marker_after_close(newline, lexer, opening, closing, marker):
    text = newline.join([opening, opening, closing, closing, f"{marker} EVOLVE-BLOCK-START", "x"])
    assert scan(text, lexer) == (
        ["code", "comment", "comment", "comment", "code", "code"], "code", False
    )


@pytest.mark.parametrize("newline", ["\n", "\r", "\r\n"])
@pytest.mark.parametrize(
    ("lexer", "text"),
    [
        ("julia", ['x = """#= \\" still string', '# EVOLVE-BLOCK-START', '=#"""', "x = 'a' # #=", "x = A'", '# EVOLVE-BLOCK-END']),
        ("lean", ['def x := " /- \\" still string', '-- EVOLVE-BLOCK-START', '-/"', "def x' := 'a' -- /-", '-- EVOLVE-BLOCK-END']),
    ],
)
def test_literals_and_line_comments(newline, lexer, text):
    states, final, ambiguous = scan(newline.join(text), lexer)
    assert states[1:3] == ["string_literal", "string_literal"]
    assert states[3:] == ["code"] * (len(text) - 3)
    assert (final, ambiguous) == ("code", False)


@pytest.mark.parametrize("newline", ["\n", "\r", "\r\n"])
@pytest.mark.parametrize("lexer,opener", [("julia", "#="), ("lean", "/-")])
def test_incomplete_contexts_are_visible(newline, lexer, opener):
    assert scan(f"{opener}{newline}nested {opener}", lexer) == (["code", "comment"], "comment", False)
    assert scan(f'"unfinished{newline}still unfinished', lexer) == (["code", "string_literal"], "string_literal", False)


def test_unknown_lexer_rejected():
    with pytest.raises(ValueError):
        scan("x", "other")


def test_lean_character_and_identifier_apostrophes():
    text = "'\"'\ndef name' := 1\n-- EVOLVE-BLOCK-START\n"
    assert scan(text, "lean") == (["code", "code", "code"], "code", False)


def test_julia_command_and_unfinished_character():
    assert scan('`#=\n# EVOLVE-BLOCK-START\n=#`\n', "julia") == (
        ["code", "string_literal", "string_literal"], "code", False
    )
    assert scan("x = '", "julia") == (["code"], "string_literal", False)


@pytest.mark.parametrize("hashes", ["#", "###"])
def test_lean_raw_string_requires_matching_hashes(hashes):
    text = f'def s := r{hashes}"a " b \\\n-- EVOLVE-BLOCK-START\nc"{hashes}\n-- EVOLVE-BLOCK-END'
    assert scan(text, "lean") == (
        ["code", "string_literal", "string_literal", "code"], "code", False
    )


def test_lean_unfinished_character_and_primed_identifier():
    assert scan("def name' := 'a'\n-- EVOLVE-BLOCK-START", "lean") == (
        ["code", "code"], "code", False
    )
    assert scan("def c : Char := 'a", "lean") == (["code"], "string_literal", False)


def test_julia_interpolation_has_independent_nested_states():
    text = 's = "$(join(xs, "#="))"\n# EVOLVE-BLOCK-START'
    assert scan(text, "julia") == (["code", "code"], "code", False)
    text = 's = "$(f( #= ) #= nested =# =#\n"$(g(\")\"))"))"\n# EVOLVE-BLOCK-START'
    assert scan(text, "julia") == (["code", "code", "code"], "code", False)


@pytest.mark.parametrize("name", ["A\u0302", "🍎", "x🍎", "€", "∑", "x′", "x₊", "👍🏽"])
def test_julia_identifier_before_adjoint(name):
    assert scan(f"B = {name}'\n# EVOLVE-BLOCK-START", "julia") == (
        ["code", "code"], "code", False
    )


@pytest.mark.parametrize('quote', ['"', '"""'])
def test_julia_raw_strings_do_not_interpolate(quote):
    text = f's = raw{quote}$(\n# EVOLVE-BLOCK-START\n){quote}\n# EVOLVE-BLOCK-END'
    assert scan(text, 'julia') == (
        ['code', 'string_literal', 'string_literal', 'code'], 'code', False
    )


def test_unfinished_interpolation_retains_enclosing_literal_at_eof():
    assert scan('s = "$(\nx', 'julia') == (
        ['code', 'code'], 'string_literal', False
    )
    assert scan('def s := s!"{\nx', 'lean') == (
        ['code', 'code'], 'string_literal', False
    )
    assert scan('s = "$( #= open', 'julia')[1] == 'comment'


def test_lean_interpolation_handles_nested_literals_comments_and_braces():
    text = 'def s := s!"{String.append "/-" "x"}"\n-- EVOLVE-BLOCK-START'
    assert scan(text, 'lean') == (['code', 'code'], 'code', False)
    text = 'def s := s!"{{literal}} {f {x := s!"{g \"/-\"}"} /- } -/\n x}"\n-- EVOLVE-BLOCK-END'
    assert scan(text, 'lean') == (['code', 'code', 'code'], 'code', False)


@pytest.mark.parametrize('lexer,text', [
    ('lean', "def check?' := true\n-- EVOLVE-BLOCK-START"),
    ('julia', "B = A!'\n# EVOLVE-BLOCK-START"),
])
def test_identifier_punctuation_before_apostrophe(lexer, text):
    assert scan(text, lexer) == (['code', 'code'], 'code', False)


@pytest.mark.parametrize("operand", ["A", "A[1, :]", "f!", "(A + B)"])
def test_julia_dotted_transpose_before_markers(operand):
    text = f"B = {operand}.'\n# EVOLVE-BLOCK-START\n# EVOLVE-BLOCK-END"
    assert scan(text, "julia") == (["code", "code", "code"], "code", False)


@pytest.mark.parametrize('lexer,text', [
    ('lean', "def c := +'a'\n-- EVOLVE-BLOCK-START"),
    ('julia', "c = x↦'a'\n# EVOLVE-BLOCK-START"),
    ('julia', "c = x×'a'\n# EVOLVE-BLOCK-START"),
    ('julia', "c = x..'#'\n# EVOLVE-BLOCK-START"),
    ('julia', "c = x.+'#'\n# EVOLVE-BLOCK-START"),
    ('julia', "c = !'a'\n# EVOLVE-BLOCK-START"),
])
def test_character_literal_after_operator(lexer, text):
    assert scan(text, lexer) == (['code', 'code'], 'code', False)
    assert scan(text.splitlines()[0][:-1], lexer)[1] == 'string_literal'


@pytest.mark.parametrize("literal", ['r"[$(]"', 'Pkg.pattern2"""[$(]"""', '🍎"[$(]"', 'custom`$(`'])
def test_julia_macro_literals_do_not_interpolate(literal):
    assert scan(f"rx = {literal}\n# EVOLVE-BLOCK-START", "julia") == (
        ["code", "code"], "code", False
    )


@pytest.mark.parametrize("prefix", ["m!", "f!"])
def test_lean_interpolation_hides_quoted_comment_delimiters(prefix):
    text = prefix + '"{"/-"}"\n-- EVOLVE-BLOCK-START'
    assert scan(text, "lean") == (["code", "code"], "code", False)


@pytest.mark.parametrize("name", ["«a/-b»", 'Ns.«a"b»', "«'a»"])
def test_lean_escaped_identifier(name):
    assert scan(f"def {name} := 1\n-- EVOLVE-BLOCK-START", "lean") == (
        ["code", "code"], "code", False
    )


def test_lean_multiline_escaped_identifier_in_interpolation():
    text = 's!"{«\n-- EVOLVE-BLOCK-START\n/-»}"\n-- EVOLVE-BLOCK-END'
    assert scan(text, "lean") == (
        ["code", "string_literal", "string_literal", "code"], "code", False
    )


@pytest.mark.parametrize("literal", ['!flag"$("', '!!flag!"""$("""', '!flag`$(`'])
def test_julia_negated_macro_literals_do_not_interpolate(literal):
    assert scan(f"ok = {literal}\n# EVOLVE-BLOCK-START", "julia") == (
        ["code", "code"], "code", False
    )


@pytest.mark.parametrize("command", ["mat`x`", "mat```x```", "`x`"])
def test_julia_adjoint_after_command(command):
    assert scan(f"B = {command}'\n# EVOLVE-BLOCK-START", "julia") == (
        ["code", "code"], "code", False
    )


def test_julia_repeated_negation_before_character():
    assert scan("c = !!'\"'\n# EVOLVE-BLOCK-START", "julia") == (
        ["code", "code"], "code", False
    )


@pytest.mark.parametrize("literal", [
    '!r#"a " /- b"#',
    '!s!"{"/-"}"',
    '!!m!"{"/-"}"',
    '!!f!"{"/-"}"',
])
def test_lean_negated_string_prefixes(literal):
    text = f"def b := {literal}.isEmpty\n-- EVOLVE-BLOCK-START"
    assert scan(text, "lean") == (["code", "code"], "code", False)


@pytest.mark.parametrize("expression", ['flag!r#"text"', 'flag!?s!"{"', "flag!!'"])
def test_lean_identifier_suffixes_do_not_start_literals(expression):
    text = f"{expression}\n-- EVOLVE-BLOCK-START"
    assert scan(text, "lean") == (["code", "code"], "code", False)


def test_lean_repeated_negation_before_character():
    text = "def b := !!'\"'.isWhitespace\n-- EVOLVE-BLOCK-START"
    assert scan(text, "lean") == (["code", "code"], "code", False)


@pytest.mark.parametrize("delimiter", ["`", "```"])
@pytest.mark.parametrize("command", ["echo '$('", "echo '\"$(\nx'", "echo 'a\\' '$('"])
def test_julia_single_quoted_command_text(delimiter, command):
    text = f"cmd = {delimiter}{command}{delimiter}\n# EVOLVE-BLOCK-START"
    states = ["code"] + ["string_literal"] * command.count("\n") + ["code"]
    assert scan(text, "julia") == (states, "code", False)


@pytest.mark.parametrize("command", [
    "echo '$(' $(\nx)",
    "echo \"'$(\nx)'\"",
    r"echo \'$(" + "\nx)",
])
def test_julia_command_interpolation_outside_single_quotes(command):
    text = f"cmd = `{command}`\n# EVOLVE-BLOCK-START"
    assert scan(text, "julia") == (["code", "code", "code"], "code", False)


@pytest.mark.parametrize("prefix", ["s!", "m!", "f!"])
@pytest.mark.parametrize("gap", [" ", "\n", " /- /- nested -/ -/ ", " -- comment\r\n  "])
def test_lean_interpolation_after_whitespace_and_comments(prefix, gap):
    text = 'def msg := ' + prefix + gap + '"{"/-"}"\n-- EVOLVE-BLOCK-START'
    assert scan(text, "lean") == (["code"] * (2 + gap.count("\n")), "code", False)


@pytest.mark.parametrize("expression", ["Ns.s! ", "«Ns».m!", "names! ", "s! + ", "m! value ", "f! ("])
def test_lean_only_immediately_preceding_token_enables_interpolation(expression):
    text = expression + '"{"\n-- EVOLVE-BLOCK-START'
    assert scan(text, "lean") == (["code", "code"], "code", False)


@pytest.mark.parametrize("prefix", [
    "throwError", "throwError /- why -/", "dbg_trace", "trace[Elab.step]",
    "throwErrorAt ref", "throwErrorAt (mkRef stx)",
    "throwErrorAt Ns.«ref»", "throwErrorAt «Ns».ref",
    "throwNamedErrorAt Ns.«a./-».ref «lean».«bad»",
    "throwNamedError lean.bad", "throwNamedErrorAt stx lean.bad",
    "logNamedError lean.bad", "logNamedErrorAt stx lean.bad",
    "logNamedWarning lean.bad", "logNamedWarningAt stx lean.bad",
])
def test_lean_interpolated_messages(prefix):
    text = prefix + ' "bad {String.append "/-" "x"}"\n-- EVOLVE-BLOCK-START'
    assert scan(text, "lean") == (["code", "code"], "code", False)


@pytest.mark.parametrize("prefix", [
    "IO.println", "logInfo", "Ns.throwError", "mythrowError", "throwError value",
    "throwError (", "trace", "throwErrorAt ref value",
])
def test_lean_ordinary_arguments_keep_literal_braces(prefix):
    assert scan(prefix + ' "{"\n-- EVOLVE-BLOCK-START', "lean") == (
        ["code", "code"], "code", False
    )


@pytest.mark.parametrize("suffix", ["\u0302", "′", "₁", "²", "ᵃ", "₊", "₁\u0302′"])
def test_julia_operator_suffix_before_character(suffix):
    text = f"""y = x+{suffix}'"'\n# EVOLVE-BLOCK-START"""
    assert scan(text, "julia") == (["code", "code"], "code", False)
    assert scan(f"y = A{suffix}'\n# EVOLVE-BLOCK-START", "julia") == (
        ["code", "code"], "code", False
    )


def test_julia_operator_suffix_does_not_create_string_macro():
    text = 'y = x+ᵃ"$(f("#="))"\n# EVOLVE-BLOCK-START'
    assert scan(text, "julia") == (["code", "code"], "code", False)


def test_lean_escaped_message_reference():
    text = 'throwErrorAt «ref» "bad {"/-"}"\n-- EVOLVE-BLOCK-START'
    assert scan(text, "lean") == (["code", "code"], "code", False)


def test_lean_multiline_dotted_message_reference():
    text = 'throwErrorAt Ns.«a\n/-».ref "bad {"/-"}"\n-- EVOLVE-BLOCK-START'
    assert scan(text, "lean") == (
        ["code", "string_literal", "code"], "code", False
    )
