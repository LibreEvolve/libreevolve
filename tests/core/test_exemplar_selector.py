from dataclasses import replace
from pathlib import Path
from textwrap import indent

import numpy as np
import pytest

from libreevolve.core.exemplar_selector import HistoricalRecord, select_exemplars
from libreevolve.core.prompt import DEFAULT_TEMPLATE, PromptSampler
from libreevolve.core.prompt_guards import MAX_EXAMPLE_CHARS, ExampleCopyGuard, HoldoutLeakGuard
from libreevolve.population.program import Program
from libreevolve.problems.loader import Problem


def code(name, value):
    return f'# EVOLVE-BLOCK-START {name}\nx = {value}\n# EVOLVE-BLOCK-END\n'


def record(id, score, text, parent_id=None, **kwargs):
    options = {'is_valid': True, 'partition': 'training', 'score_key': 'fitness'}
    options.update(kwargs)
    return HistoricalRecord(id, parent_id, {'main.py': text}, score, **options)


def choose(records, current=None, budget=10000, guard=None, counter=len):
    return select_exemplars(current or {'main.py': code('target', 0)}, records,
                            token_allowance=budget, count_tokens=counter,
                            holdout_guard=guard or HoldoutLeakGuard())


def test_relevance_gain_ties_and_dedup_are_deterministic():
    records = [record('p', 0, code('target', 0)),
               record('z', 2, code('target', 2), 'p'),
               record('a', 2, code('target', 2), 'p'),
               record('b', 1, code('target', 1), 'p'),
               record('q', 0, code('other', 0)),
               record('c', 100, code('other', 3), 'q')]
    result = choose(records)
    assert [x.child_id for x in result] == ['a', 'b', 'c']
    assert result == choose(list(reversed(records)))
    assert result[0].overlap == 1
    assert result[0].gain == 2
    assert ExampleCopyGuard(mode='reject', examples=result[0].copy_examples).check(
        {}, {'main.py': code('target', 2)})['action'] == 'rejected'


def test_only_valid_comparable_training_pairs_with_recoverable_edits():
    p = record('p', 1, code('target', 0))
    candidates = [record('good', 2, code('target', 1), 'p'),
                  record('missing', 5, code('target', 2), 'absent'),
                  record('same', 1, code('target', 3), 'p'),
                  record('unchanged', 3, p.files['main.py'], 'p'),
                  record('invalid', 4, code('target', 4), 'p', is_valid=False),
                  record('heldout', 4, code('target', 5), 'p', partition='held_out'),
                  record('other_score', 4, code('target', 6), 'p', score_key='other'),
                  record('nan', float('nan'), code('target', 7), 'p'),
                  record('no_score', None, code('target', 8), 'p')]
    assert [e.child_id for e in choose([p, *candidates])] == ['good']
    assert choose([replace(p, is_valid=False), *candidates]) == ()
    assert choose([replace(p, partition='held_out'), *candidates]) == ()


def test_unsigned_scores_cannot_wrap_in_gain_or_ranking():
    # Keep adjacent integers distinguishable even above float precision.
    high = 2**64 - 2
    records = [record('p', np.uint64(5), code('target', 0)),
               record('worse', np.uint64(4), code('target', 1), 'p'),
               record('better', np.uint64(8), code('target', 2), 'p'),
               record('q', np.uint64(high), code('target', 3)),
               record('close', np.uint64(high + 1), code('target', 4), 'q')]
    selected = choose(records)
    assert [(e.child_id, e.gain) for e in selected] == [('better', 3), ('close', 1)]
    assert all(type(e.gain) in (int, float) for e in selected)


@pytest.mark.parametrize('low, high', [
    (float(2**53), 2**53 + 1),
    (2**53 + 3, float(2**53 + 4)),
])
def test_mixed_scores_keep_unit_gain_at_float_precision_boundary(low, high):
    records = [record('p', low, code('target', 0)),
               record('better', high, code('target', 1), 'p'),
               record('worse', low, code('target', 2), 'better')]
    assert [(e.child_id, e.gain) for e in choose(records)] == [('better', 1)]


