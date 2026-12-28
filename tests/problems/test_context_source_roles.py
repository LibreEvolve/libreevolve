import pytest
import yaml

from libreevolve.core.database import validate_context_sources
from libreevolve.core.evidence_partition import discover_held_out_partition
from libreevolve.core.prompt import _render_context_header
from libreevolve.problems.context_loader import ContextLoadError, ContextLoadFailure, load_context_files


@pytest.fixture
def context(tmp_path):
    path = tmp_path / 'context'
    path.mkdir()
    return path


def manifest(context, data):
    (context / 'context.yaml').write_text(yaml.safe_dump(data), encoding='utf-8')


@pytest.mark.parametrize('policy', ['head', 'bm25_chunks'])
def test_roles_follow_redacted_excerpts(context, policy):
    secret = 'sk-' + 'Z' * 24  # pragma: allowlist secret
    (context / 'tagged.md').write_text('equation ' + secret + ' alpha ' * 1000)
    (context / 'plain.txt').write_text('plain')
    (context / 'excluded.md').write_text('excluded')
    manifest(context, {'excerpt_policy': policy, 'max_chars_per_source': 300,
                       'exclude': ['excluded.md'], 'source_roles': {
                           'tagged.md': 'equations', 'excluded.md': 'literature_pdfs'}})
    files, sources, provenance = load_context_files(context.parent, task_description='equation alpha')
    by_path = {s['path']: s for s in sources}
    assert set(files) == {'tagged.md', 'plain.txt'}
    assert by_path['tagged.md']['source_role'] == {'role': 'equations'}
    assert 'source_role' not in by_path['plain.txt']
    assert by_path['tagged.md']['redacted'] and secret not in files['tagged.md']
    assert by_path['tagged.md']['truncated']
    assert 'role=equations' in _render_context_header('tagged.md', by_path['tagged.md'])
    assert validate_context_sources(sources) == sources
    assert any(s['path'] == 'excluded.md' for s in provenance['skipped'])


@pytest.mark.parametrize('role', ['human_instructions', 'equations', 'code_snippets', 'literature_pdfs', 'background_references'])
def test_all_roles(context, role):
    (context / 'a.md').write_text('text')
    manifest(context, {'source_roles': {'a.md': role}})
    assert load_context_files(context.parent)[1][0]['source_role'] == {'role': role}


@pytest.mark.parametrize('value', [None, [], 'equations', {'a.md': 'unknown'}, {'a.md': None}, {1: 'equations'}])
def test_invalid_mapping_or_role(context, value):
    manifest(context, {'source_roles': value})
    with pytest.raises(ContextLoadError) as exc:
        load_context_files(context.parent)
    assert exc.value.code == ContextLoadFailure.MANIFEST_INVALID


@pytest.mark.parametrize('name', ['../a.md', '/a.md', 'C:/a.md', 'a//b.md', 'a/./b.md', 'a\\b.md', '*.md', 'CON.txt', 'token=abcdef.txt'])
def test_unsafe_keys(context, name):
    manifest(context, {'source_roles': {name: 'equations'}})
    with pytest.raises(ContextLoadError):
        load_context_files(context.parent)


def test_duplicate_keys(context):
    (context / 'context.yaml').write_text('source_roles:\n  a.md: equations\n  a.md: code_snippets\n')
    with pytest.raises(ContextLoadError) as exc:
        load_context_files(context.parent)
    assert exc.value.code == ContextLoadFailure.MANIFEST_INVALID


def test_held_out_copy_remains_forbidden(context):
    held = context.parent / 'held_out'
    held.mkdir()
    (held / 'case.txt').write_text('private case content')
    (context / 'copy.txt').write_text('private case content')
    manifest(context, {'source_roles': {'copy.txt': 'background_references'}, 'on_source_failure': 'skip'})
    partition = discover_held_out_partition(context.parent)
    assert partition is not None
    with pytest.raises(ContextLoadError) as exc:
        load_context_files(context.parent, held_out=partition)
    assert exc.value.code == ContextLoadFailure.HELD_OUT_COPY


def test_legacy_manifest_has_no_role_metadata(context):
    (context / 'a.md').write_text('text')
    files, sources, policy = load_context_files(context.parent)
    manifest(context, {})
    files2, sources2, policy2 = load_context_files(context.parent)
    assert files == files2 and sources == sources2
    assert 'source_role' not in sources[0] and 'source_roles' not in policy
    assert {**policy, 'manifest': 'context.yaml'} == policy2


def test_names_match_exactly_and_normalized_duplicates_are_rejected(context):
    (context / 'café.md').write_text('text')
    manifest(context, {'source_roles': {'cafe\u0301.md': 'equations'}})
    assert 'source_role' not in load_context_files(context.parent)[1][0]
    manifest(context, {'source_roles': {'cafe\u0301.md': 'equations', 'café.md': 'equations'}})
    with pytest.raises(ContextLoadError) as exc:
        load_context_files(context.parent)
    assert exc.value.code == ContextLoadFailure.DUPLICATE_PATH
