"""Chunked, relevance-ranked context retrieval for large context sources.

Prefix truncation keeps the first N characters of every context source, so
the useful part of a long paper, design document or module is often cut off.
This module instead:

1. splits each source into bounded, overlapping chunks that carry line (and,
   for PDFs, page) citations and exact character spans;
2. when the character budget is smaller than the total context, ranks every
   chunk deterministically against the task description plus the current
   error trace with Okapi BM25 (or TF-IDF), implemented in pure Python; and
3. records each source's exact SHA-256 and each selected or omitted chunk's
   span in a manifest so the prompt can be audited against the sources.

PDF text extraction uses the optional ``pypdf`` extra (``libreevolve[pdf]``)
and is imported lazily. Extracted pages are joined with form feeds, so a PDF
that was already converted to text keeps its page citations.

Held-out data is never ranked or included: sources under a ``held_out``
directory are excluded before ranking, and chunks a held-out leak guard flags
are dropped. Rendered chunk text and paths pass through the shared secret
redaction policy. The error trace is used only to form the ranking query and
is never rendered.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Protocol

from libreevolve.core.redaction import redact_sensitive_text
from libreevolve.problems.context_roles import CONTEXT_SOURCE_ROLES

CONTEXT_RETRIEVAL_MANIFEST_SCHEMA = "libreevolve.context_retrieval_manifest.v1"
CONTEXT_RETRIEVAL_RANKINGS = frozenset({"bm25", "tfidf"})
CONTEXT_RETRIEVAL_TEXT_SUFFIXES = frozenset({".txt", ".md", ".py"})
CONTEXT_RETRIEVAL_SUFFIXES = CONTEXT_RETRIEVAL_TEXT_SUFFIXES | {".pdf"}
PDF_PAGE_SEPARATOR = "\f"
HELD_OUT_PATH_COMPONENT = "held_out"

DEFAULT_CHUNK_MAX_LINES = 40
DEFAULT_CHUNK_OVERLAP_LINES = 8
DEFAULT_CHUNK_MAX_CHARS = 2000
DEFAULT_MAX_QUERY_TERMS = 512
DEFAULT_MAX_SOURCE_BYTES = 8 * 1024 * 1024

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
_CAMEL_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_STOPWORDS = frozenset(
    {
        "the", "and", "for", "are", "but", "not", "you", "all", "any", "can",
        "was", "one", "our", "out", "has", "have", "had", "its", "this",
        "that", "with", "from", "they", "will", "would", "there", "their",
        "what", "when", "which", "into", "than", "then", "them", "these",
        "those", "been", "were", "also", "such", "each", "only", "over",
        "use", "using", "used", "may", "must", "should", "def", "self",
        "return", "import", "none", "true", "false", "is", "in", "of", "to",
        "a", "an", "on", "or", "by", "as", "at", "be", "it", "if", "we",
    }
)


class ContextRetrievalError(ValueError):
    """Raised for an invalid retrieval policy or unreadable context source."""


class _LeakScanner(Protocol):
    def scan(self, text: str) -> Sequence[object]: ...


@dataclass(frozen=True)
class ContextRetrievalPolicy:
    """Opt-in settings for chunked, ranked context retrieval.

    ``budget_chars`` bounds the total characters of rendered chunk text across
    all sources (headers excluded). When every source fits, sources are kept
    whole and nothing is ranked.
    """

    budget_chars: int
    chunk_max_lines: int = DEFAULT_CHUNK_MAX_LINES
    chunk_overlap_lines: int = DEFAULT_CHUNK_OVERLAP_LINES
    chunk_max_chars: int = DEFAULT_CHUNK_MAX_CHARS
    ranking: str = "bm25"
    bm25_k1: float = 1.2
    bm25_b: float = 0.75
    max_query_terms: int = DEFAULT_MAX_QUERY_TERMS

    def __post_init__(self) -> None:
        _require_int("budget_chars", self.budget_chars, minimum=0)
        _require_int("chunk_max_lines", self.chunk_max_lines, minimum=1)
        _require_int("chunk_overlap_lines", self.chunk_overlap_lines, minimum=0)
        _require_int("chunk_max_chars", self.chunk_max_chars, minimum=1)
        _require_int("max_query_terms", self.max_query_terms, minimum=1)
        if self.chunk_overlap_lines >= self.chunk_max_lines:
            raise ContextRetrievalError(
                "context retrieval chunk_overlap_lines must be smaller than "
                "chunk_max_lines"
            )
        if self.ranking not in CONTEXT_RETRIEVAL_RANKINGS:
            allowed = ", ".join(sorted(CONTEXT_RETRIEVAL_RANKINGS))
            raise ContextRetrievalError(
                f"context retrieval ranking must be one of: {allowed}"
            )
        for name in ("bm25_k1", "bm25_b"):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
            ):
                raise ContextRetrievalError(
                    f"context retrieval {name} must be a finite non-negative number"
                )
        if self.bm25_b > 1:
            raise ContextRetrievalError("context retrieval bm25_b must be at most 1")

    def to_record(self) -> dict[str, object]:
        return {
            "budget_chars": self.budget_chars,
            "chunk_max_lines": self.chunk_max_lines,
            "chunk_overlap_lines": self.chunk_overlap_lines,
            "chunk_max_chars": self.chunk_max_chars,
            "ranking": self.ranking,
            "bm25_k1": float(self.bm25_k1),
            "bm25_b": float(self.bm25_b),
            "max_query_terms": self.max_query_terms,
        }


@dataclass(frozen=True)
class ContextDocument:
    """One context source's text plus the provenance needed to cite it."""

    path: str
    text: str
    sha256: str
    sha256_basis: str
    kind: str
    byte_count: int | None = None
    source_role: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.path, str) or not self.path:
            raise ContextRetrievalError("context document path must be a non-empty string")
        if not isinstance(self.text, str):
            raise ContextRetrievalError("context document text must be a string")
        if not isinstance(self.sha256, str) or not _SHA256_RE.fullmatch(self.sha256):
            raise ContextRetrievalError(
                "context document sha256 must be 64 lowercase hex characters"
            )
        if self.sha256_basis not in {"source_bytes", "loaded_text_utf8"}:
            raise ContextRetrievalError("context document sha256_basis is invalid")
        if self.kind not in {"text", "pdf"}:
            raise ContextRetrievalError("context document kind must be 'text' or 'pdf'")
        if self.source_role is not None and (
            not isinstance(self.source_role, str) or self.source_role not in CONTEXT_SOURCE_ROLES
        ):
            raise ContextRetrievalError("context document source_role is invalid")

    @property
    def pages(self) -> list[str]:
        if self.kind == "pdf":
            return self.text.split(PDF_PAGE_SEPARATOR)
        return [self.text]


