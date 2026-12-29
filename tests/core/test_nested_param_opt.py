import pytest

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
