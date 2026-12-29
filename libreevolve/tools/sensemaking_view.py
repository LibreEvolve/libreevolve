"""Offline trajectory and pairwise summaries of saved program workspaces.

The line ratio is changed physical lines (CR, LF, or CRLF boundaries) divided
by the sum of lines on both sides, with zero for two empty workspaces. Review
reasons are prompts for human inspection, not findings about intent or correctness.
"""

from __future__ import annotations

import ast
import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from difflib import SequenceMatcher
from html import escape
from numbers import Real
from pathlib import Path
from typing import TypedDict

from libreevolve.core.artifact_schema import ARTIFACT_SCHEMA_VERSION, HISTORY_RECORD_SCHEMA
from libreevolve.core.candidate import extract_evolve_skeleton, validate_skeleton_preserved
from libreevolve.core.database import _program_from_history_record
from libreevolve.core.evidence_partition import is_held_out_metric_name
from libreevolve.core.jsonl import iter_strict_jsonl_objects, load_strict_json_object, strict_json_loads_object
from libreevolve.core.proposal_lineage import RunLineage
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


def _validate_ratio(ratio: float) -> None:
    if isinstance(ratio, bool) or not isinstance(ratio, Real) or not 0 <= ratio <= 1:
        raise ValueError("broad_edit_line_ratio must be finite and between 0 and 1")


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
    _validate_ratio(broad_edit_line_ratio)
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


class CandidateView(TypedDict):
    program_id: str
    parent_id: str | None
    generation: int
    ancestor_ids: list[str]
    ancestry_complete: bool
    children: list[str]
    fitness: float
    is_valid: bool | None
    history_line: int
    proposal_lineage: str | None
    operations: dict[str, int | None]
    parent_diff: dict | None
    review_reasons: list[str]


class SensemakingReport(TypedDict):
    schema: str
    run_status: str
    broad_edit_line_ratio: float
    candidates: list[CandidateView]
    comparison: dict | None


def _constant_return(program: Program) -> bool:
    """Narrow review hint: a top-level Python function only returns a literal."""
    if not program.primary_file.endswith(".py"):
        return False
    try:
        body = ast.parse(program.code).body
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    for node in body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or len(node.body) != 1:
            continue
        statement = node.body[0]
        if not isinstance(statement, ast.Return):
            continue
        value = statement.value
        if isinstance(value, ast.Constant) and isinstance(value.value, (int, float)):
            return True
        if isinstance(value, ast.Dict) and any(
            isinstance(key, ast.Constant) and key.value in ("score", "fitness", "combined_score")
            and isinstance(item, ast.Constant) and isinstance(item.value, (int, float))
            for key, item in zip(value.keys, value.values)
        ):
            return True
    return False


def _input_present(path: Path) -> bool:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"Expected a regular {path.name} file")
    return path.is_file()


def _history(path: Path) -> tuple[dict[str, Program], dict[str, int], list[dict]]:
    if not _input_present(path):
        raise ValueError("Missing history.jsonl")
    programs: dict[str, Program] = {}
    lines: dict[str, int] = {}
    rows = []
    # Count physical lines, including blanks, for exact links back to the evidence.
    with path.open("rb") as stream:
        for number, raw in enumerate(stream, 1):
            if not raw.strip():
                continue
            if not raw.endswith(b"\n"):
                raise ValueError("Incomplete history.jsonl record")
            row = strict_json_loads_object(raw.decode("utf-8"), source=f"history.jsonl:{number}")
            if "schema_version" in row or "record_schema" in row:
                version = row.get("schema_version")
                if (type(version) is not int or version != ARTIFACT_SCHEMA_VERSION
                        or row.get("record_schema") != HISTORY_RECORD_SCHEMA):
                    raise ValueError("Unsupported history schema")
            if not row.get("files") and not isinstance(row.get("code"), str):
                raise ValueError("History workspace missing")
            program = _program_from_history_record(row, line_label=str(number))
            if "code" in row and row["code"] != program.code:
                raise ValueError("History primary source disagrees with workspace")
            if is_held_out_metric_name(program.id) or is_held_out_metric_name(program.parent_id):
                raise ValueError("Cannot display a reserved evidence label as a program ID")
            if program.id in programs:
                raise ValueError("Duplicate history program ID")
            programs[program.id] = program
            lines[program.id] = number
            rows.append({"id": program.id, "parent_id": program.parent_id,
                         "generation": program.generation, "lineage": program.lineage,
                         "metadata": program.metadata})
    if not programs:
        raise ValueError("No programs in history.jsonl")
    return programs, lines, rows


