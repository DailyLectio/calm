"""Regression coverage for the Reflect/Prayer feed paragraph boundary."""
import unittest
from scripts.feed_io import normalize_display_paragraphs


class DisplayParagraphTests(unittest.TestCase):
    def test_boundary_preserves_sentence_order(self):
        row = {"dailyPrayer": "unity for which you prayed.\n\nMay your holy word",
               "theologicalSynthesis": "his people.\r\n\r\nJesus brings",
               "exegesis": "First\n\nSecond"}
        normalize_display_paragraphs(row)
        self.assertEqual(row["dailyPrayer"], "unity for which you prayed. May your holy word")
        self.assertEqual(row["theologicalSynthesis"], "his people. Jesus brings")
        self.assertEqual(row["exegesis"], "First\n\nSecond")

    def test_unusual_whitespace_and_idempotence(self):
        row = {"dailyPrayer": "  First\u00a0word.\u2028Next\tword.  "}
        normalize_display_paragraphs(row)
        self.assertEqual(row["dailyPrayer"], "First word. Next word.")
        self.assertEqual(normalize_display_paragraphs(dict(row)), row)

    def test_absent_optional_fields(self):
        self.assertEqual(normalize_display_paragraphs({}), {})
