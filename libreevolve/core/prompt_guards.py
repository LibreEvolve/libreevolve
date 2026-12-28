"""Prompt example-copy detection and held-out leakage preflight.

Two deterministic, bounded guards sit around the mutation prompt:

* :class:`HoldoutLeakGuard` scans the fully assembled prompt **before** it is
  dispatched to a model. Held-out text (the hashed ``held_out/`` partition of
  #164), held-out file paths and configured held-out labels fail closed with a
  typed :class:`PromptLeakError`. This guard has no "warn" mode: held-out
  evidence must never reach a prompt.
* :class:`ExampleCopyGuard` checks a mutated candidate workspace for verbatim
  or identifier-renamed copies of the illustrative examples the prompt shows
  (for example the SEARCH/REPLACE format sample). Its enforcement mode is
  configurable: ``off``, ``warn`` (record the finding and keep evaluating) or
  ``reject`` (fail the candidate with ``diff_error="prompt_example_copy"``).

Findings never quote held-out text, paths or labels. They carry a short
SHA-256 reference instead, because failure records are fed back into later
prompts as recent-failure context.

Matching rules:

* *verbatim*: the example's token sequence (``\\w+`` runs and single
  punctuation characters, whitespace dropped) occurs as a contiguous token
  run in a candidate file. Reformatting and re-indenting do not hide a copy;
  a longer literal such as ``20`` does not match ``2``.
* *renamed*: for Python examples and ``.py`` candidate files, the example's
  statements are alpha-renamed (local names, arguments, function and class
  names map to positional placeholders) and compared as ``ast.dump`` output
  against every contiguous statement window of the same length in any
  statement body of the candidate. Examples normally ignore docstrings.
  Lineage fingerprints retain them when they participate in a reorder.

Only copies that the mutation *introduced* are reported: a match already
present in the same parent file is ignored.

All work is bounded by character and comparison limits. A scan that would
exceed them is reported as ``scan_limit_exceeded`` rather than passed.
"""

from __future__ import annotations

import ast
import copy
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import json
import re
import unicodedata

from libreevolve.core.evidence_partition import (
    HELD_OUT_DIRNAME,
    MIN_PROMPT_LEAK_CHARS,
    HeldOutIsolationError,
    HeldOutPartition,
)

PROMPT_GUARD_POLICY = "libreevolve.prompt_guard.v1"
PROMPT_EXAMPLE_GUARD_MODES = ("off", "warn", "reject")
DEFAULT_PROMPT_EXAMPLE_GUARD_MODE = "warn"
PROMPT_EXAMPLE_COPY_DIFF_ERROR = "prompt_example_copy"
PROMPT_HOLDOUT_LEAK_ERROR = "prompt_holdout_leak"

MAX_PROMPT_SCAN_CHARS = 2_000_000
MAX_CANDIDATE_SCAN_CHARS = 2_000_000
MAX_EXAMPLES = 64
MAX_EXAMPLE_CHARS = 20_000
MAX_HOLDOUT_LABELS = 256
MIN_HOLDOUT_LABEL_CHARS = 3
MAX_HOLDOUT_LABEL_CHARS = 1_000
MAX_WINDOW_COMPARISONS = 200_000
MAX_FINDINGS = 32
_REF_HEX_CHARS = 16

# The SEARCH/REPLACE sample shown by ``_render_mutation_instructions``.
ILLUSTRATIVE_SEARCH_EXAMPLE = "def foo():\n    return 1"
ILLUSTRATIVE_REPLACE_EXAMPLE = "def foo():\n    return 2"
ILLUSTRATIVE_MUTATION_EXAMPLE = (
    "Example format (do NOT copy this, use actual code from the program above):\n"
    "<<<SEARCH\n"
    f"{ILLUSTRATIVE_SEARCH_EXAMPLE}\n"
    "===\n"
    f"{ILLUSTRATIVE_REPLACE_EXAMPLE}\n"
    ">>>REPLACE"
)

_TOKEN_RE = re.compile(r"\w+|[^\w\s]", re.UNICODE)
_WHITESPACE_RE = re.compile(r"\s+", re.UNICODE)


