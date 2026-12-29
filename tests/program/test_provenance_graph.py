"""Offline inventory joins for promoted findings."""

from dataclasses import replace
from unittest.mock import patch

import pytest

from libreevolve.tools.provenance_graph import (
    Component, Edge, Finding, Graph, Issue, NamedTest, SourceLocator, validate_graph,
)


@pytest.fixture
def graph():
    return Graph(
        sources=(SourceLocator("s", "https://example.org/paper", "v1", "section 2"),),
        findings=(Finding("f", True), Finding("draft", False)),
        components=(Component("c"),),
        issues=(Issue("i"), Issue("i2")),
        tests=(NamedTest("t", "tests/test_example.py::test_one"), NamedTest("t2", "tests/test_example.py::test_two")),
        edges=(Edge("s", "f"), Edge("s", "draft"), Edge("f", "c"),
               Edge("c", "i"), Edge("i", "t"), Edge("c", "i2"), Edge("i2", "t2")),
    )


def test_shared_component_draft_and_deterministic_paths(graph):
    graph = replace(graph, findings=graph.findings + (Finding("f2", True),),
                    edges=graph.edges + (Edge("s", "f2"), Edge("f2", "c")))
    result = validate_graph(graph)
    assert result.diagnostics == ()
    assert [(p.finding, p.component, p.issue, p.test) for p in result.paths] == [
        ("f", "c", "i", "t"), ("f", "c", "i2", "t2"),
        ("f2", "c", "i", "t"), ("f2", "c", "i2", "t2"),
    ]
    assert result.paths[0].source == graph.sources[0]
    assert result.paths[0].test_name == "tests/test_example.py::test_one"
    shuffled = replace(graph, edges=tuple(reversed(graph.edges)), findings=tuple(reversed(graph.findings)))
    assert validate_graph(shuffled) == result


@pytest.mark.parametrize(("edge", "message"), [
    (Edge("f", "missing"), "f -> missing"),
    (Edge("f", "i"), "f -> i"),
    (Edge("missing", "t"), "missing -> t"),
])
def test_missing_or_wrong_edges_are_rejected(graph, edge, message):
    result = validate_graph(replace(graph, edges=graph.edges + (edge,)))
    assert result.paths == ()
    assert any(message in error for error in result.diagnostics)


def test_duplicate_ids_across_and_within_inventories_rejected(graph):
    for changed in (replace(graph, components=graph.components + (Component("c"),)),
                    replace(graph, issues=graph.issues + (Issue("c"),))):
        result = validate_graph(changed)
        assert result.paths == ()
        assert any("c" in error and "duplicate" in error for error in result.diagnostics)


def test_promoted_branch_missing_test_beside_valid_sibling(graph):
    result = validate_graph(replace(graph, edges=tuple(e for e in graph.edges if e != Edge("i2", "t2"))))
    assert result.paths == ()
    assert any("i2" in e and "test" in e for e in result.diagnostics)


def test_promoted_finding_missing_locator(graph):
    result = validate_graph(replace(graph, edges=tuple(e for e in graph.edges if e != Edge("s", "f"))))
    assert result.paths == ()
    assert any("f" in e and "source" in e for e in result.diagnostics)


def test_orphan_test_edge_rejected(graph):
    result = validate_graph(replace(graph, issues=graph.issues + (Issue("orphan"),),
                                    edges=graph.edges + (Edge("orphan", "t"),)))
    assert result.paths == ()
    assert any("orphan" in e and "component" in e for e in result.diagnostics)


def test_draft_may_be_incomplete_and_unused_inventory_allowed(graph):
    result = validate_graph(graph)
    assert result.diagnostics == ()
    assert all(p.finding != "draft" for p in result.paths)


def test_invalid_inventory_fields_and_duplicate_edges(graph):
    bad = replace(graph, sources=(SourceLocator("s", "", "", ""),),
                  edges=graph.edges + (graph.edges[0],))
    result = validate_graph(bad)
    assert result.paths == ()
    assert any("s" in e and "version" in e for e in result.diagnostics)
    assert any("duplicate edge" in e for e in result.diagnostics)


def test_unpromoted_cannot_hide_wrong_edge_or_missing_reference(graph):
    result = validate_graph(replace(graph, edges=graph.edges + (Edge("draft", "missing"),)))
    assert result.paths == ()
    assert any("draft -> missing" in e for e in result.diagnostics)


def test_missing_component_and_missing_issue_on_promoted_branches(graph):
    no_component = replace(graph, edges=tuple(e for e in graph.edges if e.source != "f"))
    assert any("f: missing component" in e for e in validate_graph(no_component).diagnostics)
    extra = replace(graph, components=graph.components + (Component("c2"),),
                    edges=graph.edges + (Edge("f", "c2"),))
    assert any("c2" in e and "issue" in e for e in validate_graph(extra).diagnostics)


def test_diagnostics_are_deterministic(graph):
    edges = graph.edges + (Edge("f", "z"), Edge("i", "c"))
    result = validate_graph(replace(graph, edges=edges))
    assert result == validate_graph(replace(graph, edges=tuple(reversed(edges))))


def test_test_name_and_promotion_type_required(graph):
    bad = replace(graph, tests=(NamedTest("t", ""),) + graph.tests[1:],
                  findings=(Finding("f", "yes"),) + graph.findings[1:])
    result = validate_graph(bad)
    assert result.paths == ()
    assert any("test name" in e for e in result.diagnostics)
    assert any("promoted must be boolean" in e for e in result.diagnostics)


