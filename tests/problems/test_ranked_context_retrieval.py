"""Chunked BM25/TF-IDF context retrieval with citations and provenance (#295)."""

from __future__ import annotations

import hashlib
import json
import random
from pathlib import Path

import pytest

from libreevolve.core.prompt import PromptSampler
from libreevolve.core.prompt_guards import HoldoutLeakGuard
from libreevolve.population.program import Program
from libreevolve.problems.context_retrieval import (
    CONTEXT_RETRIEVAL_MANIFEST_SCHEMA,
    ContextRetrievalError,
    ContextRetrievalPolicy,
    chunk_document,
    document_from_text,
    documents_from_context_files,
    load_context_document,
    program_error_trace,
    query_terms,
    rank_chunks,
    retrieve_context,
    tokenize,
)
from libreevolve.problems.loader import Problem


def _filler(prefix: str, count: int) -> str:
    return "".join(f"{prefix} filler line {index} about nothing\n" for index in range(count))


def _big_notes() -> str:
    return (
        _filler("alpha", 60)
        + "The bin packing heuristic must sort items by decreasing size.\n"
        + "First fit decreasing keeps the number of bins small.\n"
        + _filler("omega", 60)
    )


# ---------------------------------------------------------------------------
# Policy and tokenization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"budget_chars": -1},
        {"budget_chars": True},
        {"budget_chars": 10, "chunk_max_lines": 0},
        {"budget_chars": 10, "chunk_max_lines": 4, "chunk_overlap_lines": 4},
        {"budget_chars": 10, "chunk_max_chars": 0},
        {"budget_chars": 10, "ranking": "dense"},
        {"budget_chars": 10, "bm25_b": 1.5},
        {"budget_chars": 10, "bm25_k1": float("nan")},
    ],
)
def test_policy_rejects_invalid_settings(kwargs):
    with pytest.raises(ContextRetrievalError):
        ContextRetrievalPolicy(**kwargs)


def test_tokenize_splits_identifiers_and_drops_stopwords():
    tokens = tokenize("The firstFitDecreasing and bin_packing_score")
    assert "the" not in tokens and "and" not in tokens
    assert {"firstfitdecreasing", "first", "fit", "decreasing"} <= set(tokens)
    assert {"bin_packing_score", "bin", "packing", "score"} <= set(tokens)


def test_query_terms_are_deterministic_and_bounded():
    terms = query_terms("pack bins bins", "IndexError in pack", limit=2)
    assert terms == sorted(terms)
    assert len(terms) == 2
    assert set(terms) == {"pack", "bins"}


# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("suffix", [".txt", ".md", ".py"])
def test_text_sources_split_into_bounded_overlapping_chunks(suffix):
    text = "".join(f"line {index}\n" for index in range(1, 101))
    doc = document_from_text(f"notes{suffix}", text)
    policy = ContextRetrievalPolicy(
        budget_chars=50, chunk_max_lines=10, chunk_overlap_lines=3
    )
    chunks = chunk_document(doc, policy)

    assert chunks[0].start_line == 1 and chunks[0].end_line == 10
    assert chunks[1].start_line == 8  # three lines of overlap
    assert chunks[-1].end_line == 100
    for chunk in chunks:
        assert chunk.end_line - chunk.start_line + 1 <= 10
        assert len(chunk.text) <= policy.chunk_max_chars
        assert doc.text[chunk.start_char : chunk.end_char] == chunk.text
        assert chunk.page is None
        assert chunk.citation == f"lines {chunk.start_line}-{chunk.end_line}"
    covered = set()
    for chunk in chunks:
        covered.update(range(chunk.start_line, chunk.end_line + 1))
    assert covered == set(range(1, 101))


def test_long_lines_are_split_to_respect_char_bound():
    doc = document_from_text("wide.txt", "x" * 95 + "\nshort\n")
    policy = ContextRetrievalPolicy(
        budget_chars=10, chunk_max_lines=5, chunk_overlap_lines=1, chunk_max_chars=20
    )
    chunks = chunk_document(doc, policy)
    assert all(len(chunk.text) <= 20 for chunk in chunks)
    assert all(doc.text[c.start_char : c.end_char] == c.text for c in chunks)
    assert chunks[0].start_line == 1
    assert chunks[-1].end_line == 2