def test_mixed_scores_rank_by_gain_before_rounding():
    records = [record('p', 0.5, code('target', 0)),
               record('a', 2**54 + 1, code('target', 1), 'p'),
               record('z', 2**54 + 2, code('target', 2), 'p')]
    assert [e.child_id for e in choose(records)] == ['z', 'a']


@pytest.mark.parametrize('low, high', [
    pytest.param(0, 10**400, id='child'),
    pytest.param(-10**400, 0, id='parent'),
    pytest.param(-10**308, 10**308, id='gain'),
    pytest.param(-1e308, 10**308, id='mixed_gain'),
])
def test_unrepresentable_score_or_gain_skips_only_its_pair(low, high):
    records = [record('p', low, code('target', 0)),
               record('overflow', high, code('target', 1), 'p'),
               record('q', 1, code('target', 2)),
               record('good', 2, code('target', 3), 'q')]
    assert [e.child_id for e in choose(records)] == ['good']


def test_guard_blocks_material_and_oversized_examples_are_skipped():
    p = record('p', 0, code('target', 0))
    bad = record('bad', 100, code('target', 'secret_label'), 'p')
    huge = record('huge', 50, code('target', '1' * 1000), 'p')
    good = record('good', 1, code('target', 1), 'p')
    guard = HoldoutLeakGuard.from_partition(None, ['secret_label'])
    selected = choose([p, bad, huge, good], budget=500, guard=guard)
    assert [e.child_id for e in selected] == ['good']
    assert len(selected[0].text) <= 500
    assert choose([p, good], budget=0) == ()


def test_budget_counts_complete_combination_and_counter_failures():
    p = record('p', 0, code('target', 0))
    children = [record(str(i), i, code('target', i), 'p') for i in range(1, 5)]
    one = choose([p, *children])[0]
    assert len(choose([p, *children], budget=len(one.text))) == 1
    assert len(choose([p, *children])) == 3
    with pytest.raises(ValueError):
        choose([p, *children], counter=lambda _: -1)


def test_duplicate_id_is_ambiguous_and_unnamed_blocks_do_not_match():
    p = record('p', 0, '# EVOLVE-BLOCK-START\nx = 0\n# EVOLVE-BLOCK-END\n')
    c = record('c', 1, p.files['main.py'].replace('0', '1'), 'p')
    assert choose([p, replace(p, score=2), c]) == ()
    result = choose([p, c], current=p.files)
    assert len(result) == 1 and result[0].overlap == 0


def test_multifile_edits_are_complete_and_guarded():
    p = record('p', 0, code('target', 0))
    p = replace(p, files={**p.files, 'removed.py': 'old = 1\n'})
    c = replace(record('c', 1, code('target', 1), 'p'),
                files={'main.py': code('target', 1), 'added.py': 'new = 1\n'})
    selected = choose([p, c])[0]
    assert 'removed.py' in selected.text and 'added.py' in selected.text
    assert len(selected.copy_examples) == 6
    guard = HoldoutLeakGuard.from_partition(None, ['old = 1'])
    assert choose([p, c], guard=guard) == ()


def test_budget_uses_combined_counter_and_does_not_mutate_input():
    p = record('p', 0, code('target', 0))
    a = record('a', 2, code('target', 2), 'p')
    b = record('b', 1, code('target', 1), 'p')
    records = [p, a, b]
    snapshot = list(records)
    # A counter may account for separators and other non-additive effects.
    result = choose(records, budget=1, counter=lambda text: 2 if '\n' in text else 1)
    assert len(result) == 1
    assert records == snapshot and p.files == {'main.py': code('target', 0)}


