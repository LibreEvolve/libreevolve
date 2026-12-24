import unittest

from libreevolve.core.text_edit_regions import validate_edit_regions


class TextEditRegionsTest(unittest.TestCase):
    def setUp(self):
        self.original = (
            "prologue\n# EVOLVE-BLOCK-START first\nred\n"
            "# EVOLVE-BLOCK-END first\nbetween\n"
            "# EVOLVE-BLOCK-START second\nblue\n"
            "# EVOLVE-BLOCK-END second\nepilogue\n"
        )

    def test_multiple_regions_can_change_or_be_empty(self):
        candidate = self.original.replace("red\n", "green\nyellow\n").replace("blue\n", "")
        self.assertIsNone(validate_edit_regions(self.original, candidate))

    def test_fixed_text_and_markers_cannot_change(self):
        for candidate in (
            self.original.replace("between", "altered"),
            self.original.replace("epilogue", "altered"),
            self.original.replace("first", "other"),
            self.original.replace("\n", "\r\n"),
        ):
            with self.subTest(candidate=candidate), self.assertRaises(ValueError):
                validate_edit_regions(self.original, candidate)

    def test_malformed_and_ambiguous_markers_fail_closed(self):
        for candidate in (
            self.original.replace("# EVOLVE-BLOCK-END first\n", ""),
            self.original.replace("red\n", "# EVOLVE-BLOCK-START extra\n"),
            self.original.replace("second", "first"),
            self.original.replace("# EVOLVE-BLOCK-END first", "# EVOLVE-BLOCK-END wrong"),
            self.original.replace("red\n", "text EVOLVE-BLOCK-START\n"),
            "plain text\n",
        ):
            with self.subTest(candidate=candidate), self.assertRaises(ValueError):
                validate_edit_regions(self.original, candidate)

    def test_unnamed_region_and_invalid_original(self):
        source = "a\n# EVOLVE-BLOCK-START\nx\n# EVOLVE-BLOCK-END\nz\n"
        validate_edit_regions(source, source.replace("x\n", "y\n"))
        with self.assertRaises(ValueError):
            validate_edit_regions("plain", source)
        with self.assertRaises(TypeError):
            validate_edit_regions(source, None)


if __name__ == "__main__":
    unittest.main()