def test_extracted_pdf_text_chunks_carry_page_citations_and_never_cross_pages():
    pages = ["page one intro\nmore one\n", "page two body\n" * 5, "page three end\n"]
    doc = document_from_text("paper.pdf", "\f".join(pages))
    policy = ContextRetrievalPolicy(
        budget_chars=10, chunk_max_lines=2, chunk_overlap_lines=1
    )
    chunks = chunk_document(doc, policy)
    assert {chunk.page for chunk in chunks} == {1, 2, 3}
    for chunk in chunks:
        assert "\f" not in chunk.text
        assert doc.text[chunk.start_char : chunk.end_char] == chunk.text
        assert chunk.citation.startswith(f"page {chunk.page} lines ")
    page_two = [chunk for chunk in chunks if chunk.page == 2]
    assert page_two[0].start_line == 1 and page_two[-1].end_line == 5


# ---------------------------------------------------------------------------
# Ranking and selection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ranking", ["bm25", "tfidf"])
def test_ranking_prefers_relevant_chunk_and_is_deterministic(ranking):
    doc = document_from_text("notes.md", _big_notes())
    policy = ContextRetrievalPolicy(
        budget_chars=600, chunk_max_lines=10, chunk_overlap_lines=2, ranking=ranking
    )
    chunks = chunk_document(doc, policy)
    terms = query_terms("Improve the bin packing heuristic", "", limit=64)
    first = rank_chunks(chunks, terms, policy)
    second = rank_chunks(list(chunks), terms, policy)
    assert [(item.chunk.chunk_index, item.score) for item in first] == [
        (item.chunk.chunk_index, item.score) for item in second
    ]
    assert "bin packing heuristic" in first[0].chunk.text
    assert first[0].score > 0
    zero = [item for item in first if item.score == 0]
    assert [item.chunk.chunk_index for item in zero] == sorted(
        item.chunk.chunk_index for item in zero
    )


def test_prefix_truncation_is_replaced_by_relevant_chunks_under_budget():
    doc = document_from_text("notes.md", _big_notes())
    policy = ContextRetrievalPolicy(
        budget_chars=500, chunk_max_lines=8, chunk_overlap_lines=2
    )
    result = retrieve_context(
        [doc], task="Improve the bin packing heuristic.", policy=policy
    )
    assert "First fit decreasing" in result.text or "bin packing heuristic" in result.text
    assert "alpha filler line 0 " not in result.text  # not a prefix cut
    manifest = result.manifest
    assert manifest["schema"] == CONTEXT_RETRIEVAL_MANIFEST_SCHEMA
    assert manifest["ranked"] is True
    assert manifest["selected_chars"] <= 500
    assert manifest["selection_policy"] == "bm25_ranked_chunks_greedy_budget_v1"
    assert "Relevance-Rank: 1" in result.text


def test_tight_budget_retrieves_relevant_tail_and_keeps_policy_record():
    tail = "Quokka calibration needs a spectral phase correction.\n"
    doc = document_from_text("notes.md", _filler("alpha", 40) + tail)
    policy = ContextRetrievalPolicy(budget_chars=100)

    first = retrieve_context([doc], task="quokka spectral calibration", policy=policy)
    second = retrieve_context([doc], task="quokka spectral calibration", policy=policy)

    assert "Quokka calibration" in first.text
    assert first.text == second.text
    assert first.manifest == second.manifest
    assert policy.chunk_max_chars == 2000  # retrieval does not mutate its policy
    assert first.manifest["selected_chars"] <= 100
    source = first.manifest["sources"][0]
    spans = source["selected_chunks"] + source["omitted_chunks"]
    assert source["chunk_count"] == len(spans)
    for span in spans:
        assert 0 <= span["start_char"] < span["end_char"] <= len(doc.text)
        piece = doc.text[span["start_char"] : span["end_char"]]
        assert piece
        assert span["chars"] == len(piece) <= 100
        assert hashlib.sha256(piece.encode("utf-8")).hexdigest() == span[
            "chunk_sha256"
        ]
        assert span["start_line"] <= span["end_line"]


