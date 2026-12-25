"""Bounded, queryable failure memory built from ``failure_history.jsonl``.

``FailureMemory`` clusters failure records by error category, a normalized
exception signature and the files a mutation changed, and retrieves the
top-k anti-pattern reminders most relevant to a sampled parent workspace.

Retrieval is deterministic and offline. The default relevance score uses
lexical identifier overlap between an entry and the parent workspace plus a
changed-file overlap term. An injectable ``embedder`` callable may replace
the lexical term with cosine similarity; LibreEvolve itself never calls an
embedding model, and tests use a fake embedder.

Every text field is passed through secret redaction and the prompt-injection
marker neutraliser before it is stored, exported or rendered, so failure
text quoted into a prompt cannot carry chat-template tokens, role prefixes,
edit-format fences or instruction-override phrasing. This narrows obvious
injection vectors; it does not make arbitrary untrusted text safe to follow.

Records whose error, diff error, evaluation summary, mutation text or changed
files carry a held-out label are never indexed or imported (fail closed), so
held-out evidence cannot reach a prompt through failure reminders.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from libreevolve.core.evidence_partition import count_held_out_labels
from libreevolve.core.prompt import neutralize_prompt_injection_markers
from libreevolve.core.redaction import REDACTION_GRAMMAR_VERSION, redact_sensitive_text

FAILURE_MEMORY_SCHEMA = "libreevolve.failure_memory.v1"
FAILURE_CATEGORIES: tuple[str, ...] = (
    "diff",
    "compile",
    "timeout",
    "invariant",
    "runtime",
    "invalid",
    "other",
)

DEFAULT_MAX_ENTRIES = 256
DEFAULT_TOP_K = 5
MAX_TOP_K = 32
MAX_TOKENS_PER_ENTRY = 64
MAX_FILES_PER_ENTRY = 8
MAX_BLOCKS_PER_ENTRY = 8
MAX_SOURCES_PER_ENTRY = 8
MAX_IMPORT_ENTRIES = 10_000
MAX_WORKSPACE_SCAN_CHARS = 200_000
MAX_SIGNATURE_CHARS = 200
MAX_EXAMPLE_CHARS = 300
MAX_REMINDER_CHARS = 400
MAX_SOURCE_LABEL_CHARS = 80

Embedder = Callable[[str], Sequence[float]]

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
_EXCEPTION = re.compile(
    r"\b([A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt|Warning))\b[ \t]*:?[ \t]*([^\r\n]*)"
)
_DEF_OR_CLASS = re.compile(r"^[ \t+\-]*(?:async[ \t]+)?(?:def|class)[ \t]+([A-Za-z_]\w*)", re.M)
_TIMEOUT = re.compile(r"\btime[d ]?\s*out\b|\btimeout\b|\bTimeoutError\b", re.IGNORECASE)
_COMPILE_TYPES = frozenset(
    {
        "SyntaxError",
        "IndentationError",
        "TabError",
        "ImportError",
        "ModuleNotFoundError",
    }
)
_INVARIANT_TYPES = frozenset({"AssertionError"})
_INVARIANT_TERMS = re.compile(r"\binvariant\b|\bconstraint\b|\bviolat", re.IGNORECASE)
_COMPILE_TERMS = re.compile(r"\bcompil(?:e|ation)\b|\bsyntax\b", re.IGNORECASE)
_QUOTED = re.compile(r"'[^'\n]*'|\"[^\"\n]*\"")
_HEX = re.compile(r"\b0x[0-9a-fA-F]+\b")
_PATHLIKE = re.compile(r"(?:[A-Za-z]:)?[\w.\-]*[\\/][\w.\-\\/]+")
_NUMBER = re.compile(r"(?<![A-Za-z_])\d+(?:\.\d+)?")
_WHITESPACE = re.compile(r"\s+")

_STOPWORDS = frozenset(
    {
        "and", "as", "assert", "async", "await", "break", "class", "continue",
        "def", "del", "elif", "else", "except", "false", "finally", "for",
        "from", "global", "if", "import", "in", "is", "lambda", "none",
        "nonlocal", "not", "or", "pass", "raise", "return", "true", "try",
        "while", "with", "yield", "self", "the", "this", "that", "line",
        "file", "error", "exception", "traceback", "most", "recent", "call",
        "last", "main", "print",
    }
)


def _sanitize(text: object, max_chars: int) -> str:
    """Redact secrets, defang injection markers and collapse to one line."""
    if text is None:
        return ""
    value = str(text).replace("\r\n", "\n")
    value = redact_sensitive_text(value)
    value, _count = neutralize_prompt_injection_markers(value)
    value = _WHITESPACE.sub(" ", value).strip()
    if len(value) > max_chars:
        marker = "..."[:max_chars]
        value = value[: max_chars - len(marker)].rstrip() + marker
    return value


def sanitize_failure_text(text: object, max_chars: int) -> str:
    """Public form of the redact/neutralize/one-line/truncate sanitizer."""
    return _sanitize(text, max_chars)


_HELD_OUT_SCANNED_FIELDS = ("error", "diff_error", "evaluation", "mutation_text", "changed_files")


def record_has_held_out_label(record: Mapping) -> bool:
    """Whether a failure record's text-bearing fields carry a held-out label."""
    return bool(count_held_out_labels({name: record.get(name) for name in _HELD_OUT_SCANNED_FIELDS}))


