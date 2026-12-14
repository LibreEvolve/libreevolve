"""Fictional offline Messages envelopes; no provider calls."""
import unittest

from libreevolve.messages_contract import extract_message


def envelope(*blocks, stop_reason="end_turn", **extra):
    return {"type": "message", "role": "assistant", "content": list(blocks),
            "stop_reason": stop_reason, **extra}


def text(value):
    return {"type": "text", "text": value}


class MessagesContractTests(unittest.TestCase):
    def test_order_and_counts(self):
        result = extract_message(envelope(text("a\n"), text("b")))
        self.assertEqual((result.outcome, result.candidate), ("accepted", "a\nb"))
        self.assertEqual((result.stop_reason, result.content_blocks, result.text_blocks),
                         ("end_turn", 2, 2))

    def test_nonterminal_and_other_stops(self):
        for reason in (None, "max_tokens", "stop_sequence", "tool_use", "pause_turn",
                       "refusal", "model_context_window_exceeded", "future"):
            with self.subTest(reason=reason):
                result = extract_message(envelope(text("partial"), stop_reason=reason))
                self.assertEqual(result.outcome, "incomplete")
                self.assertIsNone(result.candidate)

    def test_mixed_and_unknown_blocks(self):
        for kind in ("tool_use", "thinking", "redacted_thinking", "refusal", "future"):
            with self.subTest(kind=kind):
                result = extract_message(envelope(text("partial"), {"type": kind}))
                self.assertEqual(result.outcome, "mixed_or_non_text")
                self.assertIsNone(result.candidate)

    def test_bad_shapes_and_empty(self):
        for bad in ({"content": None, "stop_reason": "end_turn"},
                    envelope({"type": "text"}), envelope(None),
                    {**envelope(text("x")), "role": "user"},
                    {**envelope(text("x")), "type": "other"}):
            with self.subTest(bad=bad):
                self.assertEqual(extract_message(bad).outcome, "invalid_output")
        for item in (envelope(), envelope(text(""))):
            self.assertEqual(extract_message(item).outcome, "empty")


if __name__ == "__main__":
    unittest.main()
