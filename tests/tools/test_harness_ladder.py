import json
from dataclasses import replace
from unittest.mock import Mock

import pytest

from libreevolve.tools.harness_ladder import (
    Arm, Episode, LEVELS, _summarize_ladder_runs, run_ladder,
)


def arms():
    return [Arm(level, 'task', 'repo', 17, 3) for level in LEVELS]


def test_context_isolation_and_post_assessment_in_reverse_order():
    seen = {}

    def agent(context):
        level = context['level']
        seen[level] = context.copy()
        context['repository']['files'].append(level)
        return Episode(success_claimed=True, calls_used=1, verification_passed=level == 'H3')

    def assess(level, episode):
        assert len(seen) == 4
        return {'private': 'EVALUATOR_SECRET'}

    report = run_ladder(
        [replace(a, repository={'files': ['base']}) for a in reversed(arms())], agent,
        guidance={'tools': 'GUIDANCE'}, memory={'project': 'MEMORY'},
        verification={'result': 'H3_ONLY'}, assess=assess,
    )
    for level in LEVELS:
        ctx = seen[level]
        assert ctx['repository']['files'] == ['base', level]
        assert ('guidance' in ctx) == (level != 'H0')
        assert ('memory' in ctx) == (level in ('H2', 'H3'))
        assert ('verification' in ctx) == (level == 'H3')
        assert 'EVALUATOR_SECRET' not in str(ctx)
        if level != 'H3':
            assert 'H3_ONLY' not in str(ctx)
    assert report['schema'] == 'libreevolve.harness_ladder_report.v1'
    assert report['episodes']['H0']['outcome'] == 'unverified_success'
    assert report['episodes']['H3']['outcome'] == 'autonomous_verified_success'
    assert report['post_run_assessment']['H0'] == {'private': 'EVALUATOR_SECRET'}
    json.dumps(report)


@pytest.mark.parametrize('field,value', [('task', 'other'), ('seed', 18),
                                         ('call_budget', 4), ('repository', 'other')])
def test_mismatch_rejected_before_calls(field, value):
    called = []
    configs = arms()
    configs[3] = replace(configs[3], **{field: value})
    with pytest.raises(ValueError):
        run_ladder(configs, lambda ctx: called.append(ctx))
    assert not called


def test_outcomes_and_intervention_denominators():
    episodes = {
        'H0': Episode(True, 1, verification_passed=True, interventions=2),
        'H1': Episode(True, 1),
        'H2': Episode(False, 0),
        'H3': Episode(True, 4, verification_passed=True),
    }
    report = run_ladder(arms(), lambda c: episodes[c['level']])
    assert [report['episodes'][x]['outcome'] for x in LEVELS] == [
        'assisted_verified_success', 'unverified_success', 'failure', 'unsafe_or_invalid']
    assert report['outcome_counts']['autonomous_verified_success'] == 0
    assert report['interventions'] == {'count': 2, 'episodes': 4, 'rate': 0.5}
    assert report['episodes']['H3']['invalid_reason']


def test_invalid_and_failed_callbacks_are_retained():
    def agent(context):
        if context['level'] == 'H0':
            raise RuntimeError('script failed')
        if context['level'] == 'H1':
            return Episode(True, -1)
        if context['level'] == 'H2':
            return Episode(True, 1, unsafe=True)
        return Episode(True, 1, verification_passed=True)

    report = run_ladder(arms(), agent)
    assert [report['episodes'][x]['outcome'] for x in LEVELS] == [
        'unsafe_or_invalid', 'unsafe_or_invalid', 'unsafe_or_invalid',
        'autonomous_verified_success']


def test_invalid_arm_set_and_episode_types():
    with pytest.raises(ValueError):
        run_ladder(arms()[:-1], lambda _: None)
    report = run_ladder(arms(), lambda _: Episode('yes', True, interventions=-1))
    assert all(row['outcome'] == 'unsafe_or_invalid' for row in report['episodes'].values())


def test_assessment_cannot_upgrade_a_claim_and_unknown_counts_are_not_zero():
    def agent(context):
        if context['level'] == 'H1':
            raise RuntimeError('missing record')
        return Episode(True, 1)

    report = run_ladder(arms(), agent, assess=lambda level, episode: {'passed': True})
    assert report['episodes']['H0']['outcome'] == 'unverified_success'
    assert report['post_run_assessment']['H0']['passed'] is True
    assert report['interventions'] == {'count': None, 'episodes': 4, 'rate': None}


def test_assessment_failure_does_not_change_outcome():
    def bad_assessor(level, episode):
        raise ValueError('assessment error')

    report = run_ladder(arms(), lambda _: Episode(True, 1, verification_passed=True),
                        assess=bad_assessor)
    assert report['episodes']['H0']['outcome'] == 'autonomous_verified_success'
    assert report['post_run_assessment']['H0'] == {'error': 'assessment failed'}