def test_malformed_source_url_is_reported(graph):
    bad = replace(graph, sources=(SourceLocator("s", "https://[invalid", "v1", "section 2"),))
    assert any("HTTPS source URL" in e for e in validate_graph(bad).diagnostics)


@pytest.mark.parametrize("url", [
    "https://:443/paper", "https://example.org:abc/paper",
    "https://example.org:65536/paper", "https://example.org:-1/paper",
    "https:// /paper", "https://exa mple.org/paper", "https://example.\torg/paper",
    "https://example.org\n:443/paper", "https://example.org\x00/paper",
    "https://example.org\x7f/paper", "https://example.org\u0085/paper",
    "https://%/paper", "https://exa%2.org/paper", "https://exa%GG.org/paper",
    "https://exa\\mple.org/paper", "https://exa|mple.org/paper",
    "https://example.org/pa\nper", "https://example.org/pa per",
    "https://example.org/paper?q=a\tb", "https://example.org/paper#x\x00y",
    "https://example.org/pa%per", "https://example.org:/paper",
])
def test_source_url_requires_hostname_and_valid_port(graph, url):
    bad = replace(graph, sources=(replace(graph.sources[0], url=url),))
    result = validate_graph(bad)
    assert result.paths == ()
    assert "s: HTTPS source URL required" in result.diagnostics


@pytest.mark.parametrize("suffix", [
    "/<paper>", "/a\\b", "/paper;version={1}", "?q=[paper]",
    '/paper?q="title"', "#section|2", "#one#two", "/" + chr(0xD800),
])
def test_source_url_rejects_illegal_raw_characters(graph, suffix):
    source = replace(graph.sources[0], url="https://example.org" + suffix)
    result = validate_graph(replace(graph, sources=(source,)))
    assert result.diagnostics == ("s: HTTPS source URL required",)
    assert result.paths == ()


def test_conflicting_duplicate_records_do_not_depend_on_order(graph):
    findings = graph.findings + (Finding("draft", True), Finding("draft", "yes"))
    sources = graph.sources + (replace(graph.sources[0], version=""),)
    bad = replace(graph, findings=findings, sources=sources)
    result = validate_graph(bad)
    assert result.paths == ()
    assert "draft: duplicate identifier" in result.diagnostics
    assert "s: duplicate identifier" in result.diagnostics
    assert result == validate_graph(replace(
        bad, findings=tuple(reversed(findings)), sources=tuple(reversed(sources)),
    ))


def test_duplicate_promotion_does_not_change_traversal_with_order(graph):
    findings = graph.findings + (Finding("draft", True),)
    result = validate_graph(replace(graph, findings=findings))
    assert result.paths == ()
    assert result == validate_graph(replace(graph, findings=tuple(reversed(findings))))
    assert "draft: duplicate identifier" in result.diagnostics


@pytest.mark.parametrize("url", [
    "https://example.org/%3Cpaper%3E",
    "https://example.org/論文;版=一:2@a?q=é/%5B1%5D?x#節/2?%23",
    "https://example.org:443/paper", "https://[2001:db8::1]:443/paper",
    "https://%65xample.org/a%20paper", "https://bücher.example/paper",
])
def test_source_url_accepts_valid_locators(graph, url):
    source = replace(graph.sources[0], url=url)
    result = validate_graph(replace(graph, sources=(source,)))
    assert result.diagnostics == ()
    assert [path.source for path in result.paths] == [source, source]


@pytest.mark.parametrize("bad_edge", [Edge("f", "missing"), Edge("c", "incomplete")])
def test_invalid_graph_does_not_construct_paths(graph, bad_edge):
    bad = replace(graph, issues=graph.issues + (Issue("incomplete"),),
                  edges=graph.edges + (bad_edge,))
    with patch("libreevolve.tools.provenance_graph.Path", side_effect=AssertionError("constructed a path")):
        result = validate_graph(bad)
    assert result.paths == ()
    assert result.diagnostics


@pytest.mark.parametrize("field", ["sources", "findings", "components", "issues", "tests", "edges"])
@pytest.mark.parametrize("malformed", [None, {}, "records", b"records", iter(())])
def test_inventory_containers_must_be_lists_or_tuples(graph, field, malformed):
    result = validate_graph(replace(graph, **{field: malformed}))
    assert result.paths == ()
    assert result.diagnostics == (f"{field}: expected a list or tuple",)


def test_one_shot_promoted_findings_are_rejected_repeatably_without_paths():
    graph = Graph((), iter((Finding("f", True),)), (), (), (), ())
    expected = ("findings: expected a list or tuple",)
    first = validate_graph(graph)
    second = validate_graph(graph)
    assert first.diagnostics == expected
    assert first.paths == ()
    assert second == first


def test_multiple_malformed_inventory_containers_are_reported_together(graph):
    bad = replace(graph, sources=None, findings={}, tests="tests")
    result = validate_graph(bad)
    assert result.paths == ()
    assert result.diagnostics == (
        "findings: expected a list or tuple",
        "sources: expected a list or tuple",
        "tests: expected a list or tuple",
    )


def test_list_and_tuple_inventories_resolve_same_paths(graph):
    lists = replace(
        graph,
        sources=list(graph.sources), findings=list(graph.findings),
        components=list(graph.components), issues=list(graph.issues),
        tests=list(graph.tests), edges=list(graph.edges),
    )
    assert validate_graph(lists) == validate_graph(graph)
