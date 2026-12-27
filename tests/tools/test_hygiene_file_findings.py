from pathlib import PurePosixPath

import pytest

from libreevolve.tools.hygiene_gate import file_findings


def reasons(path, content, **kwargs):
    return [(item.path, item.reason) for item in file_findings(path, content, **kwargs)]


def test_path_components_and_prompt_basename():
    assert reasons('a/runs/PROMPT_test.md', b'') == [
        ('a/runs/PROMPT_test.md', 'runs_artifact'),
        ('a/runs/PROMPT_test.md', 'prompt_artifact'),
    ]
    for path in ('runtime/a', 'runs.txt', 'a/myruns/file', 'PROMPT_x.md.bak',
                 'prefix_PROMPT_x.md', 'PROMPT_x.txt', 'prompt_x.md'):
        assert reasons(path, b'') == []
    assert reasons(PurePosixPath('runs/file'), b'') == [('runs/file', 'runs_artifact')]


def test_secrets_and_line_scoped_pragma():
    value = 'sk-' + 'abcdefghijklmnopqrstuvwxyz123456'  # pragma: allowlist secret
    allowed = f'{value} # pragma: allowlist secret\n'
    assert reasons('f.txt', allowed.encode()) == []
    for content in (allowed + value, value + '\n' + allowed,
                    value + '\n# pragma: allowlist secret\n'):
        result = reasons('f.txt', content.encode())
        assert result == [('f.txt', 'literal_secret')]
        assert value not in repr(result)


def test_multiline_redaction_grammar():
    content = ('-----BEGIN ' + 'PRIVATE KEY-----\nbody\n-----END '
               + 'PRIVATE KEY-----\n').encode()
    assert reasons('key.txt', content) == [('key.txt', 'literal_secret')]


@pytest.mark.parametrize('content', [b'a\nb\n', b'a\r\nb\r\n', b'a\rb\r', b''])
def test_uniform_endings_are_per_file(content):
    assert reasons('f.txt', content) == []


def test_mixed_endings_across_a_typical_read_boundary():
    content = b'a' * 8191 + b'\r\nsecond\n'
    assert reasons('f.txt', content) == [('f.txt', 'mixed_line_endings')]
    assert reasons('lf.txt', b'first\n') == []
    assert reasons('crlf.txt', b'second\r\n') == []


def test_binary_size_boundary_text_and_exemption():
    mib = 1024 * 1024
    assert reasons('blob', b'\0' * mib) == []
    assert reasons('blob', b'\0' * (mib + 1)) == [('blob', 'oversized_binary')]
    assert reasons('blob', b'\xff' * (mib + 1)) == [('blob', 'oversized_binary')]
    assert reasons('blob', b'\0' * (mib + 1), binary_exempt=True) == []
    assert reasons('large.txt', b'a' * (mib + 1)) == []
    assert reasons('small.bin', b'\0a\r\nb\n') == []


def test_findings_are_deterministic_and_do_not_include_content():
    value = 'sk-' + 'abcdefghijklmnopqrstuvwxyz123456'  # pragma: allowlist secret
    data = (value + '\r\nother\n').encode()
    expected = [('runs/PROMPT_x.md', 'runs_artifact'),
                ('runs/PROMPT_x.md', 'prompt_artifact'),
                ('runs/PROMPT_x.md', 'literal_secret'),
                ('runs/PROMPT_x.md', 'mixed_line_endings')]
    assert reasons('runs/PROMPT_x.md', data) == expected
    assert reasons('runs/PROMPT_x.md', data) == expected