def _identifiers(text: str, limit: int | None = None) -> list[str]:
    counts = Counter(
        token.lower()
        for token in _IDENTIFIER.findall(text)
        if token.lower() not in _STOPWORDS
    )
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    tokens = [token for token, _count in ranked]
    return tokens if limit is None else tokens[:limit]


def _record_error_text(record: Mapping) -> str:
    parts: list[str] = []
    for value in (record.get("error"),):
        if isinstance(value, str) and value:
            parts.append(value)
    evaluation = record.get("evaluation")
    if isinstance(evaluation, Mapping):
        for name in ("error", "stderr"):
            value = evaluation.get(name)
            if isinstance(value, str) and value:
                parts.append(value)
        stages = evaluation.get("stages")
        if isinstance(stages, list):
            for stage in stages[:8]:
                if isinstance(stage, Mapping):
                    value = stage.get("error")
                    if isinstance(value, str) and value:
                        parts.append(value)
        stage_errors = evaluation.get("stage_errors")
        if isinstance(stage_errors, list):
            parts.extend(str(value) for value in stage_errors[:8] if value)
    return "\n".join(parts)


def failure_error_text(record: Mapping) -> str:
    """Joined error, stderr and stage-error text of a failure record."""
    return _record_error_text(record)


def _normalize_message(message: str) -> str:
    message = _QUOTED.sub("<s>", message)
    message = _HEX.sub("<hex>", message)
    message = _PATHLIKE.sub("<path>", message)
    message = _NUMBER.sub("<n>", message)
    return _WHITESPACE.sub(" ", message).strip()


def _last_exception(text: str) -> tuple[str, str] | None:
    matches = list(_EXCEPTION.finditer(text))
    if not matches:
        return None
    match = matches[-1]
    exc_type = match.group(1).rsplit(".", 1)[-1]
    return exc_type, _normalize_message(match.group(2))


def classify_failure_category(record: Mapping) -> str:
    """Return one of :data:`FAILURE_CATEGORIES` for a failure record."""
    diff_error = record.get("diff_error")
    if isinstance(diff_error, str) and diff_error.strip():
        return "diff"
    text = _record_error_text(record)
    exception = _last_exception(text)
    exc_type = exception[0] if exception else None
    if _TIMEOUT.search(text):
        return "timeout"
    if exc_type in _COMPILE_TYPES or (exc_type is None and _COMPILE_TERMS.search(text)):
        return "compile"
    if exc_type in _INVARIANT_TYPES or _INVARIANT_TERMS.search(text):
        return "invariant"
    if exc_type is not None:
        return "runtime"
    is_valid = record.get("is_valid")
    if is_valid is False or text.strip():
        return "invalid"
    return "other"


