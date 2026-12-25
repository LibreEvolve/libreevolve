"""CRLF / LF / CR line-ending invariance for candidate handling (issue #656).

Windows checkouts with ``core.autocrlf=true`` hand LibreEvolve CRLF text, and
LLM responses usually arrive with LF. These tests round-trip LF, CRLF, lone-CR
and mixed workspaces in Python, C, Rust, Go and Verilog through ``apply_diff``,
``apply_candidate_mutation`` and ``validate_evolve_blocks`` and check that:

* no ``\\r\\r\\n`` is ever produced (the #639 failure mode);
* EVOLVE-BLOCK detection and region boundaries agree across line endings;
* exact digests stay byte-exact (LF digests are pinned to golden values), and
  the Python AST digest is line-ending independent;
* ``PromptSampler`` renders the candidate bytes faithfully.

Fixtures are built from ``str`` literals and converted explicitly; disk
round trips use ``write_bytes``/``read_bytes`` so text-mode newline
translation can never hide a CRLF.
"""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from libreevolve.core.candidate import (
    CandidateWorkspace,
    apply_candidate_mutation,
    extract_evolve_blocks,
    extract_evolve_skeleton,
    validate_evolve_blocks,
    validate_skeleton_preserved,
    validate_workspace_evolve_blocks,
    workspace_file_digests,
)
from libreevolve.core.diff import apply_diff
from libreevolve.core.prompt import PromptSampler
from libreevolve.core.text_edit_regions import (
    comment_grammar_for_path,
    find_language_markers,
)
from libreevolve.population.dedup_cache import (
    canonical_python_source,
    python_ast_sha256,
    workspace_fingerprint,
)
from libreevolve.population.program import Program
from libreevolve.problems.abstractions import workspace_sha256
from libreevolve.problems.loader import Problem


def _as_lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _as_crlf(text: str) -> str:
    # Normalize first: converting "\n" alone would turn existing "\r\n" into
    # "\r\r\n" (the #639 bug).
    return _as_lf(text).replace("\n", "\r\n")


def _as_cr(text: str) -> str:
    return _as_lf(text).replace("\n", "\r")


def _as_mixed(text: str) -> str:
    """Alternate CRLF and LF line by line, as a partially converted file has."""
    lines = _as_lf(text).split("\n")
    out = []
    for index, line in enumerate(lines[:-1]):
        out.append(line + ("\r\n" if index % 2 == 0 else "\n"))
    out.append(lines[-1])
    return "".join(out)


STYLES = {"lf": _as_lf, "crlf": _as_crlf, "cr": _as_cr, "mixed": _as_mixed}

# (path, source, SEARCH line, REPLACE line). Each source has one named region.
SOURCES: dict[str, tuple[str, str, str, str]] = {
    "python": (
        "main.py",
        "import math\n"
        "# EVOLVE-BLOCK-START solve\n"
        "def f(x):\n"
        "    return x + 1\n"
        "# EVOLVE-BLOCK-END\n"
        "print(f(1))\n",
        "    return x + 1",
        "    return x + 2",
    ),
    "c": (
        "main.c",
        "#include <stdio.h>\n"
        "// EVOLVE-BLOCK-START solve\n"
        "int f(int x) {\n"
        "    return x + 1;\n"
        "}\n"
        "// EVOLVE-BLOCK-END\n"
        "int main(void) { return f(1); }\n",
        "    return x + 1;",
        "    return x + 2;",
    ),
    "rust": (
        "src/main.rs",
        "fn main() {}\n"
        "// EVOLVE-BLOCK-START solve\n"
        "fn f(x: i32) -> i32 {\n"
        "    x + 1\n"
        "}\n"
        "// EVOLVE-BLOCK-END\n",
        "    x + 1",
        "    x + 2",
    ),
    "verilog": (
        "rtl/top.v",
        "module top(input a, output y);\n"
        "// EVOLVE-BLOCK-START solve\n"
        "assign y = a + 1;\n"
        "// EVOLVE-BLOCK-END\n"
        "endmodule\n",
        "assign y = a + 1;",
        "assign y = a + 2;",
    ),
}

GO_SOURCE = (
    "package main\n"
    "\n"
    "func f(x int) int {\n"
    "\treturn x + 1\n"
    "}\n"
)

SEARCH_REPLACE = "<<<<<<< SEARCH\n{search}\n=======\n{replace}\n>>>>>>> REPLACE\n"

LANGS = sorted(SOURCES)


def _diff(search: str, replace: str) -> str:
    return SEARCH_REPLACE.format(search=search, replace=replace)


def _assert_no_doubled_cr(text: str) -> None:
    assert "\r\r\n" not in text


