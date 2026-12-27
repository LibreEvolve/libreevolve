"""SEARCH/REPLACE diff engine.

Inspired by AlphaEvolve (arXiv:2506.13131) SEARCH/REPLACE mutation. LibreEvolve
accepts both the AlphaEvolve-style fence spelling and the older compact local
format for backward compatibility.
"""
from __future__ import annotations
import hashlib
import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher, unified_diff
from typing import Literal

from libreevolve.core.redaction import redact_sensitive_text

DIFF_PATTERN = re.compile(r"<<<SEARCH\n(.*?)\n===\n(.*?)\n>>>REPLACE", re.DOTALL)
CANONICAL_DIFF_PATTERN = re.compile(
    r"<<<<<<< SEARCH\n(.*?)\n=======\n(.*?)\n>>>>>>> REPLACE", re.DOTALL
)
PROPOSAL_SECTION_PATTERN = re.compile(
    r"(?im)^\s*(?:\[(IDEA|RATIONALE|HYPOTHESIS)\]|"
    r"(IDEA|RATIONALE|HYPOTHESIS)\s*:)\s*(.*?)\s*$"
)
PROPOSAL_BLOCK_OPEN_PATTERN = re.compile(r"(?im)^\s*\[(IDEA|RATIONALE|HYPOTHESIS)\]\s*$")
PROPOSAL_BLOCK_CLOSE_PATTERN = re.compile(
    r"(?im)^\s*\[/(IDEA|RATIONALE|HYPOTHESIS)\]\s*$"
)
_MAX_PROPOSAL_FIELD_CHARS = 2000
_MAX_EXPLANATORY_PREAMBLE_CHARS = 2000
SKELETON_VIOLATION = "skeleton_violation"
"""Error-code prefix for mutations that touch text outside EVOLVE-BLOCK spans."""

_MUTATION_PAYLOAD_MARKERS = (
    "<<<SEARCH",
    "<<<<<<< SEARCH",
    "<<<FILE",
    "<<<BLOCK",
)

def _strip_fences(text: str) -> str:
    """Remove one markdown code fence only when it wraps the whole response."""
    stripped_start = len(text) - len(text.lstrip())
    stripped_end = len(text.rstrip())
    if stripped_start >= stripped_end:
        return text
    candidate = text[stripped_start:stripped_end]
    first_line_end = candidate.find("\n")
    if first_line_end == -1:
        return text
    first_line = candidate[:first_line_end]
    if not re.fullmatch(r"```[A-Za-z0-9_.:+-]*[ \t]*", first_line):
        return text
    before_closing = candidate.rfind("\n```")
    if before_closing == -1:
        return text
    closing = candidate[before_closing + 1 :]
    if not re.fullmatch(r"```[ \t]*", closing):
        return text
    return candidate[first_line_end + 1 : before_closing + 1]


def apply_diff(
    code: str, diff_text: str, *, fuzzy: FuzzyMatchPolicy | None = None
) -> tuple[str, str | None]:
    """Apply SEARCH/REPLACE blocks. Returns (new_code, diff_error).
    diff_error is None on success.
    Error values: no_diff_blocks | search_not_found | ambiguous_search_match |
    no_valid_changes, plus ``fuzzy_match_bounds_exceeded`` and
    ``fuzzy_reindent_unsafe`` when the opt-in ``fuzzy`` policy is given.

    Without ``fuzzy`` (the default) matching is exact apart from line-ending
    normalization. See :func:`apply_diff_detailed` for the opt-in
    whitespace/indentation-tolerant fallback and its metadata.
    """
    application = apply_diff_detailed(code, diff_text, fuzzy=fuzzy)
    return application.code, application.error


FUZZY_MATCH_BOUNDS_EXCEEDED = "fuzzy_match_bounds_exceeded"
"""Error code when an opt-in fuzzy match would exceed its deterministic bounds."""
FUZZY_REINDENT_UNSAFE = "fuzzy_reindent_unsafe"
"""Error code when a fuzzy-matched REPLACE block cannot be re-indented safely."""

FuzzyOutcome = Literal[
    "not_attempted",
    "matched",
    "no_match",
    "ambiguous",
    "below_min_significant_chars",
    "search_too_large",
    "comparison_budget_exceeded",
    "reindent_unsafe",
    "outside_editable_regions",
    "crosses_editable_region_boundary",
]
"""Typed reason recorded for each SEARCH block's fuzzy fallback decision."""

