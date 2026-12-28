from dataclasses import asdict
import json

import pytest

from libreevolve.core.prompt_guards import HoldoutLeakGuard
from libreevolve.population.negative_failure_memory import FailedAttempt
from libreevolve.population.semantic_failure_retrieval import SemanticFailureRetrieval


def attempt(key, signature="ValueError: bad value", **kwargs):
    return FailedAttempt(key, "runtime", signature, kwargs.pop("feedback_excerpt", ""), **kwargs)


def test_structure_and_normalized_exceptions():
    entries = [attempt("similar", "ValueError: bad value 12"), attempt("other", "ValueError: bad value 33")]
    sources = {"similar": "def f(x):\n return x + 1", "other": "while True:\n pass"}
    index = SemanticFailureRetrieval(entries, sources)
    results = index.search("def g(y):\n return y + 2", "ValueError: bad value 99")
    assert results[0].identifier == "similar"
    assert results[0].score > results[1].score
    assert set(asdict(results[0])) == {"identifier", "score"}


def test_absent_malformed_and_empty():
    index = SemanticFailureRetrieval([attempt("missing"), attempt("broken")], {"broken": "def ("})
    assert [r.identifier for r in index.search(None, "ValueError: bad value")] == ["broken", "missing"]
    assert index.search("def (", "") == []
    assert SemanticFailureRetrieval([], {}).search("x = 1", "") == []
    assert index.search(None, None) == []


def test_json_surrogate_exception_is_indexed_and_searchable():
    exception = json.loads('"ValueError: bad byte \\udcff"')
    index = SemanticFailureRetrieval([attempt("surrogate", exception)], {"surrogate": "x = 1"})
    results = index.search(None, exception)
    assert [result.identifier for result in results] == ["surrogate"]
    assert results[0].score > 0


def test_holdout_excluded_before_weights_and_queries():
    guard = HoldoutLeakGuard.from_partition(None, ["SECRET_CASE"])
    clean = attempt("clean")
    source = "x = 1"
    baseline = SemanticFailureRetrieval([clean], {"clean": source}, holdout_guard=guard)
    entries = [clean, attempt("leak"), attempt("feedback", feedback_excerpt="SECRET_CASE")]
    index = SemanticFailureRetrieval(entries, {"clean": source, "leak": "# SECRET_CASE\nx = 1"}, holdout_guard=guard)
    assert index.search(source, "") == baseline.search(source, "")
    assert index.search("# SECRET_CASE\nx = 1", "") == []
    assert index.search(source, "SECRET_CASE") == []


def test_stable_ties_limits_and_duplicate_ids():
    entries = [attempt("z"), attempt("a"), attempt("m")]
    a = SemanticFailureRetrieval(entries, {})
    b = SemanticFailureRetrieval(reversed(entries), {})
    assert a.search(None, "ValueError: bad value", limit=2) == b.search(None, "ValueError: bad value", limit=2)
    assert [r.identifier for r in a.search(None, "ValueError: bad value", limit=2)] == ["a", "m"]
    assert a.search(None, "ValueError: bad value", limit=0) == []
    with pytest.raises(ValueError):
        a.search(None, "", limit=10000)
    with pytest.raises(ValueError):
        SemanticFailureRetrieval([entries[0], entries[0]], {})
