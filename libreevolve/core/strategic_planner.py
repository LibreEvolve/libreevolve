"""Guarded text handling for a separate strategic planning step.

The caller supplies an already approved training prompt and owns dispatch,
accounting and persistence. Guidance is advisory; the mutation prompt still
owns the actual edit instructions.
"""

from dataclasses import dataclass, field
import hashlib

from libreevolve.core.prompt_guards import HoldoutLeakGuard


@dataclass(frozen=True)
class StrategicPlan:
    """Accepted guidance and the digest of its exact UTF-8 bytes."""

    guidance: str = field(repr=False)
    strategic_plan_sha256: str


def _valid_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be non-empty text")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"{name} must be valid UTF-8 text") from None
    return value


def _require_guard(guard: HoldoutLeakGuard) -> None:
    if not isinstance(guard, HoldoutLeakGuard):
        raise TypeError("guard must be a HoldoutLeakGuard")


def build_planner_request(training_prompt: str, *, guard: HoldoutLeakGuard) -> str:
    """Wrap approved training content without changing the parent prompt."""
    _require_guard(guard)
    parent = _valid_text(training_prompt, "training prompt")
    request = (
        "Provide concise natural-language strategic guidance for a later mutation. "
        "Do not perform the edit or output a patch; the separate mutation step "
        "will follow its own edit instructions.\n\n"
        "Approved training prompt follows:\n" + parent
    )
    guard.require_clean(request, source="strategic planner request")
    return request


def accept_planner_reply(
    reply: object, *, max_chars: int, guard: HoldoutLeakGuard
) -> StrategicPlan:
    """Check the entire reply, then bound and recheck the accepted guidance.

    The limit counts Unicode code points. Whitespace at the edges is removed;
    clipping may leave an incomplete sentence. Neither raw reply nor guidance
    is included in diagnostics or the result's representation.
    """
    _require_guard(guard)
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 1:
        raise ValueError("max_chars must be a positive integer")
    text = _valid_text(reply, "planner reply")
    guard.require_clean(text, source="strategic planner reply")
    guidance = text.strip()[:max_chars].rstrip()
    if not guidance:
        raise ValueError("planner guidance must be non-empty")
    guard.require_clean(guidance, source="strategic planner guidance")
    digest = hashlib.sha256(guidance.encode("utf-8")).hexdigest()
    return StrategicPlan(guidance=guidance, strategic_plan_sha256=digest)