MatchStrategy = Literal["exact", "fuzzy", "none"]


@dataclass(frozen=True)
class FuzzyMatchPolicy:
    """Bounds for the opt-in whitespace/indentation-tolerant SEARCH fallback.

    The fallback compares whole lines only. Two windows match when, after
    removing trailing whitespace from every line and removing each side's
    common leading indentation, the lines are identical and blank lines line
    up with blank lines. Relative indentation inside the block must therefore
    be unchanged: only a uniform indentation shift and trailing-whitespace
    drift are tolerated.

    ``max_search_lines`` and ``max_line_comparisons`` bound the work done per
    SEARCH block; exceeding either fails closed rather than truncating the
    scan, so the result never depends on where a scan stopped.
    ``min_significant_chars`` is the smallest number of non-whitespace SEARCH
    characters for which the fallback runs at all, so short, generic SEARCH
    text (``pass``, ``return x``) is never relocated by fuzzy matching.
    """

    max_search_lines: int = 200
    max_line_comparisons: int = 2_000_000
    min_significant_chars: int = 12

    def __post_init__(self) -> None:
        for name in ("max_search_lines", "max_line_comparisons", "min_significant_chars"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")


@dataclass(frozen=True)
class DiffBlockMatch:
    """How one SEARCH block was resolved."""

    index: int
    strategy: MatchStrategy
    fuzzy_outcome: FuzzyOutcome = "not_attempted"
    start: int | None = None
    end: int | None = None


@dataclass(frozen=True)
class DiffApplication:
    """Result of :func:`apply_diff_detailed`.

    ``code`` is the original text whenever ``error`` is set; a failed block
    never leaves a partial edit behind.
    """

    code: str
    error: str | None
    blocks: tuple[DiffBlockMatch, ...] = field(default_factory=tuple)
    diagnostics: dict[str, object] = field(default_factory=dict)

    @property
    def fuzzy_match_used(self) -> bool:
        return self.error is None and any(
            block.strategy == "fuzzy" for block in self.blocks
        )

    def metadata(self) -> dict[str, object]:
        """JSON-serializable summary suitable for candidate metadata."""
        return {
            "fuzzy_match_used": self.fuzzy_match_used,
            "fuzzy_block_indexes": [
                block.index for block in self.blocks if block.strategy == "fuzzy"
            ],
            "block_strategies": [block.strategy for block in self.blocks],
            "fuzzy_outcomes": [block.fuzzy_outcome for block in self.blocks],
        }


def apply_diff_detailed(
    code: str,
    diff_text: str,
    *,
    fuzzy: FuzzyMatchPolicy | None = None,
    editable_regions: list[tuple[int, int]] | None = None,
) -> DiffApplication:
    """Apply SEARCH/REPLACE blocks and report how every block matched.

    Exact (line-ending tolerant) matching always runs first. Only when exact
    matching finds zero occurrences of a SEARCH block, and ``fuzzy`` is given,
    does the whitespace/indentation-tolerant fallback described on
    :class:`FuzzyMatchPolicy` run. The fallback must find exactly one matching
    window in the whole text; more than one fails closed with
    ``ambiguous_search_match``. The REPLACE block is re-indented from the
    SEARCH block's common indentation to the matched window's, and a REPLACE
    line indented less than that common indentation fails closed with
    ``fuzzy_reindent_unsafe`` instead of guessing.

    ``editable_regions`` (``(start, end)`` offsets into ``code``, for example
    from ``candidate.editable_evolve_spans``) restricts every edit, exact or
    fuzzy, to lie inside a single region. A unique match outside the regions
    fails with a ``skeleton_violation:*`` code and is never applied. Regions
    are shifted as earlier blocks change the text, so later blocks are checked
    against the same interiors.
    """
    blocks = parse_diff_blocks(diff_text)
    consumed_error = validate_diff_payload_shape(diff_text)
    if consumed_error is not None:
        return DiffApplication(code, consumed_error)
    regions = None if editable_regions is None else sorted(editable_regions)
    result = code
    records: list[DiffBlockMatch] = []

    def fail(error: str, record: DiffBlockMatch) -> DiffApplication:
        diagnostics: dict[str, object] = {}
        if error == "search_not_found":
            closest = _closest_match(result, search, record.index)
            if closest is not None:
                diagnostics["closest_match"] = closest
        return DiffApplication(code, error, tuple(records) + (record,), diagnostics)

    for index, (search, replace) in enumerate(blocks):
        if not search.strip():
            return fail("search_not_found", DiffBlockMatch(index, "none"))
        exact_count = _line_ending_tolerant_matches(result, search)
        if exact_count > 1:
            return fail("ambiguous_search_match", DiffBlockMatch(index, "none"))
        if exact_count == 1:
            start, end = find_search_spans(result, search)[0]
            region_error = _region_violation((start, end), regions)
            if region_error is not None:
                return fail(skeleton_violation(region_error), DiffBlockMatch(index, "none"))
            replacement = _adapt_line_endings(
                replace, _dominant_line_ending(result[start:end])
            )
            strategy: MatchStrategy = "exact"
            outcome: FuzzyOutcome = "not_attempted"
        else:
            if fuzzy is None:
                return fail("search_not_found", DiffBlockMatch(index, "none"))
            outcome, window = _fuzzy_find(result, search, fuzzy)
            if window is None:
                return fail(_fuzzy_error(outcome), DiffBlockMatch(index, "none", outcome))
            start, end, target_indent = window
            region_error = _region_violation((start, end), regions)
            if region_error is not None:
                return fail(
                    skeleton_violation(region_error),
                    DiffBlockMatch(index, "none", region_error),
                )
            reindented = _reindent_replacement(search, replace, target_indent)
            if reindented is None:
                return fail(
                    FUZZY_REINDENT_UNSAFE,
                    DiffBlockMatch(index, "none", "reindent_unsafe"),
                )
            replacement = _adapt_line_endings(
                reindented, _dominant_line_ending(result[start:end])
            )
            strategy = "fuzzy"
            outcome = "matched"
        result = result[:start] + replacement + result[end:]
        regions = _shift_regions(regions, start, end, len(replacement))
        records.append(
            DiffBlockMatch(index, strategy, outcome, start, start + len(replacement))
        )
    if result == code:
        return DiffApplication(code, "no_valid_changes", tuple(records))
    return DiffApplication(result, None, tuple(records))


# Limits apply before any quadratic matcher or unified diff is invoked.
_CLOSEST_MAX_INPUT_CHARS = 100_000
_CLOSEST_MAX_SEARCH_CHARS = 2_048
_CLOSEST_MAX_SEARCH_LINES = 40
_CLOSEST_MAX_WINDOW_CHARS = 2_048
_CLOSEST_MAX_COMPARISONS = 2_000_000
_CLOSEST_MAX_DIFF_CHARS = 1_000


def _closest_match(code: str, search: str, index: int) -> dict[str, object] | None:
    """Describe the best equal-line-count window; line spans are zero-based, end exclusive.

    The earliest window wins ties. Bounds reject the entire scan rather than
    reporting a misleading best match from a partial scan. This is advice only.
    """
    if not search.strip() or len(code) > _CLOSEST_MAX_INPUT_CHARS:
        return None
    if len(search) > _CLOSEST_MAX_SEARCH_CHARS:
        return None
    search = _normalize_line_endings(search)
    lines = _normalize_line_endings(code).splitlines()
    search_lines = search.split("\n")
    width = len(search_lines)
    windows = len(lines) - width + 1
    if width > _CLOSEST_MAX_SEARCH_LINES or windows < 1:
        return None
    max_line = max(map(len, lines), default=0)
    max_window = min(_CLOSEST_MAX_WINDOW_CHARS + 1, max_line * width + width - 1)
    if max_window > _CLOSEST_MAX_WINDOW_CHARS:
        return None
    if windows * len(search) * max_window > _CLOSEST_MAX_COMPARISONS:
        return None
    best_score = -1.0
    best_start = 0
    best_window = ""
    for start in range(windows):
        window = "\n".join(lines[start:start + width])
        score = SequenceMatcher(None, search, window, autojunk=False).ratio()
        if score > best_score:
            best_score, best_start, best_window = score, start, window
    diagnostic: dict[str, object] = {
        "hunk_index": index,
        "best_line_start": best_start,
        "best_line_end": best_start + width,
        "similarity": best_score,
    }
    # A partial PEM block cannot safely be redacted after selecting a window.
    # Omit the excerpt if either input contains a private-key boundary.
    if re.search(r"(?i)(?:BEGIN|END) [A-Z0-9 ]*PRIVATE KEY", code + search):
        return diagnostic
    if any(ord(char) < 32 and char not in "\n\t" for char in search + best_window):
        return diagnostic
    safe_search = redact_sensitive_text(search)
    safe_window = redact_sensitive_text(best_window)
    excerpt = "".join(unified_diff(
        [line + "\n" for line in safe_search.split("\n")],
        [line + "\n" for line in safe_window.split("\n")],
        fromfile="search", tofile="target", lineterm="\n",
    ))
    diagnostic["unified_diff"] = excerpt[:_CLOSEST_MAX_DIFF_CHARS]
    return diagnostic


def _fuzzy_error(outcome: FuzzyOutcome) -> str:
    if outcome == "ambiguous":
        return "ambiguous_search_match"
    if outcome in ("search_too_large", "comparison_budget_exceeded"):
        return FUZZY_MATCH_BOUNDS_EXCEEDED
    return "search_not_found"


def _region_violation(
    span: tuple[int, int], regions: list[tuple[int, int]] | None
) -> Literal["outside_editable_regions", "crosses_editable_region_boundary"] | None:
    if regions is None or span_within_regions(span, regions):
        return None
    start, end = span
    if any(start < region_end and region_start < end for region_start, region_end in regions):
        return "crosses_editable_region_boundary"
    return "outside_editable_regions"


def _shift_regions(
    regions: list[tuple[int, int]] | None, start: int, end: int, new_length: int
) -> list[tuple[int, int]] | None:
    if regions is None:
        return None
    delta = new_length - (end - start)
    shifted: list[tuple[int, int]] = []
    for region_start, region_end in regions:
        if region_end < start or (region_end == start and region_start < start):
            shifted.append((region_start, region_end))
        elif region_start <= start and end <= region_end:
            shifted.append((region_start, region_end + delta))
        else:
            shifted.append((region_start + delta, region_end + delta))
    return shifted


_LINE_PATTERN = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)?")


