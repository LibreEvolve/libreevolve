import hashlib
import json
import os
from pathlib import Path

import pytest

from libreevolve.tools.privacy_audit import scan_run


def test_clean_recursive_tree_is_read_only_and_repeatable(tmp_path):
    files = {
        "manifest.json": '{}\n',
        "history.jsonl": '{"ok": true}\n',
        "artifacts/nested/result.txt": 'ordinary text\n',
        "checkpoints/state.json": '{}',
        "best_workspace/main.py": 'print(1)\n',
        "other.bin": 'plain text',
    }
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    result = scan_run(tmp_path)
    assert result == scan_run(tmp_path)
    assert result['complete'] and not result['findings'] and not result['errors']
    assert result['files_scanned'] == len(files)
    assert before == {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}


@pytest.mark.parametrize(('text', 'category'), [
    ('sk-' + 'A' * 24, 'secret'),
    ('/home/alice/project', 'home_path'),
    ('/Users/alice/project', 'home_path'),
    (r'C:\Users\alice\project', 'home_path'),
    ('confidential-label', 'held_out_label'),
])
def test_findings_have_safe_locations_and_digests(tmp_path, text, category):
    (tmp_path / 'history.jsonl').write_text('first\n' + text + '\n')
    result = scan_run(tmp_path, holdout_labels=['confidential-label'])
    finding = next(f for f in result['findings'] if f['category'] == category)
    assert finding['file'] == 'history.jsonl' and finding['line'] == 2
    assert finding['sha256_excerpt'] == hashlib.sha256(text.encode()).hexdigest()
    serialized = json.dumps(result)
    assert text not in serialized and str(tmp_path) not in serialized
    assert result['complete']


def test_json_escaped_paths_and_multiline_secret(tmp_path):
    pem = '-----BEGIN ' + 'PRIVATE KEY-----\nabc\n-----END ' + 'PRIVATE KEY-----'
    (tmp_path / 'stream.jsonl').write_text(json.dumps({'path': r'C:\Users\alice\x'}) + '\n' + pem)
    result = scan_run(tmp_path)
    assert {(f['category'], f['line']) for f in result['findings']} == {('home_path', 1), ('secret', 2)}
    assert 'alice' not in json.dumps(result)


def test_sensitive_names_and_errors_never_echo_inputs(tmp_path):
    name = 'sk-' + 'A' * 24
    (tmp_path / name).write_text('x')
    (tmp_path / 'label-hidden').symlink_to(tmp_path / name)
    result = scan_run(tmp_path, holdout_labels=['label-hidden'])
    rendered = json.dumps(result)
    assert name not in rendered and 'label-hidden' not in rendered and str(tmp_path) not in rendered
    assert not result['complete']
    assert any(e['reason'] == 'symlink' for e in result['errors'])
    assert any(f['category'] == 'secret' for f in result['findings'])


def test_links_limits_and_invalid_data_report_incomplete(tmp_path):
    (tmp_path / 'big').write_text('x' * 11)
    (tmp_path / 'binary').write_bytes(b'\xff')
    (tmp_path / 'dirlink').symlink_to(tmp_path, target_is_directory=True)
    (tmp_path / 'filelink').symlink_to(tmp_path / 'big')
    result = scan_run(tmp_path, max_file_bytes=10)
    assert not result['complete']
    assert {(e['file'], e['reason']) for e in result['errors']} == {
        ('big', 'oversized'), ('binary', 'invalid_utf8'),
        ('dirlink', 'symlink'), ('filelink', 'symlink'),
    }
    assert not result['findings']


def test_unreadable_and_root_failures_are_safe(tmp_path, monkeypatch):
    (tmp_path / 'file').write_text('text')
    original = os.open

    def denied(path, *args, **kwargs):
        if path == 'file':
            raise PermissionError('secret /home/alice/private')
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, 'open', denied)
    result = scan_run(tmp_path)
    assert result['errors'] == [{'file': 'file', 'reason': 'unreadable'}]
    assert not result['complete'] and 'alice' not in json.dumps(result)
    missing = scan_run(tmp_path / 'missing')
    assert not missing['complete'] and str(tmp_path) not in json.dumps(missing)


def test_invalid_options_raise_safe_errors(tmp_path):
    for kwargs in ({'max_file_bytes': -1}, {'holdout_labels': ['']}, {'holdout_labels': [None]}):
        with pytest.raises(ValueError, match='invalid'):
            scan_run(tmp_path, **kwargs)


def test_root_symlink_and_special_files_are_refused(tmp_path):
    root = tmp_path / 'run'
    root.mkdir()
    (tmp_path / 'link').symlink_to(root, target_is_directory=True)
    assert not scan_run(tmp_path / 'link')['complete']
    os.mkfifo(root / 'pipe')
    result = scan_run(root)
    assert result['errors'] == [{'file': 'pipe', 'reason': 'unsupported_file'}]


def test_exact_byte_limit_and_escaped_labels(tmp_path):
    text = '{"x":"\\u0068idden"}'
    (tmp_path / 'data').write_text(text)
    result = scan_run(tmp_path, max_file_bytes=len(text), holdout_labels=['hidden'])
    assert result['complete']
    assert [(f['category'], f['line']) for f in result['findings']] == [('held_out_label', 1)]


def test_entry_replaced_by_symlink_is_not_read(tmp_path, monkeypatch):
    run = tmp_path / 'run'
    run.mkdir()
    (run / 'file').write_text('safe')
    outside = tmp_path / 'outside'
    outside.write_text('sk-' + 'Z' * 24)
    original = os.open

    def replaced(path, *args, **kwargs):
        if path == 'file':
            (run / 'file').unlink()
            (run / 'file').symlink_to(outside)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, 'open', replaced)
    result = scan_run(run)
    assert not result['complete'] and not result['findings']
    assert {'file': 'file', 'reason': 'unreadable'} in result['errors']


def test_directory_mutation_is_incomplete(tmp_path, monkeypatch):
    (tmp_path / 'original').write_text('ok')
    original_listdir = os.listdir

    def changing(fd):
        names = original_listdir(fd)
        (tmp_path / 'added').write_text('new')
        return names

    monkeypatch.setattr(os, 'listdir', changing)
    result = scan_run(tmp_path)
    assert not result['complete']
    assert {'file': '.', 'reason': 'changed'} in result['errors']