@dataclass(frozen=True)
class ContextChunk:
    """A bounded slice of one document with an exact, citable span."""

    path: str
    chunk_index: int
    text: str
    start_char: int
    end_char: int
    start_line: int
    end_line: int
    page: int | None = None

    @property
    def citation(self) -> str:
        lines = f"lines {self.start_line}-{self.end_line}"
        if self.page is None:
            return lines
        return f"page {self.page} {lines}"

    def span_record(self) -> dict[str, object]:
        return {
            "chunk_index": self.chunk_index,
            "page": self.page,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "start_char": self.start_char,
            "end_char": self.end_char,
            "chars": len(self.text),
            "chunk_sha256": hashlib.sha256(self.text.encode("utf-8")).hexdigest(),
        }


@dataclass(frozen=True)
class ScoredChunk:
    chunk: ContextChunk
    score: float
    rank: int


@dataclass
class ContextRetrievalResult:
    text: str
    manifest: dict[str, object]
    selected: list[ContextChunk] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------


def document_from_text(
    path: str,
    text: str,
    *,
    sha256: str | None = None,
    byte_count: int | None = None,
    source_role: str | None = None,
) -> ContextDocument:
    """Wrap already-loaded text, keeping a known source-byte SHA-256 if given.

    A ``.pdf`` path is treated as extracted PDF text whose pages are separated
    by form feeds. Without ``sha256`` the hash covers the UTF-8 text.
    """
    kind = "pdf" if PurePosixPath(path).suffix.lower() == ".pdf" else "text"
    if sha256 is not None and _SHA256_RE.fullmatch(str(sha256)):
        return ContextDocument(
            path=path,
            text=text,
            sha256=str(sha256),
            sha256_basis="source_bytes",
            kind=kind,
            byte_count=byte_count,
            source_role=source_role,
        )
    encoded = text.encode("utf-8")
    return ContextDocument(
        path=path,
        text=text,
        sha256=hashlib.sha256(encoded).hexdigest(),
        sha256_basis="loaded_text_utf8",
        kind=kind,
        byte_count=len(encoded),
        source_role=source_role,
    )


