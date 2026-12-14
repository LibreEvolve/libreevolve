"""Parse strict SEARCH/REPLACE blocks into intervals over an inert string.

The two supported fence styles use LF delimiters and exact text matching. The
returned intervals refer to the unchanged input; this module never applies edits.
Fence lines are reserved and cannot appear inside either block body.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class MatchInterval:
    start: int
    end: int
    replacement: str


_FENCES = {
    '<<<SEARCH': ('===', '>>>REPLACE'),
    '<<<<<<< SEARCH': ('=======', '>>>>>>> REPLACE'),
}
_RESERVED = set(_FENCES) | {part for pair in _FENCES.values() for part in pair}


def parse_string_edits(source: str, payload: str) -> tuple[MatchInterval, ...]:
    """Return non-overlapping, uniquely matched intervals, or raise ValueError.

    The payload consists only of consecutive blocks. Each fence occupies a
    complete line; a single final LF is permitted. Match offsets are Python
    string indices. Overlapping occurrences count as distinct matches.
    """
    if not isinstance(source, str) or not isinstance(payload, str):
        raise TypeError('source and payload must be strings')
    lines = payload.split('\n')
    if lines[-1] == '':
        lines.pop()
    result = []
    i = 0
    while i < len(lines):
        opener = lines[i]
        if opener not in _FENCES:
            raise ValueError('expected opening fence')
        separator, closer = _FENCES[opener]
        i += 1
        search_lines = []
        while i < len(lines) and lines[i] not in _RESERVED:
            search_lines.append(lines[i])
            i += 1
        if i == len(lines) or lines[i] != separator:
            raise ValueError('invalid search fence')
        search = '\n'.join(search_lines)
        if not search:
            raise ValueError('empty search')
        i += 1
        replacement_lines = []
        while i < len(lines) and lines[i] not in _RESERVED:
            replacement_lines.append(lines[i])
            i += 1
        if i == len(lines) or lines[i] != closer:
            raise ValueError('invalid replacement fence')
        i += 1
        start = source.find(search)
        if start < 0 or source.find(search, start + 1) >= 0:
            raise ValueError('search must match exactly once')
        end = start + len(search)
        if any(start < match.end and match.start < end for match in result):
            raise ValueError('overlapping intervals')
        result.append(MatchInterval(start, end, '\n'.join(replacement_lines)))
    if not result:
        raise ValueError('no blocks')
    return tuple(result)