def test_tight_budget_splits_long_line_for_tail_candidate():
    prefix = "unrelatedword " * 45
    relevant = "quokka spectral calibration"
    doc = document_from_text("wide.txt", prefix + relevant + "\n")
    policy = ContextRetrievalPolicy(budget_chars=100)

    result = retrieve_context([doc], task="quokka spectral calibration", policy=policy)

    assert relevant in result.text
    assert result.manifest["selected_chars"] <= 100
    source = result.manifest["sources"][0]
    spans = source["selected_chunks"] + source["omitted_chunks"]
    assert len(spans) == source["chunk_count"]
    assert any(span["chars"] <= 100 for span in spans)
    for span in spans:
        assert 0 <= span["start_char"] < span["end_char"] <= len(doc.text)
        piece = doc.text[span["start_char"] : span["end_char"]]
        assert len(piece) == span["chars"] <= 100
        assert hashlib.sha256(piece.encode("utf-8")).hexdigest() == span[
            "chunk_sha256"
        ]
        assert span["start_line"] == span["end_line"] == 1


def test_zero_budget_selects_no_context():
    doc = document_from_text("notes.md", _filler("alpha", 5))
    result = retrieve_context(
        [doc], task="alpha", policy=ContextRetrievalPolicy(budget_chars=0)
    )

    assert result.selected == []
    assert result.manifest["selected_chars"] == 0
    assert result.manifest["selected_chunk_count"] == 0


def test_error_trace_changes_ranking_toward_failing_symbol():
    text = (
        _filler("alpha", 30)
        + "def compute_overlap(a, b):\n    raise ZeroDivisionError\n"
        + _filler("beta", 30)
        + "The bin packing heuristic sorts items.\n"
        + _filler("gamma", 30)
    )
    doc = document_from_text("solver.py", text)
    policy = ContextRetrievalPolicy(
        budget_chars=200, chunk_max_lines=4, chunk_overlap_lines=1
    )
    without = retrieve_context([doc], task="bin packing heuristic", policy=policy)
    with_trace = retrieve_context(
        [doc],
        task="bin packing heuristic",
        error_trace="ZeroDivisionError in compute_overlap overlap overlap",
        policy=policy,
    )
    assert "compute_overlap" not in without.text
    assert "compute_overlap" in with_trace.text
    assert with_trace.manifest["query_sources"] == ["task_description", "error_trace"]
    assert with_trace.manifest["error_trace_sha256"] is not None
    assert "ZeroDivisionError in compute_overlap" not in with_trace.text.split(
        "Content-JSON:"
    )[0]


def test_everything_fits_means_no_ranking_and_whole_sources():
    docs = [
        document_from_text("a.md", "alpha\nbeta\n"),
        document_from_text("b.pdf", "p1\fp2 text\n"),
    ]
    result = retrieve_context(
        docs, task="anything", policy=ContextRetrievalPolicy(budget_chars=10_000)
    )
    assert result.manifest["ranked"] is False
    assert result.manifest["selection_policy"] == "all_sources_fit_budget_v1"
    assert "Citation: lines 1-2" in result.text
    assert "Citation: page 2 lines 1-1" in result.text
    assert "Relevance-Rank" not in result.text
    pdf_source = result.manifest["sources"][1]
    assert pdf_source["chunk_unit"] == "whole_source_or_page"
    assert pdf_source["chunk_count"] == len(pdf_source["selected_chunks"]) == 2
    assert pdf_source["omitted_chunks"] == []


