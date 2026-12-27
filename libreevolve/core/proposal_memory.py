"""Bounded, training-only proposal retrieval and advisory branch statistics.

Callers supply metadata from ``extract_proposal_metadata`` and explicitly
identify its evidence partition. The index is in memory, uses FIFO eviction,
and counts only retained, resolved proposals. Eviction forgets both metadata
and outcome; an evicted identifier may later be inserted as a new attempt.
No prompt or evolution controller is changed by this standalone component.
"""

from __future__ import annotations

import math
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from threading import RLock

from libreevolve.core.evidence_partition import EvidencePartition, count_held_out_labels
from libreevolve.core.memory_system import (
    MAX_LOAD_RECORDS,
    MAX_QUERY_CHARS,
    MAX_TOP_K,
    sanitize_memory_text,
    tokenize,
)


@dataclass(frozen=True)
class ProposalRecord:
    branch_id: str
    proposal_id: str
    idea: str
    rationale: str
    hypothesis: str
    success: bool | None = None


@dataclass(frozen=True)
class SearchHit:
    record: ProposalRecord
    score: int


@dataclass(frozen=True)
class BranchStats:
    attempts: int
    successes: int
    success_rate: float | None
    redirect: bool


def _identifier(value: str) -> str:
    # Reject rather than rewrite identifiers, to avoid aliasing distinct attempts.
    if (not isinstance(value, str) or not value or len(value) > 120
            or sanitize_memory_text(value, 120) != value
            or count_held_out_labels(value)):
        raise ValueError("identifier must be nonempty, bounded and safe")
    return value


class ProposalMemory:
    """An in-process FIFO index; methods are atomic across threads.

    ``failure_threshold`` is inclusive and compared against the fraction of
    retained resolved attempts that failed. A redirect is advice to the caller,
    not a controller action. Callers must supply only public training material;
    the partition declaration and label check cannot identify unlabeled leaks.
    """

    def __init__(self, *, max_records: int = 256, min_attempts: int = 3,
                 failure_threshold: float = 0.8) -> None:
        if (isinstance(max_records, bool) or not isinstance(max_records, int)
                or not 1 <= max_records <= MAX_LOAD_RECORDS):
            raise ValueError("max_records must be a bounded positive integer")
        if (isinstance(min_attempts, bool) or not isinstance(min_attempts, int)
                or min_attempts < 1):
            raise ValueError("min_attempts must be a positive integer")
        if (isinstance(failure_threshold, bool)
                or not isinstance(failure_threshold, (int, float))
                or not math.isfinite(failure_threshold)
                or not 0 <= failure_threshold <= 1):
            raise ValueError("failure_threshold must be finite and in [0, 1]")
        self.max_records = max_records
        self.min_attempts = min_attempts
        self.failure_threshold = failure_threshold
        self._records: OrderedDict[tuple[str, str], ProposalRecord] = OrderedDict()
        self._lock = RLock()

    def add(self, branch_id: str, proposal_id: str, metadata: Mapping[str, str],
            *, partition: EvidencePartition) -> bool:
        """Add a public proposal; exact duplicates are no-ops, conflicts fail."""
        branch_id, proposal_id = _identifier(branch_id), _identifier(proposal_id)
        if partition is not EvidencePartition.PUBLIC:
            raise ValueError("only public training material may be indexed")
        if (not isinstance(metadata, Mapping)
                or not set(metadata).issubset({"idea", "rationale", "hypothesis"})
                or any(not isinstance(value, str) for value in metadata.values())
                or count_held_out_labels(metadata)):
            raise ValueError("invalid or held-out proposal metadata")
        fields = {name: sanitize_memory_text(metadata.get(name, ""))
                  for name in ("idea", "rationale", "hypothesis")}
        if not any(fields.values()):
            raise ValueError("proposal metadata must contain text")
        record = ProposalRecord(branch_id, proposal_id, **fields)
        key = (branch_id, proposal_id)
        with self._lock:
            old = self._records.get(key)
            if old is not None:
                if replace(old, success=None) != record:
                    raise ValueError("proposal already exists with different metadata")
                return False
            self._records[key] = record
            if len(self._records) > self.max_records:
                self._records.popitem(last=False)
            return True

    def record_outcome(self, branch_id: str, proposal_id: str, success: bool) -> bool:
        """Resolve a retained attempt once; repeated identical updates are no-ops."""
        key = (_identifier(branch_id), _identifier(proposal_id))
        if not isinstance(success, bool):
            raise ValueError("success must be a bool")
        with self._lock:
            old = self._records[key]
            if old.success is not None:
                if old.success != success:
                    raise ValueError("proposal outcome is already resolved")
                return False
            self._records[key] = replace(old, success=success)
            return True

    def search(self, query: str, *, branch_id: str | None = None,
               limit: int = 5) -> tuple[SearchHit, ...]:
        """Rank by distinct shared terms, ties by branch then proposal ID."""
        if not isinstance(query, str) or len(query) > MAX_QUERY_CHARS:
            raise ValueError("query must be a bounded string")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 0 <= limit <= MAX_TOP_K:
            raise ValueError("limit is out of range")
        if branch_id is not None:
            _identifier(branch_id)
        terms = set(tokenize(sanitize_memory_text(query, MAX_QUERY_CHARS)))
        with self._lock:
            records = tuple(self._records.values())
        hits = []
        for record in records:
            if branch_id is not None and record.branch_id != branch_id:
                continue
            score = len(terms.intersection(tokenize(
                f"{record.idea} {record.rationale} {record.hypothesis}"
            )))
            if score:
                hits.append(SearchHit(record, score))
        hits.sort(key=lambda hit: (-hit.score, hit.record.branch_id, hit.record.proposal_id))
        return tuple(hits[:limit])

    def branch_stats(self, branch_id: str) -> BranchStats:
        """Return statistics over the branch's retained resolved attempts."""
        _identifier(branch_id)
        with self._lock:
            resolved = [record.success for record in self._records.values()
                        if record.branch_id == branch_id and record.success is not None]
        attempts = len(resolved)
        successes = sum(resolved)
        rate = successes / attempts if attempts else None
        redirect = (attempts >= self.min_attempts
                    and (attempts - successes) / attempts >= self.failure_threshold)
        return BranchStats(attempts, successes, rate, redirect)
