"""Offline completeness examples, not proof of a real release or reproduction."""
import hashlib
import unittest
from dataclasses import replace

from phase_promotion import Approval, Evidence, MilestoneReceipt, complete


def evidence(text):
    data = text.encode('ascii')
    return Evidence(data, hashlib.sha256(data).hexdigest(), Approval.APPROVED)


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.receipt = MilestoneReceipt(evidence('fictional benchmark'),
                                        evidence('fictional audit'),
                                        evidence('fictional rights'))

    def test_complete(self):
        self.assertTrue(complete(self.receipt))

    def test_every_evidence_is_required_and_approved(self):
        for field in ('benchmark', 'security', 'source_rights'):
            with self.subTest(field=field):
                self.assertFalse(complete(replace(self.receipt, **{field: None})))
                for status in (Approval.PENDING, Approval.DENIED, 'approved'):
                    self.assertFalse(complete(replace(self.receipt, **{
                        field: replace(getattr(self.receipt, field), status=status)})))

    def test_tampered_and_ambiguous_receipts_fail(self):
        for bad in (replace(self.receipt.benchmark, content=b'tampered'),
                    replace(self.receipt.benchmark, sha256='0' * 64),
                    replace(self.receipt.benchmark, sha256='A' * 64),
                    replace(self.receipt.benchmark, content=b'')):
            self.assertFalse(complete(replace(self.receipt, benchmark=bad)))
        self.assertFalse(complete(None))


if __name__ == '__main__':
    unittest.main()