def load_context_document(
    path: Path,
    *,
    display_path: str | None = None,
    max_bytes: int = DEFAULT_MAX_SOURCE_BYTES,
) -> ContextDocument:
    """Read a ``.txt``, ``.md``, ``.py`` or ``.pdf`` source from disk.

    The SHA-256 always covers the exact file bytes. PDFs need ``pypdf``.
    """
    _require_int("max_bytes", max_bytes, minimum=1)
    path = Path(path)
    name = display_path or path.name
    suffix = path.suffix.lower()
    if suffix not in CONTEXT_RETRIEVAL_SUFFIXES:
        allowed = ", ".join(sorted(CONTEXT_RETRIEVAL_SUFFIXES))
        raise ContextRetrievalError(
            f"{redact_sensitive_text(name)}: context source suffix must be one of: {allowed}"
        )
    try:
        size = path.stat().st_size
        if size > max_bytes:
            raise ContextRetrievalError(
                f"{redact_sensitive_text(name)}: context source is {size} bytes, "
                f"above the {max_bytes} byte limit"
            )
        raw = path.read_bytes()
    except OSError as exc:
        raise ContextRetrievalError(
            f"{redact_sensitive_text(name)}: could not be read: "
            f"{redact_sensitive_text(type(exc).__name__)}"
        ) from exc
    if len(raw) > max_bytes:
        raise ContextRetrievalError(
            f"{redact_sensitive_text(name)}: context source exceeds {max_bytes} bytes"
        )
    digest = hashlib.sha256(raw).hexdigest()
    if suffix == ".pdf":
        text = PDF_PAGE_SEPARATOR.join(extract_pdf_pages(raw, display_path=name))
        kind = "pdf"
    else:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ContextRetrievalError(
                f"{redact_sensitive_text(name)}: context source must be valid UTF-8"
            ) from exc
        text = text.replace("\r\n", "\n")
        kind = "text"
    return ContextDocument(
        path=name,
        text=text,
        sha256=digest,
        sha256_basis="source_bytes",
        kind=kind,
        byte_count=len(raw),
    )


def extract_pdf_pages(raw: bytes, *, display_path: str = "document.pdf") -> list[str]:
    """Return one extracted text string per PDF page using optional ``pypdf``."""
    try:
        import io

        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - exercised without the extra
        raise ContextRetrievalError(
            "PDF context sources need the optional pdf extra: "
            "pip install 'libreevolve[pdf]'"
        ) from exc
    try:
        reader = PdfReader(io.BytesIO(raw))
        pages = [page.extract_text() or "" for page in reader.pages]
    except Exception as exc:  # pypdf raises many parser-specific types
        raise ContextRetrievalError(
            f"{redact_sensitive_text(display_path)}: PDF text could not be extracted: "
            f"{type(exc).__name__}"
        ) from exc
    # A form feed inside a page would shift later page citations.
    return [
        page.replace("\r\n", "\n").replace(PDF_PAGE_SEPARATOR, "\n") for page in pages
    ]


def is_held_out_path(path: str) -> bool:
    parts = re.split(r"[\\/]+", path)
    return any(part.lower() == HELD_OUT_PATH_COMPONENT for part in parts)


# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------