def _split_lines_with_offsets(text: str) -> list[tuple[int, int]]:
    """Return ``(start, content_end)`` for each line, excluding its terminator."""
    lines: list[tuple[int, int]] = []
    for match in _LINE_PATTERN.finditer(text):
        if match.start() == len(text) and match.end() == match.start():
            break
        content = match.group(0).rstrip("\r\n")
        lines.append((match.start(), match.start() + len(content)))
    if not lines or text.endswith(("\n", "\r")):
        lines.append((len(text), len(text)))
    return lines


def _leading_whitespace(line: str) -> str:
    return line[: len(line) - len(line.lstrip(" \t"))]


def _common_indent(lines: list[str]) -> str:
    indents = [_leading_whitespace(line) for line in lines if line.strip()]
    if not indents:
        return ""
    prefix = indents[0]
    for indent in indents[1:]:
        while not indent.startswith(prefix):
            prefix = prefix[:-1]
    return prefix


def _fuzzy_find(
    code: str, search: str, policy: FuzzyMatchPolicy
) -> tuple[FuzzyOutcome, tuple[int, int, str] | None]:
    """Find the unique whole-line window equal to ``search`` modulo whitespace drift."""
    search_lines = [line.rstrip() for line in _normalize_line_endings(search).split("\n")]
    if sum(len("".join(line.split())) for line in search_lines) < policy.min_significant_chars:
        return "below_min_significant_chars", None
    if len(search_lines) > policy.max_search_lines:
        return "search_too_large", None
    search_indent = _common_indent(search_lines)
    dedented = [line[len(search_indent):] if line else "" for line in search_lines]
    anchor = next(i for i, line in enumerate(dedented) if line)
    line_spans = _split_lines_with_offsets(code)
    code_lines = [code[start:end].rstrip() for start, end in line_spans]
    width = len(dedented)
    windows = len(code_lines) - width + 1
    if windows < 1:
        return "no_match", None
    if windows * width > policy.max_line_comparisons:
        return "comparison_budget_exceeded", None
    found: list[tuple[int, str]] = []
    for first in range(windows):
        anchor_line = code_lines[first + anchor]
        expected = dedented[anchor]
        if not anchor_line.endswith(expected):
            continue
        target_indent = anchor_line[: len(anchor_line) - len(expected)]
        if target_indent.strip(" \t"):
            continue
        if all(
            (code_lines[first + offset] == target_indent + line)
            if line
            else not code_lines[first + offset]
            for offset, line in enumerate(dedented)
        ):
            found.append((first, target_indent))
            if len(found) > 1:
                return "ambiguous", None
    if not found:
        return "no_match", None
    first, target_indent = found[0]
    start = line_spans[first][0]
    end = line_spans[first + width - 1][1]
    return "matched", (start, end, target_indent)


