import unittest
import warnings

# Legacy fictional contract: deprecated on import, kept for backward compatibility (#307).
with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    from libreevolve.fictional_outcomes import Outcome
    from libreevolve.stage_receipts import StageReceipt, validate_stage_receipts


class StageReceiptsTest(unittest.TestCase):
    def test_complete_success_and_terminal_failures(self):
        plan = ["screen", "full"]
        validate_stage_receipts(plan, [StageReceipt("screen", Outcome.VALID),
                                       StageReceipt("full", Outcome.VALID)])
        for failure in Outcome:
            if failure is not Outcome.VALID:
                validate_stage_receipts(plan, [StageReceipt("screen", failure)])
                validate_stage_receipts(plan, [StageReceipt("screen", Outcome.VALID),
                                               StageReceipt("full", failure)])

    def test_malformed_progression_is_rejected(self):
        good = StageReceipt("screen", Outcome.VALID)
        fail = StageReceipt("screen", Outcome.INVALID)
        for plan, receipts in [
            ([], []), (["screen", "screen"], [good]),
            ([" screen"], [good]), (["screen", "full"], []),
            (["screen", "full"], [good]),
            (["screen", "full"], [StageReceipt("full", Outcome.VALID)]),
            (["screen", "full"], [fail, StageReceipt("full", Outcome.VALID)]),
            (["screen"], [StageReceipt("screen", "valid")]),
            (["screen"], [StageReceipt(1, Outcome.VALID)]),
            (["screen"], [good, good]),
        ]:
            with self.subTest(plan=plan, receipts=receipts), self.assertRaises(ValueError):
                validate_stage_receipts(plan, receipts)


if __name__ == "__main__":
    unittest.main()
