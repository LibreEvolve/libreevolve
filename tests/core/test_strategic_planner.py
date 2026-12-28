"""Offline text boundary tests for strategic planning."""

import hashlib

import pytest

from libreevolve.core.prompt_guards import HoldoutLeakGuard, PromptLeakError
from libreevolve.core.strategic_planner import accept_planner_reply, build_planner_request


@pytest.fixture
def guard():
    return HoldoutLeakGuard.from_partition(None, ["HIDDEN_LABEL"])


def test_request_uses_parent_without_changing_it_and_distinguishes_editing(guard):
    parent = "Training task: improve the solver.\nExisting edit instructions: produce a diff."
    original = parent
    request = build_planner_request(parent, guard=guard)
    assert parent == original
    assert parent in request
    assert "guidance" in request.lower()
    assert "do not" in request.lower()
    assert "edit" in request.lower()


def test_outgoing_request_is_checked_and_redacted(guard):
    with pytest.raises(PromptLeakError) as error:
        build_planner_request("private HIDDEN_LABEL content", guard=guard)
    assert "HIDDEN_LABEL" not in str(error.value)
    assert "HIDDEN_LABEL" not in repr(error.value.to_record())


@pytest.mark.parametrize("parent", [None, "", "  ", 7, "bad\ud800"])
def test_invalid_parent_rejected_without_text(parent, guard):
    with pytest.raises((ValueError, TypeError)) as error:
        build_planner_request(parent, guard=guard)
    assert "bad" not in str(error.value)


@pytest.mark.parametrize("limit", [0, -1, True, 1.5, "5", None])
def test_invalid_limit(limit, guard):
    with pytest.raises((ValueError, TypeError)):
        accept_planner_reply("use a cache", max_chars=limit, guard=guard)


@pytest.mark.parametrize("reply", [None, {}, [], 12, "", " \n", "bad\ud800"])
def test_invalid_reply_is_rejected_without_text(reply, guard):
    with pytest.raises((ValueError, TypeError)) as error:
        accept_planner_reply(reply, max_chars=10, guard=guard)
    assert "bad" not in str(error.value)


def test_full_reply_checked_before_clipping(guard):
    with pytest.raises(PromptLeakError) as error:
        accept_planner_reply("safe text " + "HIDDEN_LABEL", max_chars=4, guard=guard)
    assert "HIDDEN_LABEL" not in str(error.value)
    assert "HIDDEN_LABEL" not in repr(error.value.to_record())


def test_unicode_clipping_and_hash_exact_accepted_text(guard):
    reply = "  雪🙂 café and more  "
    plan = accept_planner_reply(reply, max_chars=6, guard=guard)
    assert plan.guidance == "雪🙂 café"[:6].rstrip()
    assert plan.strategic_plan_sha256 == hashlib.sha256(plan.guidance.encode("utf-8")).hexdigest()
    assert plan == accept_planner_reply(reply, max_chars=6, guard=guard)
    assert plan.guidance not in repr(plan)


def test_clipped_guidance_is_checked_again():
    # Check that both the unmodified reply and accepted guidance are scanned.
    class RecordingGuard(HoldoutLeakGuard):
        def require_clean(self, text, *, source="prompt"):
            seen.append((text, source))
            return super().require_clean(text, source=source)

    seen = []
    plan = accept_planner_reply("alpha beta", max_chars=5, guard=RecordingGuard())
    assert plan.guidance == "alpha"
    assert [text for text, _ in seen] == ["alpha beta", "alpha"]


def test_guard_is_required():
    with pytest.raises(TypeError):
        build_planner_request("training", guard=None)
    with pytest.raises(TypeError):
        accept_planner_reply("guidance", max_chars=10, guard=None)


def test_scan_limit_fails_closed_before_clipping(guard):
    from libreevolve.core.prompt_guards import MAX_PROMPT_SCAN_CHARS

    with pytest.raises(PromptLeakError) as error:
        accept_planner_reply("x" * (MAX_PROMPT_SCAN_CHARS + 1), max_chars=1, guard=guard)
    assert error.value.findings[0].reason.value == "scan_limit_exceeded"