def test_selected_exemplars_reach_prompt_and_copy_guard_as_ranked_context():
    parent_text = code('target', 0) + code('other', 0)
    parent = record('parent', 0, parent_text)
    first = record('first', 2, code('target', 1) + code('other', 0), 'parent')
    second = record('second', 1, code('target', 2) + code('other', 0), 'parent')
    unrelated = record(
        'unrelated', 20,
        code('target', 0) + code('other', ' + '.join(['3'] * 45)), 'parent'
    )
    excluded = record(
        'excluded', 30, code('target', 'HIDDEN_LABEL_92') + code('other', 0), 'parent'
    )
    guard = HoldoutLeakGuard.from_partition(None, ['HIDDEN_LABEL_92'])
    history = [parent, first, second, unrelated, excluded]
    selected = select_exemplars(
        {'main.py': code('target', 0)}, history,
        token_allowance=10_000, count_tokens=len, holdout_guard=guard,
    )
    assert [item.child_id for item in selected] == ['first', 'second', 'unrelated']
    two_records = '\n'.join(item.text for item in selected[:2])
    exact = select_exemplars(
        {'main.py': code('target', 0)}, history,
        token_allowance=len(two_records), count_tokens=len, holdout_guard=guard,
    )
    assert [item.child_id for item in exact] == ['first', 'second']
    assert '\n'.join(item.text for item in exact) == two_records

    sampler = PromptSampler(holdout_guard=guard)
    problem = Problem(
        name='exemplar-handoff', task_description='Improve the target block.',
        metrics=[{'name': 'score', 'primary': True, 'bounds': [0.0, 1.0]}],
        primary_metric='score', primary_bounds=(0.0, 1.0),
        validate_path=Path('validate.py'), initial_programs=[code('target', 0)],
        problem_dir=Path('.'),
    )
    program = Program(id='current', code=code('target', 0), fitness=0.0)
    prompt = sampler.build(program, [], problem, two_records, template=DEFAULT_TEMPLATE)
    for exemplar in exact:
        assert prompt.count(exemplar.text) == 1
    assert prompt.index(exact[0].text) < prompt.index(exact[1].text)
    assert 'unrelated' not in prompt
    assert 'HIDDEN_LABEL_92' not in prompt
    assert all(item.child_id != 'excluded' for item in exact)

    below = select_exemplars(
        {'main.py': code('target', 0)}, history,
        token_allowance=len(two_records) - 1, count_tokens=len, holdout_guard=guard,
    )
    assert [item.child_id for item in below] == ['first']
    below_prompt = sampler.build(
        program, [], problem, below[0].text, template=DEFAULT_TEMPLATE,
    )
    assert below_prompt.count(below[0].text) == 1
    assert exact[1].text not in below_prompt
    assert next(item.text for item in selected if item.child_id == 'unrelated') not in below_prompt

    copy_guard = ExampleCopyGuard(
        mode='reject', examples=(*ExampleCopyGuard(mode='reject').examples,
                                 *(example for item in exact for example in item.copy_examples)),
    )
    copied_second = {'main.py': code('target', 2)}
    independent = {'main.py': code('target', 99)}
    assert copy_guard.check(program.files, copied_second)['action'] == 'rejected'
    assert copy_guard.check(program.files, independent) is None


def test_parent_id_and_guard_scan_limits_are_fail_closed():
    p = record('label_parent', 0, code('target', 0))
    c = record('c', 1, code('target', 1), 'label_parent')
    guard = HoldoutLeakGuard.from_partition(None, ['label_parent'])
    assert choose([p, c], guard=guard) == ()
    huge = replace(c, files={'main.py': 'x' * 2_000_001})
    assert choose([p, huge]) == ()


def test_deeply_nested_example_is_skipped_without_losing_other_edits():
    p = record('p', 0, code('target', 0))
    deep = record('deep', 2, code('target', ' + '.join(['1'] * 500)), 'p')
    good = record('good', 1, code('target', 1), 'p')
    assert [example.child_id for example in choose([p, deep, good])] == ['good']


