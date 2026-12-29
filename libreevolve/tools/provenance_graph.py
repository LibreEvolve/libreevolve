"""Join declared evidence to explicit offline inventories.

IDs are globally unique across all five inventories. Edges point from source
locator to finding, finding to component, component to issue, and issue to
named test. Unused inventory entries are allowed; every declared edge must
have a valid kind and downstream edges must have a parent. Draft findings may
be incomplete. Every branch of a promoted finding must reach a named test.

``validate_graph`` returns sorted paths only when the entire graph is valid;
otherwise it returns sorted diagnostics and no paths. A path is a declaration,
not proof that a source, issue, or test exists outside the supplied inventory,
or that a test was run or passed. No filesystem or network access is performed.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from unicodedata import category
from urllib.parse import urlsplit


@dataclass(frozen=True)
class SourceLocator:
    id: str
    url: str
    version: str
    locator: str


@dataclass(frozen=True)
class Finding:
    id: str
    promoted: bool = False


@dataclass(frozen=True)
class Component:
    id: str


@dataclass(frozen=True)
class Issue:
    id: str


@dataclass(frozen=True)
class NamedTest:
    id: str
    name: str


@dataclass(frozen=True)
class Edge:
    source: str
    target: str


@dataclass(frozen=True)
class Graph:
    sources: tuple[SourceLocator, ...]
    findings: tuple[Finding, ...]
    components: tuple[Component, ...]
    issues: tuple[Issue, ...]
    tests: tuple[NamedTest, ...]
    edges: tuple[Edge, ...]


@dataclass(frozen=True)
class Path:
    source: SourceLocator
    finding: str
    component: str
    issue: str
    test: str
    test_name: str


@dataclass(frozen=True)
class Result:
    paths: tuple[Path, ...]
    diagnostics: tuple[str, ...]


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value == value.strip()


def _inventory_shape_errors(graph: Graph) -> tuple[str, ...]:
    """Return deterministic diagnostics for inventory containers we cannot reuse."""
    fields = ("sources", "findings", "components", "issues", "tests", "edges")
    return tuple(
        f"{field}: expected a list or tuple"
        for field in sorted(fields)
        if not isinstance(getattr(graph, field), (list, tuple))
    )


# RFC 3986 registered names, also allowing internationalized names.
# Percent escapes are checked separately across the entire locator.
_NAME_CHAR = r"[a-zA-Z0-9._~!$&'()*+,;=%\-\x80-\U0010ffff]"
_AUTHORITY = re.compile(
    rf"(?:(?:{_NAME_CHAR}|:)*@)?"  # optional user information
    rf"(?:{_NAME_CHAR}+|\[(?:{_NAME_CHAR}|:)+\])"  # name or IP literal
    r"(?::[0-9]+)?"
)


# RFC 3986 sections 3.3–3.5. urlsplit keeps semicolon parameters in the path.
_PATH = re.compile(rf"(?:{_NAME_CHAR}|[:@/])*")
_QUERY_OR_FRAGMENT = re.compile(rf"(?:{_NAME_CHAR}|[:@/?])*")


def _https_url(value: object) -> bool:
    if not isinstance(value, str):
        return False
    # Reject controls and surrogates before parsing the original URL.
    if any(char.isspace() or category(char) in {"Cc", "Cs"} for char in value):
        return False
    if re.search(r"%(?![0-9a-fA-F]{2})", value):
        return False
    try:
        parsed = urlsplit(value)  # Also checks bracketed IP literals.
        _ = parsed.port  # Check the port range.
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and _AUTHORITY.fullmatch(parsed.netloc) is not None
        and _PATH.fullmatch(parsed.path) is not None
        and _QUERY_OR_FRAGMENT.fullmatch(parsed.query) is not None
        and _QUERY_OR_FRAGMENT.fullmatch(parsed.fragment) is not None
    )


def validate_graph(graph: Graph) -> Result:
    """Validate all inventories and edges, then trace each promoted branch."""
    shape_errors = _inventory_shape_errors(graph)
    if shape_errors:
        return Result((), shape_errors)

    errors: list[str] = []
    records: dict[str, tuple[str, object]] = {}
    inventories = (
        ("source", SourceLocator, graph.sources),
        ("finding", Finding, graph.findings),
        ("component", Component, graph.components),
        ("issue", Issue, graph.issues),
        ("test", NamedTest, graph.tests),
    )
    counts = Counter(
        record.id for _, cls, entries in inventories for record in entries
        if isinstance(record, cls) and _text(record.id)
    )
    ambiguous = {ident for ident, count in counts.items() if count > 1}
    errors.extend(f"{ident}: duplicate identifier" for ident in ambiguous)
    for kind, cls, entries in inventories:
        for record in entries:
            if not isinstance(record, cls):
                errors.append(f"{kind} inventory: expected {cls.__name__}")
                continue
            ident = record.id
            if not _text(ident):
                errors.append(f"{kind} inventory: nonempty id required")
                continue
            if ident not in ambiguous:
                records[ident] = (kind, record)
            if isinstance(record, SourceLocator):
                if not _https_url(record.url):
                    errors.append(f"{ident}: HTTPS source URL required")
                for field in ("version", "locator"):
                    if not _text(getattr(record, field)):
                        errors.append(f"{ident}: {field} required")
            elif isinstance(record, Finding) and not isinstance(record.promoted, bool):
                errors.append(f"{ident}: promoted must be boolean")
            elif isinstance(record, NamedTest) and not _text(record.name):
                errors.append(f"{ident}: test name required")

    allowed = {"source": "finding", "finding": "component", "component": "issue", "issue": "test"}
    parents = {"finding": "source", "component": "finding", "issue": "component", "test": "issue"}
    outgoing: dict[str, set[str]] = {ident: set() for ident in records}
    incoming: dict[str, set[str]] = {ident: set() for ident in records}
    seen: set[tuple[str, str]] = set()
    for edge in graph.edges:
        if not isinstance(edge, Edge) or not _text(edge.source) or not _text(edge.target):
            errors.append("edge: expected nonempty source and target identifiers")
            continue
        pair = (edge.source, edge.target)
        label = f"{edge.source} -> {edge.target}"
        if pair in seen:
            errors.append(f"{label}: duplicate edge")
            continue
        seen.add(pair)
        if edge.source in ambiguous or edge.target in ambiguous:
            errors.append(f"{label}: ambiguous identifier")
            continue
        if edge.source not in records or edge.target not in records:
            errors.append(f"{label}: identifier missing from inventories")
            continue
        source_kind = records[edge.source][0]
        target_kind = records[edge.target][0]
        if allowed.get(source_kind) != target_kind:
            errors.append(f"{label}: invalid edge kind {source_kind} -> {target_kind}")
            continue
        outgoing[edge.source].add(edge.target)
        incoming[edge.target].add(edge.source)

    # Every finding needs a source. An inventory item alone is not an edge;
    # only used downstream items need an incoming parent.
    for ident, (kind, _) in records.items():
        if kind == "finding" or (kind in parents and outgoing[ident]):
            if not incoming[ident]:
                errors.append(f"{ident}: missing {parents[kind]} parent")

    for ident, (kind, record) in records.items():
        if kind != "finding" or not isinstance(record, Finding) or record.promoted is not True:
            continue
        for component in sorted(outgoing[ident]):
            for issue in sorted(outgoing[component]):
                if not outgoing[issue]:
                    errors.append(f"{ident}: issue {issue} missing test")
            if not outgoing[component]:
                errors.append(f"{ident}: component {component} missing issue")
        if not outgoing[ident]:
            errors.append(f"{ident}: missing component")

    if errors:
        return Result((), tuple(sorted(errors)))
    paths: list[Path] = []
    for ident, (kind, record) in records.items():
        if kind != "finding" or not isinstance(record, Finding) or record.promoted is not True:
            continue
        for component in outgoing[ident]:
            for issue in outgoing[component]:
                for test in outgoing[issue]:
                    for source in incoming[ident]:
                        source_record = records[source][1]
                        test_record = records[test][1]
                        assert isinstance(source_record, SourceLocator) and isinstance(test_record, NamedTest)
                        paths.append(Path(source_record, ident, component, issue, test, test_record.name))
    return Result(tuple(sorted(paths, key=lambda p: (p.source.id, p.finding, p.component, p.issue, p.test))), ())