def test_manifest_records_source_sha256_and_chunk_spans():
    raw_hash = hashlib.sha256(b"original bytes").hexdigest()
    docs = [
        document_from_text("notes.md", _big_notes(), sha256=raw_hash, byte_count=14),
        document_from_text("other.txt", _filler("other", 50)),
    ]
    policy = ContextRetrievalPolicy(
        budget_chars=400, chunk_max_lines=8, chunk_overlap_lines=2
    )
    result = retrieve_context(docs, task="bin packing heuristic", policy=policy)
    sources = {source["path"]: source for source in result.manifest["sources"]}
    assert sources["notes.md"]["sha256"] == raw_hash
    assert sources["notes.md"]["sha256_basis"] == "source_bytes"
    assert sources["other.txt"]["sha256"] == hashlib.sha256(
        docs[1].text.encode("utf-8")
    ).hexdigest()
    assert sources["other.txt"]["sha256_basis"] == "loaded_text_utf8"
    total = 0
    for doc in docs:
        source = sources[doc.path]
        spans = source["selected_chunks"] + source["omitted_chunks"]
        assert len(spans) == source["chunk_count"]
        for span in spans:
            text = doc.text[span["start_char"] : span["end_char"]]
            assert hashlib.sha256(text.encode("utf-8")).hexdigest() == span["chunk_sha256"]
            assert span["start_line"] <= span["end_line"]
            assert isinstance(span["rank"], int)
        total += len(source["selected_chunks"])
    assert total == result.manifest["selected_chunk_count"]
    json.dumps(result.manifest)  # serializable


def test_held_out_sources_and_guarded_chunks_are_never_ranked_or_included():
    leak = "the hidden held out answer is forty two bins exactly"
    docs = [
        document_from_text("held_out/case.md", "bin packing heuristic " * 50),
        document_from_text(
            "notes.md",
            _filler("alpha", 20) + leak + "\n" + _filler("beta", 20)
            + "bin packing heuristic here\n",
        ),
    ]
    guard = HoldoutLeakGuard(text_fragments=(("ref", leak),))
    result = retrieve_context(
        docs,
        task="bin packing heuristic forty two bins",
        policy=ContextRetrievalPolicy(
            budget_chars=100_000, chunk_max_lines=4, chunk_overlap_lines=1
        ),
        holdout_guard=guard,
    )
    assert "held_out" not in result.text
    assert leak not in result.text
    assert "bin packing heuristic here" in result.text
    assert result.manifest["held_out_excluded_source_count"] == 1
    assert result.manifest["held_out_guard_dropped_chunk_count"] >= 1
    assert all("held_out" not in source["path"] for source in result.manifest["sources"])


def test_secret_like_text_is_redacted_in_rendered_chunks():
    token = "sk-" + "abcdefghijklmnopqrstuvwxyz" + "0123456789"
    secret = f"api_key = {token}"
    doc = document_from_text("notes.md", f"bin packing notes\n{secret}\n")
    result = retrieve_context(
        [doc], task="bin packing", policy=ContextRetrievalPolicy(budget_chars=10_000)
    )
    assert token not in result.text


def test_documents_from_context_files_uses_source_hash_and_order():
    digest = "a" * 64
    docs = documents_from_context_files(
        {"b.md": "bee", "a.md": "ay"},
        ["b.md", "a.md", "missing.md"],
        [{"path": "b.md", "sha256": digest, "bytes": 3}, "junk"],
    )
    assert [doc.path for doc in docs] == ["b.md", "a.md"]
    assert docs[0].sha256 == digest and docs[0].byte_count == 3
    assert docs[1].sha256_basis == "loaded_text_utf8"


def test_program_error_trace_collects_error_fields_only():
    trace = program_error_trace(
        {"error": "boom", "stderr": "Traceback", "stdout": "ignored"},
        {"traceback": "frame"},
    )
    assert trace.split("\n") == ["boom", "Traceback", "frame"]
    assert program_error_trace(None) == ""


# ---------------------------------------------------------------------------
# Loading from disk, including PDFs
# ---------------------------------------------------------------------------


def test_load_text_document_hashes_exact_bytes(tmp_path):
    path = tmp_path / "notes.md"
    path.write_bytes(b"line one\r\nline two\r\n")
    doc = load_context_document(path, display_path="notes.md")
    assert doc.sha256 == hashlib.sha256(b"line one\r\nline two\r\n").hexdigest()
    assert doc.text == "line one\nline two\n"
    assert doc.byte_count == 20


def test_load_rejects_unsupported_suffix_oversize_and_non_utf8(tmp_path):
    bad = tmp_path / "data.bin"
    bad.write_bytes(b"x")
    with pytest.raises(ContextRetrievalError, match="suffix"):
        load_context_document(bad)
    big = tmp_path / "big.txt"
    big.write_bytes(b"x" * 11)
    with pytest.raises(ContextRetrievalError, match="byte limit"):
        load_context_document(big, max_bytes=10)
    latin = tmp_path / "latin.txt"
    latin.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ContextRetrievalError, match="UTF-8"):
        load_context_document(latin)