def test_guard_detects_changed_function_in_different_surroundings():
    before = 'import math\n# EVOLVE-BLOCK-START target\ndef calc(x):\n    return x + 1\n# EVOLVE-BLOCK-END\n'
    after = before.replace('x + 1', 'x * 7')
    selected = choose([record('p', 0, before), record('c', 1, after, 'p')])[0]
    guard = ExampleCopyGuard(mode='reject', examples=selected.copy_examples)
    candidate = 'import random\n\ndef calc(x):\n    return x * 7\n\ny = 42\n'
    assert guard.check({}, {'other.py': candidate})['action'] == 'rejected'
    renamed = 'import random\n\ndef other(y):\n    return y * 7\n\ny = 42\n'
    assert guard.check({}, {'other.py': renamed})['action'] == 'rejected'
    assert guard.check({'other.py': candidate}, {'other.py': candidate}) is None


def test_guard_detects_changed_non_python_region_and_respects_capacity():
    p = replace(record('p', 0, ''), files={'a.txt': 'header\nold unique text\nfooter\n'})
    c = replace(record('c', 1, '', 'p'), files={'a.txt': 'header\nnew unique text\nfooter\n'})
    example = choose([p, c])[0]
    guard = ExampleCopyGuard(mode='reject', examples=example.copy_examples)
    assert guard.check({}, {'other.txt': 'different\nnew unique text\nend\n'})['action'] == 'rejected'
    # Every required fingerprint must fit: do not select a partially guarded edit.
    many_before = {f'{i}.txt': f'header\nold unique {i}\nfooter\n' for i in range(17)}
    many_after = {f'{i}.txt': f'header\nnew unique {i}\nfooter\n' for i in range(17)}
    assert choose([replace(p, files=many_before), replace(c, files=many_after)]) == ()


def test_guard_detects_changed_method_without_its_class():
    before = 'class Engine:\n    def run(self, x):\n        return x + 1\n'
    after = before.replace('x + 1', 'x * 7')
    selected = choose([record('p', 0, before), record('c', 1, after, 'p')])[0]
    guard = ExampleCopyGuard(mode='reject', examples=selected.copy_examples)
    candidate = 'class Other:\n    def run(self, x):\n        return x * 7\n    def extra(self):\n        pass\n'
    assert guard.check({}, {'other.py': candidate})['action'] == 'rejected'
    renamed = 'class Other:\n    def renamed(self, y):\n        return y * 7\n    def extra(self):\n        pass\n'
    assert guard.check({}, {'other.py': renamed})['action'] == 'rejected'