def _page_sections(
    document: ContextDocument, spans: Sequence[tuple[int, int]] | None,
) -> Iterable[tuple[int | None, int, int, str]]:
    """Intersect allowed source spans with pages, preserving original coordinates."""
    if spans is None:
        spans = [(0, len(document.text))]
    offset = 0
    for number, text in enumerate(document.pages, start=1):
        page = number if document.kind == "pdf" else None
        for left, right in spans:
            start = max(left - offset, 0)
            end = min(right - offset, len(text))
            if start < end:
                # Include the first retained character to distinguish mid-line cuts
                # from cuts immediately following a line break.
                first_line = len(text[:start + 1].splitlines()) if start else 1
                yield page, offset + start, first_line, text[start:end]
        offset += len(text) + len(PDF_PAGE_SEPARATOR)


def chunk_document(
    document: ContextDocument,
    policy: ContextRetrievalPolicy,
    *,
    spans: Sequence[tuple[int, int]] | None = None,
) -> list[ContextChunk]:
    """Split a document into bounded chunks that overlap by whole lines.

    Chunks never cross a PDF page. Each chunk holds at most
    ``chunk_max_lines`` line units and ``chunk_max_chars`` characters; a line
    longer than ``chunk_max_chars`` is split into several units that share its
    line number. ``document.text[start_char:end_char] == chunk.text`` holds for
    every chunk.
    """
    chunks: list[ContextChunk] = []
    for page, offset, first_line, text in _page_sections(document, spans):
        units = _line_units(text, offset, policy.chunk_max_chars)
        start = 0
        while start < len(units):
            end = start
            chars = 0
            while (
                end < len(units)
                and end - start < policy.chunk_max_lines
                and (end == start or chars + len(units[end][2]) <= policy.chunk_max_chars)
            ):
                chars += len(units[end][2])
                end += 1
            first = units[start]
            last = units[end - 1]
            start_char = first[1]
            end_char = last[1] + len(last[2])
            chunks.append(
                ContextChunk(
                    path=document.path,
                    chunk_index=len(chunks),
                    text=document.text[start_char:end_char],
                    start_char=start_char,
                    end_char=end_char,
                    start_line=first_line + first[0] - 1,
                    end_line=first_line + last[0] - 1,
                    page=page,
                )
            )
            if end >= len(units):
                break
            start = max(start + 1, end - policy.chunk_overlap_lines)
    return chunks


def _whole_chunks(
    document: ContextDocument, spans: Sequence[tuple[int, int]] | None = None,
) -> list[ContextChunk]:
    """One chunk per contiguous allowed section of a source or PDF page."""
    return [
        ContextChunk(
            path=document.path,
            chunk_index=index,
            text=text,
            start_char=offset,
            end_char=offset + len(text),
            start_line=first_line,
            end_line=first_line + len(text.splitlines()) - 1,
            page=page,
        )
        for index, (page, offset, first_line, text) in enumerate(_page_sections(document, spans))
    ]


def _line_units(text: str, offset: int, max_chars: int) -> list[tuple[int, int, str]]:
    """Return ``(line_number, absolute_start, text)`` units of bounded size."""
    units: list[tuple[int, int, str]] = []
    position = 0
    for line_number, line in enumerate(text.splitlines(keepends=True), start=1):
        for piece_start in range(0, len(line), max_chars):
            piece = line[piece_start : piece_start + max_chars]
            units.append((line_number, offset + position + piece_start, piece))
        position += len(line)
    return units


# ---------------------------------------------------------------------------
# Ranking
# ---------------------------------------------------------------------------


def tokenize(text: str) -> list[str]:
    """Lower-case word tokens; identifiers also yield their snake/camel parts."""
    tokens: list[str] = []
    for match in _TOKEN_RE.finditer(text):
        word = match.group(0)
        pieces = [word.lower()]
        parts = [
            part.lower()
            for chunk in word.split("_")
            for part in _CAMEL_RE.findall(chunk)
        ]
        if len(parts) > 1:
            pieces.extend(parts)
        for piece in pieces:
            if len(piece) >= 2 and piece not in _STOPWORDS:
                tokens.append(piece)
    return tokens


