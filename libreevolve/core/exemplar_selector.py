"""Select offline lineage examples; this module does not read or build prompts.

Scores must be higher-is-better training scores on the same named scale.  The
caller supplies that provenance and a token counter for the exact concatenation
of example texts (joined with a newline). Rendering must budget its own wrapper,
register the returned copy examples, and run the leak guard on the final prompt.
The caller must reserve guard capacity for any other configured examples.
Changed Python statements (including nested definitions) and changed text runs
are also fingerprinted; edits exceeding the guard limits are skipped. These
fingerprints detect whole regions, not arbitrary fragments of a region.
"""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
import hashlib
from io import StringIO
import json
import math
import re
from numbers import Real
from textwrap import dedent

from libreevolve.core.candidate import extract_evolve_blocks, validate_evolve_blocks
from libreevolve.core.prompt_guards import (
    MAX_EXAMPLE_CHARS, MAX_EXAMPLES, HoldoutLeakGuard, PromptExample,
)


@dataclass(frozen=True)
class HistoricalRecord:
    """A supplied workspace and its explicit evaluation provenance."""

    id: str
    parent_id: str | None
    files: Mapping[str, str]
    score: float | None
    is_valid: bool
    partition: str
    score_key: str


@dataclass(frozen=True)
class SelectedExemplar:
    parent_id: str
    child_id: str
    gain: float
    overlap: int
    text: str
    copy_examples: tuple[PromptExample, ...]


def _named_blocks(files: Mapping[str, str]) -> dict[tuple[str, str], str]:
    result = {}
    for path, text in files.items():
        if validate_evolve_blocks(text, path=path) is not None:
            continue
        for block in extract_evolve_blocks(text, path=path):
            # The parser assigns synthetic block_N names to unnamed regions.
            marker = text[block.start:block.content_start]
            if re.search(r'EVOLVE-BLOCK-START[ \t]+' + re.escape(block.name) + r'(?=[\s*/>\-]|$)', marker):
                result[(path, block.name)] = block.content
    return result


def _valid(record: HistoricalRecord) -> bool:
    return (isinstance(record.id, str) and bool(record.id)
            and record.is_valid is True and record.partition == 'training'
            and isinstance(record.score_key, str) and bool(record.score_key)
            and isinstance(record.score, Real) and not isinstance(record.score, bool)
            and math.isfinite(record.score)
            and isinstance(record.files, Mapping)
            and all(isinstance(k, str) and isinstance(v, str)
                    for k, v in record.files.items()))