def _reindent_replacement(search: str, replace: str, target_indent: str) -> str | None:
    """Move ``replace`` from the SEARCH block's indentation to ``target_indent``."""
    search_lines = [line.rstrip() for line in _normalize_line_endings(search).split("\n")]
    search_indent = _common_indent(search_lines)
    output: list[str] = []
    for line in _normalize_line_endings(replace).split("\n"):
        if not line.strip():
            output.append("")
            continue
        if not line.startswith(search_indent):
            return None
        output.append(target_indent + line[len(search_indent):])
    return "\n".join(output)


def validate_diff_payload_shape(diff_text: str) -> str | None:
    """Validate diff syntax without requiring SEARCH text to match a candidate."""
    if not parse_diff_blocks(diff_text):
        return "no_diff_blocks"
    return _validate_consumed_diff_text(diff_text)


def find_search_spans(code: str, search: str) -> list[tuple[int, int]]:
    """Return every ``(start, end)`` span of ``search`` in ``code``.

    Matching is line-ending tolerant like :func:`apply_diff`, and the spans are
    offsets into the original ``code`` (not the normalized text), so callers can
    compare them with marker-delimited regions. Overlapping matches are
    reported so a match that straddles an edit boundary is never hidden behind
    an earlier non-overlapping one.
    """
    if not search:
        return []
    normalized_code, starts, ends = _normalize_line_endings_with_offsets(code)
    normalized_search = _normalize_line_endings(search)
    spans: list[tuple[int, int]] = []
    index = normalized_code.find(normalized_search)
    while index >= 0:
        end = index + len(normalized_search)
        spans.append((starts[index], ends[end - 1]))
        index = normalized_code.find(normalized_search, index + 1)
    return spans


