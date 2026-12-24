import unittest
from dataclasses import replace

from libreevolve.problems.abstractions import ArtifactIdentity, ConstructorRole
from libreevolve.problems.intermediate_result import ElementDeclaration, IntermediateResult, validate_result


def identity(name, digest, role):
    return ArtifactIdentity(name, digest * 64, role)


class IntermediateResultTests(unittest.TestCase):
    def setUp(self):
        a = identity("first", "a", ConstructorRole.SEARCH)
        b = identity("second", "b", ConstructorRole.CONSTRUCTOR)
        parent = identity("parent", "c", ConstructorRole.SEARCH)
        self.result = IntermediateResult(ElementDeclaration(a, 3, parent), ElementDeclaration(b, 0, None))

    def test_matching_declaration(self):
        validate_result(self.result, self.result)

    def test_rejects_tampered_metadata(self):
        first = self.result.first
        changes = [
            replace(first, identity=identity("first", "d", ConstructorRole.SEARCH)),
            replace(first, budget=4),
            replace(first, parent=None),
        ]
        for changed in changes:
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                validate_result(replace(self.result, first=changed), self.result)
        with self.assertRaises(ValueError):
            validate_result(replace(self.result, second=replace(self.result.second, budget=1)), self.result)

    def test_rejects_invalid_declarations(self):
        element = self.result.first
        for invalid in [-1, True, 1.5, "3"]:
            with self.subTest(budget=invalid), self.assertRaises(ValueError):
                replace(element, budget=invalid)
        with self.assertRaises(ValueError):
            replace(element, parent=self.result.second.identity)
        with self.assertRaises(ValueError):
            IntermediateResult(element, element)
        with self.assertRaises(ValueError):
            validate_result(self.result, None)


if __name__ == "__main__":
    unittest.main()