def query_terms(task: str, error_trace: str, *, limit: int) -> list[str]:
    """Distinct query terms, most frequent first, ties broken alphabetically."""
    counts = Counter(tokenize(task) + tokenize(error_trace))
    ordered = sorted(counts, key=lambda term: (-counts[term], term))
    return sorted(ordered[:limit])


def rank_chunks(
    chunks: Sequence[ContextChunk],
    terms: Sequence[str],
    policy: ContextRetrievalPolicy,
) -> list[ScoredChunk]:
    """Score chunks against ``terms``; ties keep path then chunk order."""
    tokenized = [Counter(tokenize(chunk.text)) for chunk in chunks]
    count = len(chunks)
    lengths = [sum(tokens.values()) for tokens in tokenized]
    average_length = (sum(lengths) / count) if count else 0.0
    document_frequency = {
        term: sum(1 for tokens in tokenized if term in tokens) for term in terms
    }
    scores: list[float] = []
    for tokens, length in zip(tokenized, lengths):
        score = 0.0
        for term in sorted(terms):
            frequency = tokens.get(term, 0)
            if not frequency:
                continue
            df = document_frequency[term]
            if policy.ranking == "bm25":
                idf = math.log(1.0 + (count - df + 0.5) / (df + 0.5))
                norm = 1.0 - policy.bm25_b + policy.bm25_b * (
                    length / average_length if average_length else 0.0
                )
                score += idf * (
                    frequency * (policy.bm25_k1 + 1.0)
                    / (frequency + policy.bm25_k1 * norm)
                )
            else:
                idf = math.log((1.0 + count) / (1.0 + df)) + 1.0
                score += (frequency / length) * idf if length else 0.0
        scores.append(round(score, 9))
    order = sorted(
        range(count),
        key=lambda index: (-scores[index], chunks[index].path, chunks[index].chunk_index),
    )
    return [
        ScoredChunk(chunk=chunks[index], score=scores[index], rank=rank)
        for rank, index in enumerate(order, start=1)
    ]


# ---------------------------------------------------------------------------
# Retrieval
# ---------------------------------------------------------------------------