def exception_signature(record: Mapping) -> str:
    """Return a normalized, number- and path-free exception signature."""
    diff_error = record.get("diff_error")
    if isinstance(diff_error, str) and diff_error.strip():
        return _sanitize(f"diff: {_normalize_message(diff_error)}", MAX_SIGNATURE_CHARS)
    text = _record_error_text(record)
    exception = _last_exception(text)
    if exception is not None:
        exc_type, message = exception
        signature = f"{exc_type}: {message}" if message else exc_type
        return _sanitize(signature, MAX_SIGNATURE_CHARS)
    for line in text.splitlines():
        if line.strip():
            return _sanitize(_normalize_message(line), MAX_SIGNATURE_CHARS)
    return "unspecified failure"


def _changed_files(record: Mapping) -> tuple[str, ...]:
    raw = record.get("changed_files")
    if not isinstance(raw, list):
        return ()
    files = sorted(
        {
            _sanitize(path.replace("\\", "/"), 200)
            for path in raw
            if isinstance(path, str) and path
        }
    )
    return tuple(files[:MAX_FILES_PER_ENTRY])


def _mutated_blocks(mutation_text: str) -> tuple[str, ...]:
    names = sorted(set(_DEF_OR_CLASS.findall(mutation_text)))
    return tuple(names[:MAX_BLOCKS_PER_ENTRY])


@dataclass(frozen=True, order=True)
class FailureKey:
    """Cluster identity: error category, exception signature, changed files."""

    category: str
    signature: str
    files: tuple[str, ...]

    @property
    def entry_id(self) -> str:
        payload = json.dumps(
            [self.category, self.signature, list(self.files)],
            separators=(",", ":"),
            ensure_ascii=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


@dataclass
class FailureMemoryEntry:
    """One clustered failure anti-pattern."""

    key: FailureKey
    blocks: tuple[str, ...] = ()
    example_error: str = ""
    mutation_excerpt: str = ""
    tokens: tuple[str, ...] = ()
    occurrence_count: int = 1
    first_generation: int | None = None
    last_generation: int | None = None
    sources: tuple[str, ...] = ()
    last_sequence: int = 0

    @property
    def entry_id(self) -> str:
        return self.key.entry_id

    def document(self) -> str:
        """Text used for embedding-based relevance."""
        return " ".join(
            part
            for part in (
                self.key.category,
                self.key.signature,
                " ".join(self.key.files),
                " ".join(self.blocks),
                self.mutation_excerpt,
            )
            if part
        )

    def to_record(self) -> dict:
        return {
            "entry_id": self.entry_id,
            "category": self.key.category,
            "signature": self.key.signature,
            "files": list(self.key.files),
            "blocks": list(self.blocks),
            "example_error": self.example_error,
            "mutation_excerpt": self.mutation_excerpt,
            "tokens": list(self.tokens),
            "occurrence_count": self.occurrence_count,
            "first_generation": self.first_generation,
            "last_generation": self.last_generation,
            "sources": list(self.sources),
        }


@dataclass(frozen=True)
class AntiPatternReminder:
    """A retrieved, sanitized reminder ready for a prompt."""

    entry_id: str
    category: str
    signature: str
    files: tuple[str, ...]
    occurrence_count: int
    relevance: float
    text: str

    def to_record(self) -> dict:
        return {
            "entry_id": self.entry_id,
            "category": self.category,
            "signature": self.signature,
            "files": list(self.files),
            "occurrence_count": self.occurrence_count,
            "relevance": self.relevance,
        }


def _workspace_files(workspace: object) -> dict[str, str]:
    files = getattr(workspace, "files", workspace)
    if not isinstance(files, Mapping):
        raise TypeError("workspace must be a mapping of path to text or expose .files")
    result: dict[str, str] = {}
    for path, content in files.items():
        if isinstance(path, str) and isinstance(content, str):
            result[path.replace("\\", "/")] = content
    return result


def _workspace_tokens(files: Mapping[str, str]) -> set[str]:
    budget = MAX_WORKSPACE_SCAN_CHARS
    tokens: set[str] = set()
    for path in sorted(files):
        tokens.update(_identifiers(path))
        if budget <= 0:
            continue
        content = files[path][:budget]
        budget -= len(content)
        tokens.update(_identifiers(content))
    return tokens


def _workspace_document(files: Mapping[str, str]) -> str:
    budget = MAX_WORKSPACE_SCAN_CHARS
    parts: list[str] = []
    for path in sorted(files):
        parts.append(path)
        if budget > 0:
            content = files[path][:budget]
            budget -= len(content)
            parts.append(content)
    return "\n".join(parts)


def _validate_vector(vector: object, name: str) -> tuple[float, ...]:
    if isinstance(vector, (str, bytes)) or not isinstance(vector, Sequence):
        raise ValueError(f"embedder returned a non-sequence for {name}")
    values: list[float] = []
    for value in vector:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"embedder returned a non-numeric value for {name}")
        number = float(value)
        if not math.isfinite(number):
            raise ValueError(f"embedder returned a non-finite value for {name}")
        values.append(number)
    if not values:
        raise ValueError(f"embedder returned an empty vector for {name}")
    return tuple(values)