def _minimal_pdf(pages: list[str]) -> bytes:
    """Build a tiny uncompressed PDF with one text line per page."""
    objects: list[bytes] = []
    page_ids = [3 + 2 * index for index in range(len(pages))]
    font_id = 3 + 2 * len(pages)
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode())
    for index, text in enumerate(pages):
        content_id = page_ids[index] + 1
        objects.append(
            (
                "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                f"/Resources << /Font << /F1 {font_id} 0 R >> >> "
                f"/Contents {content_id} 0 R >>"
            ).encode()
        )
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
        objects.append(
            b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n"
            + stream + b"\nendstream"
        )
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    ).encode()
    return bytes(out)


def test_pdf_source_is_chunked_with_page_citations_and_byte_hash(tmp_path):
    pytest.importorskip("pypdf")
    raw = _minimal_pdf(
        ["Introduction to evolutionary search", "Bin packing heuristic results", "Appendix"]
    )
    path = tmp_path / "paper.pdf"
    path.write_bytes(raw)
    doc = load_context_document(path, display_path="papers/paper.pdf")
    assert doc.kind == "pdf"
    assert doc.sha256 == hashlib.sha256(raw).hexdigest()
    assert len(doc.pages) == 3
    assert "Bin packing heuristic" in doc.pages[1]

    result = retrieve_context(
        [doc],
        task="bin packing heuristic",
        policy=ContextRetrievalPolicy(
            budget_chars=len(doc.pages[1]) + 1, chunk_max_lines=2, chunk_overlap_lines=1
        ),
    )
    assert "Citation: page 2 lines 1-" in result.text
    assert "Introduction" not in result.text
    source = result.manifest["sources"][0]
    assert source["page_count"] == 3
    assert source["sha256"] == doc.sha256
    assert source["selected_chunks"][0]["page"] == 2


def test_invalid_pdf_reports_extraction_error(tmp_path):
    pytest.importorskip("pypdf")
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"not a pdf")
    with pytest.raises(ContextRetrievalError, match="PDF text could not be extracted"):
        load_context_document(path)


# ---------------------------------------------------------------------------
# PromptSampler opt-in
# ---------------------------------------------------------------------------


def _problem(context_files: dict[str, str]) -> Problem:
    return Problem(
        name="ranked",
        task_description="Improve the bin packing heuristic.",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=Path("validate.py"),
        initial_programs=["x = 1\n"],
        problem_dir=Path("."),
        context_files=context_files,
    )


def _build(sampler: PromptSampler, problem: Problem, evaluation: dict | None = None) -> str:
    parent = Program(
        id="parent",
        code="def solve():\n    return 1\n",
        fitness=0.25,
        metrics={"score": 0.25},
        evaluation=evaluation or {},
    )
    return sampler.build(parent, [], problem, extra_context="", mutation_mode="diff")


def test_prompt_sampler_default_is_unchanged_by_retrieval_field():
    problem = _problem({"notes.md": _big_notes()})
    default = _build(PromptSampler(rng=random.Random(3)), problem)
    explicit_none = PromptSampler(rng=random.Random(3), context_retrieval=None)
    assert _build(explicit_none, problem) == default
    assert "context_retrieval" not in explicit_none.last_metadata


def test_prompt_sampler_opt_in_renders_ranked_chunks_with_manifest():
    problem = _problem({"notes.md": _big_notes(), "other.txt": _filler("zzz", 80)})
    sampler = PromptSampler(
        rng=random.Random(3),
        context_retrieval=ContextRetrievalPolicy(
            budget_chars=400, chunk_max_lines=6, chunk_overlap_lines=1
        ),
    )
    prompt = _build(sampler, problem)
    assert "bin packing heuristic must sort" in prompt
    assert "zzz filler line 0 " not in prompt
    manifest = sampler.last_metadata["context_retrieval"]
    assert manifest["ranked"] is True
    assert [source["path"] for source in manifest["sources"]] == ["notes.md", "other.txt"]
    assert sampler.last_context_text.startswith("Context-Source: ")