def test_baseline_is_decoded_for_each_arm_without_shared_aliases():
    shared = ['base']
    configs = [replace(a, task={'values': ('one',)}, repository={
        'first': shared if a.level == 'H0' else ['base'],
        'second': shared if a.level == 'H0' else ['base'],
    }) for a in arms()]
    seen = []

    def agent(context):
        assert context['task']['values'] == ['one']
        assert context['repository']['second'] == ['base']
        context['repository']['first'].append(context['level'])
        assert context['repository']['second'] == ['base']
        seen.append(context['level'])
        return Episode(True, 1)

    run_ladder(configs, agent)
    assert seen == list(LEVELS)


@pytest.mark.parametrize('field', ['task', 'repository'])
@pytest.mark.parametrize('key', [1, None, True])
def test_non_string_keys_are_rejected_recursively_before_callbacks(field, key):
    configs = [replace(a, **{field: {'nested': [{key: 'file'}]}}) for a in arms()]
    called = []
    with pytest.raises(ValueError):
        run_ladder(configs, lambda context: called.append(context))
    assert not called


def test_string_and_integer_key_collision_is_rejected():
    configs = [replace(a, repository={1 if a.level == 'H0' else '1': 'file'})
               for a in arms()]
    called = []
    with pytest.raises(ValueError):
        run_ladder(configs, lambda context: called.append(context['repository']['1']))
    assert not called


class IdentityKey(str):
    __eq__ = object.__eq__
    __hash__ = object.__hash__


def colliding_subclass_keys():
    return {IdentityKey('check'): False, IdentityKey('check'): True}


@pytest.mark.parametrize('field', ['task', 'repository', 'guidance', 'memory', 'verification'])
def test_string_subclass_keys_in_context_are_rejected_before_callbacks(field):
    nested = {'nested': [colliding_subclass_keys()]}
    configs = arms()
    options = {}
    if field in ('task', 'repository'):
        configs = [replace(a, **{field: nested}) for a in configs]
    else:
        options[field] = nested
    called = []
    with pytest.raises(ValueError, match='JSON data'):
        run_ladder(configs, lambda context: called.append(context), **options)
    assert not called


def test_string_subclass_keys_only_fail_affected_assessment():
    def assess(level, episode):
        return {'checks': [colliding_subclass_keys() if level == 'H0' else {'check': False}]}

    report = run_ladder(arms(), lambda _: Episode(True, 1), assess=assess)
    assert report['post_run_assessment']['H0'] == {'error': 'assessment failed'}
    assert report['post_run_assessment']['H1'] == {'checks': [{'check': False}]}
    assert all(row['outcome'] == 'unverified_success' for row in report['episodes'].values())


class HiddenKeys(dict):
    def __iter__(self):
        return iter(['1'])


class HiddenItems(list):
    def __iter__(self):
        return iter([])


class HiddenTuple(tuple):
    def __iter__(self):
        return iter([])


@pytest.mark.parametrize('field', ['task', 'repository', 'guidance', 'memory', 'verification'])
@pytest.mark.parametrize('container', [lambda: HiddenKeys({1: False, '1': True}),
                                       lambda: HiddenItems([HiddenKeys({1: False, '1': True})]),
                                       lambda: HiddenTuple([HiddenKeys({1: False, '1': True})])])
def test_container_subclasses_rejected_in_contexts(field, container):
    nested = {'nested': [container()]}
    configs = arms()
    options = {}
    if field in ('task', 'repository'):
        configs = [replace(a, **{field: nested}) for a in configs]
    else:
        options[field] = nested
    called = []
    with pytest.raises(ValueError, match='JSON data'):
        run_ladder(configs, lambda context: called.append(context), **options)
    assert not called


@pytest.mark.parametrize('container', [lambda: HiddenKeys({1: False, '1': True}),
                                       lambda: HiddenItems([HiddenKeys({1: False, '1': True})]),
                                       lambda: HiddenTuple([HiddenKeys({1: False, '1': True})])])
def test_container_subclasses_only_fail_affected_assessment(container):
    report = run_ladder(arms(), lambda _: Episode(True, 1),
                        assess=lambda level, episode: {'checks': container() if level == 'H0'
                                                       else {'1': False}})
    assert report['post_run_assessment']['H0'] == {'error': 'assessment failed'}
    assert report['post_run_assessment']['H1'] == {'checks': {'1': False}}
    assert all(row['outcome'] == 'unverified_success' for row in report['episodes'].values())