def build_sensemaking_report(
    run_dir: str | Path, *, compare_ids: Sequence[str] | None = None,
    broad_edit_line_ratio: float = 0.5,
) -> SensemakingReport:
    """Inspect saved evidence only. Counts refer to recorded rows, not billing.

    History owns identity and score. Never copy source, arbitrary metrics, call
    payloads, failure text or nested metadata into the report. Missing streams
    are distinct from present streams with zero matching records.
    """
    _validate_ratio(broad_edit_line_ratio)
    root = Path(run_dir)
    programs, lines, history = _history(root / "history.jsonl")
    comparison = None
    if compare_ids is not None:
        if (isinstance(compare_ids, (str, bytes)) or len(compare_ids) != 2
                or any(not isinstance(pid, str) or pid not in programs for pid in compare_ids)
                or compare_ids[0] == compare_ids[1]):
            raise ValueError("Expected two distinct program IDs from history.jsonl")
        comparison = compare_variants(
            programs[compare_ids[0]], programs[compare_ids[1]],
            broad_edit_line_ratio=broad_edit_line_ratio,
        )

    manifest = root / "manifest.json"
    runtime = load_strict_json_object(manifest).get("runtime") if _input_present(manifest) else None
    status = runtime.get("status") if isinstance(runtime, dict) else None
    calls = root / "llm_calls.jsonl"
    has_calls = _input_present(calls)
    call_rows = []
    if has_calls:
        for row in iter_strict_jsonl_objects(calls):
            if row.get("record_type", "call") == "call":
                call_rows.append({"id": row.get("id"), "status": row.get("status")})
    lineage = RunLineage(history, call_rows)
    failures = root / "failure_history.jsonl"
    has_failures = _input_present(failures)
    failed: Counter[str] = Counter()
    failed_children: Counter[str] = Counter()
    if has_failures:
        for row in iter_strict_jsonl_objects(failures):
            if isinstance(row.get("program_id"), str):
                failed[row["program_id"]] += 1
            if isinstance(row.get("parent_id"), str):
                failed_children[row["parent_id"]] += 1

    children: dict[str, list[str]] = defaultdict(list)
    for pid, program in programs.items():
        stored = program.metadata.get("proposal_lineage")
        if stored is not None and (not isinstance(stored, dict) or stored.get("program_id") != pid
                                   or lineage.get(pid).parent_id != program.parent_id):
            raise ValueError("Inconsistent proposal lineage identity")
        if program.parent_id is not None:
            children[program.parent_id].append(pid)

    candidates: list[CandidateView] = []
    for pid, program in programs.items():
        chain = lineage.ancestry(pid)
        if chain[0].parent_id in programs:
            raise ValueError("Cycle in history ancestry")
        ref = lineage.get(pid)
        call_ids = set(ref.llm_call_ids)
        logged = [call for cid in call_ids if (call := lineage.call(cid)) is not None]
        operations = {
            "linked_calls": len(call_ids),
            "logged_calls": len(logged) if has_calls else None,
            "call_errors": sum(call.get("status") == "error" for call in logged) if has_calls else None,
            "failures": failed[pid] if has_failures else None,
            "failed_children": failed_children[pid] if has_failures else None,
        }
        diff = None
        reasons = []
        if program.parent_id is not None:
            parent = programs.get(program.parent_id)
            diff = compare_variants(parent, program, broad_edit_line_ratio=broad_edit_line_ratio)
            diff["before_id"] = program.parent_id
            reasons.extend(diff["review_reasons"])
            if (parent is not None and "broad_edit" in reasons
                    and program.fitness - parent.fitness >= max(1.0, abs(parent.fitness))):
                reasons.append("large_gain_with_broad_edit")
        if _constant_return(program):
            reasons.append("constant_return")
        valid = program.evaluation.get("is_valid", program.metrics.get("is_valid"))
        candidates.append(CandidateView(
            program_id=pid, parent_id=program.parent_id, generation=program.generation,
            ancestor_ids=[r.program_id for r in chain[:-1]], ancestry_complete=chain[0].parent_id is None,
            children=children[pid], fitness=program.fitness,
            is_valid=valid if isinstance(valid, bool) else None,
            history_line=lines[pid], proposal_lineage=(
                f"history.jsonl:{lines[pid]}#/metadata/proposal_lineage" if ref.source == "recorded" else None
            ),
            operations=operations, parent_diff=diff, review_reasons=reasons,
        ))
    return SensemakingReport(
        schema="libreevolve.sensemaking_report.v1",
        run_status=status if status in ("completed", "aborted") else "unknown",
        broad_edit_line_ratio=float(broad_edit_line_ratio), candidates=candidates, comparison=comparison,
    )


