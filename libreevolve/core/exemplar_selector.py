"""Select offline lineage examples; this module does not read or build prompts.

Scores must be higher-is-better training scores on the same named scale.  The
caller supplies that provenance and a token counter for the exact concatenation
of example texts (joined with a newline). Rendering must budget its own wrapper,
register the returned copy examples, and run the leak guard on the final prompt.
The caller must reserve guard capacity for any other configured examples.
Changed Python statements, reordered sibling sequences within replaced runs,
and changed text runs are also fingerprinted. Non-Python files and their changed
runs use only token matching. Edits exceeding the guard limits are skipped.
Fingerprints cover complete regions and can miss fragments of a region.
"""

from __future__ import annotations

import ast
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from fractions import Fraction
import hashlib
from io import StringIO
import json
import math
import re
from numbers import Integral, Real
from textwrap import dedent

from libreevolve.core.candidate import extract_evolve_blocks, validate_evolve_blocks
from libreevolve.core.prompt_guards import (
    MAX_EXAMPLE_CHARS, MAX_EXAMPLES, HoldoutLeakGuard, PromptExample,
    _is_string_expression, _statement_bodies,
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


def _finite_number(value: object) -> int | float | None:
    """Use Python arithmetic without rounding adjacent large integers together."""
    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    try:
        number = int(value) if isinstance(value, Integral) else float(value)
        return number if math.isfinite(number) else None
    except (OverflowError, ValueError):
        return None


def _valid(record: HistoricalRecord) -> bool:
    return (isinstance(record.id, str) and bool(record.id)
            and record.is_valid is True and record.partition == 'training'
            and isinstance(record.score_key, str) and bool(record.score_key)
            and isinstance(record.files, Mapping)
            and all(isinstance(k, str) and isinstance(v, str)
                    for k, v in record.files.items()))


_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


@dataclass(frozen=True)
class _Region:
    text: str
    nodes: ast.stmt | list[ast.stmt] | None = None
    preserve_docstrings: bool = False


def _statement_start(lines: list[str], node: ast.stmt) -> int:
    start = node.lineno - 1
    if isinstance(node, _DEFINITIONS) and node.decorator_list:
        # A parenthesized decorator expression can start below its @.
        start = node.decorator_list[0].lineno - 1
        while start and not lines[start].lstrip().startswith('@'):
            start -= 1
    return start


def _statement_text(lines: list[str], first: ast.stmt, last: ast.stmt) -> str:
    # AST columns count UTF-8 bytes. Keep multiline string contents intact.
    rows = lines[_statement_start(lines, first):last.end_lineno]
    rows[-1] = rows[-1].encode('utf-8')[:last.end_col_offset].decode('utf-8')
    if not isinstance(first, _DEFINITIONS):
        rows[0] = rows[0].encode('utf-8')[first.col_offset:].decode('utf-8')
    return ''.join(rows)


def _reordered_sequences(
    body: list[ast.stmt], positions: dict[ast.stmt, int],
) -> Iterator[list[ast.stmt]]:
    """Find the smallest contiguous groups whose matched siblings changed order."""
    matches = [(i, positions[node]) for i, node in enumerate(body) if node in positions]
    ordered = sorted(position for _, position in matches)
    start = 0
    furthest = -1
    for i, (index, position) in enumerate(matches):
        furthest = max(furthest, position)
        # Once the two prefixes contain the same matches, no later sibling
        # has moved across this boundary. A singleton stayed in order.
        if furthest == ordered[i]:
            if start < i:
                yield body[matches[start][0]:index + 1]
            start = i + 1


def _changed_regions(
    before: str | None, after: str | None, *, is_python: bool,
) -> Iterator[_Region]:
    """Yield whole files and their changed statements or line runs."""
    sides = (before or '', after or '')
    files = [_Region(text) for text in sides]
    regions = []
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
        # can change width or disappear.
        anchors = [{}, {}]
        for i, (tag, a, b, c, d) in enumerate(opcodes):
            for side, rows in enumerate((range(a, b), range(c, d))):
                for offset, row in enumerate(rows):
                    anchors[side][row] = (i, offset if tag == 'equal' else None)

        bodies = [_statement_bodies(text) or [] for text in sides]
        statements = [{}, {}]
        for side, suites in enumerate(bodies):
            nodes = sorted((node for body in suites for node in body),
                           key=lambda node: (node.lineno, node.col_offset))
            for node in nodes:
                run, offset = anchors[side][node.lineno - 1]
                column = node.col_offset if offset is not None else None
                source = _statement_text(lines[side], node, node)
                statements[side][node] = (run, offset, column, source)

        for side, suites in enumerate(bodies):
            # Pair repeated statements in source order. The run in each key
            # keeps matches from crossing an unchanged line.
            other = defaultdict(deque)
            for position, key in enumerate(statements[1 - side].values()):
                other[key].append(position)
            positions = {}
            covered = set()
            changed = []
            for node, key in statements[side].items():
                start = _statement_start(lines[side], node)
                overlaps = {i for i, (a, b) in enumerate(spans[side])
                            if start < b and a < node.end_lineno}
                covered.update(overlaps)
                if other[key]:
                    positions[node] = other[key].popleft()
                # A deletion can leave no changed rows on the shorter side,
                # even at a compound statement's end. Compare both complete
                # statements when both files parsed, falling back to line
                # overlap when the opposite file has no usable statements.
                elif overlaps or statements[1 - side]:
                    changed.append(node)

            groups = [group for body in suites for group in _reordered_sequences(body, positions)]
            # Stripping a reordered docstring from an enclosing fingerprint
            # would also register the remaining siblings as a separate copy.
            moved_strings = {group[0] for group in groups if _is_string_expression(group[0])}
            affected = {node for node in changed
                        if isinstance(node, _DEFINITIONS) and node.body[0] in moved_strings}
            module = suites[0] if suites else []
            if module and (module[0] in moved_strings or affected.intersection(module)):
                files[side] = _Region(sides[side], preserve_docstrings=True)
            for node in changed:
                regions.append(_Region(statements[side][node][-1], node, node in affected))
            for group in groups:
                text = _statement_text(lines[side], group[0], group[-1])
                regions.append(_Region(text, group, any(node in affected for node in group)))
            spans[side] = [span for i, span in enumerate(spans[side]) if i not in covered]
    yield from files
    yield from regions
    for side, runs in enumerate(spans):
        for start, end in runs:
            yield _Region(dedent(''.join(lines[side][start:end])))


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
    by_id = {}
    for record in records:
        if counts[record.id] == 1 and _valid(record):
            score = _finite_number(record.score)
            if score is not None:
                by_id[record.id] = (record, score)
    current_names = {name for _, name in _named_blocks(current_parent)}
    ranked = []
    for child, child_score in by_id.values():
        if child.parent_id not in by_id or child.parent_id == child.id:
            continue
        parent, parent_score = by_id[child.parent_id]
        if parent.score_key != child.score_key:
            continue
        # Fraction uses the exact integer ratio of each float. Keep that
        # precision through ranking even if the reported gain rounds.
        exact_gain = Fraction(child_score) - Fraction(parent_score)
        gain = _finite_number(exact_gain.numerator if exact_gain.denominator == 1 else exact_gain)
        if gain is None or gain <= 0:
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
                is_python = path.lower().endswith('.py')
                regions = _changed_regions(before_text, after_text, is_python=is_python)
                for j, region in enumerate(regions):
                    if not region.text.strip():
                        continue
                    example = PromptExample.from_text(
                        f'exemplar_{digest}_{i}_{j}', region.text, parsed_statement=region.nodes,
                        token_only=not is_python, preserve_docstrings=region.preserve_docstrings,
                    )
                    fingerprint = (example.tokens, example.statements)
                    if fingerprint not in fingerprints:
                        fingerprints.add(fingerprint)
                        examples_list.append(example)
                    if len(examples_list) > MAX_EXAMPLES:
                        raise ValueError('edit exceeds copy guard capacity')
            examples = tuple(examples_list)
        except (ValueError, RecursionError):
            continue
        ranked.append((-overlap, -exact_gain, parent.id, child.id, edit,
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
