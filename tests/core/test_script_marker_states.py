import pytest

from libreevolve.core.script_marker_states import _scan_js_ts
from libreevolve.core.text_edit_regions import split_text_lines


def scan(text):
    return _scan_js_ts(split_text_lines(text))


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_nested_templates_and_comments(newline):
    text = newline.join([
        'const x = `outer ${ {a: `inner ${"}"} \\` text`}.a',
        '/* comment',
        '// EVOLVE-BLOCK-START',
        '*/ + /[}]/.test("}")',
        '} tail`;',
        '// EVOLVE-BLOCK-START',
    ])
    states, final, ambiguous = scan(text)
    assert states == ["code", "string_literal", "comment", "comment", "string_literal", "code"]
    assert final == "code"
    assert not ambiguous


def test_escaped_strings_and_backticks():
    states, final, ambiguous = scan('const x = `a \\`\n// EVOLVE-BLOCK-START\nend`;\n"a\\\ncontinued";\n// ok\n')
    assert states == ["code", "string_literal", "string_literal", "code", "string_literal", "code"]
    assert final == "code"
    assert not ambiguous


@pytest.mark.parametrize("text,final", [
    ('/* open\n// marker\n', 'comment'),
    ('`open ${ {x: 1}\n// marker\n', 'string_literal'),
    ('"open\n// marker\n', 'string_literal'),
    ('const x = /unterminated[}\n// marker\n', 'string_literal'),
])
def test_unterminated_constructs_do_not_expose_lines(text, final):
    states, end, _ = scan(text)
    assert states[1] != 'code'
    assert end == final


def test_regular_expression_in_interpolation_cannot_close_it():
    states, final, ambiguous = scan('`${ /[}]/.test("x") ? /\\}/ : /x/\n// marker\n}`\n// actual\n')
    assert states == ['code', 'string_literal', 'string_literal', 'code']
    assert final == 'code'
    assert not ambiguous


def test_jsx_text_fails_closed():
    states, final, ambiguous = scan('const x = <div>\n// EVOLVE-BLOCK-START\n</div>;\n// marker\n')
    assert ambiguous
    assert all(state != 'code' for state in states[1:])
    assert final != 'code'


def test_division_is_conservatively_ambiguous():
    states, final, ambiguous = scan('const x = a / b;\n// marker\n')
    assert states == ['code', 'code']
    assert final == 'code'
    assert ambiguous


def test_normal_code_and_comments():
    assert scan('// comment\n/* inline */ const x = "ok";\n// marker\n') == (
        ['code', 'code', 'code'], 'code', False
    )


@pytest.mark.parametrize('text', [
    'const x = /unterminated\n/;\n// marker\n',
    'const x = "unterminated\n";\n// marker\n',
])
def test_invalid_multiline_literals_remain_ambiguous(text):
    _, _, ambiguous = scan(text)
    assert ambiguous


@pytest.mark.parametrize('separator', ['\u2028', '\u2029'])
def test_unicode_line_terminator_after_line_comment(separator):
    text = '// note' + separator + 'const t = `\n// START\n// END\n`; // `\n'
    states, final, ambiguous = scan(text)
    assert states[1:3] == ['string_literal', 'string_literal'] or ambiguous
    assert final == 'code'


@pytest.mark.parametrize('comment', ['<!-- `', '--> `'])
def test_html_line_comments_cannot_expose_template_markers(comment):
    text = comment + '\nconst t = `\n// START\n// END\n`; // `\n'
    states, _, ambiguous = scan(text)
    assert ambiguous or states[2:4] == ['string_literal', 'string_literal']


@pytest.mark.parametrize('separator', ['\u2028', '\u2029'])
@pytest.mark.parametrize('prefix', ['"a', '/a', '`a', '/* a'])
def test_unicode_line_terminators_are_ambiguous_in_other_contexts(separator, prefix):
    _, _, ambiguous = scan(prefix + separator + 'b\n// marker\n')
    assert ambiguous


def test_html_comment_tokens_inside_strings_and_comments_are_not_quarantined():
    assert scan('const s = "<!-- -->"; /* <!-- --> */\n// marker\n') == (
        ['code', 'code'], 'code', False
    )


@pytest.mark.parametrize('operand', [
    'obj.return', 'obj.default', 'obj.extends', 'obj?.throw', 'obj. /* note */\n defaultValue.delete',
    'obj. /* note */\n in', 'this.#return', 'of', 'yield', 'await',
    '/a/', '/[a/]/gi', 'π', 'e\u0301', r'\u{61}return', 'value!',
])
def test_division_cannot_swallow_template_opener(operand):
    text = f'const x = {operand} / `a/b\n// EVOLVE-BLOCK-START\n// EVOLVE-BLOCK-END\n`; // `'
    states, final, ambiguous = scan(text)
    assert states[-3:-1] == ['string_literal', 'string_literal']
    assert final == 'code'
    assert ambiguous