def _boundaries(code: str, path: str) -> list[tuple[str, int, int]]:
    """Region names and interior line spans, independent of line-ending width."""
    out = []
    for block in extract_evolve_blocks(code, path=path):
        first = _as_lf(code[: block.content_start]).count("\n")
        last = first + _as_lf(block.content).count("\n")
        out.append((block.name, first, last))
    return out


# -- helper self-check ------------------------------------------------------


def test_as_crlf_is_idempotent_and_never_doubles_cr():
    text = "a\nb\r\nc\rd\n"
    once = _as_crlf(text)
    assert once == "a\r\nb\r\nc\r\nd\r\n"
    assert _as_crlf(once) == once
    _assert_no_doubled_cr(once)


# -- validate_evolve_blocks / extract_evolve_blocks -------------------------


@pytest.mark.parametrize("style", sorted(STYLES))
@pytest.mark.parametrize("lang", LANGS)
def test_evolve_block_detection_is_line_ending_invariant(lang, style):
    path, source, _search, _replace = SOURCES[lang]
    code = STYLES[style](source)

    assert validate_evolve_blocks(code, path=path) is None
    blocks = extract_evolve_blocks(code, path=path)
    assert [block.name for block in blocks] == ["solve"]
    assert _boundaries(code, path) == _boundaries(source, path)
    # The interior never carries the terminator of its last line: LF, CRLF and
    # CR files report the same region text up to line endings.
    (block,) = blocks
    assert not block.content.endswith(("\r", "\n"))
    assert _as_lf(block.content) == extract_evolve_blocks(source, path=path)[0].content
    assert code[block.content_end : block.end_marker_start] in {"\n", "\r\n", "\r"}


@pytest.mark.parametrize("style", sorted(STYLES))
@pytest.mark.parametrize("lang", LANGS)
def test_evolve_skeleton_differs_only_in_line_endings(lang, style):
    path, source, _search, _replace = SOURCES[lang]
    code = STYLES[style](source)
    skeleton = extract_evolve_skeleton(code, path=path)
    reference = extract_evolve_skeleton(source, path=path)
    assert skeleton is not None and reference is not None
    assert skeleton.block_names == reference.block_names
    assert tuple(_as_lf(seg) for seg in skeleton.fixed_segments) == reference.fixed_segments
    # Fixed segments stay byte-exact: concatenated with the interior they
    # rebuild the original file.
    (block,) = extract_evolve_blocks(code, path=path)
    first, last = skeleton.fixed_segments
    assert first + code[block.content_start : block.end_marker_start] + last == code


@pytest.mark.parametrize("style", sorted(STYLES))
def test_python_lone_cr_markers_are_found_not_ignored(style):
    """A lone ``\\r`` is a Python line break; markers must not merge into one comment."""
    source = "# EVOLVE-BLOCK-START\nx = 1\n# EVOLVE-BLOCK-END\n"
    code = STYLES[style](source)
    assert validate_evolve_blocks(code, path="main.py") is None
    (block,) = extract_evolve_blocks(code, path="main.py")
    assert block.name == "block_0"
    assert block.content == "x = 1"


@pytest.mark.parametrize("style", sorted(STYLES))
def test_python_malformed_markers_fail_the_same_way(style):
    nested = "# EVOLVE-BLOCK-START a\n# EVOLVE-BLOCK-START b\n# EVOLVE-BLOCK-END\n"
    orphan = "x = 1\n# EVOLVE-BLOCK-END\n"
    missing = "# EVOLVE-BLOCK-START a\nx = 1\n"
    convert = STYLES[style]
    assert validate_evolve_blocks(convert(nested)) == "nested_start"
    assert validate_evolve_blocks(convert(orphan)) == "orphan_end"
    assert validate_evolve_blocks(convert(missing)) == "missing_end"


def test_python_form_feed_line_does_not_shift_marker_offsets():
    # str.splitlines() breaks on "\f" but the tokenizer does not; marker
    # offsets must follow the tokenizer's rows.
    code = "x = 1  # \f note\n# EVOLVE-BLOCK-START\ny = 2\n# EVOLVE-BLOCK-END\n"
    (block,) = extract_evolve_blocks(code)
    assert block.content == "y = 2"
    assert code[block.start :].startswith("# EVOLVE-BLOCK-START")