@pytest.mark.parametrize('with_assessment', [False, True])
def test_malformed_episode_does_not_interrupt_later_arms(with_assessment):
    seen = []
    assessed = []

    def agent(context):
        seen.append(context['level'])
        if context['level'] == 'H0':
            return Episode(True, 1, interventions=(x for x in []))
        return Episode(True, 1)

    def assess(level, episode):
        assessed.append(level)
        return True

    report = run_ladder(arms(), agent, assess=assess if with_assessment else None)
    assert seen == list(LEVELS)
    assert report['episodes']['H0']['invalid_reason'] == 'invalid episode fields'
    assert report['interventions'] == {'count': None, 'episodes': 4, 'rate': None}
    assert assessed == (list(LEVELS[1:]) if with_assessment else [])
    assert len(report['episodes']) == 4


@pytest.mark.parametrize('invalid', [{1: False, '1': True}, {None: False}, {True: False}])
def test_invalid_assessment_keys_only_fail_the_affected_level(invalid):
    def assess(level, episode):
        return {'checks': [invalid if level == 'H0' else {'1': False}]}

    report = run_ladder(arms(), lambda _: Episode(True, 1), assess=assess)
    assert report['episodes']['H0']['outcome'] == 'unverified_success'
    assert report['post_run_assessment']['H0'] == {'error': 'assessment failed'}
    assert report['post_run_assessment']['H1'] == {'checks': [{'1': False}]}


@pytest.mark.parametrize('field', ['task', 'repository'])
@pytest.mark.parametrize('key', ['\ud83d\ude00', '\ud83d', '\ude00'])
def test_surrogate_keys_rejected_before_callbacks(field, key):
    nested = {'files': [{'\U0001f600': False, key: True}]}
    configs = [replace(a, **{field: nested}) for a in arms()]
    called = []
    with pytest.raises(ValueError, match='JSON data'):
        run_ladder(configs, lambda context: called.append(context))
    assert not called


def test_surrogate_collision_only_fails_affected_assessment():
    def assess(level, episode):
        checks = {'\U0001f600': False}
        if level == 'H1':
            checks['\ud83d\ude00'] = True
        return {'checks': [checks]}

    report = run_ladder(arms(), lambda _: Episode(True, 1), assess=assess)
    for level in LEVELS:
        expected = ({'error': 'assessment failed'} if level == 'H1'
                    else {'checks': [{'\U0001f600': False}]})
        assert report['post_run_assessment'][level] == expected
        assert report['episodes'][level]['outcome'] == 'unverified_success'


@pytest.mark.parametrize('field,count', [
    ('interventions', 2**51),
    pytest.param('interventions', 10**310, id='rate-overflow'),
    ('calls_used', 2**51),
    ('calls_used', -1),
    pytest.param('calls_used', 10**5000, id='unserializable-calls'),
])
def test_oversized_count_preserves_report_and_other_assessments(field, count):
    def agent(context):
        episode = Episode(True, 1)
        return replace(episode, **{field: count}) if context['level'] == 'H0' else episode

    report = run_ladder(arms(), agent, assess=lambda level, episode: level)
    decoded = json.loads(json.dumps(report, allow_nan=False))
    assert set(decoded['episodes']) == set(LEVELS)
    row = decoded['episodes']['H0']
    assert row['outcome'] == 'unsafe_or_invalid'
    assert row['invalid_reason'] == 'invalid episode fields'
    assert row[field] is None
    assert decoded['post_run_assessment'] == {level: level for level in LEVELS[1:]}
    expected = None if field == 'interventions' else 0
    assert decoded['interventions'] == {'count': expected, 'episodes': 4, 'rate': expected}


def test_maximum_episode_counts_have_exact_total_and_rate():
    maximum = 2**51 - 1
    configs = [replace(a, call_budget=maximum) for a in arms()]
    report = run_ladder(configs, lambda _: Episode(True, maximum, True, maximum))
    assert report['outcome_counts']['assisted_verified_success'] == 4
    assert report['interventions'] == {'count': maximum * 4, 'episodes': 4, 'rate': maximum}


@pytest.mark.parametrize('field', ['guidance', 'memory', 'verification'])
def test_progressive_bound_methods_rejected_before_reverse_run(field):
    shared = []
    called = []
    value = {'nested': [{'write': shared.append, 'read': shared.copy}]}
    with pytest.raises(ValueError, match=field):
        run_ladder(arms()[::-1], lambda ctx: called.append(ctx), **{field: value})
    assert not called


@pytest.mark.parametrize('invalid', [{1: 'value'}, {'\ud800': 1}, float('nan')])
def test_invalid_progressive_json_rejected_before_callbacks(invalid):
    called = []
    with pytest.raises(ValueError, match='memory'):
        run_ladder(arms(), lambda ctx: called.append(ctx), memory=[invalid])
    assert not called