def test_prompt_sampler_rejects_non_policy_retrieval_setting():
    with pytest.raises(ValueError, match="ContextRetrievalPolicy"):
        PromptSampler(context_retrieval={"budget_chars": 10})  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Problem context loader integration (excerpt_policy: bm25_chunks)
# ---------------------------------------------------------------------------


def _context_dir(tmp_path: Path, manifest: str | None) -> Path:
    context = tmp_path / "context"
    context.mkdir()
    if manifest is not None:
        (context / "context.yaml").write_text(manifest, encoding="utf-8")
    return context


def _long_notes() -> str:
    return (
        _filler("alpha", 300)
        + "The bin packing heuristic must sort items by decreasing size.\n"
        + _filler("omega", 300)
    )


def test_context_loader_default_head_excerpt_is_unchanged(tmp_path):
    from libreevolve.problems.context_loader import load_context_files

    context = _context_dir(tmp_path, None)
    (context / "notes.md").write_text(_long_notes(), encoding="utf-8")
    (context / "paper.pdf").write_bytes(b"%PDF-1.4\n")
    files, sources, policy = load_context_files(
        tmp_path, task_description="bin packing heuristic"
    )
    assert files["notes.md"].startswith("alpha filler line 0 ")
    assert "bin packing heuristic" not in files["notes.md"]
    assert sources[0]["excerpt_policy"] == "head"
    assert "chunks" not in sources[0]
    assert "excerpt_policy" not in policy
    assert ".pdf" not in policy["extensions"]
    assert {"path": "paper.pdf", "reason": "unsupported_type"} in policy["skipped"]


def test_context_loader_bm25_chunks_ranks_against_task(tmp_path):
    from libreevolve.problems.context_loader import load_context_files

    context = _context_dir(tmp_path, "excerpt_policy: bm25_chunks\nmax_chars_per_source: 800\n")
    raw = _long_notes().encode("utf-8")
    (context / "notes.md").write_bytes(raw)
    (context / "short.txt").write_text("tiny note\n", encoding="utf-8")
    files, sources, policy = load_context_files(
        tmp_path, task_description="Improve the bin packing heuristic."
    )
    assert policy["excerpt_policy"] == "bm25_chunks"
    assert len(files["notes.md"]) <= 800
    assert "bin packing heuristic must sort" in files["notes.md"]
    assert files["notes.md"].startswith("[lines ")
    by_path = {source["path"]: source for source in sources}
    notes = by_path["notes.md"]
    assert notes["sha256"] == hashlib.sha256(raw).hexdigest()
    assert notes["ranked"] is True and notes["truncated"] is True
    text = raw.decode("utf-8")
    for span in notes["chunks"]:
        piece = text[span["start_char"] : span["end_char"]]
        assert hashlib.sha256(piece.encode("utf-8")).hexdigest() == span["chunk_sha256"]
    assert files["short.txt"] == "tiny note\n"
    assert by_path["short.txt"]["ranked"] is False


def test_context_loader_rejects_unknown_excerpt_policy(tmp_path):
    from libreevolve.problems.context_loader import ContextLoadError, load_context_files

    _context_dir(tmp_path, "excerpt_policy: dense\n")
    with pytest.raises(ContextLoadError, match="excerpt_policy"):
        load_context_files(tmp_path)


def test_context_loader_bm25_chunks_loads_pdf_with_page_citations(tmp_path):
    pytest.importorskip("pypdf")
    from libreevolve.problems.context_loader import load_context_files

    context = _context_dir(tmp_path, "excerpt_policy: bm25_chunks\nmax_chars_per_source: 60\n")
    raw = _minimal_pdf(["Introduction to evolutionary search", "Bin packing heuristic results"])
    (context / "paper.pdf").write_bytes(raw)
    files, sources, _ = load_context_files(tmp_path, task_description="bin packing heuristic")
    assert files["paper.pdf"].startswith("[page 2 lines 1-")
    assert "Introduction" not in files["paper.pdf"]
    assert sources[0]["sha256"] == hashlib.sha256(raw).hexdigest()
    assert sources[0]["source_type"] == "pdf"
    assert sources[0]["page_count"] == 2
    assert sources[0]["chunks"][0]["page"] == 2


