"""Standalone, in-process repository of caller-distilled training insights.

Publication requires the archive's admission event and an explicit training
partition. Evidence is a caller assertion, not authenticated provenance. The
optional holdout guard must be supplied by the caller when a partition exists.
No plugin hooks, persistence, model calls, or cross-process sharing are wired.
Published island IDs must be integers from 0 through 2**63 - 1 inclusive.

Retrieval uses a conservative UTF-8 byte budget over a compact JSON rendering
of each complete note (including attribution), not a model-specific tokenizer.
Consumers must budget any enclosing prompt and use their model's tokenizer if
an exact model token limit is required. Stored text remains untrusted data.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from threading import Lock

from libreevolve.core.evidence_partition import count_held_out_labels
from libreevolve.core.prompt import neutralize_prompt_injection_markers
from libreevolve.core.prompt_context_snapshot import text_held_out_score_labels
from libreevolve.core.prompt_guards import HoldoutLeakGuard
from libreevolve.core.redaction import redact_sensitive_text

# The score scanner only sees the last four words of a long metric name.
# Treat underscores as metric separators as well as ordinary word boundaries.
_SPACED_HOLDOUT = re.compile(r"(?<![a-z0-9])h[eo]ld\s+out(?![a-z0-9])", re.IGNORECASE)


@dataclass(frozen=True)
class NoteDraft:
    program_id: str
    island_id: int
    title: str
    insight: str
    partition: str
    admission: Mapping[str, object]


@dataclass(frozen=True, order=True)
class Attribution:
    program_id: str
    island_id: int


@dataclass(frozen=True)
class Note:
    title: str
    insight: str
    attributions: tuple[Attribution, ...]

    @property
    def token_cost(self) -> int:
        """UTF-8 bytes in the canonical JSON payload, used as budget units."""
        payload = {"title": self.title, "insight": self.insight,
                   "attributions": [[a.program_id, a.island_id] for a in self.attributions]}
        return len(json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8"))


def _positive(value: int) -> bool:
    return type(value) is int and value > 0


def _safe_text(value: str) -> str:
    value = redact_sensitive_text(value)
    value, _ = neutralize_prompt_injection_markers(value)
    value = " ".join(value.split())
    # Joining lines can expose the rest of a quoted credential to the redactor.
    value = redact_sensitive_text(value)
    value, _ = neutralize_prompt_injection_markers(value)
    return value


def _key(title: str, insight: str) -> tuple[str, str]:
    return title.casefold(), insight.casefold()


def _note_text(title: str, insight: str) -> str:
    return title + " " + insight


def _cross_field_match(title: str, insight: str) -> bool:
    """Reject substitutions that cannot be confined to a single field."""
    joined = _note_text(title, insight)
    if redact_sensitive_text(joined) != _note_text(
        redact_sensitive_text(title), redact_sensitive_text(insight)
    ):
        return True
    # Keep the insight mid-line for this comparison. Its own leading role
    # markers are still neutralized when the field is sanitized separately.
    marked_title, _ = neutralize_prompt_injection_markers(title)
    marked_tail, _ = neutralize_prompt_injection_markers("x " + insight)
    marked_note, _ = neutralize_prompt_injection_markers(joined)
    return marked_note != marked_title + marked_tail[1:]


def _terms(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9_]+", text.casefold()))


class CoralKB:
    """Bounded FIFO store with atomic writes and immutable reader snapshots."""

    def __init__(self, *, capacity: int = 256, max_note_chars: int = 400,
                 max_attributions: int = 32, holdout_guard: HoldoutLeakGuard | None = None):
        if not all(_positive(v) for v in (capacity, max_note_chars, max_attributions)):
            raise ValueError("capacity and limits must be positive integers")
        self._capacity = capacity
        self._max_note_chars = max_note_chars
        self._max_attributions = max_attributions
        self._guard = holdout_guard
        self._notes: dict[tuple[str, str], Note] = {}
        self._lock = Lock()

    def _blocked(self, fields: tuple[str, str, str]) -> bool:
        if count_held_out_labels(fields):
            return True
        _, title, insight = fields
        texts = (*fields, _note_text(title, insight))
        if any(_SPACED_HOLDOUT.search(text) or text_held_out_score_labels(text) for text in texts):
            return True
        if self._guard is None:
            return False
        return any(self._guard.scan(text) for text in texts)

    def publish(self, draft: NoteDraft) -> bool:
        """Admit one short structured note; refused drafts leave the store unchanged."""
        if not isinstance(draft, NoteDraft) or not isinstance(draft.admission, Mapping):
            return False
        if (not isinstance(draft.program_id, str) or not draft.program_id.strip()
                or len(draft.program_id) > 128 or type(draft.island_id) is not int
                or not 0 <= draft.island_id <= 2**63 - 1 or draft.partition != "training"
                or draft.admission.get("admitted") is not True
                or draft.admission.get("program_id") != draft.program_id
                or type(draft.admission.get("island_id")) is not int
                or draft.admission.get("island_id") != draft.island_id):
            return False
        if not isinstance(draft.title, str) or not isinstance(draft.insight, str):
            return False
        fields = (draft.program_id, draft.title, draft.insight)
        if (sum(len(field) for field in fields[1:]) > self._max_note_chars
                or count_held_out_labels(draft.admission) or self._blocked(fields)):
            return False
        if _cross_field_match(draft.title, draft.insight):
            return False
        program_id, title, insight = (_safe_text(field) for field in fields)
        if program_id != draft.program_id or not title or not insight:
            return False
        if self._blocked((program_id, title, insight)):
            return False
        if len(title) + len(insight) > self._max_note_chars:
            return False
        # Normalization can complete a marker or credential across the boundary.
        joined = _note_text(title, insight)
        if redact_sensitive_text(joined) != joined or neutralize_prompt_injection_markers(joined)[1]:
            return False
        key = _key(title, insight)
        attribution = Attribution(program_id, draft.island_id)
        with self._lock:
            existing = self._notes.get(key)
            if existing is not None:
                if attribution in existing.attributions:
                    return True
                if len(existing.attributions) >= self._max_attributions:
                    return False
                self._notes[key] = replace(existing, attributions=tuple(sorted(
                    (*existing.attributions, attribution))))
            else:
                if len(self._notes) >= self._capacity:
                    del self._notes[next(iter(self._notes))]
                self._notes[key] = Note(title, insight, (attribution,))
        return True

    def snapshot(self) -> tuple[Note, ...]:
        """Return a consistent immutable snapshot in insertion order."""
        with self._lock:
            return tuple(self._notes.values())

    def retrieve(self, query: str, *, island_id: int, token_limit: int) -> tuple[Note, ...]:
        """Rank peer notes by shared query terms, breaking ties by content.

        Only complete notes fitting the remaining budget are returned; notes
        with no overlap or only local attribution are excluded.
        """
        if (not isinstance(query, str) or type(island_id) is not int or island_id < 0
                or type(token_limit) is not int or token_limit < 0):
            raise ValueError("invalid query, island or token limit")
        query_terms = _terms(query)
        ranked = []
        for note in self.snapshot():
            if not any(a.island_id != island_id for a in note.attributions):
                continue
            score = len(query_terms & _terms(_note_text(note.title, note.insight)))
            if score:
                ranked.append((-score, _key(note.title, note.insight), note))
        ranked.sort(key=lambda item: (item[0], item[1]))
        result = []
        for _, _, note in ranked:
            if note.token_cost <= token_limit:
                result.append(note)
                token_limit -= note.token_cost
        return tuple(result)
