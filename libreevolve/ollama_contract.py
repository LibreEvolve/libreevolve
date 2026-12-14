"""Offline extraction from a decoded Ollama Chat response envelope.

This conservative text-only policy is not a provider adapter or stream parser.
See https://docs.ollama.com/api/chat.
"""
from dataclasses import dataclass
from typing import Any, Mapping, Optional


@dataclass(frozen=True)
class Extraction:
    done_reason: Optional[str]
    outcome: str
    candidate: Optional[str] = None


def extract_chat(response: Mapping[str, Any]) -> Extraction:
    """Accept only a completed, naturally stopped assistant text response.

    Unknown termination reasons and tool calls fail closed. Thinking text is
    never returned as candidate content. This policy expects a whole response,
    not an individual streaming chunk.
    """
    reason = response.get("done_reason")
    reason = reason if isinstance(reason, str) else None
    if response.get("done") is not True or reason != "stop":
        return Extraction(reason, "incomplete")
    message = response.get("message")
    if not isinstance(message, Mapping) or message.get("role") != "assistant":
        return Extraction(reason, "invalid_output")
    for field in ("tool_calls", "images"):
        if field in message and message[field] != []:
            return Extraction(reason, "mixed_or_non_text")
    content = message.get("content")
    if not isinstance(content, str):
        return Extraction(reason, "invalid_output")
    if not content:
        return Extraction(reason, "empty")
    return Extraction(reason, "accepted", content)
