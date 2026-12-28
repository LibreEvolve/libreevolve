from dataclasses import replace

import pytest

from libreevolve.core.exemplar_selector import HistoricalRecord, select_exemplars
from libreevolve.core.prompt_guards import ExampleCopyGuard, HoldoutLeakGuard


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
    assert len(selected.copy_examples) == 4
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
