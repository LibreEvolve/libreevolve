import ast
import warnings

import pytest

from libreevolve.population.parsimony import MAX_SOURCE_CHARS, measure_program_size
from libreevolve.population.program import Program


def test_measurement_does_not_depend_on_warning_filters():
    program = Program(files={"main.py": "x = 1 is 1\n", "other.py": "y = 2 is 2\n"})
    with warnings.catch_warnings():
        warnings.simplefilter("default")
        expected = measure_program_size(program)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        actual = measure_program_size(program)
    assert expected is not None
    assert actual == expected


def test_smaller_equivalent_functions_have_smaller_measurements():
    short = Program(code="def f(x):\n    return x + 1\n")
    long = Program(code="def f(x):\n    result = x + 1\n    return result\n")
    a, b = measure_program_size(short), measure_program_size(long)
    assert a is not None and b is not None
    assert a.ast_nodes == len(list(ast.walk(ast.parse(short.code))))
    assert a.ast_nodes < b.ast_nodes
    assert (a.effective_lines, b.effective_lines) == (2, 3)


def test_physical_lines_comments_strings_and_continuations():
    code = '''# heading
x = "# not a comment"  # comment
text = """first
# still a string

last"""
value = (1 +  # inline
         2)
a = 1; b = 2
z = 1 + \\
    2
# end
'''
    result = measure_program_size(Program(code=code))
    assert result is not None
    assert result.effective_lines == 9
    assert result.ast_nodes == len(list(ast.walk(ast.parse(code))))


def test_order_python_files_and_ignore_assets():
    files = {"main.py": "x = 1\n", "pkg/helper.py": "y = 2\n", "notes.txt": "not python ("}
    a = Program(files=files, static_files=({"path": "asset.py", "kind": "binary", "bytes": 0, "sha256": "0" * 64},))
    b = Program(files=dict(reversed(list(files.items()))))
    result = measure_program_size(a)
    assert result == measure_program_size(b)
    assert result is not None
    assert result.effective_lines == 2
    assert result.ast_nodes == sum(len(list(ast.walk(ast.parse(files[p])))) for p in ("main.py", "pkg/helper.py"))


@pytest.mark.parametrize("files,primary", [
    ({"main.py": "def broken(:\n"}, "main.py"),
    ({"main.py": "x = 1\n", "bad.py": "x = (\n"}, "main.py"),
    ({"main.py": "x = 1\n", "bad.py": "return 1\n"}, "main.py"),
    ({"main.py": "# only a comment\n"}, "main.py"),
    ({"main.txt": "x = 1\n"}, "main.txt"),
    ({"main.py": "x = '\x00'\n"}, "main.py"),
])
def test_unavailable_for_missing_or_invalid_python(files, primary):
    assert measure_program_size(Program(files=files, primary_file=primary)) is None


def test_equivalent_physical_line_endings():
    results = [
        measure_program_size(Program(code=ending.join(["x=1", "# comment", "y=2", ""])))
        for ending in ("\n", "\r\n", "\r")
    ]
    assert results[0] is not None
    assert results[0].effective_lines == 2
    assert results[0] == results[1] == results[2]


def test_bounded_failure_and_no_partial_result(monkeypatch):
    monkeypatch.setattr("libreevolve.population.parsimony.MAX_SOURCE_CHARS", 10)
    assert measure_program_size(Program(files={"main.py": "x=1\n", "more.py": "y=123456\n"})) is None
    assert MAX_SOURCE_CHARS > 10


def test_parser_resource_failure_is_unavailable(monkeypatch):
    def fail(*args, **kwargs):
        raise RecursionError
    monkeypatch.setattr("libreevolve.population.parsimony.ast.parse", fail)
    assert measure_program_size(Program(code="x=1\n")) is None


def test_ast_node_limit_applies_across_files(monkeypatch):
    monkeypatch.setattr("libreevolve.population.parsimony.MAX_AST_NODES", 8)
    assert measure_program_size(Program(files={"main.py": "x=1\n", "other.py": "y=2\n"})) is None


def test_no_disk_read_or_import_execution(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    program = Program(code="import nonexistent_candidate_module\n")
    result = measure_program_size(program)
    assert result is not None and result.effective_lines == 1
    assert list(tmp_path.iterdir()) == []