class PromptGuardReason(str, Enum):
    """Closed vocabulary of prompt-guard finding reasons."""

    EXAMPLE_COPY_VERBATIM = "example_copy_verbatim"
    EXAMPLE_COPY_RENAMED = "example_copy_renamed"
    HOLDOUT_TEXT_LEAK = "holdout_text_leak"
    HOLDOUT_PATH_LEAK = "holdout_path_leak"
    HOLDOUT_LABEL_LEAK = "holdout_label_leak"
    SCAN_LIMIT_EXCEEDED = "scan_limit_exceeded"


@dataclass(frozen=True)
class PromptGuardFinding:
    reason: PromptGuardReason
    ref: str
    location: str = ""

    def to_record(self) -> dict:
        record = {"reason": self.reason.value, "ref": self.ref}
        if self.location:
            record["location"] = self.location
        return record


class PromptLeakError(HeldOutIsolationError):
    """An assembled prompt would expose held-out evidence; never dispatch it."""

    def __init__(self, findings: Iterable[PromptGuardFinding], *, source: str) -> None:
        self.findings = tuple(findings)
        if not self.findings:
            raise ValueError("PromptLeakError needs at least one finding")
        self.source = source
        reasons = sorted({finding.reason.value for finding in self.findings})
        super().__init__(
            self.findings[0].reason.value,
            f"{source} would expose held-out evidence ({', '.join(reasons)}); "
            "it was not dispatched",
        )

    def to_record(self) -> dict:
        return {
            "policy": PROMPT_GUARD_POLICY,
            "guard": "holdout_leak",
            "action": "blocked",
            "source": self.source,
            "reasons": sorted({finding.reason.value for finding in self.findings}),
            "findings": [finding.to_record() for finding in self.findings],
        }


def validate_prompt_example_guard_mode(value: object) -> str:
    if not isinstance(value, str) or value not in PROMPT_EXAMPLE_GUARD_MODES:
        raise ValueError(
            "prompt_example_guard_mode must be one of: "
            + ", ".join(PROMPT_EXAMPLE_GUARD_MODES)
        )
    return value


def validate_prompt_guard_examples(value: object) -> list[str]:
    if not isinstance(value, list):
        raise ValueError("prompt_guard_examples must be a list of strings")
    if len(value) > MAX_EXAMPLES:
        raise ValueError(f"prompt_guard_examples may hold at most {MAX_EXAMPLES} entries")
    examples: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"prompt_guard_examples[{index}] must be a non-empty string")
        if len(item) > MAX_EXAMPLE_CHARS:
            raise ValueError(
                f"prompt_guard_examples[{index}] exceeds {MAX_EXAMPLE_CHARS} characters"
            )
        if not _tokens(item):
            raise ValueError(f"prompt_guard_examples[{index}] has no code tokens")
        examples.append(item)
    return examples


def validate_prompt_holdout_labels(value: object) -> list[str]:
    if not isinstance(value, list):
        raise ValueError("prompt_holdout_labels must be a list of strings")
    if len(value) > MAX_HOLDOUT_LABELS:
        raise ValueError(
            f"prompt_holdout_labels may hold at most {MAX_HOLDOUT_LABELS} entries"
        )
    labels: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise ValueError(f"prompt_holdout_labels[{index}] must be a string")
        stripped = _strip_format_chars(item).strip()
        if len(stripped) < MIN_HOLDOUT_LABEL_CHARS:
            raise ValueError(
                f"prompt_holdout_labels[{index}] must have at least "
                f"{MIN_HOLDOUT_LABEL_CHARS} visible characters"
            )
        if len(stripped) > MAX_HOLDOUT_LABEL_CHARS:
            raise ValueError(
                f"prompt_holdout_labels[{index}] exceeds {MAX_HOLDOUT_LABEL_CHARS} characters"
            )
        labels.append(stripped)
    return labels


