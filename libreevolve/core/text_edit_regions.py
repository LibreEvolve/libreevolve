"""Pure-text fixed-skeleton validation for explicitly marked edit regions.

Marker lines are exactly ``# EVOLVE-BLOCK-START`` and ``# EVOLVE-BLOCK-END``,
optionally followed by a space and the same identifier on both lines. Markers
must occupy complete lines; nested, malformed, unmatched and duplicate named
regions are rejected. The marker lines and all text outside regions, including
line endings, must match exactly. This is independent of candidate parsing and
does not execute or assess the safety of the text inside regions.
"""

import re

_MARKER = re.compile(r"# EVOLVE-BLOCK-(START|END)(?: ([A-Za-z0-9_.:-]+))?(?:\r\n|\n|\r)?\Z")
_TOKEN = "EVOLVE-BLOCK-"


def _skeleton(text: str) -> tuple[str, ...]:
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    segments = []
    fixed = []
    current = None
    seen = set()
    count = 0
    for line in text.splitlines(keepends=True):
        marker = _MARKER.fullmatch(line)
        if _TOKEN in line and marker is None:
            raise ValueError("malformed marker")
        if marker:
            kind, name = marker.groups()
            if kind == "START":
                if current is not None:
                    raise ValueError("nested region")
                if name is not None and name in seen:
                    raise ValueError("duplicate region name")
                if name is not None:
                    seen.add(name)
                fixed.append(line)
                segments.append("".join(fixed))
                fixed = []
                current = (name,)
                count += 1
            else:
                if current is None or current[0] != name:
                    raise ValueError("unmatched region end")
                current = None
                fixed.append(line)
        elif current is None:
            fixed.append(line)
    if current is not None or not count:
        raise ValueError("missing region or end marker")
    segments.append("".join(fixed))
    return tuple(segments)


def validate_edit_regions(original: str, candidate: str) -> None:
    """Raise ValueError unless only region interiors differ; otherwise return None."""
    if _skeleton(original) != _skeleton(candidate):
        raise ValueError("fixed skeleton differs")
