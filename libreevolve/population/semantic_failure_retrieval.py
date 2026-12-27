"""Offline retrieval of failed attempts from supplied training source.

Source is keyed by FailedAttempt.dedup_key; attempts themselves have no
workspace. Only bounded AST node-type bigrams and hashed normalized exception
signatures are retained. This index is independent of prompt selection.
"""

from __future__ import annotations

import ast
import hashlib
import math
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from libreevolve.core.evidence_partition import count_held_out_labels
from libreevolve.core.prompt_guards import HoldoutLeakGuard
from libreevolve.population.failure_memory import exception_signature
from libreevolve.population.negative_failure_memory import FailedAttempt

MAX_SOURCE_CHARS = 100_000
MAX_AST_NODES = 4096
MAX_RESULTS = 100


@dataclass(frozen=True)
class RetrievalResult:
    identifier: str
    score: float


def _clean(texts: Iterable[str], guard: HoldoutLeakGuard) -> bool:
    return all(not count_held_out_labels(text) and not guard.scan(text) for text in texts)


def _features(source: str | None, exception: str | None) -> Counter[str]:
    features: Counter[str] = Counter()
    if source and len(source) <= MAX_SOURCE_CHARS:
        try:
            tree = ast.parse(source)
            previous = None
            for number, node in enumerate(ast.walk(tree)):
                if number >= MAX_AST_NODES:
                    break
                current = type(node).__name__
                if previous is not None:
                    features[f"ast:{previous}:{current}"] += 1
                previous = current
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            pass
    if exception and exception.strip():
        signature = exception_signature({"error": exception})
        if signature != "unspecified failure":
            digest = hashlib.sha256(signature.casefold().encode("utf-8", errors="surrogatepass")).hexdigest()
            features[f"exception:{digest}"] += 1
    return features


class SemanticFailureRetrieval:
    """A local TF-IDF cosine index; results with no shared terms are omitted.

    Inputs and all attempt text fields are checked before features and corpus
    frequencies are computed. Duplicate identifiers are rejected. Oversized or
    malformed source contributes no AST features, but its exception can match.
    """

    def __init__(
        self,
        attempts: Iterable[FailedAttempt],
        sources: Mapping[str, str],
        *,
        holdout_guard: HoldoutLeakGuard | None = None,
    ) -> None:
        guard = holdout_guard if holdout_guard is not None else HoldoutLeakGuard()
        if not isinstance(guard, HoldoutLeakGuard):
            raise TypeError("holdout_guard must be a HoldoutLeakGuard")
        self._guard = guard
        self._documents: dict[str, Counter[str]] = {}
        seen: set[str] = set()
        for attempt in attempts:
            key = attempt.dedup_key
            if key in seen:
                raise ValueError("duplicate attempt identifier")
            seen.add(key)
            source = sources.get(key)
            texts = (key, attempt.reason, attempt.signature, attempt.feedback_excerpt,
                     *attempt.changed_files, *attempt.program_ids, *attempt.parent_ids)
            if not _clean((*texts, source or ""), guard):
                continue
            features = _features(source, attempt.signature)
            if features:
                self._documents[key] = features
        frequencies: Counter[str] = Counter()
        for features in self._documents.values():
            frequencies.update(features.keys())
        n = len(self._documents)
        self._idf = {term: math.log((1 + n) / (1 + count)) + 1
                     for term, count in frequencies.items()}

    def search(
        self, source: str | None, exception: str | None, *, limit: int = 10
    ) -> list[RetrievalResult]:
        """Return at most limit positive matches, ordered by score then identifier."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 0 <= limit <= MAX_RESULTS:
            raise ValueError(f"limit must be an integer between 0 and {MAX_RESULTS}")
        if not limit or not _clean((source or "", exception or ""), self._guard):
            return []
        query = _features(source, exception)
        query_weights = {term: count * self._idf[term] for term, count in query.items()
                         if term in self._idf}
        query_norm = math.sqrt(sum(value * value for value in query_weights.values()))
        if not query_norm:
            return []
        results = []
        for key, features in self._documents.items():
            weights = {term: count * self._idf[term] for term, count in features.items()}
            norm = math.sqrt(sum(weights[term] ** 2 for term in sorted(weights)))
            dot = sum(query_weights[term] * weights[term]
                      for term in sorted(query_weights.keys() & weights.keys()))
            if dot:
                results.append(RetrievalResult(key, dot / (query_norm * norm)))
        return sorted(results, key=lambda result: (-result.score, result.identifier))[:limit]
