import math
import unittest
import warnings

# Legacy fictional contract: deprecated on import, kept for backward compatibility (#307).
with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    from libreevolve.fictional_outcomes import Outcome, classify_outcome


def classify(flags, score=None):
    return classify_outcome(parse_failure=flags[0], unchanged=flags[1],
                            no_solution=flags[2], invalid=flags[3], score=score)


class FictionalOutcomesTest(unittest.TestCase):
    def test_rejection_precedence(self):
        for flags, expected in [
            ((True, True, True, True), Outcome.PARSE_FAILURE),
            ((False, True, True, True), Outcome.UNCHANGED),
            ((False, False, True, True), Outcome.NO_SOLUTION),
            ((False, False, False, True), Outcome.INVALID),
        ]:
            with self.subTest(flags=flags):
                result = classify(flags)
                self.assertIs(result.outcome, expected)
                self.assertIsNone(result.score)

    def test_valid_scores_are_not_failure_codes(self):
        for score in [-0.4, -0.3, -0.2, -0.1, -12, 0, 1.5, 10**1000, -(10**1000)]:
            with self.subTest(score=score):
                result = classify((False,) * 4, score)
                self.assertIs(result.outcome, Outcome.VALID)
                self.assertEqual(result.score, score)

    def test_invalid_scores(self):
        for score in [math.nan, math.inf, -math.inf]:
            with self.subTest(score=score), self.assertRaises(ValueError):
                classify((False,) * 4, score)
        for score in [None, True, '-0.4']:
            with self.subTest(score=score), self.assertRaises(TypeError):
                classify((False,) * 4, score)

    def test_rejected_outcome_cannot_carry_score(self):
        with self.assertRaises(ValueError):
            classify((True, False, False, False), -0.4)

    def test_all_flags_must_be_booleans(self):
        with self.assertRaises(TypeError):
            classify((True, False, False, 1))


if __name__ == '__main__':
    unittest.main()