@pytest.mark.parametrize("style", sorted(STYLES))
@pytest.mark.parametrize("lang", sorted(set(LANGS) - {"python"}))
def test_find_language_markers_offsets_track_line_endings(lang, style):
    path, source, _search, _replace = SOURCES[lang]
    code = STYLES[style](source)
    grammar = comment_grammar_for_path(path)
    assert grammar is not None
    markers = find_language_markers(code, grammar)
    assert [(m.kind, m.name) for m in markers] == [("START", "solve"), ("END", None)]
    for marker in markers:
        line = code[marker.line_start : marker.line_end]
        assert "EVOLVE-BLOCK-" + marker.kind in line
        assert marker.line_start == 0 or code[marker.line_start - 1] in "\r\n"


# -- apply_diff and apply_candidate_mutation round trips --------------------


@pytest.mark.parametrize("diff_style", ["lf", "crlf"])
@pytest.mark.parametrize("style", sorted(STYLES))
@pytest.mark.parametrize("lang", LANGS)
def test_diff_mutation_round_trip_is_line_ending_invariant(lang, style, diff_style):
    path, source, search, replace = SOURCES[lang]
    code = STYLES[style](source)
    diff = STYLES[diff_style](_diff(search, replace))

    result, error = apply_candidate_mutation(code, diff, "diff", path=path)
    reference, reference_error = apply_candidate_mutation(
        source, _diff(search, replace), "diff", path=path
    )

    assert error is None and reference_error is None
    _assert_no_doubled_cr(result)
    assert _as_lf(result) == reference
    assert _boundaries(result, path) == _boundaries(reference, path)
    assert validate_skeleton_preserved(code, result, path=path) is None
    if style in {"crlf", "cr"}:
        # The edited line keeps the file's own ending: no mixed line endings.
        assert result == STYLES[style](reference)
    # Reverting the edit restores the original bytes exactly.
    back, back_error = apply_candidate_mutation(
        result, _diff(replace, search), "diff", path=path
    )
    assert back_error is None
    assert back == code


@pytest.mark.parametrize("style", sorted(STYLES))
@pytest.mark.parametrize("lang", LANGS)
def test_full_block_replacement_keeps_file_line_endings(lang, style):
    path, source, _search, replace = SOURCES[lang]
    code = STYLES[style](source)
    body = replace + "\n"

    result, error = apply_candidate_mutation(code, _as_crlf(body), "full", path=path)
    reference, reference_error = apply_candidate_mutation(source, body, "full", path=path)

    assert error is None and reference_error is None
    _assert_no_doubled_cr(result)
    assert _as_lf(result) == reference
    assert _boundaries(result, path) == _boundaries(reference, path)
    assert validate_skeleton_preserved(code, result, path=path) is None
    if style in {"crlf", "cr"}:
        assert result == STYLES[style](reference)


def test_full_block_replacement_on_lf_file_is_unchanged():
    # LF regions keep the replacement byte for byte (pre-#656 behavior).
    code = "# EVOLVE-BLOCK-START\nx = 1\n# EVOLVE-BLOCK-END\n"
    result, error = apply_candidate_mutation(code, "x = 2", "full")
    assert error is None
    assert result == "# EVOLVE-BLOCK-START\nx = 2\n# EVOLVE-BLOCK-END\n"


@pytest.mark.parametrize("style", sorted(STYLES))
def test_named_block_sections_keep_file_line_endings(style):
    source = (
        "# EVOLVE-BLOCK-START a\nx = 1\n# EVOLVE-BLOCK-END\n"
        "mid = 0\n"
        "# EVOLVE-BLOCK-START b\ny = 1\n# EVOLVE-BLOCK-END\n"
    )
    sections = "<<<BLOCK a\nx = 2\nx += 1\n>>>BLOCK\n<<<BLOCK b\ny = 3\n>>>BLOCK\n"
    code = STYLES[style](source)

    result, error = apply_candidate_mutation(code, _as_crlf(sections), "full")
    reference, reference_error = apply_candidate_mutation(source, sections, "full")

    assert error is None and reference_error is None
    _assert_no_doubled_cr(result)
    assert _as_lf(result) == reference
    if style in {"crlf", "cr"}:
        assert result == STYLES[style](reference)


@pytest.mark.parametrize("style", sorted(STYLES))
def test_go_workspace_round_trips_and_rejects_unsupported_markers(style):
    """Go has no marker grammar: plain diffs work, markers fail closed."""
    code = STYLES[style](GO_SOURCE)
    assert validate_workspace_evolve_blocks({"main.go": code}) is None

    result, error = apply_candidate_mutation(
        code, _diff("\treturn x + 1", "\treturn x + 2"), "diff", path="main.go"
    )
    assert error is None
    _assert_no_doubled_cr(result)
    assert _as_lf(result) == GO_SOURCE.replace("x + 1", "x + 2")
    if style in {"crlf", "cr"}:
        assert result == STYLES[style](GO_SOURCE.replace("x + 1", "x + 2"))

    marked = STYLES[style]("// EVOLVE-BLOCK-START\n" + GO_SOURCE + "// EVOLVE-BLOCK-END\n")
    assert validate_workspace_evolve_blocks({"main.go": marked}) == (
        "main.go:unsupported_evolve_block_marker_syntax"
    )


