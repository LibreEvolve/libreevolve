import pytest

import libreevolve.core.nested_param_opt as nested_param_opt
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.nested_param_opt import (
    extract_parameters,
    rewrite_parameters,
)


def workspace(code: str) -> CandidateWorkspace:
    return CandidateWorkspace.from_code(code)


def test_extracts_and_rewrites_signed_literal_without_touching_other_bytes():
    source = (
        "# π stays here\r\n"
        "# EVOLVE-BLOCK-START\r\n"
        "# EVOLVE-PARAM gain=-1.5 bounds=(-2, 3)\r\n"
        "gain = -1.5  # preserve this\r\n"
        "# EVOLVE-BLOCK-END\r\n"
    )
    original = workspace(source)

    (parameter,) = extract_parameters(original)
    changed = rewrite_parameters(original, {"gain": 2.25})

    assert (parameter.name, parameter.value, parameter.lower, parameter.upper) == (
        "gain", -1.5, -2.0, 3.0
    )
    assert changed is not original
    assert changed.code == source.replace("gain=-1.5", "gain=2.25").replace(
        "gain = -1.5", "gain = 2.25"
    )
    assert original.code == source


def test_ignores_fake_annotations_inside_strings_and_requires_real_comment_token():
    source = '''# EVOLVE-BLOCK-START
message = "# EVOLVE-PARAM fake=1 bounds=(0, 2)"
# EVOLVE-PARAM real=1 bounds=(0, 2)
real = 1
# EVOLVE-BLOCK-END
'''
    (parameter,) = extract_parameters(workspace(source))
    assert parameter.name == "real"


def test_parameter_keyword_is_a_valid_block_name():
    source = (
        "# EVOLVE-BLOCK-START EVOLVE-PARAM\n"
        "# EVOLVE-PARAM x=1 bounds=(0, 2)\n"
        "x=1\n"
        "# EVOLVE-BLOCK-END\n"
    )
    candidate = workspace(source)
    assert [p.name for p in extract_parameters(candidate)] == ["x"]
    assert rewrite_parameters(candidate, {"x": 2}).code == source.replace("x=1", "x=2")


@pytest.mark.parametrize("comment", [
    "# See EVOLVE-PARAM for adjustable values.",
    "# EVOLVE-PARAMETERS are optional.",
    "#EVOLVE-PARAM_extra",
])
def test_ignores_parameter_mentions_in_helper_comments(comment):
    source = "# EVOLVE-BLOCK-START\n# EVOLVE-PARAM x=1 bounds=(0, 2)\nx=1\n# EVOLVE-BLOCK-END\n"
    helper = f"{comment}\ny=-1\n"
    candidate = CandidateWorkspace({"main.py": source, "helper.py": helper}, "main.py")
    assert [p.name for p in extract_parameters(candidate)] == ["x"]
    assert rewrite_parameters(candidate, {"x": 2}).files == {
        "main.py": source.replace("x=1", "x=2"),
        "helper.py": helper,
    }


@pytest.mark.parametrize("comment", ["#EVOLVE-PARAM", "# \tEVOLVE-PARAM: x=1", "# EVOLVE-PARAM x=1"])
def test_rejects_malformed_parameter_keyword_comments(comment):
    with pytest.raises(ValueError, match="malformed EVOLVE-PARAM"):
        extract_parameters(workspace(comment + "\n"))


def test_skips_assignment_analysis_without_declarations(monkeypatch):
    def unexpected_analysis(*args):
        pytest.fail("analyzed assignments in a file without declarations")

    monkeypatch.setattr(nested_param_opt, "_bindings", unexpected_analysis)
    monkeypatch.setattr(nested_param_opt, "_numeric_assignment", unexpected_analysis)
    source = 'message = "# EVOLVE-PARAM x=-1 bounds=(-2, 2)"\n' + "x=-1\n" * 100
    assert extract_parameters(workspace(source)) == ()


def test_ast_positions_use_precomputed_line_offsets():
    class NoSplit(str):
        def split(self, *args, **kwargs):
            pytest.fail("split the entire source for an AST position")

    source = NoSplit("# first\n'界'; x=-1\n# last")
    offsets = nested_param_opt._line_offsets(source)
    column = len("'界'; x=".encode("utf-8"))
    assert nested_param_opt._absolute(source, offsets, 2, column) == source.index("-1")