def test_return_still_allows_a_regex():
    assert scan('function f() { return /[`]/g; }\n// marker') == (
        ['code', 'code'], 'code', False
    )


@pytest.mark.parametrize('newline', ['\n', '\r\n', '\r'])
def test_hashbang_cannot_open_a_template(newline):
    text = newline.join([
        '#!/bin/node `', 'const t = `', '// EVOLVE-BLOCK-START',
        '// EVOLVE-BLOCK-END', '`; // `',
    ])
    assert scan(text) == (
        ['code', 'code', 'string_literal', 'string_literal', 'string_literal'],
        'code', False,
    )


@pytest.mark.parametrize('name', ['_Box', '$Box', 'ⅣBox', ' _Box'])
def test_jsx_opener_quarantines_text_even_when_closing_tag_is_hidden(name):
    text = f'const x = <{name}>\n// EVOLVE-BLOCK-START\n// EVOLVE-BLOCK-END\n// </{name}>;'
    states, final, ambiguous = scan(text)
    assert ambiguous
    assert all(state != 'code' for state in states[1:])
    assert final != 'code'


@pytest.mark.parametrize('prefix', [
    'export default', 'export default /* note */\n', 'const x = await',
    'yield // note\n', 'for (const x of', 'if (ready)', 'if (ready) {}',
    'f(...', 'x >', 'class C extends',
])
def test_spaced_jsx_after_expression_prefix(prefix):
    text = f'{prefix} < Box>\n// EVOLVE-BLOCK-START\n// EVOLVE-BLOCK-END\n// </Box>;'
    states, final, ambiguous = scan(text)
    assert ambiguous
    assert states[-3:-1] == ['string_literal', 'string_literal']
    assert final != 'code'


@pytest.mark.parametrize('operand', [
    '1 as Box< number>', '1 as Box< Box< number>>', 'fn< number>!',
    'value as any | void',
])
@pytest.mark.parametrize('gap', ['', ' ', ' /* note */\n', ' // note\r\n'])
def test_division_after_types_preserves_tagged_template(operand, gap):
    text = f'const x = {operand}{gap}/ num`a/b\n// EVOLVE-BLOCK-START\n// EVOLVE-BLOCK-END\n`; // `'
    states, final, ambiguous = scan(text)
    assert ambiguous
    assert states[-3:-1] == ['string_literal', 'string_literal']
    assert final == 'code'


@pytest.mark.parametrize('prefix', ['export default', 'const f = () =>'])
def test_regex_after_expression_prefix(prefix):
    assert scan(f'{prefix} /[`]/;\n// marker') == (['code', 'code'], 'code', False)


@pytest.mark.parametrize('newline', ['\n', '\r\n', '\r'])
@pytest.mark.parametrize('prefix', [
    'let x\n!', 'let x /* note\n */ !!',
    'let x\n', 'debugger\n', 'let x // note\n  /* more */ ',
    'debugger /* note\n */ ', 'let x\n\n// note\n',
])
def test_spaced_jsx_after_automatic_semicolon_insertion(prefix, newline):
    text = f'{prefix}< Box>\n// EVOLVE-BLOCK-START\n// EVOLVE-BLOCK-END\n// </Box>;'
    states, final, ambiguous = scan(text.replace('\n', newline))
    assert ambiguous
    assert states[-3:-1] == ['string_literal', 'string_literal']
    assert final != 'code'


@pytest.mark.parametrize('operand', ['value!', 'value /* note */', '`a\nb`', '"a\\\nb"'])
def test_spaced_comparison_after_operand_on_same_line(operand):
    states, final, ambiguous = scan(f'const ok =\n{operand} < limit;\n// marker')
    assert states[-1] == final == 'code'
    assert not ambiguous


@pytest.mark.parametrize('operator', ['++', '--'])
@pytest.mark.parametrize('prefix', ['', 'const x = ', 'value\n', 'if (ready) '])
def test_prefix_update_quarantines_spaced_jsx(operator, prefix):
    text = f'{prefix}{operator}< Box>\n// EVOLVE-BLOCK-START\ntext\n// EVOLVE-BLOCK-END\n// </Box>.props.count;'
    states, final, ambiguous = scan(text)
    assert ambiguous
    assert states[-4:-1] == ['string_literal'] * 3
    assert final == 'string_literal'


@pytest.mark.parametrize('operator', ['++', '--'])
def test_postfix_update_keeps_same_line_comparison(operator):
    assert scan(f'value{operator} < limit;\n// marker') == (['code', 'code'], 'code', False)


@pytest.mark.parametrize('operator', ['++', '--'])
def test_prefix_update_does_not_assume_slash_is_regex(operator):
    _, _, ambiguous = scan(f'{operator}/x/;\n// marker')
    assert ambiguous
