"""Program-ID provenance snapshots and held-out score guards for mutation prompts.

AlphaEvolve's prompt sampler renders the task, the parent program, selected
inspirations with their scores and metrics, evaluator feedback and the
mutation instructions. :class:`~libreevolve.core.prompt.PromptSampler`
already renders those channels; this module records **what actually reached
the model** and adds one more fail-closed guard.

* :func:`build_prompt_context_snapshot` returns a deterministic, bounded
  ``libreevolve.prompt_context_snapshot.v1`` record: per channel whether it
  was rendered, disabled by the context policy or dropped by the section
  packer (with its character count and SHA-256), and every candidate program
  ID with its role and whether it survived inspiration limits and packing.
  The rendered prompt text is unchanged; the snapshot is metadata only.
* :func:`find_held_out_score_markers` scans the evaluator-derived prompt
  inputs (program metrics, evaluation and proposal metadata) and the
  evaluator-derived rendered sections (parent metrics and feedback, recent
  failures, extra context) for held-out *scores*: a
  held-out-labeled field holding a number or boolean, or free text such as
  ``held_out_accuracy=0.91``. The sampler runs it only while a held-out guard
  is active, so problems without a held-out partition render exactly as
  before. Typed isolation diagnostics (``held_out_isolation_violation``) are
  not scores and are allowed, so a candidate rejected for an isolation
  violation can still appear in recent-failure context.

Program source code is never scanned for score markers: a candidate may
legitimately name a variable ``holdout``. Held-out *text* and paths in code are
caught by :class:`~libreevolve.core.prompt_guards.HoldoutLeakGuard`, which
scans the whole assembled prompt.

Findings never quote the offending label or value; they carry a short
SHA-256 reference and a location such as ``inspiration[2].evaluation``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from libreevolve.core.evidence_partition import (
    MAX_RESULT_SCAN_DEPTH,
    is_held_out_metric_name,
)
from libreevolve.core.prompt_guards import PromptGuardFinding, PromptGuardReason
from libreevolve.population.program import Program

PROMPT_CONTEXT_SNAPSHOT_SCHEMA = "libreevolve.prompt_context_snapshot.v1"
PROMPT_HOLDOUT_SCORE_SCAN_POLICY = "libreevolve.prompt_holdout_score_scan.v1"

# Upper bounds keep the snapshot and the scan O(limit) whatever the archive holds.
MAX_SNAPSHOT_PROGRAMS = 256
MAX_SCORE_SCAN_NODES = 50_000
MAX_SCORE_SCAN_TEXT_CHARS = 2_000_000
MAX_SCORE_FINDINGS = 32

# Rendered sections whose text is evaluator-derived (never program source).
EVALUATOR_DERIVED_SECTIONS = (
    "parent_metrics",
    "parent_feedback",
    "recent_failures",
    "extra_context",
)

CHANNEL_RENDERED = "rendered"
CHANNEL_EMPTY = "empty"
CHANNEL_DISABLED = "disabled_by_policy"
CHANNEL_PACKED_OUT = "omitted_by_packer"
CHANNEL_NOT_IN_TEMPLATE = "not_in_template"

PROGRAM_ROLE_PARENT = "parent"
PROGRAM_ROLE_INSPIRATION = "inspiration"
PROGRAM_ROLE_SEMANTIC_DELTA = "semantic_delta_child"

_DISABLED_PREFIX = "[disabled by prompt context policy: "
_PACKED_PREFIX = "[omitted by prompt section packer: "

# Words that mark a typed isolation diagnostic or guard bookkeeping field
# (``held_out_isolation_violation``, ``held_out_guard_dropped_chunk_count``)
# rather than a held-out score.
_ISOLATION_DIAGNOSTIC_WORDS = frozenset(
    {
        "isolation",
        "violation",
        "leak",
        "link",
        "guard",
        "count",
        "checked",
        "check",
        "status",
        "excluded",
        "dropped",
        "active",
        "exposed",
        "mismatch",
    }
)
_WORD = re.compile(r"[0-9a-z]+")
_SCORE_MARKER = re.compile(
    r"(?P<label>[A-Za-z0-9_.\-]+(?:[ \t]+[A-Za-z0-9_.\-]+){0,3})"
    r"[\"']?[ \t]*[:=][ \t]*[\"']?"
    r"(?:[-+]?(?:\d|\.\d)|(?:nan|inf|infinity|true|false)\b)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SnapshotProgram:
    """One candidate prompt program and the section that would show it."""

    program_id: str
    role: str
    visible_index: int
    fitness: float | None = None
    metric_names: tuple[str, ...] = ()

    @classmethod
    def from_program(
        cls, program: Program, role: str, visible_index: int
    ) -> "SnapshotProgram":
        return cls(
            program_id=program.id,
            role=role,
            visible_index=visible_index,
            fitness=float(program.fitness) if _finite(program.fitness) else None,
            metric_names=tuple(sorted(str(key) for key in program.metrics)),
        )


def is_held_out_score_label(label: object) -> bool:
    """Whether ``label`` names a held-out result rather than an isolation diagnostic."""
    if not isinstance(label, str) or not is_held_out_metric_name(label):
        return False
    words = set(_WORD.findall(label.casefold().replace("_", " ")))
    return not (words & _ISOLATION_DIAGNOSTIC_WORDS)


def text_held_out_score_labels(text: object) -> tuple[str, ...]:
    """Held-out labels in ``text`` that are directly followed by a score."""
    if not isinstance(text, str) or not text:
        return ()
    found: list[str] = []
    for match in _SCORE_MARKER.finditer(text[:MAX_SCORE_SCAN_TEXT_CHARS]):
        label = match.group("label")
        if is_held_out_score_label(label):
            found.append(label)
    return tuple(found)


def find_held_out_score_markers(
    programs: Sequence[tuple[str, Program]],
    *,
    rendered_sections: Mapping[str, object] | None = None,
) -> tuple[PromptGuardFinding, ...]:
    """Find held-out scores in evaluator-derived prompt inputs and sections.

    ``programs`` pairs a location prefix (``parent``, ``inspiration[1]``) with
    each prompt program. The fields prompt feedback is rendered from are
    walked: ``metrics``, ``evaluation`` and ``metadata["proposal"]``, never
    source files or loop bookkeeping. Recent failures are checked as the
    rendered ``recent_failures`` section, because failure records also carry
    prompt diagnostics that never reach the model. A scan that exceeds its
    node budget or depth reports ``scan_limit_exceeded`` so an unreadable
    payload fails closed.
    """
    findings: list[PromptGuardFinding] = []
    budget = [MAX_SCORE_SCAN_NODES]
    for prefix, program in programs:
        metadata = getattr(program, "metadata", None)
        proposal = metadata.get("proposal") if isinstance(metadata, Mapping) else None
        for attribute, value in (
            ("metrics", getattr(program, "metrics", None)),
            ("evaluation", getattr(program, "evaluation", None)),
            ("metadata.proposal", proposal),
        ):
            _scan_value(value, f"{prefix}.{attribute}", findings, budget)
    for name in EVALUATOR_DERIVED_SECTIONS:
        value = (rendered_sections or {}).get(name)
        if isinstance(value, str):
            for label in text_held_out_score_labels(value):
                findings.append(_finding(label, f"section:{name}"))
    return _dedupe(findings)[:MAX_SCORE_FINDINGS]


def _scan_value(
    value: object,
    location: str,
    findings: list[PromptGuardFinding],
    budget: list[int],
) -> None:
    stack: list[tuple[object, int]] = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        budget[0] -= 1
        if budget[0] < 0 or depth > MAX_RESULT_SCAN_DEPTH:
            findings.append(
                PromptGuardFinding(
                    PromptGuardReason.SCAN_LIMIT_EXCEEDED, _ref(location), location
                )
            )
            return
        if isinstance(item, Mapping):
            for key, child in item.items():
                if _is_score_value(child) and is_held_out_score_label(key):
                    findings.append(_finding(str(key), location))
                elif isinstance(key, str):
                    for label in text_held_out_score_labels(key):
                        findings.append(_finding(label, location))
                stack.append((child, depth + 1))
        elif isinstance(item, (list, tuple)):
            stack.extend((child, depth + 1) for child in item)
        elif isinstance(item, str):
            for label in text_held_out_score_labels(item):
                findings.append(_finding(label, location))


def _is_score_value(value: object) -> bool:
    if isinstance(value, (bool, int, float)):
        return True
    if isinstance(value, str):
        try:
            float(value.strip())
        except ValueError:
            return value.strip().casefold() in {"true", "false"}
        return True
    return False


def _finding(label: str, location: str) -> PromptGuardFinding:
    return PromptGuardFinding(
        PromptGuardReason.HOLDOUT_LABEL_LEAK,
        _ref(label),
        f"score_marker:{location}",
    )


def _ref(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _dedupe(findings: Iterable[PromptGuardFinding]) -> tuple[PromptGuardFinding, ...]:
    return tuple(dict.fromkeys(findings))


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------


def build_prompt_context_snapshot(
    *,
    template_fields: Iterable[str],
    channel_names: Iterable[str],
    render_values: Mapping[str, object],
    candidates: Sequence[SnapshotProgram],
    visible_inspiration_count: int,
    holdout_guard_active: bool,
    score_scan_ran: bool,
    final_truncated: bool = False,
    uncertain_template_fields: Iterable[str] = (),
) -> dict[str, object]:
    """Record every channel and program ID the final prompt includes.

    ``render_values`` are the section values after the context policy and the
    section packer ran, so a program counts as included only if its section
    text survived: the parent through its code section, a full-code
    inspiration through its ``--- Inspiration N (`` header, and a
    semantic-delta inspiration or delta child through its program ID.
    Fields in ``uncertain_template_fields`` have no plain occurrence in the
    template, so formatting may have changed the section and inclusion is
    unknown. Channel counts and hashes then describe pre-formatting values.
    """
    fields = set(template_fields)
    uncertain_fields = set(uncertain_template_fields)
    channels: dict[str, dict[str, object]] = {}
    for name in sorted(set(channel_names)):
        text = _section_text(render_values.get(name, ""))
        channels[name] = {
            "status": _channel_status(name, text, fields),
            "chars": len(text),
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        }
    programs: list[dict[str, object]] = []
    included: list[str] = []
    omitted: list[str] = []
    unknown: set[str] = set()
    for candidate in candidates[:MAX_SNAPSHOT_PROGRAMS]:
        evidence = _program_evidence(
            candidate, channels, render_values, visible_inspiration_count
        )
        is_included = evidence in {
            "parent_code_section",
            "inspiration_header",
            "program_id_listed",
        }
        field = "parent_code" if candidate.role == PROGRAM_ROLE_PARENT else "inspirations"
        if is_included and field in uncertain_fields:
            is_included = None
            evidence = "unknown_after_template_formatting"
        if final_truncated and is_included:
            is_included = None
            evidence = "unknown_after_final_truncation"
        program_id = candidate.program_id
        programs.append(
            {
                "program_id": program_id,
                "role": candidate.role,
                "visible_index": candidate.visible_index,
                "fitness": candidate.fitness,
                "metric_names": list(candidate.metric_names),
                "included": is_included,
                "evidence": evidence,
            }
        )
        if is_included is not None:
            target = included if is_included else omitted
            if program_id not in target:
                target.append(program_id)
        else:
            unknown.add(program_id)
    record: dict[str, object] = {
        "schema": PROMPT_CONTEXT_SNAPSHOT_SCHEMA,
        "channels": channels,
        "channel_evidence_scope": (
            "before_final_truncation" if final_truncated else
            "before_template_formatting" if uncertain_fields else "final_prompt"
        ),
        "programs": programs,
        "program_count": len(candidates),
        "programs_truncated": max(0, len(candidates) - MAX_SNAPSHOT_PROGRAMS),
        "included_program_ids": included,
        "omitted_program_ids": [pid for pid in omitted if pid not in included and pid not in unknown],
        "holdout_guard": {
            "active": holdout_guard_active,
            "score_scan_policy": PROMPT_HOLDOUT_SCORE_SCAN_POLICY,
            "score_scan": "clean" if score_scan_ran else "not_run",
        },
    }
    record["snapshot_sha256"] = hashlib.sha256(
        json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return record


def _channel_status(name: str, text: str, fields: set[str]) -> str:
    if name not in fields:
        return CHANNEL_NOT_IN_TEMPLATE
    if text.startswith(_DISABLED_PREFIX):
        return CHANNEL_DISABLED
    if text.startswith(_PACKED_PREFIX):
        return CHANNEL_PACKED_OUT
    if not text.strip():
        return CHANNEL_EMPTY
    return CHANNEL_RENDERED


def _program_evidence(
    candidate: SnapshotProgram,
    channels: Mapping[str, Mapping[str, object]],
    render_values: Mapping[str, object],
    visible_inspiration_count: int,
) -> str:
    if candidate.role == PROGRAM_ROLE_PARENT:
        status = channels.get("parent_code", {}).get("status")
        return "parent_code_section" if status == CHANNEL_RENDERED else f"parent_code_{status}"
    status = channels.get("inspirations", {}).get("status")
    if status != CHANNEL_RENDERED:
        return f"inspirations_{status}"
    if (
        candidate.role == PROGRAM_ROLE_INSPIRATION
        and candidate.visible_index >= visible_inspiration_count
    ):
        return "dropped_by_inspiration_limit"
    text = _section_text(render_values.get("inspirations", ""))
    if candidate.program_id in text:
        return "program_id_listed"
    if candidate.role == PROGRAM_ROLE_INSPIRATION:
        header = f"--- Inspiration {candidate.visible_index + 1} ("
        if header in text:
            return "inspiration_header"
    return "dropped_by_section_budget"


def _section_text(value: object) -> str:
    if isinstance(value, str):
        return value
    return format(value)


def _finite(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value == value
        and value not in (float("inf"), float("-inf"))
    )