def test_signed_assignments_do_not_rescan_source(monkeypatch):
    def unexpected_scan(*args):
        pytest.fail("ast.get_source_segment splits the whole file on each call")

    monkeypatch.setattr(nested_param_opt.ast, "get_source_segment", unexpected_scan)
    source = "x=-1\r\n" * 100 + (
        "# EVOLVE-BLOCK-START\r\n"
        "# EVOLVE-PARAM x=+1 bounds=(-2, 2)\r\n"
        "'界'; x=+1  # keep\r\n"
        "# EVOLVE-BLOCK-END\r\n"
    )
    assert rewrite_parameters(workspace(source), {"x": -2}).code == source.replace("x=+1", "x=-2")


@pytest.mark.parametrize(
    "declaration, assignment",
    [
        ("x=1 bounds=(0, 2)", "x = 1 + 0"),
        ("x=1 bounds=(0, 2)", "x = 1\nx = 1"),
        ("x=1 bounds=(0, 2)", "x = 3"),
        ("x=nan bounds=(0, 2)", "x = 1"),
        ("x=1 bounds=(2, 0)", "x = 1"),
    ],
)
def test_rejects_invalid_declarations(declaration, assignment):
    source = (
        "# EVOLVE-BLOCK-START\n"
        f"# EVOLVE-PARAM {declaration}\n{assignment}\n"
        "# EVOLVE-BLOCK-END\n"
    )
    with pytest.raises(ValueError):
        extract_parameters(workspace(source))


def test_rejects_duplicate_names_across_workspace_files():
    line = "# EVOLVE-BLOCK-START\n# EVOLVE-PARAM x=1 bounds=(0, 2)\nx=1\n# EVOLVE-BLOCK-END\n"
    candidate = CandidateWorkspace({"a.py": line, "b.py": line}, "a.py")
    with pytest.raises(ValueError, match="duplicate"):
        extract_parameters(candidate)


def test_rejects_out_of_range_updates_and_unknown_names():
    source = "# EVOLVE-BLOCK-START\n# EVOLVE-PARAM x=1 bounds=(0, 2)\nx=1\n# EVOLVE-BLOCK-END\n"
    candidate = workspace(source)
    for values in ({"x": 3}, {"missing": 1}, {"x": float("inf")}):
        with pytest.raises(ValueError):
            rewrite_parameters(candidate, values)


def test_rewrite_refuses_structural_or_syntax_changes_and_preserves_other_files():
    source = "# EVOLVE-BLOCK-START\n# EVOLVE-PARAM x=1 bounds=(0, 2)\nx=1\n# EVOLVE-BLOCK-END\n"
    candidate = CandidateWorkspace({"main.py": source, "helper.py": "# bytes\r\ny=4\r\n"}, "main.py")
    assert rewrite_parameters(candidate, {"x": 1.5}).files["helper.py"] == candidate.files["helper.py"]
    with pytest.raises(ValueError):
        rewrite_parameters(candidate, {"x": "__import__('os').system('false')"})


def test_partial_update_keeps_all_declarations_valid_and_reextractable():
    source = (
        "# EVOLVE-BLOCK-START\n"
        "# EVOLVE-PARAM x=1 bounds=(0, 2)\nx=1\n"
        "# EVOLVE-PARAM y=-2 bounds=(-3, 0)\ny=-2\n"
        "# EVOLVE-BLOCK-END\n"
    )
    child = rewrite_parameters(workspace(source), {"x": 1.25})
    parameters = {item.name: item.value for item in extract_parameters(child)}
    assert parameters == {"x": 1.25, "y": -2.0}


def test_annotation_and_assignment_must_agree():
    source = "# EVOLVE-BLOCK-START\n# EVOLVE-PARAM x=1 bounds=(0, 2)\nx=1.1\n# EVOLVE-BLOCK-END\n"
    with pytest.raises(ValueError, match="mismatch"):
        extract_parameters(workspace(source))


@pytest.mark.parametrize("literal", ["-(1  # keep\r\n)", "- 1", "+(1)"])
def test_rejects_noncontiguous_signed_literals_without_changing_bytes(literal):
    source = (
        "# EVOLVE-BLOCK-START\r\n"
        "# EVOLVE-PARAM x=-1 bounds=(-2, 2)\r\n"
        f"x = {literal}\r\n"
        "# EVOLVE-BLOCK-END\r\n"
    )
    candidate = workspace(source)
    with pytest.raises(ValueError):
        rewrite_parameters(candidate, {"x": 2})
    assert candidate.code == source


def test_declaration_value_offset_skips_digits_in_name_and_whitespace():
    source = "# EVOLVE-BLOCK-START\n#  EVOLVE-PARAM rate1=1 bounds=(0, 3)  \nrate1 = 1\n# EVOLVE-BLOCK-END\n"
    changed = rewrite_parameters(workspace(source), {"rate1": 2})
    assert changed.code == source.replace("rate1=1", "rate1=2").replace("rate1 = 1", "rate1 = 2")


