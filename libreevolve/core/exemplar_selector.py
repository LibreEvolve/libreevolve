"""Select offline lineage examples; this module does not read or build prompts.

Scores must be higher-is-better training scores on the same named scale.  The
caller supplies that provenance and a token counter for the exact concatenation
of example texts (joined with a newline). Rendering must budget its own wrapper,
register the returned copy examples, and run the leak guard on the final prompt.
The caller must reserve guard capacity for any other configured examples.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
import math
import re
from numbers import Real

from libreevolve.core.candidate import extract_evolve_blocks, validate_evolve_blocks
from libreevolve.core.prompt_guards import MAX_EXAMPLES, HoldoutLeakGuard, PromptExample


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
        if not changes:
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
            examples = tuple(
                PromptExample.from_text(f'exemplar_{digest}_{i}_{side}', content)
                for i, (_, before_text, after_text) in enumerate(changes)
                for side, content in (('before', before_text), ('after', after_text))
                if content is not None and content.strip()
            )
            if len(examples) > MAX_EXAMPLES:
                continue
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