def span_within_regions(
    span: tuple[int, int], regions: list[tuple[int, int]]
) -> bool:
    """Return True when ``span`` lies entirely inside one ``(start, end)`` region."""
    start, end = span
    return any(region_start <= start and end <= region_end for region_start, region_end in regions)


def skeleton_violation(detail: str) -> str:
    """Build the explicit error code for an edit outside EVOLVE-BLOCK spans."""
    return f"{SKELETON_VIOLATION}:{detail}"


def _line_ending_tolerant_matches(code: str, search: str) -> int:
    normalized_code, _starts, _ends = _normalize_line_endings_with_offsets(code)
    normalized_search = _normalize_line_endings(search)
    return normalized_code.count(normalized_search)


def _replace_line_ending_tolerant(code: str, search: str, replace: str) -> str:
    normalized_code, starts, ends = _normalize_line_endings_with_offsets(code)
    normalized_search = _normalize_line_endings(search)
    start = normalized_code.find(normalized_search)
    if start < 0:
        return code
    end = start + len(normalized_search)
    original_start = starts[start] if start < len(starts) else len(code)
    original_end = ends[end - 1] if end > 0 else original_start
    original_span = code[original_start:original_end]
    replacement = _adapt_line_endings(replace, _dominant_line_ending(original_span))
    return code[:original_start] + replacement + code[original_end:]