@pytest.mark.parametrize('oversized_side', ['parent', 'child'])
def test_oversized_edit_skips_diff_for_all_files(monkeypatch, oversized_side):
    def unexpected_diff(*args):
        pytest.fail('oversized edit reached the differ')

    monkeypatch.setattr('libreevolve.core.exemplar_selector._changed_regions', unexpected_diff)
    before = {'a.py': 'x = 1'}
    after = {'a.py': 'x = 2'}
    files = before if oversized_side == 'parent' else after
    files['z.txt'] = 'x\n' * (MAX_EXAMPLE_CHARS // 2) + 'x'
    p = replace(record('p', 0, ''), files=before)
    c = replace(record('c', 1, '', 'p'), files=after)
    assert choose([p, c], budget=100_000) == ()


@pytest.mark.parametrize('newline', ['\n', '\r\n', '\r'])
@pytest.mark.parametrize('separator', ['\u2028', '\f'])
def test_signature_change_after_comment_keeps_python_rows(newline, separator):
    before = newline.join([f'# first{separator}second', 'import math',
                           'def calc(x=1):', '    return x * 7', ''])
    after = before.replace('x=1', 'x=2')
    example = choose([record('p', 0, before), record('c', 1, after, 'p')])[0]
    guard = ExampleCopyGuard(mode='reject', examples=example.copy_examples)
    renamed = 'import random\ndef other(y=2):\n    return y * 7\n'
    assert guard.check({}, {'other.py': renamed})['action'] == 'rejected'


# Keep the removed call distinct from process(x) under identifier renaming.
@pytest.mark.parametrize('body', [
    '    log(x, 1)\n    process(x)\n',
    '    process(x)\n    log(x, 1)\n',
])
@pytest.mark.parametrize('reverse', [False, True])
def test_shorter_definition_guarded_on_either_side_of_edit(body, reverse):
    longer = 'import math\nclass Engine:\n    @staticmethod\n    async def run(x):\n' + (
        ''.join('    ' + line for line in body.splitlines(keepends=True)))
    shorter = longer.replace('        log(x, 1)\n', '')
    before, after = (shorter, longer) if reverse else (longer, shorter)
    example = choose([record('p', 0, before), record('c', 1, after, 'p')])[0]
    guard = ExampleCopyGuard(mode='reject', examples=example.copy_examples)
    copied = 'import random\n@staticmethod\nasync def other(y):\n    process(y)\n'
    assert guard.check({}, {'other.py': copied})['action'] == 'rejected'
    assert guard.check({}, {'other.py': copied.replace('@staticmethod\n', '')}) is None


@pytest.mark.parametrize('statement', ['é = 1', 'b = 7'])
@pytest.mark.parametrize('prefix', ['', 'def run():\n    '])
def test_guard_separates_statements_sharing_a_line(statement, prefix):
    before = 'import math\n' + prefix + 'é = 0; b = 2\n'
    after = 'import math\n' + prefix + 'é = 1; b = 7\n'
    example = choose([record('p', 0, before), record('c', 1, after, 'p')])[0]
    guard = ExampleCopyGuard(mode='reject', examples=example.copy_examples)
    assert guard.check({}, {'other.py': statement})['action'] == 'rejected'


def test_removing_sibling_does_not_guard_unchanged_definition():
    after = 'import math\ndef keep():\n    return 123\n'
    before = after + 'def removed():\n    return 456\n'
    example = choose([record('p', 0, before), record('c', 1, after, 'p')])[0]
    guard = ExampleCopyGuard(mode='reject', examples=example.copy_examples)
    assert guard.check({}, {'other.py': 'def keep():\n    return 123\n'}) is None


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('longer, shorter', [
    ('values = [\n    1,\n    2,\n]\n', 'values = [\n    1,\n]\n'),
    ('if ready:\n    start()\n    finish()\n', 'if ready:\n    start()\n'),
])
def test_guard_keeps_both_multiline_statements(longer, shorter, reverse):
    before, after = (shorter, longer) if reverse else (longer, shorter)
    example = choose([record('p', 0, 'import math\n' + before),
                      record('c', 1, 'import math\n' + after, 'p')])[0]
    guard = ExampleCopyGuard(mode='reject', examples=example.copy_examples)
    for statement in (shorter, longer):
        candidate = 'import random\n' + statement
        assert guard.check({}, {'other.py': candidate})['action'] == 'rejected'


@pytest.mark.parametrize('prefix', ['', 'def run():\n    '])
@pytest.mark.parametrize('before, after', [
    ('x = 1; y = 2', 'x = 1; y = 3'),
    ('y = 2; x = 1', 'y = 300; x = 1'),
    ('x = 1; y = 2', 'x = 1'),
    ('x = 1', 'x = 1; y = 2'),
])
def test_guard_ignores_unchanged_sibling(prefix, before, after):
    context = 'import math\n' + prefix
    example = choose([record('p', 0, context + before),
                      record('c', 1, context + after, 'p')])[0]
    guard = ExampleCopyGuard(mode='reject', examples=example.copy_examples)
    assert guard.check({}, {'other.py': 'x = 1'}) is None
    assert guard.check({}, {'other.py': 'y = 2'})['action'] == 'rejected'


@pytest.mark.parametrize('prefix', ['', 'def run():\n    ', 'if ready: '])
@pytest.mark.parametrize('before, after', [
    ('start(1); finish(2)', 'finish(2); start(1)'),
    ('start(1); start(1); finish(2)', 'start(1); finish(2); start(1)'),
    ('start(1); finish(2); x = 0', 'finish(2); start(1); x = 7'),
])
def test_guard_detects_reordered_siblings_as_a_sequence(prefix, before, after):
    context = 'import math\n' + prefix
    example = choose([record('p', 0, context + before),
                      record('c', 1, context + after, 'p')])[0]
    guard = ExampleCopyGuard(mode='reject', examples=example.copy_examples)
    for sequence in ('start(1); finish(2)', 'finish(2); start(1)'):
        candidate = 'import random\n' + sequence
        assert guard.check({}, {'other.py': candidate})['action'] == 'rejected'
        renamed = candidate.replace('start', 'open_file').replace('finish', 'close_file')
        assert guard.check({}, {'other.py': renamed})['action'] == 'rejected'
    for single in ('start(1)', 'finish(2)'):
        assert guard.check({}, {'other.py': single}) is None


@pytest.mark.parametrize('prefix', ['import random\n', '', 'if ready:\n    ', 'def run():\n    '])
def test_guard_keeps_string_expression_in_reordered_sequence(prefix):
    before = 'import math\n"label"; tick(4)'
    after = 'import math\ntick(4); "label"'
    example = choose([record('p', 0, before), record('c', 1, after, 'p')])[0]
    guard = ExampleCopyGuard(mode='reject', examples=example.copy_examples)
    for sequence in ('"label"; next_tick(4)', 'next_tick(4); "label"'):
        assert guard.check({}, {'other.py': prefix + sequence})['reasons'] == ['example_copy_renamed']
    assert guard.check({}, {'other.py': prefix + 'tick(4)'}) is None
    assert guard.check({}, {'other.py': prefix + 'unrelated(4)'}) is None


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('prefix', ['', 'def run():\n    ', 'class Engine:\n    '])
def test_reordered_docstring_does_not_guard_a_lone_call(prefix, reverse):
    before = prefix + '"label"; tick(4)'
    after = prefix + 'tick(4); "label"'
    if reverse:
        before, after = after, before
    example = choose([record('p', 0, before), record('c', 1, after, 'p')])[0]
    guard = ExampleCopyGuard(mode='reject', examples=example.copy_examples)
    assert guard.check({}, {'other.py': prefix + 'unrelated(4)'}) is None
    assert guard.check({}, {'other.py': prefix + '"different"; unrelated(4)'}) is None
    for sequence in ('"label"; next_tick(4)', 'next_tick(4); "label"'):
        assert guard.check({}, {'other.py': sequence})['reasons'] == ['example_copy_renamed']


@pytest.mark.parametrize('assignment', ['result = x * 7', 'answer = y * 7'])
def test_guard_detects_changed_nested_assignment(assignment):
    before = 'def calc(x):\n    result = x + 1\n    return result\n'
    after = before.replace('x + 1', 'x * 7')
    example = choose([record('p', 0, before), record('c', 1, after, 'p')])[0]
    guard = ExampleCopyGuard(mode='reject', examples=example.copy_examples)
    candidate = f'def other(x, y):\n    {assignment}\n    return 0\n'
    assert guard.check({}, {'other.py': candidate})['action'] == 'rejected'
    assert guard.check({}, {'other.py': 'def other(result):\n    return result\n'}) is None


@pytest.mark.parametrize('literal', ['"""first\nsecond"""', '"""first\n    second"""'])
def test_guard_keeps_method_with_multiline_string(literal):
    before = (f'class Engine:\n    def run(self, x=1):\n        {literal}\n'
              f'        label = {literal}\n        return x + 1\n')
    # Only the signature changes, so no body fingerprint can mask a missed method.
    after = before.replace('x=1', 'x=2')
    example = choose([record('p', 0, before), record('c', 1, after, 'p')])[0]
    guard = ExampleCopyGuard(mode='reject', examples=example.copy_examples)
    candidate = (f'class Other:\n    def renamed(self, y=2):\n        {literal}\n'
                 f'        name = {literal}\n        return y + 1\n'
                 '    def extra(self):\n        pass\n')
    assert guard.check({}, {'other.py': candidate})['action'] == 'rejected'
    assert guard.check({}, {'other.py': candidate.replace(literal, '"different"')}) is None


def test_non_python_files_and_changed_runs_only_match_verbatim():
    parent = replace(record('p', 0, ''), files={'settings.ini': 'timeout = 10\nretries = 2\n'})
    child = replace(record('c', 1, '', 'p'), files={'settings.ini': 'timeout = 10\nretries = 3\n'})
    example = choose([parent, child])[0]
    guard = ExampleCopyGuard(mode='reject', examples=example.copy_examples)
    for value in (2, 3):
        assert guard.check({}, {'other.py': f'retries = {value}\n'})['action'] == 'rejected'
        assert guard.check({}, {'other.py': f'count = {value}\n'}) is None
        assert guard.check({}, {'other.py': f'limit = 10\ncount = {value}\n'}) is None


@pytest.mark.parametrize('prefix, indent', [
    ('', ''),
    ('def run():\n', '    '),
    ('if ready:\n    wait()\nelse:\n', '    '),
])
@pytest.mark.parametrize('repeat', [False, True])
def test_guard_groups_multiline_reorders_across_diff_runs(prefix, indent, repeat):
    context = 'import math\n' + prefix
    if repeat:
        context += indent + 'start(1)\n'
    orders = [('start(1)', 'finish(2)'), ('finish(2)', 'start(1)')]
    before, after = [context + ''.join(indent + call + '\n' for call in order)
                     for order in orders]
    example = choose([record('p', 0, before), record('c', 1, after, 'p')])[0]
    guard = ExampleCopyGuard(mode='reject', examples=example.copy_examples)
    for first, second in orders:
        candidate = f'import random\n{first}\n{second}\n'
        assert guard.check({}, {'other.py': candidate})['action'] == 'rejected'
        renamed = candidate.replace('start', 'begin').replace('finish', 'end')
        assert guard.check({}, {'other.py': renamed})['reasons'] == ['example_copy_renamed']
        assert guard.check({}, {'other.py': first}) is None
    for single in ('begin(1)', 'end(2)'):
        assert guard.check({}, {'other.py': single}) is None


def test_guard_keeps_moves_between_suites_as_individual_edits():
    before = 'if ready:\n    start(1)\n    wait()\nelse:\n    finish(2)\n'
    after = 'if ready:\n    wait()\nelse:\n    finish(2)\n    start(1)\n'
    example = choose([record('p', 0, before), record('c', 1, after, 'p')])[0]
    guard = ExampleCopyGuard(mode='reject', examples=example.copy_examples)
    assert guard.check({}, {'other.py': 'begin(1)'})['reasons'] == ['example_copy_renamed']
    assert guard.check({}, {'other.py': 'finish(2)'}) is None


@pytest.mark.parametrize('prefix, suffix', [
    ('', ''),
    ('def run():\n    ', '    return é\n'),
])
@pytest.mark.parametrize('adjacent', [False, True])
def test_guard_keeps_trailing_comment_edit_as_tokens(prefix, suffix, adjacent):
    before = 'import math\n' + prefix
    if adjacent:
        before += 'limit = 3\n' + ('    ' if prefix else '')
    before += 'é = 1  # old guidance\n' + suffix
    after = before.replace('old', 'new').replace('limit = 3', 'limit = 7')
    example = choose([record('p', 0, before), record('c', 1, after, 'p')])[0]
    guard = ExampleCopyGuard(mode='reject', examples=example.copy_examples)
    for label in ('old', 'new'):
        copied = f'import random\né = 1  # {label} guidance\n'
        assert guard.check({}, {'other.py': copied})['reasons'] == ['example_copy_verbatim']
        assert guard.check({}, {'other.py': copied.replace('é', 'unrelated')}) is None
    assert guard.check({}, {'other.py': 'é = 1'}) is None
    assert guard.check({}, {'other.py': 'é = 1  # different guidance'}) is None


@pytest.mark.parametrize('label', ['old', 'new'])
@pytest.mark.parametrize('nested', [False, True])
def test_guard_keeps_standalone_comment_runs(label, nested):
    comments = '# old guidance\n'
    if nested:
        comments += '# old details\n'
    body = 'start(1)\n' + comments + 'finish(2)\n'
    if nested:
        body = 'if ready:\n' + indent(body, '    ')
    before = 'def run():\n' + indent(body, '    ')
    after = before.replace('old', 'new')
    example = choose([record('p', 0, before), record('c', 1, after, 'p')])[0]
    guard = ExampleCopyGuard(mode='reject', examples=example.copy_examples)
    copied = comments.replace('old', label)
    candidate = 'def other():\n    begin(3)\n' + indent(copied, '    ') + '    end(4)\n'
    assert guard.check({}, {'other.py': candidate})['reasons'] == ['example_copy_verbatim']
    assert guard.check({}, {'other.py': 'start(1)\nfinish(2)\n'}) is None
    if nested:
        assert guard.check({}, {'other.py': f'# {label} guidance\n'}) is None


def test_guard_ignores_comment_like_rows_inside_multiline_strings():
    before = 'def run():\n    text = """first\n    # old guidance\n    last"""\n'
    after = before.replace('old', 'new')
    example = choose([record('p', 0, before), record('c', 1, after, 'p')])[0]
    guard = ExampleCopyGuard(mode='reject', examples=example.copy_examples)
    for label in ('old', 'new'):
        assert guard.check({}, {'other.py': f'# {label} guidance\n'}) is None


def test_guard_ignores_standalone_comment_in_moved_function():
    moved = 'def run():\n    # guidance\n    start(1)\n'
    other = 'def other():\n    begin(3)\n    wait()\n    end(4)\n'
    example = choose([record('p', 0, moved + other), record('c', 1, other + moved, 'p')])[0]
    guard = ExampleCopyGuard(mode='reject', examples=example.copy_examples)
    assert guard.check({}, {'other.py': '# guidance\n'}) is None


@pytest.mark.parametrize('old_prefix, new_prefix, suffix', [
    ('def run():\n', 'def extra():\n    other(3)\ndef run():\n',
     'def extra():\n    other(3)\n'),
    ('try:\n    work()\nexcept Error:\n',
     'try:\n    work()\nexcept ValueError:\n    other(3)\nexcept Error:\n', ''),
    ('match value:\n    case 1:\n',
     'match value:\n    case 2:\n        other(3)\n    case 1:\n', ''),
])
def test_guard_follows_reordered_suite_when_its_header_shifts(old_prefix, new_prefix, suffix):
    before = old_prefix + '        start(1)\n        finish(2)\n' + suffix
    after = new_prefix + '        finish(2)\n        start(1)\n'
    example = choose([record('p', 0, before), record('c', 1, after, 'p')])[0]
    guard = ExampleCopyGuard(mode='reject', examples=example.copy_examples)
    for candidate in ('begin(1)\nend(2)', 'end(2)\nbegin(1)'):
        assert guard.check({}, {'other.py': candidate})['reasons'] == ['example_copy_renamed']
    for candidate in ('begin(1)', 'end(2)'):
        assert guard.check({}, {'other.py': candidate}) is None


@pytest.mark.parametrize('tail', [';', '  # guidance'])
def test_guard_does_not_register_unchanged_trailing_text_on_a_move(tail):
    first, second = 'start(1)' + tail, 'finish(2)' + tail
    before = f'import math\n{first}\n{second}\n'
    after = f'import math\n{second}\n{first}\n'
    example = choose([record('p', 0, before), record('c', 1, after, 'p')])[0]
    guard = ExampleCopyGuard(mode='reject', examples=example.copy_examples)
    for single in (first, second):
        assert guard.check({}, {'other.py': single}) is None
