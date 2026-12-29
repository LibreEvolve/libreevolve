"""Language-aware EVOLVE-BLOCK marker grammars (issue #291).

All checks are text-level: no compiler, interpreter or model is involved.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from libreevolve.core.candidate import (
    CandidateWorkspace,
    WorkspaceTopologyOp,
    apply_candidate_mutation,
    apply_workspace_mutation,
    apply_workspace_topology,
    extract_evolve_blocks,
    extract_evolve_skeleton,
    validate_evolve_blocks,
    validate_skeleton_preserved,
    validate_untouched_files,
    validate_workspace_evolve_blocks,
)
from libreevolve.core.text_edit_regions import (
    LANGUAGE_COMMENT_GRAMMARS,
    PYTHON_GRAMMAR,
    C_GRAMMAR,
    comment_grammar_for_path,
    find_language_markers,
    split_text_lines,
)
from libreevolve.population.program import Program
from libreevolve.problems.loader import load_problem


REQUIRED_EXTENSIONS = (
    ".py", ".c", ".h", ".cpp", ".hpp", ".cu", ".rs", ".v", ".sv", ".sql", ".yaml", ".md",
)

# One well-formed two-region file per supported non-Python extension. Each
# region interior holds the line ``BODY_<name>`` so edits are uniform.
_LINE_STYLE = {
    ".c": "//", ".h": "//", ".cpp": "//", ".hpp": "//", ".cu": "//",
    ".rs": "//", ".v": "//", ".sv": "//", ".sql": "--", ".yaml": "#",
}
_BLOCK_STYLE = {
    ".c": ("/*", "*/"), ".h": ("/*", "*/"), ".cpp": ("/*", "*/"),
    ".hpp": ("/*", "*/"), ".cu": ("/*", "*/"), ".rs": ("/*", "*/"),
    ".v": ("/*", "*/"), ".sv": ("/*", "*/"), ".sql": ("/*", "*/"),
    ".md": ("<!--", "-->"),
}
_PROLOGUE = {
    ".c": "#include <stdio.h>\nstatic int keep = 1;\n",
    ".h": "#pragma once\nint api(void);\n",
    ".cpp": "#include <vector>\nnamespace k { int keep = 1; }\n",
    ".hpp": "#pragma once\ntemplate <class T> T id(T x) { return x; }\n",
    ".cu": "__global__ void kernel(float* x) {\n  int i = threadIdx.x;\n",
    ".rs": "fn keep<'a>(s: &'a str) -> char { '\"' }\n",
    ".v": "module top(input clk);\n  wire [7:0] x = 8'hFF;\n",
    ".sv": "module top(input logic clk);\n  logic [7:0] x = 8'hFF;\n",
    ".sql": "CREATE TABLE t (name TEXT DEFAULT 'it''s');\n",
    ".yaml": "name: demo\nnote: 'quoted # not a comment'\n",
    ".md": "# Title\n\nIntro with `<!--` inline code.\n",
}
NON_PYTHON_EXTENSIONS = tuple(ext for ext in REQUIRED_EXTENSIONS if ext != ".py")


def _line_marker(ext: str, kind: str, name: str | None = None) -> str:
    suffix = f" {name}" if name else ""
    if ext in _LINE_STYLE:
        return f"{_LINE_STYLE[ext]} EVOLVE-BLOCK-{kind}{suffix}\n"
    opener, closer = _BLOCK_STYLE[ext]
    return f"{opener} EVOLVE-BLOCK-{kind}{suffix} {closer}\n"


def _block_marker(ext: str, kind: str, name: str | None = None) -> str:
    opener, closer = _BLOCK_STYLE[ext]
    suffix = f" {name}" if name else ""
    return f"  {opener} EVOLVE-BLOCK-{kind}{suffix} {closer}  \n"


def _source(ext: str, *, newline: str = "\n") -> str:
    text = (
        _PROLOGUE[ext]
        + _line_marker(ext, "START", "first")
        + "BODY_first\n"
        + _line_marker(ext, "END")
        + "between\n"
        + (_block_marker(ext, "START", "second") if ext in _BLOCK_STYLE else _line_marker(ext, "START", "second"))
        + "BODY_second\n"
        + (_block_marker(ext, "END") if ext in _BLOCK_STYLE else _line_marker(ext, "END"))
        + "epilogue\n"
    )
    return text.replace("\n", newline)


def _diff(search: str, replace: str) -> str:
    return f"<<<<<<< SEARCH\n{search}\n=======\n{replace}\n>>>>>>> REPLACE\n"


# --- grammar table ---------------------------------------------------------


def test_grammar_table_covers_required_extensions():
    for ext in REQUIRED_EXTENSIONS:
        assert ext in LANGUAGE_COMMENT_GRAMMARS
        assert comment_grammar_for_path(f"src/file{ext}") is LANGUAGE_COMMENT_GRAMMARS[ext]
    assert comment_grammar_for_path("main.py") is PYTHON_GRAMMAR
    assert comment_grammar_for_path("kernels/triton_kernel.py") is PYTHON_GRAMMAR
    assert comment_grammar_for_path("a.cu").language == "cuda"
    assert comment_grammar_for_path("a.sv").language == "verilog"
    assert comment_grammar_for_path("a.md").block_comments == (("<!--", "-->"),)
    assert comment_grammar_for_path("a.sql").line_comments == ("--",)


def test_grammar_lookup_is_case_insensitive_and_separator_neutral():
    assert comment_grammar_for_path("SRC\\KERNEL.CU") is LANGUAGE_COMMENT_GRAMMARS[".cu"]
    assert comment_grammar_for_path("dir.c/readme") is None
    for unsupported in ("script.js", "notes.txt", "Makefile", ".c", "archive.tar.gz"):
        assert comment_grammar_for_path(unsupported) is None
    with pytest.raises(TypeError):
        comment_grammar_for_path(None)  # type: ignore[arg-type]


def test_grammar_table_is_read_only():
    with pytest.raises(TypeError):
        LANGUAGE_COMMENT_GRAMMARS[".js"] = C_GRAMMAR  # type: ignore[index]


def test_find_language_markers_leaves_python_to_tokenizer():
    with pytest.raises(ValueError):
        find_language_markers("# EVOLVE-BLOCK-START\n", PYTHON_GRAMMAR)
    with pytest.raises(TypeError):
        find_language_markers(None, C_GRAMMAR)  # type: ignore[arg-type]


def test_split_text_lines_keeps_every_character():
    text = "a\r\nb\rc\n\x0cd e"
    assert split_text_lines(text) == ["a\r\n", "b\r", "c\n", "\x0cd e"]
    assert "".join(split_text_lines(text)) == text
    assert split_text_lines("") == []


# --- well-formed regions and skeleton hashes --------------------------------


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("ext", NON_PYTHON_EXTENSIONS)
def test_regions_parse_for_every_language(ext, newline):
    code = _source(ext, newline=newline)
    path = f"pkg/file{ext}"
    assert validate_evolve_blocks(code, path=path) is None
    blocks = extract_evolve_blocks(code, path=path)
    assert [block.name for block in blocks] == ["first", "second"]
    # The interior excludes its last line terminator for LF and CRLF alike (#656).
    assert [block.content for block in blocks] == ["BODY_first", "BODY_second"]
    skeleton = extract_evolve_skeleton(code, path=path)
    assert skeleton is not None
    assert "".join(skeleton.fixed_segments) + "BODY_first" + "BODY_second" != code
    assert len(skeleton.sha256()) == 64


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("ext", NON_PYTHON_EXTENSIONS)
def test_interior_edit_keeps_skeleton_hash(ext, newline):
    code = _source(ext, newline=newline)
    path = f"file{ext}"
    before = extract_evolve_skeleton(code, path=path)

    diffed, err = apply_candidate_mutation(
        code, _diff("BODY_second", "EDITED_second"), "diff", path=path
    )
    assert err is None
    assert "EDITED_second" in diffed
    assert extract_evolve_skeleton(diffed, path=path).sha256() == before.sha256()

    full, err = apply_candidate_mutation(
        code,
        "<<<BLOCK first\nNEW_first\n>>>BLOCK\n",
        "full",
        path=path,
    )
    assert err is None
    assert "NEW_first" in full
    assert extract_evolve_skeleton(full, path=path).sha256() == before.sha256()
    assert validate_skeleton_preserved(code, full, path=path) is None


@pytest.mark.parametrize("ext", NON_PYTHON_EXTENSIONS)
def test_skeleton_edits_are_rejected_before_admission(ext):
    code = _source(ext)
    path = f"file{ext}"
    before = extract_evolve_skeleton(code, path=path).sha256()

    changed = code.replace("between\n", "altered\n")
    assert extract_evolve_skeleton(changed, path=path).sha256() != before
    assert validate_skeleton_preserved(code, changed, path=path) == (
        "skeleton_violation:fixed_text_changed"
    )
    assert validate_skeleton_preserved(
        code, code.replace("\n", "\r\n"), path=path
    ) == "skeleton_violation:fixed_text_changed"

    result, err = apply_candidate_mutation(
        code, _diff("epilogue", "rewritten"), "diff", path=path
    )
    assert result == code
    assert err == "skeleton_violation:search_outside_evolve_blocks"

    original = CandidateWorkspace({path: code, "main.py": "x = 1\n"}, "main.py")
    tampered = CandidateWorkspace({path: changed, "main.py": "x = 1\n"}, "main.py")
    edited = CandidateWorkspace(
        {path: code.replace("BODY_first", "EDITED"), "main.py": "x = 1\n"}, "main.py"
    )
    assert validate_untouched_files(original, tampered, [path]) == (
        f"{path}:skeleton_violation:fixed_text_changed"
    )
    assert validate_untouched_files(original, edited, [path]) is None


@pytest.mark.parametrize("ext", NON_PYTHON_EXTENSIONS)
def test_workspace_mutation_routes_by_file_extension(ext):
    path = f"src/file{ext}"
    code = _source(ext)
    workspace = CandidateWorkspace({"main.py": "x = 1\n", path: code}, "main.py")

    child, err = apply_workspace_mutation(
        workspace,
        f"<<<FILE {path}\n{_diff('BODY_first', 'EDITED_first')}>>>FILE\n",
        "diff",
        editable_paths=[path],
    )
    assert err is None
    assert "EDITED_first" in child.files[path]

    rejected, err = apply_workspace_mutation(
        workspace,
        f"<<<FILE {path}\n{_diff('between', 'changed')}>>>FILE\n",
        "diff",
        editable_paths=[path],
    )
    assert rejected is workspace
    assert err == f"{path}:skeleton_violation:search_outside_evolve_blocks"


@pytest.mark.parametrize("ext", NON_PYTHON_EXTENSIONS)
def test_marked_files_cannot_be_deleted_or_moved(ext):
    path = f"file{ext}"
    workspace = CandidateWorkspace({"main.py": "x = 1\n", path: _source(ext)}, "main.py")
    _, err = apply_workspace_topology(workspace, [WorkspaceTopologyOp.delete(path)])
    assert err == f"{path}:skeleton_violation:fixed_skeleton_file_deleted"
    _, err = apply_workspace_topology(
        workspace, [WorkspaceTopologyOp.rename(path, f"moved{ext}")]
    )
    assert err == f"{path}:skeleton_violation:fixed_skeleton_file_moved"


def test_primary_file_in_another_language_uses_its_grammar():
    code = _source(".rs")
    workspace = CandidateWorkspace({"lib.rs": code}, "lib.rs")
    child, err = apply_workspace_mutation(
        workspace, "<<<BLOCK second\nNEW\n>>>BLOCK\n", "full"
    )
    assert err is None
    assert "\nNEW\n" in child.files["lib.rs"]
    assert "BODY_first" in child.files["lib.rs"]


# --- malformed and nested markers fail closed -------------------------------


def _malformed_cases(ext: str) -> dict[str, tuple[str, str]]:
    start = _line_marker(ext, "START", "core")
    end = _line_marker(ext, "END")
    keyword_line = start.split("EVOLVE-BLOCK")[0]
    return {
        "nested": (start + "a\n" + _line_marker(ext, "START", "inner") + end + end, "nested_start"),
        "orphan_end": ("a\n" + end, "orphan_end"),
        "missing_end": (start + "a\n", "missing_end"),
        "duplicate": (start + end + start + end, "duplicate_name"),
        "named_end": (start + _line_marker(ext, "END", "core"), "invalid_end_marker"),
        "invalid_name": (_line_marker(ext, "START", "bad/name") + end, "invalid_name"),
        "trailing_text": (start.rstrip("\n") + " extra words\n" + end, "malformed_marker"),
        "no_space": (start.replace(keyword_line + "EVOLVE", keyword_line.rstrip() + "EVOLVE"), "malformed_marker"),
        "bare_keyword": ("EVOLVE-BLOCK-START core\n" + end, "malformed_marker"),
        "typo": (start.replace("START", "STARTS") + end, "malformed_marker"),
    }


def test_code_text_after_a_marker_comment_fails_closed():
    code = "/* EVOLVE-BLOCK-START */ int x;\n/* EVOLVE-BLOCK-END */\n"
    assert validate_evolve_blocks(code, path="a.c") == "malformed_marker"


@pytest.mark.parametrize("ext", NON_PYTHON_EXTENSIONS)
def test_malformed_markers_fail_closed_in_every_language(ext):
    path = f"file{ext}"
    for label, (code, expected) in _malformed_cases(ext).items():
        assert validate_evolve_blocks(code, path=path) == expected, label
        with pytest.raises(ValueError):
            extract_evolve_skeleton(code, path=path)
        assert validate_workspace_evolve_blocks({path: code}) == (
            f"{path}:malformed_evolve_blocks:{expected}"
        ), label
        result, err = apply_candidate_mutation(code, "x\n", "full", path=path)
        assert result == code
        assert err == f"malformed_evolve_blocks:{expected}", label


@pytest.mark.parametrize(
    "ext,foreign",
    [
        (".c", "# EVOLVE-BLOCK-START core\n"),
        (".rs", "/// EVOLVE-BLOCK-START core\n"),
        (".cu", "-- EVOLVE-BLOCK-START core\n"),
        (".sql", "// EVOLVE-BLOCK-START core\n"),
        (".sql", "# EVOLVE-BLOCK-START core\n"),
        (".yaml", "// EVOLVE-BLOCK-START core\n"),
        (".md", "# EVOLVE-BLOCK-START core\n"),
        (".md", "<!-- EVOLVE-BLOCK-START core\n"),
        (".v", " * EVOLVE-BLOCK-START core\n"),
    ],
)
def test_foreign_comment_syntax_fails_closed(ext, foreign):
    assert validate_evolve_blocks(foreign + "x\n", path=f"f{ext}") == "malformed_marker"


@pytest.mark.parametrize("ext", NON_PYTHON_EXTENSIONS)
def test_program_load_rejects_malformed_markers(ext):
    path = f"file{ext}"
    code, _ = _malformed_cases(ext)["nested"]
    with pytest.raises(ValueError, match="nested_start"):
        Program(files={"main.py": "x = 1\n", path: code}, primary_file="main.py")
    Program(files={"main.py": "x = 1\n", path: _source(ext)}, primary_file="main.py")


def _problem_dir(root: Path, seed_files: dict[str, str]) -> Path:
    (root / "task_description.txt").write_text("test task")
    (root / "metrics.yaml").write_text(
        yaml.dump(
            {
                "metrics": [
                    {"name": "score", "direction": "maximize", "primary": True, "bounds": [0.0, 1.0]}
                ]
            }
        )
    )
    (root / "validate.py").write_text("def evaluate(c): return {'score': 1.0, 'is_valid': True}")
    seed = root / "initial_programs" / "seed_a"
    seed.mkdir(parents=True)
    for name, content in seed_files.items():
        (seed / name).write_bytes(content.encode("utf-8"))
    return root


@pytest.mark.parametrize("ext", [".cu", ".rs", ".sql", ".md"])
def test_problem_load_rejects_malformed_markers(tmp_path, ext):
    code, _ = _malformed_cases(ext)["nested"]
    problem = _problem_dir(tmp_path, {"main.py": "x = 1\n", f"kernel{ext}": code})
    with pytest.raises(ValueError, match="nested_start"):
        load_problem(problem)


def test_problem_load_accepts_crlf_language_seed(tmp_path):
    code = _source(".cu", newline="\r\n")
    problem = _problem_dir(tmp_path, {"main.py": "x = 1\n", "kernel.cu": code})
    loaded = load_problem(problem)
    loaded_code = loaded.initial_workspaces[0].files["kernel.cu"]
    assert [b.name for b in extract_evolve_blocks(loaded_code, path="kernel.cu")] == [
        "first",
        "second",
    ]


@pytest.mark.parametrize("ext", NON_PYTHON_EXTENSIONS)
def test_mutation_introducing_bad_markers_is_rejected(ext):
    path = f"file{ext}"
    code = _source(ext)
    nested = _line_marker(ext, "START", "inner") + "x\n" + _line_marker(ext, "END")
    result, err = apply_candidate_mutation(
        code, f"<<<BLOCK first\n{nested}>>>BLOCK\n", "full", path=path
    )
    assert result == code
    assert err == "skeleton_violation:evolve_markers_broken"

    workspace = CandidateWorkspace({"main.py": "x = 1\n", path: code}, "main.py")
    rejected, err = apply_workspace_mutation(
        workspace,
        f"<<<FILE {path}\n{_diff('BODY_first', nested.rstrip(chr(10)))}>>>FILE\n",
        "diff",
    )
    assert rejected is workspace
    assert err == f"{path}:skeleton_violation:evolve_markers_broken"

    created, err = apply_workspace_mutation(
        workspace,
        f"<<<FILE new{ext}\n" + _malformed_cases(ext)["orphan_end"][0] + ">>>FILE\n",
        "full",
    )
    assert created is workspace
    assert err == f"new{ext}:malformed_evolve_blocks:orphan_end"


# --- string literals and block comments ------------------------------------


@pytest.mark.parametrize(
    "path,code,expected",
    [
        ("a.c", "/*\n// EVOLVE-BLOCK-START\n*/\n", "marker_in_comment"),
        ("a.h", "/* open\n/* EVOLVE-BLOCK-START */\n", "marker_in_comment"),
        ("a.cpp", "// first \\ \nsecond \\\t\r\n// EVOLVE-BLOCK-START\n", "marker_in_comment"),
        ("a.cu", 'auto s = "a\\ \t\r\n// EVOLVE-BLOCK-START\n";\n', "marker_in_string_literal"),
        ("a.cpp", "// continued \\\n// EVOLVE-BLOCK-START\n", "marker_in_comment"),
        ("a.cpp", 'auto s = R"x(\n// EVOLVE-BLOCK-START\n)x";\n', "marker_in_string_literal"),
        ("a.cu", 'const char* s = "a\\\n// EVOLVE-BLOCK-START\n";\n', "marker_in_string_literal"),
        ("a.rs", "/* outer /* inner */\n// EVOLVE-BLOCK-START\n*/\n", "marker_in_comment"),
        ("a.rs", 'let s = "\n// EVOLVE-BLOCK-START\n";\n', "marker_in_string_literal"),
        ("a.rs", 'let s = r#"say "hi"\n// EVOLVE-BLOCK-START\n"#;\n', "marker_in_string_literal"),
        ("a.v", "/*\n// EVOLVE-BLOCK-START\n*/\n", "marker_in_comment"),
        ("a.sql", "SELECT 'multi\n-- EVOLVE-BLOCK-START\n';\n", "marker_in_string_literal"),
        ("a.sql", 'SELECT "col\n-- EVOLVE-BLOCK-START\n";\n', "marker_in_string_literal"),
        ("a.yaml", "text: |\n  # EVOLVE-BLOCK-START\n  more\n", "marker_in_string_literal"),
        ("a.yaml", "- >-\n    # EVOLVE-BLOCK-START\n", "marker_in_string_literal"),
        ("a.yaml", 'text: "multi\n# EVOLVE-BLOCK-START\n"\n', "marker_in_string_literal"),
        ("a.md", "<!--\n<!-- EVOLVE-BLOCK-START -->\n", "marker_in_comment"),
        ("a.md", "```c\n<!-- EVOLVE-BLOCK-START -->\n```\n", "marker_in_code_fence"),
        ("a.md", "~~~~\n<!-- EVOLVE-BLOCK-START -->\n~~~~\n", "marker_in_code_fence"),
    ],
)
def test_markers_inside_comments_or_strings_fail_closed(path, code, expected):
    assert validate_evolve_blocks(code, path=path) == expected
    assert validate_workspace_evolve_blocks({path: code}) == (
        f"{path}:malformed_evolve_blocks:{expected}"
    )


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("ext", [".cpp", ".cu"])
@pytest.mark.parametrize(
    "literal",
    [
        "1'000", "07'55", "0b10'01", "0xA'BC", "0x1.a'bp+3", "1.25e+0'1",
        "1\\ \n'000", "1'\\\t\n0\\ \n'000", "0xA\\ \t\n\\\v\f\n'BC",
        "1'000\\\n'000", "1'\\\n000'000", "0xA\\\n\\\n'BC",
    ],
)
def test_cpp_numeric_separator_does_not_hide_block_comment(ext, literal, newline):
    path = f"a{ext}"
    code = (
        f"int n = {literal}; /*\n"
        "// EVOLVE-BLOCK-START example\n"
        "text\n"
        "*/\n"
        "// EVOLVE-BLOCK-END\n"
    ).replace("\n", newline)

    assert validate_evolve_blocks(code, path=path) == "marker_in_comment"
    assert extract_evolve_blocks(code, path=path) == []
    assert apply_candidate_mutation(code, _diff("text", "replacement"), path=path) == (
        code,
        "malformed_evolve_blocks:marker_in_comment",
    )


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("ext", [".cpp", ".cu"])
@pytest.mark.parametrize("splice_count", [1, 2])
@pytest.mark.parametrize("padding", ["", " ", "\t", " \t\v\f"])
def test_spliced_utf8_char_prefix_does_not_hide_comment(newline, ext, splice_count, padding):
    path = f"a{ext}"
    code = (
        "auto c = u" + ("\\" + padding + newline) * splice_count + "8'a'; /*" + newline
        + "// EVOLVE-BLOCK-START example" + newline
        + "text" + newline + "*/" + newline + "// EVOLVE-BLOCK-END" + newline
    )

    assert validate_evolve_blocks(code, path=path) == "marker_in_comment"
    assert extract_evolve_blocks(code, path=path) == []
    assert apply_candidate_mutation(code, _diff("text", "replacement"), path=path) == (
        code, "malformed_evolve_blocks:marker_in_comment"
    )


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_verilog_recognizes_block_comment_after_escaped_identifier(newline):
    path = "a.sv"
    code = (
        "module top;\n"
        "wire \\looks//like_comment\t/*\n"
        "// EVOLVE-BLOCK-START example\n"
        "*/ ;\n"
        "// EVOLVE-BLOCK-END\n"
        "endmodule\n"
    ).replace("\n", newline)

    assert validate_evolve_blocks(code, path=path) == "marker_in_comment"
    assert extract_evolve_blocks(code, path=path) == []
    assert apply_candidate_mutation(code, _diff("*/ ;", "replacement"), path=path) == (
        code,
        "malformed_evolve_blocks:marker_in_comment",
    )


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("ext", [".cpp", ".cu", ".sv"])
def test_native_token_boundaries_preserve_region_offsets_and_mutation(ext, newline):
    if ext == ".sv":
        prologue = "module top;\nwire \\looks/*like_comment ;\n"
        body = "wire value;"
        replacement = "wire changed_value;"
        epilogue = "endmodule\n"
    else:
        prologue = (
            "int token = '/*';\nchar quote = '\\'';\nint n = '7' + 1'000; /* note */\n"
            "int total = 1'000\\\n'000 + '/*';\n"
        )
        body = "int value = 0xA'BC;"
        replacement = "int changed_value = 0b10'01;"
        epilogue = ""
    prologue = prologue.replace("\n", newline)
    start = _line_marker(ext, "START", "example").replace("\n", newline)
    end = _line_marker(ext, "END").replace("\n", newline)
    epilogue = epilogue.replace("\n", newline)
    code = prologue + start + body + newline + end + epilogue
    path = f"a{ext}"

    assert validate_evolve_blocks(code, path=path) is None
    [block] = extract_evolve_blocks(code, path=path)
    assert block.name == "example"
    assert block.content == body
    assert block.start == len(prologue)
    assert block.content_start == len(prologue + start)
    assert block.content_end == len(prologue + start + body)
    assert block.end_marker_start == len(prologue + start + body + newline)
    assert block.end == len(code) - len(epilogue)

    assert apply_candidate_mutation(code, _diff(body, replacement), path=path) == (
        prologue + start + replacement + newline + end + epilogue,
        None,
    )


@pytest.mark.parametrize(
    "path,code,expected",
    [
        ("a.c", "// EVOLVE-BLOCK-START\nx\n// EVOLVE-BLOCK-END\n/* open\n", "unterminated_comment_or_string"),
        ("a.rs", '// EVOLVE-BLOCK-START\nx\n// EVOLVE-BLOCK-END\nlet s = "\n', "unterminated_comment_or_string"),
        ("a.md", "<!-- EVOLVE-BLOCK-START -->\nx\n<!-- EVOLVE-BLOCK-END -->\n```\n", "unterminated_comment_or_string"),
        ("a.sql", "/* a /* b */\n-- EVOLVE-BLOCK-START\nx\n-- EVOLVE-BLOCK-END\n", "ambiguous_nested_block_comment"),
    ],
)
def test_ambiguous_lexical_context_fails_closed(path, code, expected):
    assert validate_evolve_blocks(code, path=path) == expected


@pytest.mark.parametrize(
    "path,code",
    [
        ("a.c", 'puts("// EVOLVE-BLOCK-START");\nint x; /* EVOLVE-BLOCK-END mention */\n'),
        ("a.c", "/* unterminated comment without markers\n"),
        ("a.sql", "/* a /* b */ */\nSELECT 1;\n"),
        ("a.md", "Use `EVOLVE-BLOCK-START` comments to mark regions.\n```\nunclosed\n"),
        ("a.yaml", "doc: 'EVOLVE-BLOCK-START is a keyword'\n"),
    ],
)
def test_mid_line_mentions_and_marker_free_files_are_plain_text(path, code):
    assert validate_evolve_blocks(code, path=path) is None
    assert extract_evolve_blocks(code, path=path) == []


def test_markers_after_closed_comments_and_strings_are_recognised():
    cases = {
        "a.c": "/* doc\n*/\nchar q = '\"';\n// EVOLVE-BLOCK-START\nx\n// EVOLVE-BLOCK-END\n",
        "a.rs": "/* a /* b */ */\nlet s = r#\"x\"#;\n// EVOLVE-BLOCK-START\nx\n// EVOLVE-BLOCK-END\n",
        "a.sql": "SELECT 'a' || 'b';\n-- EVOLVE-BLOCK-START\nx\n-- EVOLVE-BLOCK-END\n",
        "a.yaml": "text: |\n  body\nnext: 1\n# EVOLVE-BLOCK-START\nx\n# EVOLVE-BLOCK-END\n",
        "a.md": "```\ncode\n```\n<!-- note -->\n<!-- EVOLVE-BLOCK-START -->\nx\n<!-- EVOLVE-BLOCK-END -->\n",
    }
    for path, code in cases.items():
        assert validate_evolve_blocks(code, path=path) is None, path
        assert [b.content for b in extract_evolve_blocks(code, path=path)] == ["x"], path


# --- Python and unsupported files keep their existing behaviour ------------


_PYTHON_SAMPLES = (
    "keep = 1\n# EVOLVE-BLOCK-START core\nx = 1\n# EVOLVE-BLOCK-END\ntail = 2\n",
    "keep = 1\r\n# EVOLVE-BLOCK-START\r\nx = 1\r\n# EVOLVE-BLOCK-END\r\n",
    "s = '''\n# EVOLVE-BLOCK-START\n'''\n",
    "# EVOLVE-BLOCK-START a\n# EVOLVE-BLOCK-START b\n# EVOLVE-BLOCK-END\n",
    "def f(:\n# EVOLVE-BLOCK-START\n",
    "#EVOLVE-BLOCK-START\nx\n",
)


@pytest.mark.parametrize("code", _PYTHON_SAMPLES)
def test_python_paths_match_pathless_behaviour(code):
    for path in ("main.py", "pkg/KERNEL.PY", "notes.txt", "script.js"):
        assert validate_evolve_blocks(code, path=path) == validate_evolve_blocks(code)
        assert extract_evolve_blocks(code, path=path) == extract_evolve_blocks(code)
    mutation = _diff("x = 1", "x = 2")
    assert apply_candidate_mutation(code, mutation, path="main.py") == (
        apply_candidate_mutation(code, mutation)
    )


def test_python_style_markers_still_unsupported_for_unknown_extensions():
    code = "// EVOLVE-BLOCK-START core\nx\n// EVOLVE-BLOCK-END\n"
    assert validate_workspace_evolve_blocks({"script.js": code}) == (
        "script.js:unsupported_evolve_block_marker_syntax"
    )
    assert validate_workspace_evolve_blocks({"script.c": code}) is None
