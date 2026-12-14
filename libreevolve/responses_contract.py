"""Conservative, offline contract for a future Responses adapter.

This module does not call a provider. It accepts decoded response mappings and
returns candidate text only for complete, text-only message output. A caller can
record the returned counts and outcome as telemetry without recording content.
"""
from dataclasses import dataclass
from typing import Any, Mapping, Optional


@dataclass(frozen=True)
class Extraction:
    status: Optional[str]
    outcome: str
    output_items: int
    content_parts: int
    text_parts: int
    candidate: Optional[str] = None


def extract_response(response: Mapping[str, Any], *, sdk_output_text: Optional[str] = None) -> Extraction:
    """Extract complete text or classify a response without admitting a candidate.

    Text parts are concatenated in output order, without inserted separators.
    Any non-message item or non-output_text content (including refusals and tool
    calls) is rejected. Unknown shapes fail closed. A supplied SDK helper value
    must match exactly. A completed response with incomplete_details is rejected.
    """
    status = response.get("status")
    status = status if isinstance(status, str) else None
    output = response.get("output")
    if not isinstance(output, list):
        return Extraction(status, "invalid_output", 0, 0, 0)
    item_count = len(output)
    part_count = 0
    texts = []
    mixed = False
    invalid = False
    for item in output:
        if not isinstance(item, Mapping) or not isinstance(item.get("type"), str):
            invalid = True
            continue
        if item["type"] != "message":
            mixed = True
            continue
        if item.get("role") != "assistant" or item.get("status") != "completed":
            invalid = True
        content = item.get("content")
        if not isinstance(content, list):
            invalid = True
            continue
        part_count += len(content)
        for part in content:
            if not isinstance(part, Mapping) or not isinstance(part.get("type"), str):
                invalid = True
            elif part["type"] != "output_text":
                mixed = True
            elif not isinstance(part.get("text"), str):
                invalid = True
            else:
                texts.append(part["text"])
    counts = (status, item_count, part_count, len(texts))
    def result(outcome: str, candidate: Optional[str] = None) -> Extraction:
        return Extraction(counts[0], outcome, counts[1], counts[2], counts[3], candidate)

    if status != "completed" or response.get("incomplete_details") is not None:
        return result("incomplete")
    if invalid:
        return result("invalid_output")
    if mixed:
        return result("mixed_or_non_text")
    text = "".join(texts)
    if not text:
        return result("empty")
    if sdk_output_text is not None and sdk_output_text != text:
        return result("sdk_mismatch")
    return result("accepted", text)