def retrieve_context(
    documents: Iterable[ContextDocument],
    *,
    task: str,
    error_trace: str = "",
    policy: ContextRetrievalPolicy,
    holdout_guard: _LeakScanner | None = None,
    source_spans: Mapping[str, Sequence[tuple[int, int]]] | None = None,
    source_max_chars: int | None = None,
    role_max_chars: Mapping[str, int] | None = None,
) -> ContextRetrievalResult:
    """Select and render context within ``policy.budget_chars``.

    Documents are rendered in the given order; selected chunks of one source
    are rendered in reading order. The returned manifest records every
    source's SHA-256 and every selected and omitted chunk span. For paths in
    ``source_spans``, only the specified disjoint half-open ranges are eligible.
    ``source_max_chars`` limits source characters per path and ``role_max_chars``
    across all documents of a role. Both charge overlap each time it is selected,
    even when the entire source is eligible.
    """
    if source_max_chars is not None:
        _require_int("source_max_chars", source_max_chars, minimum=0)
    docs = list(documents)
    excluded_held_out = [doc for doc in docs if is_held_out_path(doc.path)]
    eligible = [doc for doc in docs if not is_held_out_path(doc.path)]
    terms = query_terms(task, error_trace, limit=policy.max_query_terms)
    source_spans = source_spans or {}
    whole = [
        chunk for doc in eligible for chunk in _whole_chunks(doc, source_spans.get(doc.path))
    ]
    total_chars = sum(len(redact_sensitive_text(chunk.text)) for chunk in whole)
    all_chunks: dict[str, list[ContextChunk]] = {
        doc.path: chunk_document(doc, policy, spans=source_spans.get(doc.path))
        for doc in eligible
    }
    guard_dropped: list[ContextChunk] = []
    if holdout_guard is not None:
        for path, chunks in all_chunks.items():
            kept = []
            for chunk in chunks:
                if holdout_guard.scan(chunk.text):
                    guard_dropped.append(chunk)
                else:
                    kept.append(chunk)
            all_chunks[path] = kept

    role_remaining = dict(role_max_chars or {})
    capped_roles = {
        doc.path: doc.source_role for doc in eligible
        if doc.source_role is not None and doc.source_role in role_remaining
    }
    whole_fit = total_chars <= policy.budget_chars and not guard_dropped
    if whole_fit and (source_max_chars is not None or capped_roles):
        whole_by_source: Counter[str] = Counter()
        whole_by_role: Counter[str] = Counter()
        for chunk in whole:
            whole_by_source[chunk.path] += len(chunk.text)
            if chunk.path in capped_roles:
                whole_by_role[capped_roles[chunk.path]] += len(chunk.text)
        whole_fit = (
            source_max_chars is None or max(whole_by_source.values(), default=0) <= source_max_chars
        ) and all(chars <= role_remaining[role] for role, chars in whole_by_role.items())
    scored: list[ScoredChunk] = []
    if whole_fit:
        selected = whole
        selection_policy = "all_sources_fit_budget_v1"
        omitted: list[ScoredChunk] = []
    else:
        candidates = [chunk for doc in eligible for chunk in all_chunks[doc.path]]
        scored = rank_chunks(candidates, terms, policy)
        remaining = policy.budget_chars
        source_spent: Counter[str] = Counter()
        chosen: list[ScoredChunk] = []
        omitted = []
        for item in scored:
            path = item.chunk.path
            role = capped_roles.get(path)
            chars = len(item.chunk.text)
            size = len(redact_sensitive_text(item.chunk.text))
            if (
                size <= remaining
                and (source_max_chars is None or source_spent[path] + chars <= source_max_chars)
                and (role is None or chars <= role_remaining[role])
            ):
                chosen.append(item)
                remaining -= size
                source_spent[path] += chars
                if role is not None:
                    role_remaining[role] -= chars
            else:
                omitted.append(item)
        doc_index = {doc.path: index for index, doc in enumerate(eligible)}
        chosen.sort(key=lambda item: (doc_index[item.chunk.path], item.chunk.start_char))
        selected = [item.chunk for item in chosen]
        selection_policy = (
            "bm25_ranked_chunks_greedy_budget_v1"
            if policy.ranking == "bm25"
            else "tfidf_ranked_chunks_greedy_budget_v1"
        )
    score_by_key = {
        (item.chunk.path, item.chunk.chunk_index): item for item in scored
    }
    rendered = _render_chunks(eligible, selected, score_by_key)
    manifest = _manifest(
        docs=eligible,
        excluded_held_out=excluded_held_out,
        guard_dropped=guard_dropped,
        selected=selected,
        omitted=omitted,
        score_by_key=score_by_key,
        all_chunks=all_chunks,
        source_spans=source_spans,
        terms=terms,
        error_trace=error_trace,
        policy=policy,
        total_chars=total_chars,
        selection_policy=selection_policy,
        rendered=rendered,
    )
    return ContextRetrievalResult(text=rendered, manifest=manifest, selected=selected)


