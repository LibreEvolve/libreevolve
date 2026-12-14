import unittest

from libreevolve.tools.lease_contract import Lease, renew_expired, satisfy


class LeaseContractTest(unittest.TestCase):
    def test_satisfaction_and_exact_replay(self):
        lease = Lease("fictional-work", 0, 10)
        done = satisfy(lease, work_id="fictional-work", generation=0,
                       receipt_id="fictional-receipt", now=9)
        self.assertEqual(done.receipt_id, "fictional-receipt")
        self.assertEqual(satisfy(done, work_id="fictional-work", generation=0,
                                 receipt_id="fictional-receipt", now=20), done)
        with self.assertRaises(ValueError):
            satisfy(done, work_id="fictional-work", generation=0,
                    receipt_id="other", now=9)
        with self.assertRaises(ValueError):
            renew_expired(done, now=20, expires_at=30)

    def test_expiry_retry_and_stale_receipt(self):
        lease = Lease("fictional-work", 0, 10)
        with self.assertRaises(ValueError):
            renew_expired(lease, now=9, expires_at=20)
        with self.assertRaises(ValueError):
            satisfy(lease, work_id="fictional-work", generation=0,
                    receipt_id="old", now=10)
        retry = renew_expired(lease, now=10, expires_at=20)
        self.assertEqual(retry.generation, 1)
        with self.assertRaises(ValueError):
            satisfy(retry, work_id="fictional-work", generation=0,
                    receipt_id="old", now=11)
        self.assertEqual(satisfy(retry, work_id="fictional-work", generation=1,
                                 receipt_id="new", now=11).receipt_id, "new")

    def test_invalid_and_mismatched_metadata(self):
        for lease, now in ((Lease("", 0, 10), 0), (Lease("a", True, 10), 0),
                           (Lease("a", 0, -1), 0), (Lease("a", 0, 10), True)):
            with self.assertRaises(ValueError):
                satisfy(lease, work_id="a", generation=0, receipt_id="r", now=now)
        lease = Lease("a", 0, 10)
        for work_id, generation, receipt in (("b", 0, "r"), ("a", True, "r"),
                                              ("a", 0, "")):
            with self.assertRaises(ValueError):
                satisfy(lease, work_id=work_id, generation=generation,
                        receipt_id=receipt, now=0)
        with self.assertRaises(ValueError):
            renew_expired(lease, now=10, expires_at=10)


if __name__ == "__main__":
    unittest.main()