def test_context_loader_bm25_chunks_skips_broken_pdf_when_configured(tmp_path):
    pytest.importorskip("pypdf")
    from libreevolve.problems.context_loader import ContextLoadError, load_context_files

    context = _context_dir(tmp_path, "excerpt_policy: bm25_chunks\n")
    (context / "broken.pdf").write_bytes(b"not a pdf")
    with pytest.raises(ContextLoadError, match="context_pdf_extraction"):
        load_context_files(tmp_path)
    (context / "context.yaml").write_text(
        "excerpt_policy: bm25_chunks\non_source_failure: skip\n", encoding="utf-8"
    )
    files, _, policy = load_context_files(tmp_path)
    assert files == {}
    assert policy["skipped"][-1]["reason"] == "context_pdf_extraction"


def test_ranked_excerpt_respects_budget_with_citations():
    from libreevolve.problems.context_retrieval import ranked_excerpt

    doc = document_from_text("notes.md", _long_notes())
    excerpt, spans, ranked = ranked_excerpt(
        doc, query_text="bin packing heuristic", max_chars=500
    )
    assert ranked is True
    assert len(excerpt) <= 500
    assert "bin packing heuristic" in excerpt
    assert spans and all(isinstance(span["rank"], int) for span in spans)
    whole, whole_spans, whole_ranked = ranked_excerpt(
        doc, query_text="x", max_chars=len(doc.text)
    )
    assert whole == doc.text and whole_ranked is False and len(whole_spans) == 1


def test_context_loader_bm25_chunks_skips_pdf_when_pypdf_missing(tmp_path, monkeypatch):
    import sys

    from libreevolve.problems.context_loader import load_context_files

    monkeypatch.setitem(sys.modules, "pypdf", None)
    context = _context_dir(tmp_path, "excerpt_policy: bm25_chunks\n")
    (context / "paper.pdf").write_bytes(b"%PDF-1.4\n")
    (context / "notes.md").write_text("bin packing\n", encoding="utf-8")
    files, _, policy = load_context_files(tmp_path, task_description="bin packing")
    assert list(files) == ["notes.md"]
    assert ".pdf" not in policy["extensions"]
    assert {"path": "paper.pdf", "reason": "unsupported_type"} in policy["skipped"]


@pytest.mark.parametrize("budget", [10000, 100])
def test_loaded_source_roles_reach_retrieval_prompt(tmp_path, budget):
    from libreevolve.problems.context_loader import load_context_files

    context = tmp_path / "context"
    context.mkdir()
    (context / "equations.md").write_text("bin packing equation\n" * 20)
    (context / "plain.txt").write_text("unlabelled reference\n")
    (context / "context.yaml").write_text("source_roles:\n  equations.md: equations\n")
    files, sources, _ = load_context_files(tmp_path)
    problem = _problem(files)
    problem.context_sources = sources
    sampler = PromptSampler(
        rng=random.Random(3),
        context_retrieval=ContextRetrievalPolicy(
            budget_chars=budget, chunk_max_lines=2, chunk_overlap_lines=0
        ),
    )
    prompt = _build(sampler, problem)
    assert "Context-Source: equations.md\nSource-Role: equations\n" in prompt
    if budget == 10000:
        assert "Context-Source: plain.txt\nSource-SHA256:" in prompt
    assert sampler.last_metadata["context_retrieval"]["ranked"] == (budget == 100)


def test_retrieval_ignores_invalid_roles_and_keeps_roles_without_hash():
    docs = documents_from_context_files(
        {"a.md": "alpha", "b.md": "beta"}, ["a.md", "b.md"],
        [{"path": "a.md", "source_role": {"role": "equations"}},
         {"path": "b.md", "source_role": {"role": "bad\nInjected: value"}}],
    )
    result = retrieve_context(docs, task="", policy=ContextRetrievalPolicy(budget_chars=100))
    assert "Context-Source: a.md\nSource-Role: equations\n" in result.text
    assert "Context-Source: b.md\nSource-SHA256:" in result.text
    assert "Injected" not in result.text