def ranked_excerpt(
    document: ContextDocument,
    *,
    query_text: str,
    max_chars: int,
    error_trace: str = "",
    policy: ContextRetrievalPolicy | None = None,
) -> tuple[str, list[dict[str, object]], bool]:
    """Return a redacted excerpt of one source of at most ``max_chars``.

    A source whose redacted text fits is returned whole. Otherwise its chunks
    are ranked against ``query_text`` plus ``error_trace`` and the best ones
    that fit, citation markers included, are rendered in reading order. The
    result is ``(excerpt, selected chunk spans, ranked)``; spans index the
    document text.
    """
    _require_int("max_chars", max_chars, minimum=0)
    whole = redact_sensitive_text(document.text)
    if len(whole) <= max_chars:
        spans = [chunk.span_record() for chunk in _whole_chunks(document)]
        return whole, spans, False
    if policy is None:
        policy = ContextRetrievalPolicy(
            budget_chars=max_chars,
            chunk_max_chars=max(1, min(DEFAULT_CHUNK_MAX_CHARS, max_chars // 2)),
        )
    chunks = chunk_document(document, policy)
    terms = query_terms(query_text, error_trace, limit=policy.max_query_terms)
    scored = rank_chunks(chunks, terms, policy)
    remaining = max_chars
    chosen: list[tuple[ScoredChunk, str]] = []
    for item in scored:
        block = f"[{item.chunk.citation}]\n{redact_sensitive_text(item.chunk.text)}"
        cost = len(block) + (2 if chosen else 0)
        if cost <= remaining:
            chosen.append((item, block))
            remaining -= cost
    chosen.sort(key=lambda pair: pair[0].chunk.start_char)
    excerpt = "\n\n".join(block for _, block in chosen)
    spans = []
    for item, _ in chosen:
        record = item.chunk.span_record()
        record["rank"] = item.rank
        record["score"] = item.score
        spans.append(record)
    return excerpt, spans, True


def documents_from_context_files(
    context_files: Mapping[str, str],
    order: Sequence[str],
    context_sources: object = None,
) -> list[ContextDocument]:
    """Build documents for ``order`` from a problem's loaded context files.

    A matching ``context_sources`` entry's ``sha256`` (exact source bytes) is
    kept when present; otherwise the hash covers the loaded UTF-8 text. A
    recognized source role is carried independently of the hash.
    """
    sources: dict[str, Mapping] = {}
    hashes: dict[str, tuple[str, int | None]] = {}
    if isinstance(context_sources, list):
        for source in context_sources:
            if not isinstance(source, Mapping):
                continue
            path = source.get("path")
            if isinstance(path, str):
                sources.setdefault(path, source)
                digest = source.get("sha256")
                if isinstance(digest, str):
                    size = source.get("bytes", source.get("byte_count"))
                    hashes.setdefault(
                        path,
                        (digest, size if isinstance(size, int) and not isinstance(size, bool) else None),
                    )
    documents = []
    for name in order:
        if name not in context_files:
            continue
        source = sources.get(name, {})
        digest, size = hashes.get(name, (None, None))
        role_metadata = source.get("source_role")
        role = role_metadata.get("role") if isinstance(role_metadata, Mapping) else None
        if not isinstance(role, str) or role not in CONTEXT_SOURCE_ROLES:
            role = None
        documents.append(
            document_from_text(
                name,
                context_files[name],
                sha256=digest,
                byte_count=size,
                source_role=role,
            )
        )
    return documents


def program_error_trace(evaluation: object, metadata: object = None) -> str:
    """Collect the parent's error text used only as a ranking query."""
    parts: list[str] = []
    for record in (evaluation, metadata):
        if not isinstance(record, Mapping):
            continue
        for key in ("error", "stderr", "traceback"):
            value = record.get(key)
            if isinstance(value, str) and value.strip():
                parts.append(value)
    return "\n".join(parts)


def _render_chunks(
    docs: Sequence[ContextDocument],
    selected: Sequence[ContextChunk],
    score_by_key: Mapping[tuple[str, int], ScoredChunk],
) -> str:
    if not selected:
        return "(none)"
    by_path: dict[str, list[ContextChunk]] = {}
    for chunk in selected:
        by_path.setdefault(chunk.path, []).append(chunk)
    blocks: list[str] = []
    for doc in docs:
        chunks = by_path.get(doc.path)
        if not chunks:
            continue
        for chunk in chunks:
            content = redact_sensitive_text(chunk.text)
            lines = [
                f"Context-Source: {redact_sensitive_text(doc.path)}",
            ]
            if doc.source_role is not None:
                lines.append(f"Source-Role: {doc.source_role}")
            lines.extend([f"Source-SHA256: {doc.sha256}", f"Citation: {chunk.citation}"])
            scored = score_by_key.get((chunk.path, chunk.chunk_index))
            if scored is not None:
                lines.append(f"Relevance-Rank: {scored.rank}")
            lines.extend(
                [
                    f"Content-Characters: {len(content)}",
                    "Content-JSON:",
                    json.dumps(content),
                ]
            )
            blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _manifest(
    *,
    docs: Sequence[ContextDocument],
    excluded_held_out: Sequence[ContextDocument],
    guard_dropped: Sequence[ContextChunk],
    selected: Sequence[ContextChunk],
    omitted: Sequence[ScoredChunk],
    score_by_key: Mapping[tuple[str, int], ScoredChunk],
    all_chunks: Mapping[str, Sequence[ContextChunk]],
    source_spans: Mapping[str, Sequence[tuple[int, int]]],
    terms: Sequence[str],
    error_trace: str,
    policy: ContextRetrievalPolicy,
    total_chars: int,
    selection_policy: str,
    rendered: str,
) -> dict[str, object]:
    ranked = selection_policy != "all_sources_fit_budget_v1"
    selected_by_path: dict[str, list[dict[str, object]]] = {}
    for chunk in selected:
        record = chunk.span_record()
        scored = score_by_key.get((chunk.path, chunk.chunk_index))
        record["rank"] = scored.rank if scored is not None else None
        record["score"] = scored.score if scored is not None else None
        selected_by_path.setdefault(chunk.path, []).append(record)
    omitted_by_path: dict[str, list[dict[str, object]]] = {}
    for item in omitted:
        record = item.chunk.span_record()
        record["rank"] = item.rank
        record["score"] = item.score
        omitted_by_path.setdefault(item.chunk.path, []).append(record)
    sources = []
    for doc in docs:
        sources.append(
            {
                "path": redact_sensitive_text(doc.path),
                "sha256": doc.sha256,
                "sha256_basis": doc.sha256_basis,
                "kind": doc.kind,
                "byte_count": doc.byte_count,
                "chars": len(doc.text),
                "page_count": len(doc.pages) if doc.kind == "pdf" else None,
                # Whole-fit selection renders whole sources (or PDF pages), so
                # its chunk indices refer to those units, not to ranked chunks.
                "chunk_unit": "ranked_chunk" if ranked else "whole_source_or_page",
                "chunk_count": len(all_chunks.get(doc.path, ()))
                if ranked
                else len(selected_by_path.get(doc.path, [])),
                "selected_chunks": selected_by_path.get(doc.path, []),
                "omitted_chunks": sorted(
                    omitted_by_path.get(doc.path, []),
                    key=lambda record: int(record["chunk_index"]),  # type: ignore[call-overload]
                ),
            }
        )
        if doc.path in source_spans:
            sources[-1]["eligible_spans"] = [
                {"start_char": start, "end_char": end} for start, end in source_spans[doc.path]
            ]
            if not ranked:
                sources[-1]["chunk_unit"] = "eligible_span_or_page"
    selected_chars = sum(len(redact_sensitive_text(chunk.text)) for chunk in selected)
    return {
        "schema": CONTEXT_RETRIEVAL_MANIFEST_SCHEMA,
        "policy": policy.to_record(),
        "selection_policy": selection_policy,
        "ranked": ranked,
        "query_sources": ["task_description", "error_trace"]
        if error_trace.strip()
        else ["task_description"],
        "query_term_count": len(terms),
        "query_terms_sha256": hashlib.sha256(
            " ".join(terms).encode("utf-8")
        ).hexdigest(),
        "error_trace_sha256": hashlib.sha256(error_trace.encode("utf-8")).hexdigest()
        if error_trace.strip()
        else None,
        "total_source_chars": total_chars,
        "selected_chars": selected_chars,
        "selected_chunk_count": len(selected),
        "omitted_chunk_count": len(omitted),
        "held_out_excluded_source_count": len(excluded_held_out),
        "held_out_guard_dropped_chunk_count": len(guard_dropped),
        "rendered_sha256": hashlib.sha256(rendered.encode("utf-8")).hexdigest(),
        "sources": sources,
    }


def _require_int(name: str, value: object, *, minimum: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ContextRetrievalError(
            f"context retrieval {name} must be an integer >= {minimum}"
        )