@pytest.mark.parametrize("diff_style", ["lf", "crlf"])
@pytest.mark.parametrize("style", sorted(STYLES))
def test_apply_diff_never_doubles_carriage_returns(style, diff_style):
    code = STYLES[style]("a = 1\nb = 2\nc = 3\n")
    diff = STYLES[diff_style](_diff("b = 2\nc = 3", "b = 20\nb2 = 21\nc = 3"))
    result, error = apply_diff(code, diff)
    assert error is None
    _assert_no_doubled_cr(result)
    assert _as_lf(result) == "a = 1\nb = 20\nb2 = 21\nc = 3\n"


def test_lone_cr_diff_payload_fails_closed():
    # SEARCH/REPLACE envelopes are recognized with LF or CRLF line endings; a
    # payload using lone CR is rejected cleanly and leaves the code untouched.
    code = "a = 1\r\nb = 2\r\n"
    result, error = apply_diff(code, _as_cr(_diff("b = 2", "b = 3")))
    assert error == "no_diff_blocks"
    assert result == code


@pytest.mark.parametrize("style", sorted(STYLES))
@pytest.mark.parametrize("trailing", [True, False], ids=["eol", "no-eol"])
def test_trailing_newline_presence_is_preserved(style, trailing):
    source = "# EVOLVE-BLOCK-START\nx = 1\n# EVOLVE-BLOCK-END\nprint(x)"
    if trailing:
        source += "\n"
    code = STYLES[style](source)
    result, error = apply_candidate_mutation(code, _diff("x = 1", "x = 2"), "diff")
    assert error is None
    _assert_no_doubled_cr(result)
    assert result.endswith(("\n", "\r")) is trailing
    assert result.endswith("print(x)" + code[len(code.rstrip("\r\n")) :])


@pytest.mark.parametrize("style", sorted(STYLES))
def test_region_ending_at_end_of_file_without_newline(style):
    source = "x = 0\n# EVOLVE-BLOCK-START\nx = 1\n# EVOLVE-BLOCK-END"
    code = STYLES[style](source)
    (block,) = extract_evolve_blocks(code)
    assert block.content == "x = 1"
    assert block.end == len(code)
    result, error = apply_candidate_mutation(code, _diff("x = 1", "x = 2"), "diff")
    assert error is None
    assert result.endswith("# EVOLVE-BLOCK-END")
    _assert_no_doubled_cr(result)


# -- digests ----------------------------------------------------------------

# Pinned before #656 changed region parsing: LF workspaces must keep hashing
# exactly as they always have. workspace_sha256 and workspace_file_digests are
# byte-exact by design, so a CRLF checkout of the same tree hashes differently.
# They hash raw bytes / JSON, so they are interpreter-independent. The AST
# digest is not pinned: ``ast.dump`` differs across Python versions (3.12 adds
# ``type_params``), so it is only compared across line-ending styles.
_LF_WORKSPACE_SHA256 = "2d983130a90e728c2b39786298139ce565bf459254b53c13a534e70033133a6a"  # pragma: allowlist secret (golden SHA-256)
_LF_MAIN_PY_SHA256 = "afd7b87acfc1d8e86c5f4e0607d2a787ddcdc4a8d872f7c6c01a36b2e8456234"  # pragma: allowlist secret (golden SHA-256)


def _workspace(style: str) -> CandidateWorkspace:
    convert = STYLES[style]
    return CandidateWorkspace(
        files={path: convert(source) for path, source, _s, _r in SOURCES.values()}
        | {"main.go": convert(GO_SOURCE)},
        primary_file="main.py",
    )


def test_lf_workspace_digests_match_pinned_golden_values():
    workspace = _workspace("lf")
    assert workspace_sha256(workspace) == _LF_WORKSPACE_SHA256
    assert workspace_file_digests(workspace)["main.py"] == _LF_MAIN_PY_SHA256
    assert python_ast_sha256(workspace.code) is not None


