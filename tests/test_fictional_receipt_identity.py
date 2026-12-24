"""Consumer-side comparison of fictional identity labels, not artifact verification."""
import unittest
from dataclasses import dataclass, replace

from libreevolve.problems.abstractions import ArtifactIdentity, ConstructorRole


@dataclass(frozen=True)
class Receipt:
    selected: ArtifactIdentity
    acquired: ArtifactIdentity
    recorded: ArtifactIdentity


def agrees_with_expected(receipt, expected):
    """Require each supplied declaration to match an independent expected label."""
    if not isinstance(receipt, Receipt) or not isinstance(expected, ArtifactIdentity):
        return False
    return all(isinstance(label, ArtifactIdentity) and label == expected for label in (
        receipt.selected, receipt.acquired, receipt.recorded
    ))


class ReceiptIdentityTests(unittest.TestCase):
    def setUp(self):
        self.expected = ArtifactIdentity("example", "a" * 64, ConstructorRole.RAW)
        self.receipt = Receipt(self.expected, self.expected, self.expected)

    def test_all_stages_must_match_independent_expected_identity(self):
        self.assertTrue(agrees_with_expected(self.receipt, self.expected))
        alternatives = (
            replace(self.expected, name="other"),
            replace(self.expected, sha256="b" * 64),
            replace(self.expected, role=ConstructorRole.SEARCH),
            None,
        )
        for stage in ("selected", "acquired", "recorded"):
            for alternative in alternatives:
                with self.subTest(stage=stage, alternative=alternative):
                    self.assertFalse(agrees_with_expected(
                        replace(self.receipt, **{stage: alternative}), self.expected
                    ))

    def test_agreement_between_wrong_stages_is_not_enough(self):
        wrong = replace(self.expected, sha256="b" * 64)
        self.assertFalse(agrees_with_expected(Receipt(wrong, wrong, wrong), self.expected))
        self.assertFalse(agrees_with_expected(self.receipt, None))
        self.assertFalse(agrees_with_expected(None, self.expected))


if __name__ == "__main__":
    unittest.main()