def _cosine(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    if len(left) != len(right):
        raise ValueError("embedder returned vectors of different lengths")
    dot = sum(a * b for a, b in zip(left, right))
    norm = math.sqrt(sum(a * a for a in left)) * math.sqrt(sum(b * b for b in right))
    if norm == 0.0:
        return 0.0
    return max(0.0, min(1.0, dot / norm))


def _positive_int(value: object, name: str, *, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be at most {maximum}")
    return value


def _optional_generation(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


class FailureMemory:
    """Bounded failure index with deterministic top-k retrieval."""

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        embedder: Embedder | None = None,
    ) -> None:
        self.max_entries = _positive_int(max_entries, "max_entries")
        if embedder is not None and not callable(embedder):
            raise TypeError("embedder must be callable")
        self._embedder = embedder
        self._entries: dict[FailureKey, FailureMemoryEntry] = {}
        self._sequence = 0
        self._evicted_count = 0
        self._held_out_excluded_count = 0
        self._embedding_cache: dict[str, tuple[float, ...]] = {}

    # -- construction -------------------------------------------------

    @classmethod
    def from_records(
        cls,
        records: Iterable[Mapping],
        *,
        source: str = "current",
        max_entries: int = DEFAULT_MAX_ENTRIES,
        embedder: Embedder | None = None,
    ) -> FailureMemory:
        memory = cls(max_entries=max_entries, embedder=embedder)
        for record in records:
            memory.add_record(record, source=source)
        return memory

    @classmethod
    def from_failure_history(
        cls,
        path: str | Path,
        *,
        source: str = "current",
        max_entries: int = DEFAULT_MAX_ENTRIES,
        embedder: Embedder | None = None,
    ) -> FailureMemory:
        """Build a memory from a validated ``failure_history.jsonl`` stream."""
        from libreevolve.core.database import load_failure_history_records

        return cls.from_records(
            load_failure_history_records(path),
            source=source,
            max_entries=max_entries,
            embedder=embedder,
        )

    # -- indexing -----------------------------------------------------

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def evicted_count(self) -> int:
        return self._evicted_count

    @property
    def held_out_excluded_count(self) -> int:
        return self._held_out_excluded_count

    def entries(self) -> list[FailureMemoryEntry]:
        return sorted(self._entries.values(), key=lambda entry: entry.entry_id)

    def add_record(self, record: Mapping, *, source: str = "current") -> str | None:
        """Index one failure record; return its entry id, or None if skipped."""
        if not isinstance(record, Mapping):
            return None
        if record_has_held_out_label(record):
            self._held_out_excluded_count += 1
            return None
        source_label = _sanitize(source, MAX_SOURCE_LABEL_CHARS) or "current"
        category = classify_failure_category(record)
        signature = exception_signature(record)
        files = _changed_files(record)
        mutation_text = record.get("mutation_text")
        mutation_text = mutation_text if isinstance(mutation_text, str) else ""
        blocks = tuple(_sanitize(name, 80) for name in _mutated_blocks(mutation_text))
        example_error = _sanitize(_record_error_text(record), MAX_EXAMPLE_CHARS)
        mutation_excerpt = _sanitize(mutation_text, MAX_EXAMPLE_CHARS)
        # Changed files are scored by the separate file-overlap term, so they
        # are left out of the lexical tokens to avoid counting them twice.
        token_source = " ".join([signature, " ".join(blocks), mutation_excerpt])
        candidate = FailureMemoryEntry(
            key=FailureKey(category, signature, files),
            blocks=blocks,
            example_error=example_error,
            mutation_excerpt=mutation_excerpt,
            tokens=tuple(_identifiers(token_source, MAX_TOKENS_PER_ENTRY)),
            occurrence_count=1,
            first_generation=_optional_generation(record.get("generation")),
            last_generation=_optional_generation(record.get("generation")),
            sources=(source_label,),
        )
        return self._merge(candidate)

    def extend(self, records: Iterable[Mapping], *, source: str = "current") -> int:
        added = 0
        for record in records:
            if self.add_record(record, source=source) is not None:
                added += 1
        return added

    def _merge(self, candidate: FailureMemoryEntry) -> str:
        self._sequence += 1
        existing = self._entries.get(candidate.key)
        if existing is None:
            candidate.last_sequence = self._sequence
            self._entries[candidate.key] = candidate
        else:
            existing.occurrence_count += candidate.occurrence_count
            existing.blocks = tuple(
                sorted(set(existing.blocks) | set(candidate.blocks))[
                    :MAX_BLOCKS_PER_ENTRY
                ]
            )
            merged_tokens = list(existing.tokens)
            for token in candidate.tokens:
                if token not in merged_tokens:
                    merged_tokens.append(token)
            existing.tokens = tuple(merged_tokens[:MAX_TOKENS_PER_ENTRY])
            if candidate.example_error:
                existing.example_error = candidate.example_error
            if candidate.mutation_excerpt:
                existing.mutation_excerpt = candidate.mutation_excerpt
            generations = [
                value
                for value in (
                    existing.first_generation,
                    existing.last_generation,
                    candidate.first_generation,
                    candidate.last_generation,
                )
                if value is not None
            ]
            existing.first_generation = min(generations) if generations else None
            existing.last_generation = max(generations) if generations else None
            sources = list(existing.sources)
            for label in candidate.sources:
                if label not in sources:
                    sources.append(label)
            existing.sources = tuple(sources[-MAX_SOURCES_PER_ENTRY:])
            existing.last_sequence = self._sequence
            self._embedding_cache.pop(existing.entry_id, None)
        self._enforce_bound()
        return candidate.key.entry_id

    def _enforce_bound(self) -> None:
        while len(self._entries) > self.max_entries:
            victim = min(
                self._entries.values(),
                key=lambda entry: (
                    entry.occurrence_count,
                    entry.last_sequence,
                    entry.entry_id,
                ),
            )
            del self._entries[victim.key]
            self._embedding_cache.pop(victim.entry_id, None)
            self._evicted_count += 1

    # -- retrieval ----------------------------------------------------

    def _entry_vector(self, entry: FailureMemoryEntry) -> tuple[float, ...]:
        cached = self._embedding_cache.get(entry.entry_id)
        if cached is None:
            assert self._embedder is not None
            cached = _validate_vector(self._embedder(entry.document()), entry.entry_id)
            self._embedding_cache[entry.entry_id] = cached
        return cached

    def query(
        self,
        workspace: object,
        *,
        k: int = DEFAULT_TOP_K,
        min_relevance: float = 0.0,
    ) -> list[AntiPatternReminder]:
        """Return up to ``k`` deduplicated reminders relevant to ``workspace``.

        ``workspace`` is a mapping of path to text, or an object exposing such
        a ``files`` mapping (``Program``/``CandidateWorkspace``). Ranking is
        deterministic: relevance, then occurrence count, then recency, then
        entry id. Reminders sharing a category and signature are collapsed.
        """
        k = _positive_int(k, "k", maximum=MAX_TOP_K)
        if isinstance(min_relevance, bool) or not isinstance(min_relevance, (int, float)):
            raise ValueError("min_relevance must be a number")
        if not math.isfinite(min_relevance) or not 0.0 <= min_relevance <= 1.0:
            raise ValueError("min_relevance must be within [0, 1]")
        files = _workspace_files(workspace)
        if not self._entries:
            return []
        workspace_paths = set(files)
        workspace_tokens = _workspace_tokens(files)
        workspace_vector = None
        if self._embedder is not None:
            workspace_vector = _validate_vector(
                self._embedder(_workspace_document(files)), "workspace"
            )
        scored: list[tuple[float, FailureMemoryEntry]] = []
        for entry in self._entries.values():
            file_term = (
                len(set(entry.key.files) & workspace_paths) / len(entry.key.files)
                if entry.key.files
                else 0.0
            )
            if workspace_vector is not None:
                content_term = _cosine(self._entry_vector(entry), workspace_vector)
            elif entry.tokens:
                content_term = len(set(entry.tokens) & workspace_tokens) / len(
                    entry.tokens
                )
            else:
                content_term = 0.0
            relevance = round(0.5 * file_term + 0.5 * content_term, 6)
            if relevance < min_relevance:
                continue
            scored.append((relevance, entry))
        scored.sort(
            key=lambda item: (
                -item[0],
                -item[1].occurrence_count,
                -item[1].last_sequence,
                item[1].entry_id,
            )
        )
        reminders: list[AntiPatternReminder] = []
        seen: set[tuple[str, str]] = set()
        for relevance, entry in scored:
            dedupe_key = (entry.key.category, entry.key.signature)
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            reminders.append(
                AntiPatternReminder(
                    entry_id=entry.entry_id,
                    category=entry.key.category,
                    signature=entry.key.signature,
                    files=entry.key.files,
                    occurrence_count=entry.occurrence_count,
                    relevance=relevance,
                    text=_reminder_text(entry),
                )
            )
            if len(reminders) >= k:
                break
        return reminders

    # -- cross-run import/export -------------------------------------

    def export_state(self) -> dict:
        """Return a bounded, redacted, JSON-serializable snapshot."""
        return {
            "schema": FAILURE_MEMORY_SCHEMA,
            "redaction_schema": REDACTION_GRAMMAR_VERSION,
            "max_entries": self.max_entries,
            "entry_count": len(self._entries),
            "evicted_count": self._evicted_count,
            "entries": [
                _sanitized_entry_record(entry.to_record())
                for entry in sorted(
                    self._entries.values(),
                    key=lambda entry: (
                        -entry.occurrence_count,
                        -entry.last_sequence,
                        entry.entry_id,
                    ),
                )
            ],
        }

    def import_state(self, state: Mapping, *, source: str) -> int:
        """Merge an exported snapshot; return the number of entries merged.

        Every text field is re-redacted and re-neutralised on import, so a
        hand-edited or foreign snapshot cannot bypass sanitisation, and the
        memory bound is enforced after merging.
        """
        if not isinstance(state, Mapping):
            raise ValueError("failure memory state must be a mapping")
        if state.get("schema") != FAILURE_MEMORY_SCHEMA:
            raise ValueError(
                f"unsupported failure memory schema: {state.get('schema')!r}"
            )
        entries = state.get("entries")
        if not isinstance(entries, list):
            raise ValueError("failure memory state entries must be a list")
        if len(entries) > MAX_IMPORT_ENTRIES:
            raise ValueError(
                f"failure memory state has more than {MAX_IMPORT_ENTRIES} entries"
            )
        source_label = _sanitize(source, MAX_SOURCE_LABEL_CHARS)
        if not source_label:
            raise ValueError("source must be a non-empty label")
        # Merge least-frequent first so frequent entries are most recent and
        # survive eviction when the import overflows the bound.
        parsed = []
        for raw in entries:
            if count_held_out_labels(raw):
                self._held_out_excluded_count += 1
                continue
            parsed.append(_entry_from_record(raw, source_label))
        parsed.sort(key=lambda entry: (entry.occurrence_count, entry.entry_id))
        for entry in parsed:
            self._merge(entry)
        return len(parsed)

    def snapshot_metadata(self) -> dict:
        return {
            "schema": FAILURE_MEMORY_SCHEMA,
            "entry_count": len(self._entries),
            "max_entries": self.max_entries,
            "evicted_count": self._evicted_count,
            "retrieval": "embedder_cosine" if self._embedder else "lexical_overlap",
            "categories": dict(
                sorted(Counter(key.category for key in self._entries).items())
            ),
        }


def _reminder_text(entry: FailureMemoryEntry) -> str:
    parts = [f"[{entry.key.category}] {entry.key.signature}"]
    details = [f"seen {entry.occurrence_count}x"]
    if entry.key.files:
        details.append("files: " + ", ".join(entry.key.files))
    if entry.blocks:
        details.append("blocks: " + ", ".join(entry.blocks))
    parts.append(f"({'; '.join(details)})")
    return _sanitize(" ".join(parts), MAX_REMINDER_CHARS)


def _sanitized_entry_record(record: dict) -> dict:
    record = dict(record)
    record["signature"] = _sanitize(record["signature"], MAX_SIGNATURE_CHARS)
    record["example_error"] = _sanitize(record["example_error"], MAX_EXAMPLE_CHARS)
    record["mutation_excerpt"] = _sanitize(
        record["mutation_excerpt"], MAX_EXAMPLE_CHARS
    )
    return record


def _string_list(value: object, name: str, limit: int, max_chars: int) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"failure memory entry {name} must be a list of strings")
    cleaned: list[str] = []
    for item in value:
        text = _sanitize(item, max_chars)
        if text and text not in cleaned:
            cleaned.append(text)
    return tuple(cleaned[:limit])


def _entry_from_record(raw: object, source_label: str) -> FailureMemoryEntry:
    if not isinstance(raw, Mapping):
        raise ValueError("failure memory entry must be a mapping")
    category = raw.get("category")
    if category not in FAILURE_CATEGORIES:
        raise ValueError(f"failure memory entry has unknown category: {category!r}")
    signature = raw.get("signature")
    if not isinstance(signature, str) or not signature.strip():
        raise ValueError("failure memory entry signature must be a non-empty string")
    occurrence_count = _positive_int(
        raw.get("occurrence_count"), "failure memory entry occurrence_count"
    )
    files = tuple(
        sorted(
            _string_list(raw.get("files"), "files", MAX_FILES_PER_ENTRY, 200)
        )
    )
    sources = list(
        _string_list(
            raw.get("sources"), "sources", MAX_SOURCES_PER_ENTRY, MAX_SOURCE_LABEL_CHARS
        )
    )
    if source_label not in sources:
        sources.append(source_label)
    tokens = tuple(
        token.lower()
        for token in _string_list(raw.get("tokens"), "tokens", MAX_TOKENS_PER_ENTRY, 64)
        if _IDENTIFIER.fullmatch(token)
    )
    example_error = raw.get("example_error", "")
    mutation_excerpt = raw.get("mutation_excerpt", "")
    if not isinstance(example_error, str) or not isinstance(mutation_excerpt, str):
        raise ValueError("failure memory entry text fields must be strings")
    return FailureMemoryEntry(
        key=FailureKey(category, _sanitize(signature, MAX_SIGNATURE_CHARS), files),
        blocks=_string_list(raw.get("blocks"), "blocks", MAX_BLOCKS_PER_ENTRY, 80),
        example_error=_sanitize(example_error, MAX_EXAMPLE_CHARS),
        mutation_excerpt=_sanitize(mutation_excerpt, MAX_EXAMPLE_CHARS),
        tokens=tokens,
        occurrence_count=occurrence_count,
        first_generation=_optional_generation(raw.get("first_generation")),
        last_generation=_optional_generation(raw.get("last_generation")),
        sources=tuple(sources[-MAX_SOURCES_PER_ENTRY:]),
    )


def render_failure_memory_reminders(reminders: Sequence[AntiPatternReminder]) -> str:
    """Render reminders as a prompt section; empty string when none."""
    if not reminders:
        return ""
    lines = []
    for reminder in reminders:
        if not isinstance(reminder, AntiPatternReminder):
            raise TypeError("reminders must be AntiPatternReminder instances")
        lines.append(f"- {_sanitize(reminder.text, MAX_REMINDER_CHARS)}")
    body = "\n".join(lines)
    return f"\n[KNOWN FAILURE PATTERNS - avoid repeating these]\n{body}\n"


__all__ = [
    "AntiPatternReminder",
    "DEFAULT_MAX_ENTRIES",
    "DEFAULT_TOP_K",
    "Embedder",
    "FAILURE_CATEGORIES",
    "FAILURE_MEMORY_SCHEMA",
    "FailureKey",
    "FailureMemory",
    "FailureMemoryEntry",
    "classify_failure_category",
    "exception_signature",
    "failure_error_text",
    "record_has_held_out_label",
    "render_failure_memory_reminders",
    "sanitize_failure_text",
]
