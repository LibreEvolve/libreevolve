"""Offline, conservative extraction from decoded Anthropic Messages envelopes.

This is a standalone fixture contract, not a provider adapter. Only a natural
end-of-turn with assistant text alone is admitted. See the Messages API:
https://platform.claude.com/docs/en/api/messages/create
"""
from dataclasses import dataclass
from typing import Any, Mapping, Optional


@dataclass(frozen=True)
class Extraction:
    stop_reason: Optional[str]
    outcome: str
    content_blocks: int
    text_blocks: int
    candidate: Optional[str] = None


def extract_message(response: Mapping[str, Any]) -> Extraction:
    """Join ordered text blocks, rejecting incomplete or mixed envelopes.

    Custom stop sequences are not evidence of a complete answer under this
    policy. Unknown blocks and stop reasons fail closed. Counts contain no text.
    """
    reason = response.get("stop_reason")
    reason = reason if isinstance(reason, str) else None
    content = response.get("content")
    if not isinstance(content, list):
        return Extraction(reason, "invalid_output", 0, 0)
    texts = []
    invalid = response.get("type") != "message" or response.get("role") != "assistant"
    mixed = False
    for block in content:
        if not isinstance(block, Mapping) or not isinstance(block.get("type"), str):
            invalid = True
        elif block["type"] != "text":
            mixed = True
        elif not isinstance(block.get("text"), str):
            invalid = True
        else:
            texts.append(block["text"])
    def result(outcome: str, candidate: Optional[str] = None) -> Extraction:
        return Extraction(reason, outcome, len(content), len(texts), candidate)
    if reason != "end_turn":
        return result("incomplete")
    if invalid:
        return result("invalid_output")
    if mixed:
        return result("mixed_or_non_text")
    candidate = "".join(texts)
    if not candidate:
        return result("empty")
    return result("accepted", candidate)
