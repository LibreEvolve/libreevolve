import unittest

from libreevolve.tools.lease_contract import (
    Lease, extend, renew_expired, revoke, satisfy,
)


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

    def test_extend_is_a_heartbeat_within_one_generation(self):
        lease = Lease("fictional-work", 2, 10)
        longer = extend(lease, now=5, expires_at=15)
        self.assertEqual((longer.generation, longer.expires_at), (2, 15))
        self.assertEqual(extend(longer, now=6, expires_at=15), longer)
        for now, expires_at in ((5, 14), (15, 20), (16, 30), (5, 5)):
            with self.assertRaises(ValueError):
                extend(longer, now=now, expires_at=expires_at)
        done = satisfy(longer, work_id="fictional-work", generation=2,
                       receipt_id="r", now=7)
        with self.assertRaises(ValueError):
            extend(done, now=8, expires_at=20)

    def test_revoke_expires_now_and_blocks_receipts(self):
        lease = Lease("fictional-work", 0, 10)
        gone = revoke(lease, now=4)
        self.assertEqual(gone.expires_at, 4)
        self.assertEqual(revoke(gone, now=6), gone)
        with self.assertRaises(ValueError):
            satisfy(gone, work_id="fictional-work", generation=0,
                    receipt_id="late", now=4)
        self.assertEqual(renew_expired(gone, now=4, expires_at=9).generation, 1)
        done = satisfy(lease, work_id="fictional-work", generation=0,
                       receipt_id="r", now=1)
        with self.assertRaises(ValueError):
            revoke(done, now=2)


if __name__ == "__main__":
    unittest.main()
