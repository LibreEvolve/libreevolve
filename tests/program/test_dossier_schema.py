"""Offline fictional records; checksum matches do not authenticate a source."""
import copy
import hashlib

import pytest

from libreevolve.tools.dossier_validator import validate


def record():
    one = hashlib.sha256(b'first edition').hexdigest()
    two = hashlib.sha256(b'second edition').hexdigest()
    return {
        'sources': [
            {'id': 'paper', 'version': 'v1', 'file': 'paper-v1.pdf'},
            {'id': 'paper', 'version': 'v2', 'file': 'paper-v2.pdf'},
            {'id': 'paper', 'version': 'v2', 'file': 'paper-v2-copy.pdf'},
        ],
        'checksums': (f'{one}  paper-v1.pdf\n{two}  paper-v2.pdf\n'
                      f'{two}  paper-v2-copy.pdf\n'),
        'claims': [
            {'text': 'A fictional result', 'attributions': [
                {'source': 'paper', 'version': 'v2',
                 'locator': {'kind': 'figure', 'value': '2'}}]},
        ],
    }


def unambiguous_record():
    data = record()
    data['sources'].pop()
    data['checksums'] = '\n'.join(data['checksums'].splitlines()[:2]) + '\n'
    return data


def test_valid_versions_and_pin_statuses():
    data = unambiguous_record()
    result = validate(data, {'paper-v1.pdf': b'first edition'})
    assert result.diagnostics == ()
    assert result.pins == {'paper-v1.pdf': 'matched', 'paper-v2.pdf': 'unchecked'}
    assert validate(data).pins == {'paper-v1.pdf': 'unchecked', 'paper-v2.pdf': 'unchecked'}


def test_repeated_identity_is_ambiguous_and_omits_affected_pins():
    data = record()
    result = validate(data, {
        'paper-v1.pdf': b'first edition',
        'paper-v2.pdf': b'second edition',
        'paper-v2-copy.pdf': b'second edition',
    })
    assert result.pins == {'paper-v1.pdf': 'matched'}
    assert any(item.startswith('sources[2]: duplicate source and version')
               for item in result.diagnostics)
    assert any(item.startswith(
        'claims[0].attributions[0].version: source and version are ambiguous'
    )
               for item in result.diagnostics)

    data['sources'].reverse()
    result_reversed = validate(data, {
        'paper-v1.pdf': b'first edition',
        'paper-v2.pdf': b'second edition',
        'paper-v2-copy.pdf': b'second edition',
    })
    assert result_reversed.pins == result.pins
    assert any(item.startswith(
        'claims[0].attributions[0].version: source and version are ambiguous'
    )
               for item in result_reversed.diagnostics)


def test_shared_filename_makes_both_attributions_ambiguous():
    data = record()
    data['sources'] = [
        {'id': 'paper', 'version': 'v1', 'file': 'paper-v1.pdf'},
        {'id': 'paper', 'version': 'v2', 'file': 'paper-v1.pdf'},
    ]
    data['claims'][0]['attributions'].append({
        'source': 'paper', 'version': 'v1',
        'locator': {'kind': 'section', 'value': '1'},
    })
    result = validate(data, {'paper-v1.pdf': b'first edition'})
    assert result.pins == {}
    for position in (0, 1):
        assert any(item.startswith(
            f'claims[0].attributions[{position}].version: source and version are ambiguous'
        ) for item in result.diagnostics)

    data['sources'].reverse()
    result_reversed = validate(data, {'paper-v1.pdf': b'first edition'})
    assert result_reversed.pins == result.pins
    for position in (0, 1):
        assert any(item.startswith(
            f'claims[0].attributions[{position}].version: source and version are ambiguous'
        ) for item in result_reversed.diagnostics)


def test_digest_mismatch_is_not_success():
    result = validate(unambiguous_record(), {'paper-v2.pdf': b'wrong'})
    assert 'sources[1].file: checksum mismatch' in result.diagnostics
    assert result.pins['paper-v2.pdf'] == 'mismatch'


@pytest.mark.parametrize('change, diagnostic', [
    (lambda d: d['claims'][0]['attributions'][0]['locator'].update(value='  '), 'claims[0].attributions[0].locator.value'),
    (lambda d: d['claims'][0]['attributions'][0]['locator'].update(kind='page'), 'claims[0].attributions[0].locator.kind'),
    (lambda d: d['claims'][0]['attributions'][0].update(version='v3'), 'claims[0].attributions[0].version'),
    (lambda d: d['claims'][0].update(attributions=[]), 'claims[0].attributions'),
    (lambda d: d['claims'][0].update(text='  '), 'claims[0].text'),
    (lambda d: d.update(checksums='bad  paper-v1.pdf\n'), 'checksums[1]'),
    (lambda d: d.update(checksums=d['checksums'] + '0' * 64 + '  paper-v1.pdf\n'), 'checksums[3]'),
    (lambda d: d.update(checksums=d['checksums'].splitlines()[0] + '\n'), 'sources[1].file'),
    (lambda d: d['sources'].append(copy.deepcopy(d['sources'][0])), 'sources[2]'),
    (lambda d: d['sources'][1].update(file='paper-v1.pdf'), 'sources[1].file'),
])
def test_invalid_records_have_field_diagnostics(change, diagnostic):
    data = unambiguous_record()
    change(data)
    result = validate(data)
    assert any(item.startswith(diagnostic + ':') for item in result.diagnostics)


@pytest.mark.parametrize('bad', [None, [], {}, {'sources': 'bad', 'claims': None, 'checksums': 1},
                                 {'sources': [None], 'claims': [None], 'checksums': ''}])
def test_malformed_shapes_are_rejected(bad):
    assert validate(bad).diagnostics


def test_duplicate_checksum_even_when_identical_is_rejected():
    data = unambiguous_record()
    data['checksums'] += data['checksums'].splitlines()[0] + '\n'
    assert any(item.startswith('checksums[3]:') for item in validate(data).diagnostics)


@pytest.mark.parametrize('kind', ['section', 'figure', 'table'])
def test_supported_locator_kinds(kind):
    data = unambiguous_record()
    data['claims'][0]['attributions'][0]['locator']['kind'] = kind
    assert not validate(data).diagnostics


@pytest.mark.parametrize('separator', ['\v', '\f', '\x85', '\u2028', '\u2029', '\r'])
def test_non_lf_separators_cannot_create_checksum_entries(separator):
    data = unambiguous_record()
    data['checksums'] = data['checksums'].replace('\n', separator, 1)
    result = validate(data)
    assert any(item.startswith('checksums[1]:') for item in result.diagnostics)
    assert any(item.startswith('sources[1].file:') for item in result.diagnostics)
    assert 'paper-v2.pdf' not in result.pins


@pytest.mark.parametrize('ending', ['\n', '\r\n'])
@pytest.mark.parametrize('trailing', [True, False])
def test_lf_and_crlf_manifest_lines(ending, trailing):
    data = unambiguous_record()
    data['checksums'] = data['checksums'].rstrip('\n').replace('\n', ending)
    if trailing:
        data['checksums'] += ending
    assert validate(data).diagnostics == ()
    assert len(validate(data).pins) == 2


def test_nul_filename_is_rejected_in_source_and_manifest():
    data = unambiguous_record()
    name = 'paper\x00.pdf'
    data['sources'][0]['file'] = name
    data['checksums'] = data['checksums'].replace('paper-v1.pdf', name)
    result = validate(data, {name: b'first edition'})
    assert any(item.startswith('checksums[1]:') for item in result.diagnostics)
    assert any(item.startswith('sources[0].file:') for item in result.diagnostics)
    assert name not in result.pins