@pytest.mark.parametrize("other", ["x = compute()", "x = y = 3", "x += 1", "for x in []:\n    pass", "del x", "import x"])
def test_rejects_competing_bindings(other):
    source = f"# EVOLVE-BLOCK-START\n# EVOLVE-PARAM x=1 bounds=(0, 3)\nx = 1\n{other}\n# EVOLVE-BLOCK-END\n"
    with pytest.raises(ValueError, match="unambiguous"):
        extract_parameters(workspace(source))


@pytest.mark.parametrize("suffix", ["# EVOLVE-BLOCK-END\n", "# EVOLVE-BLOCK-START\n"])
def test_rejects_malformed_markers_after_valid_block(suffix):
    source = "# EVOLVE-BLOCK-START\n# EVOLVE-PARAM x=1 bounds=(0, 2)\nx=1\n# EVOLVE-BLOCK-END\n" + suffix
    with pytest.raises(ValueError, match="malformed_evolve_blocks"):
        rewrite_parameters(workspace(source), {"x": 2})


def test_large_integers_are_compared_and_rewritten_exactly():
    limit = 9007199254740992
    source = f"# EVOLVE-BLOCK-START\n# EVOLVE-PARAM x={limit} bounds=(0, {limit})\nx={limit}\n# EVOLVE-BLOCK-END\n"
    with pytest.raises(ValueError, match="mismatch"):
        extract_parameters(workspace(source.replace(f"x={limit}\n", f"x={limit + 1}\n")))
    with pytest.raises(ValueError, match="outside bounds"):
        rewrite_parameters(workspace(source), {"x": limit + 1})
    wider = source.replace(f"bounds=(0, {limit})", f"bounds=(0, {limit + 2})")
    child = rewrite_parameters(workspace(wider), {"x": limit + 1})
    assert extract_parameters(child)[0].value == limit + 1
    assert child.code == wider.replace(f"x={limit}", f"x={limit + 1}")


def test_large_integer_bounds_are_exact():
    limit = 9007199254740992
    source = f"# EVOLVE-BLOCK-START\n# EVOLVE-PARAM x={limit + 1} bounds=(0, {limit})\nx={limit + 1}\n# EVOLVE-BLOCK-END\n"
    with pytest.raises(ValueError, match="bounds"):
        extract_parameters(workspace(source))


def test_unicode_line_separator_in_comment_does_not_shift_assignment_offsets():
    source = "# note\u2028still a comment\n# EVOLVE-BLOCK-START\n# EVOLVE-PARAM x=1 bounds=(0, 2)\nx=1\n# EVOLVE-BLOCK-END\n"
    assert rewrite_parameters(workspace(source), {"x": 2}).code == source.replace("x=1", "x=2")


@pytest.mark.parametrize("ending", ["\n", "\r"])
def test_lone_cr_competing_binding_is_rejected(ending):
    source = ending.join([
        "# EVOLVE-BLOCK-START", "# EVOLVE-PARAM x=1 bounds=(0, 3)",
        "x=1\rx=compute()", "# EVOLVE-BLOCK-END", "",
    ])
    with pytest.raises(ValueError, match="unambiguous"):
        extract_parameters(workspace(source))


@pytest.mark.parametrize("ending", ["\r", "\r\n"])
def test_rewrite_preserves_line_endings_and_unicode(ending):
    source = ending.join([
        "# π", "# EVOLVE-BLOCK-START", "# EVOLVE-PARAM x=-1 bounds=(-2, 3)",
        "x=-1", "# EVOLVE-BLOCK-END", "",
    ])
    assert rewrite_parameters(workspace(source), {"x": 2}).code == source.replace("x=-1", "x=2")


@pytest.mark.parametrize("base", [int, float])
def test_rejects_numeric_subclasses_with_misleading_repr(base):
    class Misleading(base):
        def __repr__(self):
            return "2"

    source = "# EVOLVE-BLOCK-START\n# EVOLVE-PARAM x=1 bounds=(0, 3)\nx=1\n# EVOLVE-BLOCK-END\n"
    with pytest.raises(ValueError, match="finite numeric"):
        rewrite_parameters(workspace(source), {"x": Misleading(1)})