# ---------------------------------------------------------------------------
# Held-out leakage preflight
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HoldoutLeakGuard:
    """Fail-closed scan of assembled prompt text for held-out evidence."""

    text_fragments: tuple[tuple[str, str], ...] = ()
    path_needles: tuple[tuple[str, str], ...] = ()
    labels: tuple[tuple[str, str], ...] = ()
    # JSON string-escaped forms of ``text_fragments`` that differ from them.
    # Prompt sections render file content as ``Content-JSON`` (``json.dumps``),
    # where quotes, backslashes, newlines and non-ASCII characters are escaped
    # but stay readable to a model.
    escaped_fragments: tuple[tuple[str, str], ...] = ()

    @classmethod
    def from_partition(
        cls,
        partition: HeldOutPartition | None,
        labels: Iterable[str] = (),
    ) -> "HoldoutLeakGuard":
        fragments: list[tuple[str, str]] = []
        escaped: list[tuple[str, str]] = []
        paths: list[tuple[str, str]] = []
        if partition is not None:
            for record_id, text in partition.prompt_fragments:
                normalized = _collapse_whitespace(_strip_format_chars(text))
                if len(normalized) >= MIN_PROMPT_LEAK_CHARS:
                    fragments.append((_ref(record_id), normalized))
                    for variant in _json_escaped_variants(text):
                        if variant != normalized:
                            escaped.append((_ref(record_id), variant))
            for record in partition.records:
                record_id = record.metadata.record_id
                paths.append(
                    (_ref(record_id), _path_key(f"{HELD_OUT_DIRNAME}/{record_id}"))
                )
            root_key = _path_key(str(partition.root))
            paths.append((_ref(HELD_OUT_DIRNAME), root_key))
            canonical_key = _path_key(str(partition.canonical_root))
            if canonical_key != root_key:
                paths.append((_ref(HELD_OUT_DIRNAME), canonical_key))
        label_items = tuple(
            (_ref(label), label) for label in validate_prompt_holdout_labels(list(labels))
        )
        return cls(
            text_fragments=tuple(fragments),
            path_needles=tuple(dict.fromkeys(paths)),
            labels=label_items,
            escaped_fragments=tuple(dict.fromkeys(escaped)),
        )

    @property
    def active(self) -> bool:
        return bool(self.text_fragments or self.path_needles or self.labels)

    def scan(self, text: str) -> tuple[PromptGuardFinding, ...]:
        if not isinstance(text, str):
            raise TypeError("prompt text must be a string")
        if len(text) > MAX_PROMPT_SCAN_CHARS:
            return (
                PromptGuardFinding(
                    PromptGuardReason.SCAN_LIMIT_EXCEEDED, _ref("prompt"), "prompt"
                ),
            )
        visible = _strip_format_chars(text).replace("\r\n", "\n")
        collapsed = _collapse_whitespace(visible)
        path_haystack = _path_key(visible)
        findings: list[PromptGuardFinding] = []
        for ref, fragment in (*self.text_fragments, *self.escaped_fragments):
            if fragment in collapsed:
                findings.append(PromptGuardFinding(PromptGuardReason.HOLDOUT_TEXT_LEAK, ref))
        for ref, needle in self.path_needles:
            if needle and needle in path_haystack:
                findings.append(PromptGuardFinding(PromptGuardReason.HOLDOUT_PATH_LEAK, ref))
        for ref, label in self.labels:
            if label in visible:
                findings.append(
                    PromptGuardFinding(PromptGuardReason.HOLDOUT_LABEL_LEAK, ref)
                )
        return _dedupe(findings)

    def require_clean(self, text: str, *, source: str = "prompt") -> dict:
        """Return a report for a clean prompt; raise :class:`PromptLeakError` otherwise."""
        findings = self.scan(text)
        if findings:
            raise PromptLeakError(findings, source=source)
        return self.report()

    def report(self) -> dict:
        return {
            "policy": PROMPT_GUARD_POLICY,
            "guard": "holdout_leak",
            "action": "allowed",
            "text_fragment_count": len(self.text_fragments),
            "path_needle_count": len(self.path_needles),
            "label_count": len(self.labels),
        }


