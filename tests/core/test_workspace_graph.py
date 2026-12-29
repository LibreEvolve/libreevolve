import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.workspace_graph import WorkspaceDependencyGraph


def workspace(files):
    return CandidateWorkspace(files, 'main.py')


def fixture_files():
    return {
        'main.py': 'from mathpkg import left, right\n',
        'mathpkg/__init__.py': '',
        'mathpkg/base.py': 'def add(a, b): return a + b\n_hidden = 1\n',
        'mathpkg/left.py': 'from .base import add as plus\n',
        'mathpkg/right.py': 'from .nested import helper\n',
        'mathpkg/nested/__init__.py': '',
        'mathpkg/nested/helper.py': 'from ..base import add\n',
        'unused.py': 'x = 1\n',
        'notes.txt': 'not python',
    }


def test_diamond_relative_imports_aliases_and_determinism():
    files = fixture_files()
    graph = WorkspaceDependencyGraph(workspace(files))
    assert graph.dependencies['mathpkg/left.py'] == ('mathpkg/base.py',)
    assert graph.dependencies['mathpkg/nested/helper.py'] == ('mathpkg/base.py',)
    record = graph.imports['mathpkg/left.py'][0]
    assert (record.module, record.name, record.alias, record.target) == ('mathpkg.base', 'add', 'plus', 'mathpkg/base.py')
    assert graph.exports['mathpkg/base.py'] == ('add',)
    assert graph.dependents(['mathpkg/base.py'], hops=1) == ('mathpkg/left.py', 'mathpkg/nested/helper.py')
    assert graph.dependents(['mathpkg/base.py'], hops=3) == ('main.py', 'mathpkg/left.py', 'mathpkg/nested/helper.py', 'mathpkg/right.py')
    order = graph.topological_order()
    assert order.index('mathpkg/base.py') < order.index('mathpkg/left.py') < order.index('main.py')
    other = WorkspaceDependencyGraph(workspace(dict(reversed(list(files.items())))))
    assert graph.dependencies == other.dependencies
    assert graph.imports == other.imports
    assert order == other.topological_order()


def test_cycles_are_explicit_and_reverse_walk_is_bounded():
    graph = WorkspaceDependencyGraph(workspace({'main.py': 'import a\n', 'a.py': 'import b\n', 'b.py': 'import a\n', 'selfref.py': 'import selfref\n'}))
    assert graph.cycles == (('a.py', 'b.py'), ('selfref.py',))
    with pytest.raises(ValueError, match='cycle'):
        graph.topological_order()
    assert graph.dependents(['a.py'], hops=100) == ('b.py', 'main.py')
    assert graph.dependents(['a.py', 'b.py'], hops=100) == ('main.py',)
    assert graph.dependents(['a.py'], hops=0) == ()
    with pytest.raises(ValueError):
        graph.dependents(['a.py'], hops=-1)
    with pytest.raises(KeyError):
        graph.dependents(['absent.py'])


def test_no_execution_and_exports(tmp_path):
    marker = tmp_path / 'executed'
    files = {'main.py': f'open({str(marker)!r}, "w").write("bad")\nfrom mod import public as p\n',
             'mod.py': '__all__ = ["_private", "public"]\n_private = 1\npublic = 2\n'}
    graph = WorkspaceDependencyGraph(workspace(files))
    assert not marker.exists()
    assert graph.exports['mod.py'] == ('_private', 'public')
    assert graph.dependencies['main.py'] == ('mod.py',)


def test_syntax_errors_do_not_return_partial_graph():
    with pytest.raises(SyntaxError):
        WorkspaceDependencyGraph(workspace({'main.py': 'def broken(:\n'}))


def test_aliases_namespace_and_computed_exports():
    graph = WorkspaceDependencyGraph(workspace({
        'main.py': 'import ns.mod as m\nimport ns.mod\nfrom ns import mod as other\nimport external\n',
        'ns/mod.py': '__all__ = ["hidden"]\n__all__ += extra\npublic = 1\n_hidden = 2\n',
    }))
    assert graph.dependencies['main.py'] == ('ns/mod.py',)
    assert len(graph.imports['main.py']) == 3
    assert graph.exports['ns/mod.py'] == ('public',)
    assert graph.dependents(['ns/mod.py'], 1) == ('main.py',)