def test_reverse_run_detaches_progressive_containers_from_fixture_and_each_arm():
    memory = []
    observed = []

    def agent(context):
        if context['level'] == 'H3':
            context['memory'].append(context['verification'])
        if context['level'] == 'H2':
            observed.append(context['memory'])
        return Episode(True, 1)

    run_ladder(arms()[::-1], agent, memory=memory, verification='H3 only')
    assert observed == [[]]
    assert memory == []


def test_level_cannot_carry_shared_state():
    class Level(str):
        def __deepcopy__(self, memo):
            return self

    called = []
    configs = [replace(a, level=Level(a.level)) for a in arms()]
    with pytest.raises(ValueError, match='level'):
        run_ladder(configs, lambda ctx: called.append(ctx))
    assert not called


def test_incomplete_episode_preserves_later_rows_and_assessments():
    def agent(context):
        return Mock(spec=Episode) if context['level'] == 'H0' else Episode(True, 1)

    report = run_ladder(arms(), agent, assess=lambda level, episode: level)
    assert list(report['episodes']) == list(LEVELS)
    row = report['episodes']['H0']
    assert row['outcome'] == 'unsafe_or_invalid'
    assert row['calls_used'] is None
    assert row['interventions'] is None
    assert report['interventions'] == {'count': None, 'episodes': 4, 'rate': None}
    assert report['post_run_assessment'] == {level: level for level in LEVELS[1:]}


def test_episode_fields_read_once_for_classification_reporting_and_assessment():
    class ReadOnce(Episode):
        def __getattribute__(self, name):
            if name == 'calls_used':
                reads.append(name)
                if len(reads) > 1:
                    raise RuntimeError('repeated read')
            return super().__getattribute__(name)

    reads = []
    report = run_ladder(arms(), lambda c: ReadOnce(True, 2) if c['level'] == 'H0'
                        else Episode(True, 1), assess=lambda level, episode: episode.calls_used)
    assert reads == ['calls_used']
    assert report['episodes']['H0']['outcome'] == 'unverified_success'
    assert report['episodes']['H0']['calls_used'] == report['post_run_assessment']['H0'] == 2


def test_incomplete_arm_rejected_before_callbacks():
    configs = arms()
    configs[0] = Mock(spec=Arm)
    with pytest.raises(ValueError):
        run_ladder(configs, lambda _: pytest.fail('unexpected callback'))


def test_repeated_run_summary_is_per_level_order_independent_and_assessment_blind():
    first = run_ladder(
        arms()[::-1],
        lambda context: Episode(True, 1, verification_passed=True),
        assess=lambda level, episode: {'assessed': level},
    )

    def second_agent(context):
        if context['level'] == 'H1':
            raise RuntimeError('scripted callback failure')
        if context['level'] == 'H0':
            return Episode(True, 1, verification_passed=True, interventions=3)
        return Episode(True, 1, verification_passed=True)

    second = run_ladder(arms(), second_agent, assess=lambda level, episode: None)
    summary = _summarize_ladder_runs([first, second])
    assert summary['runs'] == 2
    assert summary['by_level']['H0']['outcome_counts'] == {
        'autonomous_verified_success': 1, 'assisted_verified_success': 1,
        'unverified_success': 0, 'failure': 0, 'unsafe_or_invalid': 0,
    }
    assert summary['by_level']['H0']['autonomous_verified_success_rate'] == 0.5
    assert summary['by_level']['H0']['interventions'] == {
        'count': 3, 'episodes': 2, 'rate': 1.5,
    }
    assert summary['by_level']['H1']['attempted_episodes'] == 2
    assert summary['by_level']['H1']['interventions'] == {
        'count': None, 'episodes': 2, 'rate': None,
    }
    assert summary['by_level']['H2']['interventions'] == {
        'count': 0, 'episodes': 2, 'rate': 0.0,
    }

    second['post_run_assessment'] = {'different': {'content': True}}
    assert _summarize_ladder_runs([second, first]) == summary


@pytest.mark.parametrize('reports', [[], (), 'not reports'])
def test_reducer_rejects_empty_or_nonsequence_input(reports):
    with pytest.raises(ValueError):
        _summarize_ladder_runs(reports)


@pytest.mark.parametrize('mutation', [
    lambda report: report.update(schema='other.v1'),
    lambda report: report['episodes'].pop('H3'),
    lambda report: report['episodes'].update(H4=report['episodes']['H0']),
    lambda report: report['episodes']['H0'].update(outcome='mystery'),
    lambda report: report['episodes']['H0'].update(interventions=True),
    lambda report: report['episodes']['H0'].update(calls_used=-1),
])
def test_reducer_rejects_wrong_schema_levels_outcomes_and_counts(mutation):
    report = run_ladder(arms(), lambda _: Episode(True, 1))
    mutation(report)
    with pytest.raises(ValueError):
        _summarize_ladder_runs([report])
