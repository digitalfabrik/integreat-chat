import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from matching import compare_field, list_scores, same


def approved(expected, actual, **extra):
    return dict(status="correct", reviewed_expected_value=expected,
                reviewed_actual_value=actual, **extra)


class SentencePeriodTests(unittest.TestCase):
    def test_text_and_approved_variant(self):
        self.assertEqual(compare_field("required_action", "Brief aufbewahren",
                                       "Brief aufbewahren."), "correct")
        r = approved("Keep letter", "Brief behalten",
                     approved_actual_variants=["Bitte Brief aufbewahren."])
        self.assertEqual(compare_field("required_action", "Keep letter",
                                       "Bitte Brief aufbewahren", r), "correct")

    def test_list_aliases_reordered_and_duplicates(self):
        expected = ["Removal", "Ban"]
        old = ["Abschiebung nach Schweden.", "Einreiseverbot fuer 3 Monate."]
        actual = [old[1][:-1], old[0][:-1]]
        r = approved(expected, old, matches=[[0, 0], [1, 1]])
        self.assertEqual(compare_field("consequences", expected, actual, r), "correct")
        self.assertEqual(list_scores("consequences", expected, actual, r),
                         {"tp": 2, "fp": 0, "fn": 0})
        self.assertEqual(list_scores("consequences", ["Brief", "Brief."], ["Brief"], {}),
                         {"tp": 1, "fp": 0, "fn": 1})

    def test_whole_list_variant(self):
        r = approved(["Removal"], ["Old wording"],
                     approved_actual_variants=[["Abschiebung nach Schweden."]])
        self.assertEqual(compare_field("consequences", ["Removal"],
                                       ["Abschiebung nach Schweden"], r), "correct")
        self.assertEqual(list_scores("consequences", ["Removal"],
                                     ["Abschiebung nach Schweden"], r)["tp"], 0)

    def test_number_and_negation_changes_not_approved(self):
        expected = ["Ban"]
        r = approved(expected, ["Einreiseverbot fuer 3 Monate."], matches=[[0, 0]])
        for value in ["Einreiseverbot fuer 6 Monate", "Kein Einreiseverbot fuer 3 Monate"]:
            with self.subTest(value=value):
                self.assertEqual(compare_field("consequences", expected, [value], r),
                                 "unreviewed")
                self.assertEqual(list_scores("consequences", expected, [value], r),
                                 {"tp": 0, "fp": 1, "fn": 1})

    def test_reference_binding_stays_exact(self):
        r = approved("Original reference.", "Approved answer.")
        self.assertEqual(compare_field("topic", "Original reference",
                                       "Approved answer", r), "unreviewed")

    def test_non_sentence_punctuation_preserved(self):
        for field, left, right in [
            ("authority", "BAMF", "BAMF."),
            ("deadline_date", "2026-11-30", "2026-11-30."),
            ("consequences", "Betrag 3", "Betrag 3."),
            ("topic", "Warten", "Warten..."),
            ("topic", "Betrag 1.5 Euro", "Betrag 15 Euro"),
        ]:
            with self.subTest(field=field, left=left):
                self.assertFalse(same(field, left, right))


if __name__ == "__main__":
    unittest.main()
