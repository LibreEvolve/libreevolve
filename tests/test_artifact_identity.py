import unittest

from libreevolve.problems.abstractions import ArtifactIdentity, ConstructorRole


class ArtifactIdentityTests(unittest.TestCase):
    def test_each_role_accepts_fictional_identity(self):
        for role in ConstructorRole:
            self.assertIs(ArtifactIdentity("example", "a" * 64, role).role, role)

    def test_rejects_malformed_identity(self):
        for name, digest, role in [
            ("", "a" * 64, ConstructorRole.RAW),
            ("example", "a" * 63 + "G", ConstructorRole.RAW),
            ("example", "a" * 64, "raw"),
        ]:
            with self.subTest(name=name, digest=digest, role=role):
                with self.assertRaises(ValueError):
                    ArtifactIdentity(name, digest, role)
