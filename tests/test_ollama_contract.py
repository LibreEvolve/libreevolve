from libreevolve.ollama_contract import extract_chat


def envelope(**updates):
    value = {"done": True, "done_reason": "stop", "message": {"role": "assistant", "content": "hello"}}
    value.update(updates)
    return value


def test_completed_text_and_thinking_are_separate():
    result = extract_chat(envelope(message={"role": "assistant", "content": "hello", "thinking": "private reasoning"}))
    assert result.outcome == "accepted"
    assert result.candidate == "hello"


def test_incomplete_and_unknown_reasons_never_return_candidate():
    for value in (envelope(done=False), envelope(done=1), envelope(done_reason="length"), envelope(done_reason=None), envelope(done_reason="future")):
        result = extract_chat(value)
        assert result.outcome == "incomplete"
        assert result.candidate is None


def test_invalid_message_and_tool_calls_fail_closed():
    for message in (None, [], {"role": "user", "content": "hello"}, {"role": "assistant", "content": None}, {"role": "assistant", "content": "hello", "tool_calls": [{"function": {"name": "f"}}]}, {"role": "assistant", "content": "hello", "tool_calls": None}, {"role": "assistant", "content": "hello", "images": ["fake"]}, {"role": "assistant", "content": "hello", "images": None}):
        result = extract_chat(envelope(message=message))
        assert result.outcome in ("invalid_output", "mixed_or_non_text")
        assert result.candidate is None


def test_empty_and_empty_tool_list():
    assert extract_chat(envelope(message={"role": "assistant", "content": ""})).outcome == "empty"
    assert extract_chat(envelope(message={"role": "assistant", "content": "ok", "tool_calls": []})).candidate == "ok"
