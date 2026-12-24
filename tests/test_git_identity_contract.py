import unittest

from libreevolve.tools.git_identity_contract import IncompleteGitIdentity, parse_git_identity


class GitIdentityContractTests(unittest.TestCase):
    def test_full_identities(self):
        for size in (40, 64):
            for suffix in (b"", b"\n"):
                with self.subTest(size=size, suffix=suffix):
                    value = b"a" * size
                    self.assertEqual(parse_git_identity(value + suffix, complete=True), value.decode())

    def test_rejects_truncated_valid_looking_prefix_and_oversize(self):
        with self.assertRaises(IncompleteGitIdentity):
            parse_git_identity(b"a" * 40, complete=False)
        with self.assertRaises(IncompleteGitIdentity):
            parse_git_identity(b"a" * 40, complete=True, max_bytes=39)

    def test_rejects_malformed_responses(self):
        for value in (b"", b"a" * 39, b"A" * 40, b"a" * 40 + b"\nextra", b"a" * 40 + b"\n\n"):
            with self.subTest(value=value), self.assertRaises(IncompleteGitIdentity):
                parse_git_identity(value, complete=True)

    def test_requires_explicit_boolean_and_positive_limit(self):
        with self.assertRaises(TypeError):
            parse_git_identity(b"a" * 40, complete=1)
        with self.assertRaises(ValueError):
            parse_git_identity(b"a" * 40, complete=True, max_bytes=0)