@pytest.mark.parametrize("base", [int, float])
def test_rejects_numeric_subclasses_that_compare_equal_to_builtin_types(base):
    class EqualToBase(type):
        def __eq__(cls, other):
            return other is base

    class Misleading(base, metaclass=EqualToBase):
        def __repr__(self):
            return "2\t"

    source = "# EVOLVE-BLOCK-START\n# EVOLVE-PARAM x=1 bounds=(0, 3)\nx=1\n# EVOLVE-BLOCK-END\n"
    with pytest.raises(ValueError, match="finite numeric"):
        rewrite_parameters(workspace(source), {"x": Misleading(2)})


def test_rewrite_checks_rescanned_value_against_request(monkeypatch):
    source = "# EVOLVE-BLOCK-START\n# EVOLVE-PARAM x=1 bounds=(0, 3)\nx=1\n# EVOLVE-BLOCK-END\n"
    real_scan = nested_param_opt._scan_file

    def wrong_rescan(path, code):
        if "x=2" in code:
            code = code.replace("x=2", "x=3")
        return real_scan(path, code)

    monkeypatch.setattr(nested_param_opt, "_scan_file", wrong_rescan)
    with pytest.raises(ValueError, match="value mismatch"):
        rewrite_parameters(workspace(source), {"x": 2})


def test_wildcard_import_can_rebind_pi_in_parameter_block():
    source = (
        "# EVOLVE-BLOCK-START\n"
        "# EVOLVE-PARAM pi=1 bounds=(0, 2)\n"
        "pi = 1\n"
        "from math import *\n"
        "# EVOLVE-BLOCK-END\n"
    )
    with pytest.raises(ValueError, match="unambiguous"):
        rewrite_parameters(workspace(source), {"pi": 2})


@pytest.mark.parametrize("prefix", ["a" * 40, "界" * 40])
def test_assignment_cannot_precede_trailing_declaration(prefix):
    source = (
        "# EVOLVE-BLOCK-START\n"
        f"'{prefix}'; x=1  # EVOLVE-PARAM x=1 bounds=(0, 2)\n"
        "# EVOLVE-BLOCK-END\n"
    )
    with pytest.raises(ValueError, match="precedes"):
        extract_parameters(workspace(source))


def test_rewrite_compiles_changed_module_without_executing_it():
    source = (
        "# EVOLVE-BLOCK-START\n"
        "# EVOLVE-PARAM x=1 bounds=(0, 2)\n"
        "x=1\n"
        "# EVOLVE-BLOCK-END\n"
        "raise RuntimeError('must not execute')\n"
    )
    assert rewrite_parameters(workspace(source), {"x": 2}).code == source.replace("x=1", "x=2")
    with pytest.raises(ValueError, match="cannot compile") as error:
        rewrite_parameters(workspace(source + "return 1\n"), {"x": 2})
    assert isinstance(error.value.__cause__, SyntaxError)


@pytest.mark.parametrize("name, other", [("__x", "_C__x"), ("_C__x", "__x")])
def test_rejects_mangled_class_binding_collisions(name, other):
    source = (
        "class _C:\n"
        "    # EVOLVE-BLOCK-START\n"
        f"    # EVOLVE-PARAM {name}=1 bounds=(0, 3)\n"
        f"    {name}=1\n"
        f"    {other}=3\n"
        "    # EVOLVE-BLOCK-END\n"
    )
    with pytest.raises(ValueError, match="unambiguous"):
        rewrite_parameters(workspace(source), {name: 2})


@pytest.mark.parametrize("before, inside", [
    ("", "pi as x"),
    ("pi", "as x"),
    ("pi as", "x"),
])
def test_import_alias_crossing_block_start_is_a_binding(before, inside):
    source = (
        f"from math import ({before}\n"
        "# EVOLVE-BLOCK-START\n"
        f"    {inside})\n"
        "# EVOLVE-PARAM x=1 bounds=(0, 3)\n"
        "x=1\n"
        "# EVOLVE-BLOCK-END\n"
    )
    with pytest.raises(ValueError, match="unambiguous"):
        extract_parameters(workspace(source))


def test_python_grammar_controls_rewrites_and_duplicate_detection():
    source = "# EVOLVE-BLOCK-START\n# EVOLVE-PARAM x=1 bounds=(0, 3)\nx=1\n# EVOLVE-BLOCK-END\n"
    duplicate = CandidateWorkspace({"a.py": source, "b.PY": source}, "a.py")
    with pytest.raises(ValueError, match="duplicate"):
        extract_parameters(duplicate)
    candidate = CandidateWorkspace({"b.Py": source}, "b.Py")
    assert rewrite_parameters(candidate, {"x": 2}).code == source.replace("x=1", "x=2")


