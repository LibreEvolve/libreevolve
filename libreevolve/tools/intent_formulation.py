"""Internal, static problem-intent checks; no candidate or validator is run.

The direction check recognizes only explicit statements naming the primary
metric. Unrecognized prose is unspecified, not evidence of alignment. Findings
carry fixed codes and coarse locations, never source text or user filenames.
Seed and negative-control checks are reserved for a later integration.
"""

from __future__ import annotations

from pathlib import Path
import re

from libreevolve.core.evidence_partition import HeldOutIsolationError, text_has_held_out_label
from libreevolve.problems.context_loader import ContextLoadError, ContextLoadFailure
from libreevolve.problems.loader import ProblemLoadError, ProblemLoadReason, load_problem


SCHEMA = "problem_intent_audit.v1"


def _directions(text: str, metric: str) -> set[str]:
    # Require an adjacent metric and optimization phrase. This deliberately
    # avoids interpreting formulas, secondary metrics, or distant clauses.
    words = re.split(r"[_\s-]+", metric.strip())
    name = r"[_\s-]+".join(re.escape(word) for word in words)
    name = rf"(?<![\w]){name}(?![\w])"
    directions: set[str] = set()
    for direction, verb, comparative in (
        ("maximize", r"maximi[sz](?:e|es|ing)", "higher"),
        ("minimize", r"minimi[sz](?:e|es|ing)", "lower"),
    ):
        before = rf"\b{verb}\s+(?:the\s+)?{name}"
        after = rf"{name}\s*(?:is\s+to\s+be\s+|should\s+be\s+){verb}d?\b"
        comparison = rf"{name}\s*[:;,]\s*{comparative}\s+is\s+better\b"
        for match in re.finditer(rf"(?:{before}|{after}|{comparison})", text, re.IGNORECASE):
            # Negated directives are not positive statements of an objective.
            prefix = text[max(0, match.start() - 24):match.start()]
            if not re.search(r"\b(?:not|never|don't|do not)\s+$", prefix, re.IGNORECASE):
                directions.add(direction)
    return directions


def audit_problem_intent(problem_dir: str | Path) -> dict[str, object]:
    """Return deterministic static findings; unperformed checks stay explicit.

    Context is the prompt-ready material selected by the existing loader.
    Loader failures are reported without their potentially sensitive messages.
    A clean static report is not a full audit or proof of absence of leakage.
    """
    checks = {
        "direction": "not_run",
        "held_out_markers": "not_run",
        "seed_metrics": "not_run",
        "negative_control": "not_run",
    }
    findings: list[dict[str, str]] = []
    report: dict[str, object] = {"schema": SCHEMA, "checks": checks, "findings": findings}

    try:
        problem = load_problem(problem_dir)
    except ProblemLoadError as exc:
        code = "held_out_reference" if exc.reason == ProblemLoadReason.HELD_OUT_REFERENCE else "load_failed"
        location = "task_description.txt" if exc.path == "task_description.txt" else "problem"
        if exc.path.startswith("context/"):
            location = "context"
        findings.append({"code": code, "severity": "error", "location": location})
        return report
    except HeldOutIsolationError:
        findings.append({"code": "held_out_isolation", "severity": "error", "location": "problem"})
        return report
    except ContextLoadError as exc:
        code = "held_out_isolation" if exc.code == ContextLoadFailure.HELD_OUT_COPY else "load_failed"
        findings.append({"code": code, "severity": "error", "location": "context"})
        return report
    except (ValueError, OSError):
        findings.append({"code": "load_failed", "severity": "error", "location": "problem"})
        return report

    primary = next(metric for metric in problem.metrics if metric["name"] == problem.primary_metric)
    observed = _directions(problem.task_description, problem.primary_metric)
    if any(direction != primary["direction"] for direction in observed):
        result, severity = "direction_conflict", "error"
    elif observed:
        result, severity = "direction_consistent", "info"
    else:
        result, severity = "direction_unspecified", "warning"
    checks["direction"] = result
    findings.append({"code": result, "severity": severity, "location": "task_description.txt"})

    checks["held_out_markers"] = "checked"
    if text_has_held_out_label(problem.task_description):
        findings.append({"code": "held_out_label", "severity": "warning", "location": "task_description.txt"})
    if any(text_has_held_out_label(text) for text in problem.context_files.values()):
        findings.append({"code": "held_out_label", "severity": "warning", "location": "context"})
    return report