def _display(value: object) -> str:
    return escape(str(value)) if value is not None else "unknown"


def _digest(diff: dict) -> str:
    return (
        f'{_display(diff["before_id"])} &rarr; {_display(diff["after_id"])}: '
        f'{_display(diff["status"])}; lines +{_display(diff["lines_added"])} '
        f'&minus;{_display(diff["lines_deleted"])} (ratio {_display(diff["line_ratio"])}); '
        f'AST nodes {_display(diff["ast_before"])} &rarr; {_display(diff["ast_after"])}; '
        f'{_display(diff["edit_class"])}. Review: {_display(", ".join(diff["review_reasons"]) or "none")}.'
    )


def render_sensemaking_html(report: SensemakingReport) -> str:
    """Self-contained, script-free view; fragment links never open the raw run."""
    candidates = report["candidates"]
    anchors = {row["program_id"]: index for index, row in enumerate(candidates)}

    def link(pid: str) -> str:
        return f'<a href="#candidate-{anchors[pid]}">{escape(pid)}</a>'

    def table(rows: list[CandidateView], order: str) -> str:
        body = []
        for row in rows:
            ops = row["operations"]
            cells = (row["generation"], row["fitness"], row["is_valid"],
                     ", ".join(row["review_reasons"]) or "none", ops["logged_calls"],
                     ops["call_errors"], ops["failures"], ops["failed_children"])
            body.append(f'<tr><th scope="row">{link(row["program_id"])}</th>'
                        + "".join(f"<td>{_display(value)}</td>" for value in cells) + "</tr>")
        return (f'<div class="{order}"><table><thead><tr><th>Program</th><th>Generation</th>'
                '<th>Score</th><th>Valid</th><th>Review hints</th><th>Logged calls</th>'
                '<th>Call errors</th><th>Failures</th><th>Failed children</th></tr></thead>'
                f'<tbody>{"".join(body)}</tbody></table></div>')

    parts = ["""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Candidate trajectories</title><style>
body{font:1rem/1.5 system-ui,sans-serif;max-width:80rem;margin:auto;padding:1rem;overflow-wrap:anywhere}
div{overflow:auto}table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{padding:.5rem;text-align:left;border-bottom:1px solid;vertical-align:top;overflow-wrap:normal}
#history:checked~.score,#score:checked~.history{display:none}article:target{outline:2px solid;outline-offset:4px}
</style><body><h1>Candidate trajectories</h1>""",
             f'<p>Engineering preview &middot; Run status: {_display(report["run_status"])}. '
             'Saved evidence only. Review hints are not proof of misconduct or correctness.</p>']
    if report["comparison"] is not None:
        parts.append(f'<h2>Selected comparison</h2><p>{_digest(report["comparison"])}</p>')
    parts.extend([
        '<h2>Variants</h2><p>Select a program to inspect its ancestry and evidence.</p>',
        '<input type="radio" name="sort" id="history" checked><label for="history">History order</label> ',
        '<input type="radio" name="sort" id="score"><label for="score">Highest score first</label>',
        table(candidates, "history"), table(sorted(candidates, key=lambda row: -row["fitness"]), "score"),
        '<h2>Candidate tree</h2>',
    ])
    for index, row in enumerate(candidates):
        ancestors = " &rarr; ".join(map(link, row["ancestor_ids"]))
        if not row["ancestry_complete"]:
            ancestors = "Incomplete ancestry: " + (ancestors or _display(row["parent_id"]))
        provenance = row["proposal_lineage"] or f'history.jsonl:{row["history_line"]} (derived lineage)'
        parts.append(
            f'<article id="candidate-{index}"><h3>{escape(row["program_id"])}</h3>'
            f'<p>Ancestors: {ancestors or "root"}<br>Children: {", ".join(map(link, row["children"])) or "none"}</p>'
            f'<p>{_digest(row["parent_diff"]) if row["parent_diff"] else "No parent comparison"}</p>'
            f'<p>Evidence: <code>{escape(provenance)}</code> &middot; <a href="#history">Variants</a></p></article>'
        )
    return "\n".join([*parts, "</body></html>"])