# ---------------------------------------------------------------------------
# Example-copy detection
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PromptExample:
    """One illustrative prompt example and its precomputed fingerprints."""

    example_id: str
    tokens: tuple[str, ...]
    statements: tuple[str, ...] | None
    preserve_docstrings: bool = False

    @classmethod
    def from_text(
        cls, example_id: str, text: str, *,
        parsed_statement: ast.stmt | list[ast.stmt] | None = None,
        token_only: bool = False,
        preserve_docstrings: bool = False,
    ) -> "PromptExample":
        """Skip Python parsing for token-only examples such as configuration files.

        For nested Python source, supply the original statement or a list
        of reordered siblings to avoid dedenting. Preserve docstrings when
        the edit reorders them with other statements.
        """
        if not isinstance(example_id, str) or not example_id:
            raise ValueError("example_id must be a non-empty string")
        if not isinstance(text, str) or len(text) > MAX_EXAMPLE_CHARS:
            raise ValueError("example text must be a string within the size limit")
        tokens = _tokens(text)
        if not tokens:
            raise ValueError("example text has no code tokens")
        if token_only:
            return cls(example_id, tokens, None)
        if parsed_statement is None:
            statements = _canonical_statements_of_source(text, preserve_docstrings)
        elif isinstance(parsed_statement, list):
            # A reordered window can start mid-body. Dropping a leading
            # string as a docstring could fingerprint a lone sibling.
            statements = _canonical_dump(parsed_statement, preserve_docstrings)
        else:
            body = _strip_docstring([parsed_statement])
            statements = _canonical_dump(body, preserve_docstrings) if body else None
        return cls(example_id, tokens, statements, preserve_docstrings)


def default_prompt_examples() -> tuple[PromptExample, ...]:
    return (
        PromptExample.from_text("mutation_format_search", ILLUSTRATIVE_SEARCH_EXAMPLE),
        PromptExample.from_text("mutation_format_replace", ILLUSTRATIVE_REPLACE_EXAMPLE),
    )


@dataclass(frozen=True)
class ExampleCopyGuard:
    """Detect verbatim or renamed copies of prompt examples in a mutation."""

    mode: str = DEFAULT_PROMPT_EXAMPLE_GUARD_MODE
    examples: tuple[PromptExample, ...] = field(default_factory=default_prompt_examples)

    def __post_init__(self) -> None:
        validate_prompt_example_guard_mode(self.mode)
        if len(self.examples) > MAX_EXAMPLES + 2:
            raise ValueError("too many prompt examples")

    @classmethod
    def from_config(cls, mode: str, extra_examples: Iterable[str] = ()) -> "ExampleCopyGuard":
        extras = validate_prompt_guard_examples(list(extra_examples))
        examples = default_prompt_examples() + tuple(
            PromptExample.from_text(f"configured_{index}", text)
            for index, text in enumerate(extras)
        )
        return cls(mode=validate_prompt_example_guard_mode(mode), examples=examples)

    def check(
        self,
        parent_files: Mapping[str, str],
        child_files: Mapping[str, str],
    ) -> dict | None:
        """Return a guard record when the mutation introduced a copy, else ``None``."""
        if self.mode == "off" or not self.examples:
            return None
        findings = detect_example_copies(child_files, self.examples, parent_files)
        if not findings:
            return None
        return {
            "policy": PROMPT_GUARD_POLICY,
            "guard": "example_copy",
            "mode": self.mode,
            "action": "rejected" if self.mode == "reject" else "warned",
            "reasons": sorted({finding.reason.value for finding in findings}),
            "findings": [finding.to_record() for finding in findings],
        }


def detect_example_copies(
    files: Mapping[str, str],
    examples: Iterable[PromptExample],
    baseline_files: Mapping[str, str] | None = None,
) -> tuple[PromptGuardFinding, ...]:
    """Find example copies in ``files`` that ``baseline_files`` did not already hold."""
    examples = tuple(examples)
    baseline = dict(baseline_files or {})
    budget = _Budget(MAX_WINDOW_COMPARISONS)
    findings: list[PromptGuardFinding] = []
    for path in sorted(files):
        content = files[path]
        if not isinstance(content, str):
            continue
        if baseline.get(path) == content:
            continue
        current = _file_matches(path, content, examples, budget)
        prior_content = baseline.get(path)
        prior: set[tuple[str, PromptGuardReason]] = set()
        if isinstance(prior_content, str) and current:
            prior = {
                (finding.ref, finding.reason)
                for finding in _file_matches(path, prior_content, examples, _Budget(MAX_WINDOW_COMPARISONS))
            }
            # A renamed match in the parent covers a verbatim one too.
            prior |= {
                (ref, PromptGuardReason.EXAMPLE_COPY_VERBATIM)
                for ref, reason in list(prior)
                if reason is PromptGuardReason.EXAMPLE_COPY_RENAMED
            }
            prior |= {
                (ref, PromptGuardReason.EXAMPLE_COPY_RENAMED)
                for ref, reason in list(prior)
                if reason is PromptGuardReason.EXAMPLE_COPY_VERBATIM
            }
        for finding in current:
            if (finding.ref, finding.reason) not in prior:
                findings.append(finding)
        if len(findings) >= MAX_FINDINGS:
            break
    return _dedupe(findings)[:MAX_FINDINGS]