@pytest.mark.parametrize("encoding", ["ascii", "latin-1", "unknown-encoding"])
def test_incompatible_materialized_source_encoding_is_rejected(encoding):
    source = (
        f"# coding: {encoding}\n"
        "# π\n"
        "# EVOLVE-BLOCK-START\n"
        "# EVOLVE-PARAM x=1 bounds=(0, 3)\n"
        "x=1\n"
        "# EVOLVE-BLOCK-END\n"
        "raise RuntimeError('must not execute')\n"
    )
    with pytest.raises(ValueError, match="cannot compile"):
        rewrite_parameters(workspace(source), {"x": 2})


@pytest.mark.parametrize("header", [
    "try:\n    pass\nexcept (Exception\n# EVOLVE-BLOCK-START\n) as x:",
    "match value:\n    case (1\n    # EVOLVE-BLOCK-START\n    ) as x:",
    "match value:\n    case {\n    # EVOLVE-BLOCK-START\n        **x}:",
])
def test_multiline_capture_inside_block_is_a_binding(header):
    source = (
        f"{header}\n"
        "        # EVOLVE-PARAM x=1 bounds=(0, 3)\n"
        "        x=1\n"
        "        # EVOLVE-BLOCK-END\n"
    )
    with pytest.raises(ValueError, match="unambiguous"):
        extract_parameters(workspace(source))


def test_rejects_repeated_updates_before_shorter_edits_can_remove_comments():
    class RepeatedItems(dict):
        def items(self):
            yield from super().items()
            yield from super().items()

    source = (
        "# EVOLVE-BLOCK-START\n"
        "# EVOLVE-PARAM x=1000    bounds=(0, 2000)\n"
        "x=1000#hi\n"
        "# EVOLVE-BLOCK-END\n"
    )
    candidate = workspace(source)
    with pytest.raises(ValueError, match="duplicate"):
        rewrite_parameters(candidate, RepeatedItems(x=2))
    assert rewrite_parameters(candidate, {"x": 2}).code == source.replace("1000", "2")


def test_rewrite_uses_workspace_snapshot_before_iterating_updates():
    source = (
        "# EVOLVE-BLOCK-START\n"
        "# EVOLVE-PARAM x=1000 bounds=(0, 2000)\n"
        "x=1000#hi\n"
        "# EVOLVE-BLOCK-END\n"
    )
    candidate = CandidateWorkspace(files={"main.py": source, "notes.txt": "original"})

    class MutatingUpdates(dict):
        def items(self):
            candidate.files["main.py"] = source.replace("1000#hi", "1#hi")
            candidate.files["notes.txt"] = "changed"
            candidate.primary_file = "notes.txt"
            yield from super().items()

    child = rewrite_parameters(candidate, MutatingUpdates(x=2))

    assert child.files["main.py"] == source.replace("1000", "2")
    assert child.files["notes.txt"] == "original"
    assert child.primary_file == "main.py"


def test_rewrite_preserves_comments_with_overridden_source_slicing():
    class MisleadingSource(str):
        def __getitem__(self, index):
            return super().__getitem__(index).replace("# keep", "# lost")

        def __str__(self):
            return self.replace("# keep", "# lost")

    source = (
        "# EVOLVE-BLOCK-START\r\n"
        "# EVOLVE-PARAM x=1 bounds=(0, 2)\r\n"
        "x=1  # keep\r\n"
        "# EVOLVE-BLOCK-END\r\n"
    )
    candidate = workspace(MisleadingSource(source))
    child = rewrite_parameters(candidate, {"x": 2})

    assert child.code == source.replace("x=1", "x=2")
    assert candidate.code == source


def test_extraction_uses_plain_source_for_block_slices():
    class UnsliceableSource(str):
        def __getitem__(self, index):
            raise AssertionError("called source subclass while scanning blocks")

    source = "# EVOLVE-BLOCK-START\n# EVOLVE-PARAM x=1 bounds=(0, 2)\nx=1\n# EVOLVE-BLOCK-END\n"
    assert extract_parameters(workspace(UnsliceableSource(source))) == extract_parameters(workspace(source))


def test_update_name_cannot_impersonate_a_declared_parameter():
    class MisleadingName(str):
        def __hash__(self):
            return hash("x")

        def __eq__(self, other):
            return other == "x"

    source = "# EVOLVE-BLOCK-START\n# EVOLVE-PARAM x=1 bounds=(0, 2)\nx=1\n# EVOLVE-BLOCK-END\n"
    with pytest.raises(ValueError, match="unknown parameter"):
        rewrite_parameters(workspace(source), {MisleadingName("missing"): 2})