_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _python_regions(
    text: str, lines: list[str],
) -> tuple[list[tuple[ast.stmt, int, int]], set[ast.stmt]]:
    """Locate top-level statements, nested definitions and same-line statements."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return [], set()
    selected = set(tree.body)
    for parent in ast.walk(tree):
        for _, body in ast.iter_fields(parent):
            if not isinstance(body, list) or not body or not isinstance(body[0], ast.stmt):
                continue
            for left, right in zip(body, body[1:]):
                if left.end_lineno == right.lineno:
                    selected.update((left, right))
    regions = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.stmt):
            continue
        if node.end_lineno is None or node.end_col_offset is None:
            continue
        start = node.lineno - 1
        if isinstance(node, _DEFINITIONS):
            selected.add(node)
            if node.decorator_list:
                # A parenthesized decorator expression can start below its @.
                start = node.decorator_list[0].lineno - 1
                while start and not lines[start].lstrip().startswith('@'):
                    start -= 1
        regions.append((node, start, node.end_lineno))
    return regions, selected


def _statement_text(lines: list[str], node: ast.stmt, start: int, end: int) -> str:
    # AST columns count UTF-8 bytes. Keep definition indentation until dedent
    # so its decorators and body retain their relative indentation.
    rows = lines[start:end]
    rows[-1] = rows[-1].encode('utf-8')[:node.end_col_offset].decode('utf-8')
    if not isinstance(node, _DEFINITIONS):
        rows[0] = rows[0].encode('utf-8')[node.col_offset:].decode('utf-8')
    return dedent(''.join(rows))


def _changed_regions(path: str, before: str | None, after: str | None):
    """Yield changed statements for Python and changed line runs otherwise."""
    sides = (before or '', after or '')
    is_python = path.lower().endswith('.py')
    # Python AST rows count only universal newlines, even inside comments.
    if is_python:
        lines = [StringIO(side, newline=None).readlines() for side in sides]
    else:
        lines = [side.splitlines(keepends=True) for side in sides]
    opcodes = SequenceMatcher(None, *lines, autojunk=False).get_opcodes()
    spans = [[(op[i], op[i + 1]) for op in opcodes if op[0] != 'equal' and op[i] < op[i + 1]]
             for i in (1, 3)]
    if is_python:
        # Align unchanged starts by row and byte column. Within a replaced
        # run align by individual statement text, since an earlier sibling
        # can change width or disappear. Include lone nested statements in
        # the comparison even if only their former siblings are guarded.
        anchors = [{}, {}]
        for i, (tag, a, b, c, d) in enumerate(opcodes):
            for side, rows in enumerate((range(a, b), range(c, d))):
                for offset, row in enumerate(rows):
                    anchors[side][row] = (i, offset if tag == 'equal' else None)

        regions = [_python_regions(text, lines[i]) for i, text in enumerate(sides)]
        statements = [{}, {}]
        for side, (nodes, _) in enumerate(regions):
            for node, start, end in nodes:
                run, offset = anchors[side][node.lineno - 1]
                column = node.col_offset if offset is not None else None
                source = _statement_text(lines[side], node, start, end)
                statements[side][node] = (run, offset, column, source)

        for side, (nodes, selected) in enumerate(regions):
            other = Counter(statements[1 - side].values())
            covered = set()
            for node, start, end in nodes:
                key = statements[side][node]
                unchanged = other[key] > 0
                if unchanged:
                    other[key] -= 1
                if node not in selected:
                    continue
                overlaps = {i for i, (a, b) in enumerate(spans[side]) if start < b and a < end}
                covered.update(overlaps)
                # A deletion can leave no changed rows on the shorter side,
                # even at a compound statement's end. Compare both complete
                # statements when both files parsed, falling back to line
                # overlap when the opposite file has no usable statements.
                if not unchanged and (overlaps or statements[1 - side]):
                    yield key[-1]
            spans[side] = [span for i, span in enumerate(spans[side]) if i not in covered]
    for side, runs in enumerate(spans):
        for start, end in runs:
            yield dedent(''.join(lines[side][start:end]))


def select_exemplars(
    current_parent: Mapping[str, str],
    records: Sequence[HistoricalRecord],
    *,
    token_allowance: int,
    count_tokens: Callable[[str], int],
    holdout_guard: HoldoutLeakGuard,
) -> tuple[SelectedExemplar, ...]:
    """Rank complete workspace edits and greedily pack up to three examples.

    Repeated identities are ambiguous and excluded. Repeated identical edits
    are represented by their best-ranked lineage. An edit includes all changed
    files, including additions and deletions; no example is truncated.
    """
    if isinstance(token_allowance, bool) or not isinstance(token_allowance, int) or token_allowance < 0:
        raise ValueError('token_allowance must be a non-negative integer')
    if not isinstance(holdout_guard, HoldoutLeakGuard):
        raise TypeError('holdout_guard is required')
    counts = Counter(r.id for r in records)
    by_id = {r.id: r for r in records if counts[r.id] == 1 and _valid(r)}
    current_names = {name for _, name in _named_blocks(current_parent)}
    ranked = []
    for child in by_id.values():
        parent = by_id.get(child.parent_id)
        if parent is None or parent.id == child.id or parent.score_key != child.score_key:
            continue
        gain = child.score - parent.score
        if not math.isfinite(gain) or gain <= 0:
            continue
        changes = [(path, parent.files.get(path), child.files.get(path))
                   for path in sorted(parent.files.keys() | child.files.keys())
                   if parent.files.get(path) != child.files.get(path)]
        # Reject the entire edit before diffing even its first file.
        if not changes or any(
            len(content) > MAX_EXAMPLE_CHARS
            for _, old, new in changes
            for content in (old, new) if content is not None
        ):
            continue
        before, after = _named_blocks(parent.files), _named_blocks(child.files)
        touched = {name for path, name in before.keys() | after.keys()
                   if before.get((path, name)) != after.get((path, name))}
        overlap = len(current_names & touched)
        edit = json.dumps(changes, ensure_ascii=True, separators=(',', ':'))
        text = json.dumps({'parent_id': parent.id, 'child_id': child.id,
                           'changes': changes}, ensure_ascii=True, separators=(',', ':'))
        # Scan raw fields as well as JSON so escaping cannot hide a finding.
        if any(holdout_guard.scan(s) for s in (parent.id, child.id, text, *(
            field for change in changes for field in change if field is not None
        ))):
            continue
        digest = hashlib.sha256(edit.encode('utf-8')).hexdigest()
        try:
            examples_list = []
            fingerprints = set()
            for i, (path, before_text, after_text) in enumerate(changes):
                regions = (before_text, after_text, *_changed_regions(path, before_text, after_text))
                for j, content in enumerate(regions):
                    if content is None or not content.strip():
                        continue
                    example = PromptExample.from_text(f'exemplar_{digest}_{i}_{j}', content)
                    fingerprint = (example.tokens, example.statements)
                    if fingerprint not in fingerprints:
                        fingerprints.add(fingerprint)
                        examples_list.append(example)
                    if len(examples_list) > MAX_EXAMPLES:
                        raise ValueError('edit exceeds copy guard capacity')
            examples = tuple(examples_list)
        except (ValueError, RecursionError):
            continue
        ranked.append((-overlap, -gain, parent.id, child.id, edit,
                       SelectedExemplar(parent.id, child.id, gain, overlap, text, examples)))
    ranked.sort(key=lambda item: item[:4])
    selected = []
    seen = set()
    for _, _, _, _, edit, example in ranked:
        if edit in seen:
            continue
        if sum(len(item.copy_examples) for item in selected) + len(example.copy_examples) > MAX_EXAMPLES:
            continue
        combined = '\n'.join([*(item.text for item in selected), example.text])
        size = count_tokens(combined)
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ValueError('count_tokens must return a non-negative integer')
        if size <= token_allowance and not holdout_guard.scan(combined):
            seen.add(edit)
            selected.append(example)
            if len(selected) == 3:
                break
    return tuple(selected)