class _Budget:
    def __init__(self, limit: int) -> None:
        self.remaining = limit

    def spend(self, amount: int = 1) -> bool:
        self.remaining -= amount
        return self.remaining >= 0


def _file_matches(
    path: str,
    content: str,
    examples: tuple[PromptExample, ...],
    budget: _Budget,
) -> list[PromptGuardFinding]:
    if len(content) > MAX_CANDIDATE_SCAN_CHARS:
        return [PromptGuardFinding(PromptGuardReason.SCAN_LIMIT_EXCEEDED, _ref(path), path)]
    findings: list[PromptGuardFinding] = []
    tokens = _tokens(content)
    token_key = _token_key(tokens)
    unmatched: list[PromptExample] = []
    for example in examples:
        if _token_key(example.tokens) in token_key:
            findings.append(
                PromptGuardFinding(
                    PromptGuardReason.EXAMPLE_COPY_VERBATIM, example.example_id, path
                )
            )
        elif example.statements is not None:
            unmatched.append(example)
    if unmatched and path.lower().endswith(".py"):
        bodies = _statement_bodies(content)
        if bodies is not None:
            for example in unmatched:
                matched = _renamed_match(example, bodies, budget)
                if matched is None:
                    findings.append(
                        PromptGuardFinding(
                            PromptGuardReason.SCAN_LIMIT_EXCEEDED, _ref(path), path
                        )
                    )
                    break
                if matched:
                    findings.append(
                        PromptGuardFinding(
                            PromptGuardReason.EXAMPLE_COPY_RENAMED,
                            example.example_id,
                            path,
                        )
                    )
    return findings


def _renamed_match(
    example: PromptExample,
    bodies: list[list[ast.stmt]],
    budget: _Budget,
) -> bool | None:
    """True on a match, False on none, None when the comparison budget ran out."""
    statements = example.statements or ()
    width = len(statements)
    if width == 0:
        return False
    first = statements[0]
    for body in bodies:
        for start in range(0, len(body) - width + 1):
            if not budget.spend():
                return None
            window = body[start : start + width]
            # Cheap prefilter: the dump starts with the statement's node type.
            if not first.startswith(type(window[0]).__name__ + "("):
                continue
            if _canonical_dump(window, example.preserve_docstrings) == statements:
                return True
    return False


def _canonical_statements_of_source(
    text: str, preserve_docstrings: bool,
) -> tuple[str, ...] | None:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    body = tree.body if preserve_docstrings else _strip_docstring(tree.body)
    if not body:
        return None
    return _canonical_dump(body, preserve_docstrings)


def _statement_bodies(text: str) -> list[list[ast.stmt]] | None:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    # A reordered sequence can include the first string of a suite.
    # Other examples still match windows starting after that string.
    return [body for parent in ast.walk(tree) for _, body in ast.iter_fields(parent)
            if isinstance(body, list) and body and isinstance(body[0], ast.stmt)]


