"""Offline contract tests; no provider or network is involved."""
import unittest

from libreevolve.responses_contract import extract_response


def message(*parts):
    return {"type": "message", "role": "assistant", "status": "completed", "content": list(parts)}


def text(value):
    return {"type": "output_text", "text": value}


def response(*items, status="completed", incomplete_details=None):
    return {"status": status, "output": list(items), "incomplete_details": incomplete_details}


class FakeProvider:
    def __init__(self, envelope, helper=None):
        self.envelope = envelope
        self.helper = helper

    def complete(self):
        return extract_response(self.envelope, sdk_output_text=self.helper)


class ResponsesContractTests(unittest.TestCase):
    def test_multipart_and_helper_parity(self):
        result = FakeProvider(response(message(text("a"), text("b")), message(text("c"))), "abc").complete()
        self.assertEqual((result.outcome, result.candidate), ("accepted", "abc"))
        self.assertEqual((result.status, result.output_items, result.content_parts, result.text_parts),
                         ("completed", 2, 3, 3))
        self.assertEqual(FakeProvider(response(message(text("a"))), "b").complete().outcome, "sdk_mismatch")

    def test_mixed_and_refusal_only_rejected(self):
        for envelope in (response(message(text("partial"), {"type": "refusal", "refusal": "no"})),
                         response(message({"type": "refusal", "refusal": "no"})),
                         response(message(text("partial")), {"type": "function_call", "name": "f"})):
            with self.subTest(envelope=envelope):
                result = FakeProvider(envelope).complete()
                self.assertEqual(result.outcome, "mixed_or_non_text")
                self.assertIsNone(result.candidate)

    def test_completion_gate(self):
        for envelope in (response(message(text("partial")), status="incomplete",
                                  incomplete_details={"reason": "max_output_tokens"}),
                         response(message(text("partial")), status="in_progress"),
                         response(message(text("partial")), incomplete_details={"reason": "max_output_tokens"})):
            with self.subTest(envelope=envelope):
                result = FakeProvider(envelope).complete()
                self.assertEqual(result.outcome, "incomplete")
                self.assertIsNone(result.candidate)

    def test_message_role_and_status_fail_closed(self):
        for item in ({"type": "message", "status": "completed", "content": [text("x")]},
                     {"type": "message", "role": "user", "status": "completed", "content": [text("x")]},
                     {"type": "message", "role": "assistant", "content": [text("x")]},
                     {"type": "message", "role": "assistant", "status": "in_progress", "content": [text("x")]}):
            self.assertEqual(extract_response(response(item)).outcome, "invalid_output")

    def test_empty_and_malformed_fail_closed(self):
        self.assertEqual(extract_response(response()).outcome, "empty")
        self.assertEqual(extract_response({"status": "completed", "output": None}).outcome, "invalid_output")
        self.assertEqual(extract_response(response(message({"type": "output_text"}))).outcome, "invalid_output")


if __name__ == "__main__":
    unittest.main()