def _normalize_line_endings(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _normalize_line_endings_with_offsets(text: str) -> tuple[str, list[int], list[int]]:
    chars: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    index = 0
    while index < len(text):
        if text.startswith("\r\n", index):
            chars.append("\n")
            starts.append(index)
            ends.append(index + 2)
            index += 2
            continue
        char = text[index]
        chars.append("\n" if char == "\r" else char)
        starts.append(index)
        ends.append(index + 1)
        index += 1
    return "".join(chars), starts, ends


def _dominant_line_ending(text: str) -> str:
    crlf = text.count("\r\n")
    without_crlf = text.replace("\r\n", "")
    lf = without_crlf.count("\n")
    cr = without_crlf.count("\r")
    if crlf >= lf and crlf >= cr and crlf > 0:
        return "\r\n"
    if cr > lf and cr > 0:
        return "\r"
    return "\n"


def _adapt_line_endings(text: str, line_ending: str) -> str:
    normalized = _normalize_line_endings(text)
    if line_ending == "\n":
        return normalized
    return normalized.replace("\n", line_ending)


def parse_diff_blocks(diff_text: str) -> list[tuple[str, str]]:
    """Parse compact and AlphaEvolve-style SEARCH/REPLACE blocks."""
    diff_text = diff_text.replace("\r\n", "\n")
    diff_text = _strip_fences(diff_text)
    matches = _diff_matches(diff_text)
    return [(search, replace) for _, search, replace in sorted(matches, key=lambda item: item[0])]


def _diff_matches(diff_text: str) -> list[tuple[int, str, str]]:
    matches: list[tuple[int, str, str]] = []
    for pattern in (DIFF_PATTERN, CANONICAL_DIFF_PATTERN):
        matches.extend(
            (match.start(), match.group(1).rstrip("\n"), match.group(2).rstrip("\n"))
            for match in pattern.finditer(diff_text)
        )
    return matches


def _diff_match_spans(diff_text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for pattern in (DIFF_PATTERN, CANONICAL_DIFF_PATTERN):
        spans.extend(match.span() for match in pattern.finditer(diff_text))
    return sorted(spans)


def _validate_consumed_diff_text(diff_text: str) -> str | None:
    text = _strip_fences(diff_text.replace("\r\n", "\n"))
    spans = _diff_match_spans(text)
    if not spans:
        return None
    outside: list[str] = []
    cursor = 0
    for start, end in spans:
        outside.append(text[cursor:start])
        cursor = end
    outside.append(text[cursor:])
    leading = strip_allowed_leading_preamble(outside[0])
    remainder = leading + "".join(strip_proposal_metadata(segment) for segment in outside[1:])
    if remainder.strip():
        return "malformed_diff:unconsumed_text"
    return None


def extract_proposal_metadata(response_text: str) -> dict:
    """Extract optional IDEA/RATIONALE/HYPOTHESIS sections from a mutation response."""
    metadata: dict[str, str] = {}
    sections, _ = _proposal_sections_and_payload(response_text)
    for label, raw_value in sections:
        value = _truncate_metadata_field(raw_value.strip())
        if label and value and label not in metadata:
            metadata[label] = value
    return metadata


def strip_proposal_metadata(response_text: str) -> str:
    """Remove optional proposal sections, leaving only the mutation payload."""
    _, payload = _split_proposal_preamble(response_text)
    return payload.lstrip("\n")


def extract_explanatory_preamble(response_text: str) -> dict:
    """Return bounded freeform rationale before the first mutation marker."""
    if not isinstance(response_text, str):
        return {}
    text = response_text.replace("\r\n", "\n")
    text = _strip_fences(text)
    structured_preamble, payload = _split_proposal_preamble(text)
    if structured_preamble.strip() and payload.strip() and not payload.startswith("\n"):
        return {}
    marker_index = _first_mutation_marker_index(payload)
    if marker_index is None:
        return {}
    preamble = payload[:marker_index].strip()
    if not preamble or _contains_mutation_marker_fragment(preamble):
        return {}
    redacted = redact_sensitive_text(preamble)
    truncated = len(redacted) > _MAX_EXPLANATORY_PREAMBLE_CHARS
    preview = (
        redacted[: _MAX_EXPLANATORY_PREAMBLE_CHARS - 14].rstrip()
        + "\n...[truncated]"
        if truncated
        else redacted
    )
    return {
        "schema": "libreevolve.explanatory_preamble.v1",
        "source": "freeform_text_before_first_mutation_marker",
        "policy": "bounded_redacted_leading_preamble_only",
        "structured_proposal_preamble_present": bool(structured_preamble.strip()),
        "sha256": hashlib.sha256(redacted.encode("utf-8")).hexdigest(),
        "chars": len(redacted),
        "preview": preview,
        "preview_chars": len(preview),
        "truncated": truncated,
    }


def strip_allowed_leading_preamble(text: str) -> str:
    """Strip structured metadata plus safe freeform text before a payload marker."""
    structured_preamble, payload = _split_proposal_preamble(text)
    if not payload.strip():
        return ""
    if structured_preamble.strip() and not payload.startswith("\n"):
        return payload
    if _contains_mutation_marker_fragment(payload):
        return payload
    return ""


def validate_proposal_metadata_preamble(response_text: str) -> str | None:
    """Return an error for ambiguous proposal metadata before mutation payload."""
    text = response_text.replace("\r\n", "\n")
    text = _strip_fences(text)
    lines = text.splitlines(keepends=True)
    seen_metadata = False
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped_line = line.rstrip("\n")
        open_match = PROPOSAL_BLOCK_OPEN_PATTERN.match(stripped_line)
        if open_match:
            seen_metadata = True
            label = open_match.group(1).upper()
            index += 1
            closed = False
            while index < len(lines):
                close_match = PROPOSAL_BLOCK_CLOSE_PATTERN.match(lines[index].rstrip("\n"))
                if close_match and close_match.group(1).upper() == label:
                    closed = True
                    index += 1
                    break
                index += 1
            if not closed:
                return "malformed_proposal_metadata:unterminated_section"
            continue
        if PROPOSAL_SECTION_PATTERN.match(stripped_line):
            seen_metadata = True
            index += 1
            continue
        if not seen_metadata:
            return None
        if not stripped_line.strip():
            return None
        if any(
            PROPOSAL_SECTION_PATTERN.match(candidate.rstrip("\n"))
            or PROPOSAL_BLOCK_OPEN_PATTERN.match(candidate.rstrip("\n"))
            for candidate in lines[index + 1 :]
        ):
            return "malformed_proposal_metadata:multiline_continuation"
        return None
    return None


def _split_proposal_preamble(response_text: str) -> tuple[str, str]:
    _, payload = _proposal_sections_and_payload(response_text)
    response_text = response_text.replace("\r\n", "\n")
    response_text = _strip_fences(response_text)
    return response_text[: len(response_text) - len(payload)], payload


def _proposal_sections_and_payload(response_text: str) -> tuple[list[tuple[str, str]], str]:
    response_text = response_text.replace("\r\n", "\n")
    response_text = _strip_fences(response_text)
    cursor = 0
    sections: list[tuple[str, str]] = []
    while cursor < len(response_text):
        line_end = response_text.find("\n", cursor)
        if line_end == -1:
            line_end = len(response_text)
            line = response_text[cursor:line_end]
        else:
            line = response_text[cursor : line_end + 1]
        line_text = line.rstrip("\n")
        open_match = PROPOSAL_BLOCK_OPEN_PATTERN.match(line_text)
        if open_match:
            label = open_match.group(1).lower()
            content_start = cursor + len(line)
            close_match = _proposal_block_close_match(response_text, content_start, label)
            if close_match is None:
                break
            content = response_text[content_start : close_match.start()]
            sections.append((label, content.strip()))
            cursor = close_match.end()
            if cursor < len(response_text) and response_text[cursor : cursor + 1] == "\n":
                cursor += 1
            continue
        match = PROPOSAL_SECTION_PATTERN.match(line_text)
        if match:
            label = (match.group(1) or match.group(2) or "").lower()
            sections.append((label, match.group(3).strip()))
            cursor += len(line)
            continue
        break
    if not sections:
        return [], response_text
    return sections, response_text[cursor:]


def _proposal_block_close_match(
    response_text: str, start: int, label: str
) -> re.Match[str] | None:
    for match in PROPOSAL_BLOCK_CLOSE_PATTERN.finditer(response_text, start):
        if match.group(1).lower() == label:
            return match
    return None


def _truncate_metadata_field(value: str) -> str:
    if len(value) <= _MAX_PROPOSAL_FIELD_CHARS:
        return value
    return value[: _MAX_PROPOSAL_FIELD_CHARS - 14].rstrip() + "\n...[truncated]"


def _first_mutation_marker_index(text: str) -> int | None:
    indexes = [text.find(marker) for marker in _MUTATION_PAYLOAD_MARKERS]
    indexes = [index for index in indexes if index >= 0]
    return min(indexes) if indexes else None


def _contains_mutation_marker_fragment(text: str) -> bool:
    return "<<<" in text or ">>>>" in text or "=======" in text