def _is_string_expression(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def _strip_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    return body[1:] if body and _is_string_expression(body[0]) else body


def _canonical_dump(
    statements: list[ast.stmt], preserve_docstrings: bool,
) -> tuple[str, ...]:
    """Alpha-rename identifiers in order of first use and dump each statement."""
    renamer = _AlphaRenamer()
    dumped: list[str] = []
    for statement in statements:
        clone = renamer.visit(copy.deepcopy(statement))
        if not preserve_docstrings and isinstance(
            clone, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            clone.body = _strip_docstring(clone.body) or [ast.Pass()]
        dumped.append(ast.dump(clone, annotate_fields=True, include_attributes=False))
    return tuple(dumped)


class _AlphaRenamer(ast.NodeTransformer):
    def __init__(self) -> None:
        self.names: dict[str, str] = {}

    def _name(self, value: str | None) -> str | None:
        if value is None:
            return None
        return self.names.setdefault(value, f"_v{len(self.names)}")

    def visit_Name(self, node: ast.Name) -> ast.AST:
        node.id = self._name(node.id) or node.id
        return node

    def visit_arg(self, node: ast.arg) -> ast.AST:
        node.arg = self._name(node.arg) or node.arg
        self.generic_visit(node)
        return node

    def _visit_def(self, node: ast.AST) -> ast.AST:
        node.name = self._name(node.name) or node.name  # type: ignore[attr-defined]
        self.generic_visit(node)
        return node

    visit_FunctionDef = _visit_def
    visit_AsyncFunctionDef = _visit_def
    visit_ClassDef = _visit_def

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> ast.AST:
        node.name = self._name(node.name)
        self.generic_visit(node)
        return node

    def visit_alias(self, node: ast.alias) -> ast.AST:
        node.asname = self._name(node.asname)
        return node


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _tokens(text: str) -> tuple[str, ...]:
    return tuple(_TOKEN_RE.findall(_strip_format_chars(text)))


def _token_key(tokens: tuple[str, ...]) -> str:
    return "\x00" + "\x00".join(tokens) + "\x00"


def _strip_format_chars(text: str) -> str:
    if text.isascii():
        return text
    return "".join(char for char in text if unicodedata.category(char) != "Cf")


def _collapse_whitespace(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text).strip()


def _json_escaped_variants(text: str) -> tuple[str, ...]:
    """Whitespace-collapsed JSON string bodies of ``text`` (ASCII and UTF-8 forms)."""
    variants: list[str] = []
    for ensure_ascii in (True, False):
        body = json.dumps(text, ensure_ascii=ensure_ascii)[1:-1]
        variant = _collapse_whitespace(_strip_format_chars(body))
        if len(variant) >= MIN_PROMPT_LEAK_CHARS and variant not in variants:
            variants.append(variant)
    return tuple(variants)


def _path_key(text: str) -> str:
    return text.replace("\\", "/").casefold()


def _ref(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:_REF_HEX_CHARS]


def _dedupe(findings: Iterable[PromptGuardFinding]) -> tuple[PromptGuardFinding, ...]:
    return tuple(dict.fromkeys(findings))


def guard_record_copy(value: object) -> dict | None:
    """A bounded copy of a guard record for history and failure streams."""
    if not isinstance(value, Mapping) or value.get("policy") != PROMPT_GUARD_POLICY:
        return None
    record = {
        key: copy.deepcopy(value[key])
        for key in ("policy", "guard", "mode", "action", "source", "reasons")
        if key in value
    }
    findings = value.get("findings")
    if isinstance(findings, list):
        record["findings"] = [
            {key: item[key] for key in ("reason", "ref", "location") if key in item}
            for item in findings[:MAX_FINDINGS]
            if isinstance(item, Mapping)
        ]
    return record


__all__ = [
    "DEFAULT_PROMPT_EXAMPLE_GUARD_MODE",
    "ExampleCopyGuard",
    "HoldoutLeakGuard",
    "ILLUSTRATIVE_MUTATION_EXAMPLE",
    "PROMPT_EXAMPLE_COPY_DIFF_ERROR",
    "PROMPT_EXAMPLE_GUARD_MODES",
    "PROMPT_GUARD_POLICY",
    "PROMPT_HOLDOUT_LEAK_ERROR",
    "PromptExample",
    "PromptGuardFinding",
    "PromptGuardReason",
    "PromptLeakError",
    "default_prompt_examples",
    "detect_example_copies",
    "guard_record_copy",
    "validate_prompt_example_guard_mode",
    "validate_prompt_guard_examples",
    "validate_prompt_holdout_labels",
]
