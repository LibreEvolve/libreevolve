"""Normalized, lineage-scoped oscillation diagnostics."""
import json

from libreevolve.tools.evotrace import analyze_history_rows


def row(pid, parent, generation, files=None):
    result = {"id": pid, "parent_id": parent, "generation": generation}
    if files is not None:
        result["files"] = files
    return result


def test_add_remove_readd_and_whitespace():
    rows = [row("s", None, 0, {"a.py": "base\n"}),
            row("a", "s", 1, {"a.py": "base\n  secret = 1  \n"}),
            row("b", "a", 2, {"a.py": "base\n"}),
            row("c", "b", 3, {"a.py": "base\n\tsecret = 1\n"})]
    analysis = analyze_history_rows(rows)
    diag = analysis.oscillation
    assert diag["reversal_count"] == 1
    assert diag["events"] == [{"program_ids": ["a", "b", "c"], "count": 1}]
    assert "secret = 1" not in json.dumps(diag)
    assert analysis.edges[-1]["cycling"]["reintroduced_lines"] == 0


def test_paths_and_siblings_do_not_mix():
    rows = [row("s", None, 0, {"a": "", "b": ""}),
            row("a", "s", 1, {"a": "x\n", "b": ""}),
            row("b", "a", 2, {"a": "", "b": ""}),
            row("c", "b", 3, {"a": "", "b": "x\n"}),
            row("sibling", "s", 1, {"a": "x\n", "b": ""}),
            row("sibling2", "sibling", 2, {"a": "x\n", "b": ""})]
    assert analyze_history_rows(rows).oscillation["reversal_count"] == 0


def test_missing_source_breaks_chain_and_is_distinct_from_unchanged():
    rows = [row("s", None, 0, {"a": ""}), row("a", "s", 1, {"a": "x"}),
            row("b", "a", 2, {"a": ""}), row("gap", "b", 3),
            row("c", "gap", 4, {"a": "x"}), row("d", "c", 5, {"a": "x"}),
            row("orphan", "lost", 5, {"a": "x"})]
    diag = analyze_history_rows(rows).oscillation
    assert diag["reversal_count"] == 0
    statuses = {e["program_id"]: e["status"] for e in diag["edges"]}
    assert statuses["gap"] == statuses["c"] == "missing_source"
    assert statuses["d"] == "unchanged"
    assert statuses["orphan"] == "missing_parent"


def test_counts_are_bounded_and_generation_span_required():
    rows = [row("s", None, 0, {"a": ""}), row("a", "s", 1, {"a": "x\nx\n"}),
            row("b", "a", 1, {"a": ""}), row("c", "b", 1, {"a": "x\n"})]
    assert analyze_history_rows(rows).oscillation["reversal_count"] == 0
    rows[-1]["generation"] = 3
    diag = analyze_history_rows(rows).oscillation
    assert diag["reversal_count"] == 1
    assert diag["events"][0]["count"] == 1


def test_sibling_removal_is_not_a_reversal_on_other_branch():
    rows = [row("s", None, 0, {"a": ""}),
            row("a", "s", 1, {"a": "x"}),
            row("b", "a", 2, {"a": ""}),
            row("c", "a", 2, {"a": "x\ny"}),
            row("d", "c", 3, {"a": "x\ny\nx"})]
    assert analyze_history_rows(rows).oscillation["reversal_count"] == 0


def test_remove_add_remove_and_repeated_reversals():
    rows = [row("s", None, 0, {"a": "x"}),
            row("a", "s", 1, {"a": ""}),
            row("b", "a", 2, {"a": "x"}),
            row("c", "b", 3, {"a": ""}),
            row("d", "c", 4, {"a": "x"})]
    diag = analyze_history_rows(rows).oscillation
    assert diag["reversal_count"] == 2
    assert diag["events"] == [
        {"program_ids": ["a", "b", "c"], "count": 1},
        {"program_ids": ["b", "c", "d"], "count": 1},
    ]


def test_embedded_form_feed_remains_one_physical_line():
    comment = "# one\fsecond\n"
    rows = [row("s", None, 0, {"a.py": ""}),
            row("a", "s", 1, {"a.py": comment}),
            row("b", "a", 2, {"a.py": ""}),
            row("c", "b", 3, {"a.py": comment})]
    diag = analyze_history_rows(rows).oscillation
    assert diag["events"] == [{"program_ids": ["a", "b", "c"], "count": 1}]


def test_diagnostic_counts_repeated_lines_without_alignment(monkeypatch):
    from libreevolve.tools import evotrace

    repeated = "0\n" * 50000
    def program(pid, parent, generation, changing):
        return evotrace._Program(0, pid, parent, generation,
                                 {"stable": repeated, "changing": changing},
                                 None, None, "", (), "", "")

    programs = {p.program_id: p for p in [
        program("s", None, 0, "x\nx\n"),
        program("a", "s", 1, "x\n"),
        program("b", "a", 2, "x\nx\nx\n"),
        program("c", "b", 3, "x\n"),
    ]}
    original_lines = evotrace._lines

    def lines(text):
        assert text != repeated, "unchanged files must be skipped"
        return original_lines(text)

    def no_alignment(*args, **kwargs):
        raise AssertionError("diagnostic must not align lines")

    monkeypatch.setattr(evotrace, "_lines", lines)
    monkeypatch.setattr(evotrace.difflib, "SequenceMatcher", no_alignment)
    diag = evotrace._oscillation_diagnostic(
        programs, {"s": ["a"], "a": ["b"], "b": ["c"]}, ["s"])
    assert diag["events"] == [{"program_ids": ["a", "b", "c"], "count": 1}]


def test_branching_state_memory_and_missing_source_isolation():
    import tracemalloc
    from libreevolve.tools import evotrace

    def program(pid, parent, generation, sources):
        return evotrace._Program(0, pid, parent, generation, sources,
                                 None, None, "", (), "", "")

    many_lines = "".join(f"line {i}\n" for i in range(4000))
    full = {"data": many_lines}
    empty = {}
    programs = {p.program_id: p for p in [
        program("root", None, 0, full),
        program("deleted", "root", 1, empty),
    ]}
    children = {"root": ["deleted"]}
    parent = "deleted"
    for i in range(150):
        chain, leaf = f"chain{i}", f"leaf{i}"
        programs[chain] = program(chain, parent, i + 2, empty)
        programs[leaf] = program(leaf, parent, i + 2, empty)
        children[parent] = [chain, leaf]
        parent = chain
    programs["gap"] = program("gap", parent, 152, None)
    programs["after_gap"] = program("after_gap", "gap", 153, empty)
    programs["gap_add"] = program("gap_add", "after_gap", 154, full)
    programs["add"] = program("add", parent, 152, full)
    programs["remove"] = program("remove", "add", 153, empty)
    children[parent] = ["gap", "add"]
    children.update({"gap": ["after_gap"], "after_gap": ["gap_add"],
                     "add": ["remove"]})

    tracemalloc.start()
    try:
        diag = evotrace._oscillation_diagnostic(programs, children, ["root"])
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 12_000_000
    assert diag["events"] == [
        {"program_ids": ["deleted", "add", "remove"], "count": 4000}
    ]