@pytest.mark.parametrize("style", ["crlf", "cr", "mixed"])
def test_exact_digests_are_byte_exact_and_ast_digest_is_invariant(style):
    lf = _workspace("lf")
    other = _workspace(style)
    # Exact identity follows the bytes that are materialized and exported.
    assert workspace_sha256(other) != workspace_sha256(lf)
    assert workspace_file_digests(other) != workspace_file_digests(lf)
    assert workspace_sha256(other) == workspace_sha256(_workspace(style))
    # The Python AST identity ignores line endings.
    assert canonical_python_source(other.code) == canonical_python_source(lf.code)
    assert python_ast_sha256(other.code) == python_ast_sha256(lf.code)
    # Non-Python members are fingerprinted by exact bytes, so compare a
    # Python-only workspace for the AST-normalized workspace identity.
    path, source, _search, _replace = SOURCES["python"]
    python_lf = CandidateWorkspace.from_code(source, path)
    python_other = CandidateWorkspace.from_code(STYLES[style](source), path)
    assert (
        workspace_fingerprint(python_other).ast_sha256
        == workspace_fingerprint(python_lf).ast_sha256
    )


@pytest.mark.parametrize("style", sorted(STYLES))
def test_workspace_materialize_preserves_bytes(style, tmp_path: Path):
    workspace = _workspace(style)
    root = tmp_path / "ws"
    workspace.materialize(root)
    for rel, content in workspace.files.items():
        data = (root / rel).read_bytes()
        assert data == content.encode("utf-8")
        assert b"\r\r\n" not in data
    reloaded = CandidateWorkspace.from_dict(json.loads(json.dumps(workspace.to_dict())))
    assert workspace_sha256(reloaded) == workspace_sha256(workspace)


def test_autocrlf_checkout_round_trip(tmp_path: Path):
    """Simulate ``core.autocrlf=true``: LF in the repo, CRLF in the work tree."""
    lf = _workspace("lf")
    checkout = tmp_path / "checkout"
    for rel, content in lf.files.items():
        target = checkout / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(_as_crlf(content).encode("utf-8"))
        # A second smudge of an already-CRLF file must stay CRLF, not \r\r\n.
        target.write_bytes(_as_crlf(target.read_bytes().decode("utf-8")).encode("utf-8"))

    files = {
        rel: (checkout / rel).read_bytes().decode("utf-8") for rel in lf.files
    }
    windows = CandidateWorkspace(files=files, primary_file="main.py")
    for rel, content in windows.files.items():
        assert "\r\r\n" not in content
        assert validate_evolve_blocks(content, path=rel) is None
        assert _boundaries(content, rel) == _boundaries(lf.files[rel], rel)
    assert validate_workspace_evolve_blocks(windows.files) is None

    path, _source, search, replace = SOURCES["python"]
    mutated, error = apply_candidate_mutation(
        windows.code, _diff(search, replace), "diff", path=path
    )
    assert error is None
    # Committing normalizes back to LF; the result equals the LF-native edit.
    expected, _ = apply_candidate_mutation(lf.code, _diff(search, replace), "diff", path=path)
    assert mutated.replace("\r\n", "\n") == expected
    assert python_ast_sha256(mutated) == python_ast_sha256(expected)


# -- PromptSampler ----------------------------------------------------------


def _prompt(convert, mode: str) -> str:
    problem = Problem(
        name="crlf",
        task_description=convert("Improve solve().\nKeep it pure.\n"),
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=Path("validate.py"),
        initial_programs=["x = 1\n"],
        problem_dir=Path("."),
        context_files={"notes.md": convert("Keep solve() pure.\nline 2\n")},
    )
    parent = Program(
        id="parent",
        code=convert("# EVOLVE-BLOCK-START\ndef solve():\n    return 1\n# EVOLVE-BLOCK-END\n"),
        fitness=0.25,
        metrics={"score": 0.25},
    )
    inspiration = Program(
        id="i1",
        code=convert("def solve():\n    return 2\n"),
        fitness=0.5,
        metrics={"score": 0.5},
    )
    sampler = PromptSampler(rng=random.Random(7))
    return sampler.build(
        parent,
        [inspiration],
        problem,
        extra_context=convert("Prefer\nsmall edits."),
        mutation_mode=mode,
    )


@pytest.mark.parametrize("mode", ["diff", "full"])
@pytest.mark.parametrize("style", sorted(STYLES))
def test_prompt_sampler_renders_candidate_bytes_faithfully(style, mode):
    convert = STYLES[style]
    prompt = _prompt(convert, mode)
    _assert_no_doubled_cr(prompt)
    # Candidate files are JSON-encoded, so their exact line endings reach the
    # model (SEARCH text can then match them) without raw control characters.
    encoded = json.dumps(
        convert("# EVOLVE-BLOCK-START\ndef solve():\n    return 1\n# EVOLVE-BLOCK-END\n")
    )
    assert encoded in prompt
    if style == "lf":
        assert "\r" not in prompt
