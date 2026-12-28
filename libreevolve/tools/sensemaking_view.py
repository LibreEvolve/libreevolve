"""Internal, offline pairwise summaries of saved program workspaces.

The line ratio is changed physical lines (CR, LF, or CRLF boundaries) divided
by the sum of lines on both sides, with zero for two empty workspaces. Review
reasons are prompts for human inspection, not findings about intent or correctness.
"""

from __future__ import annotations

import ast
import re
from difflib import SequenceMatcher
from math import isfinite
from numbers import Real

from libreevolve.core.candidate import extract_evolve_skeleton, validate_skeleton_preserved
from libreevolve.population.program import Program
from libreevolve.tools.evotrace import classify_edit


def _physical_lines(source: str) -> list[str]:
    """Split on Python physical line boundaries, excluding a final terminator."""
    if not source:
        return []
    lines = re.split(r"\r\n|\r|\n", source)
    if lines[-1] == "":
        lines.pop()
    return lines


def _ast_count(files: dict[str, str]) -> int | None:
    count = 0
    for path, source in files.items():
        if path.endswith(".py"):
            try:
                count += sum(1 for _ in ast.walk(ast.parse(source)))
            except (SyntaxError, ValueError, RecursionError, MemoryError):
                return None
    return count


def _static_digests(files: tuple[dict[str, str | int], ...]) -> dict:
    return {
        item["path"]: (
            item["sha256"],
            isinstance(item.get("content_b64"), str)
            or isinstance(item.get("source_copy_path"), str),
        )
        for item in files
    }


def compare_variants(
    before: Program | None,
    after: Program | None,
    *,
    broad_edit_line_ratio: float = 0.5,
) -> dict:
    """Compare two available programs without running them or returning source.

    A missing Program means unavailable source; an empty Program is available
    empty source. Region scope is unknown unless every changed text file has a
    known original skeleton; a demonstrated violation takes precedence over
    unknown scope elsewhere. Static members are compared by saved digest and
    whether they have materializable content, without reading copied files.
    Entry point switches are reported separately without changing file counts;
    the flag is None when either program is unavailable. Classification is
    unclassifiable if the classifier exceeds Python's recursion or integer
    conversion limit.
    """
    if (isinstance(broad_edit_line_ratio, bool)
            or not isinstance(broad_edit_line_ratio, Real)
            or not isfinite(broad_edit_line_ratio)
            or not 0 <= broad_edit_line_ratio <= 1):
        raise ValueError("broad_edit_line_ratio must be finite and between 0 and 1")
    result = {
        "before_id": before.id if before is not None else None,
        "after_id": after.id if after is not None else None,
        "status": "missing_source",
        "lines_added": None, "lines_deleted": None, "files_changed": None,
        "line_ratio": None, "ast_before": None, "ast_after": None,
        "ast_delta": None, "edit_class": None, "entry_point_changed": None,
        "outside_editable_regions": None, "review_reasons": ["missing_source"],
    }
    if before is None or after is None:
        return result

    old_ws, new_ws = before.workspace(), after.workspace()
    entry_point_changed = old_ws.primary_file != new_ws.primary_file
    old, new = old_ws.files, new_ws.files
    changed = [path for path in sorted(set(old) | set(new)) if old.get(path) != new.get(path)]
    added = deleted = 0
    scope_unknown = False
    scope_violation = False
    for path in changed:
        old_text, new_text = old.get(path), new.get(path)
        a = _physical_lines(old_text) if old_text is not None else []
        b = _physical_lines(new_text) if new_text is not None else []
        for tag, i, j, k, l in SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes():
            if tag in ("replace", "delete"):
                deleted += j - i
            if tag in ("replace", "insert"):
                added += l - k
        if old_text is None:
            scope_unknown = True
            continue
        try:
            skeleton = extract_evolve_skeleton(old_text, path=path)
        except ValueError:
            scope_unknown = True
            continue
        if skeleton is None:
            scope_unknown = True
        elif new_text is None or validate_skeleton_preserved(old_text, new_text, path=path):
            scope_violation = True

    old_static = _static_digests(old_ws.static_files)
    new_static = _static_digests(new_ws.static_files)
    static_changed = {p for p in set(old_static) | set(new_static) if old_static.get(p) != new_static.get(p)}
    if static_changed:
        scope_unknown = True
    total = sum(len(_physical_lines(text)) for text in old.values()) + sum(
        len(_physical_lines(text)) for text in new.values()
    )
    ratio = (added + deleted) / total if total else 0.0
    old_count, new_count = _ast_count(old), _ast_count(new)
    parse_error = old_count is None or new_count is None
    reasons = []
    if (added or deleted) and ratio >= broad_edit_line_ratio:
        reasons.append("broad_edit")
    if scope_violation:
        reasons.append("outside_editable_regions")
    if parse_error:
        reasons.append("parse_error")
    if static_changed:
        reasons.append("binary_change_unmeasured")
    try:
        edit_class = classify_edit(old, new).edit_class
    except (RecursionError, ValueError):
        edit_class = "unclassifiable"
    result.update(
        status="parse_error" if parse_error else "changed" if changed or static_changed or entry_point_changed else "unchanged",
        lines_added=added, lines_deleted=deleted,
        files_changed=len(set(changed) | static_changed), line_ratio=ratio,
        ast_before=old_count, ast_after=new_count,
        ast_delta=new_count - old_count if old_count is not None and new_count is not None else None,
        edit_class=edit_class, entry_point_changed=entry_point_changed,
        outside_editable_regions=True if scope_violation else None if scope_unknown or not changed else False,
        review_reasons=reasons,
    )
    return result
