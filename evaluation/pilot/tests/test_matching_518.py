import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent
if not (BASE / "matching.py").exists():
    BASE = BASE.parent
sys.path.insert(0, str(BASE))
from matching import ABSENT, compare_field, empty, list_scores


def review(expected, actual, status="correct", **extra):
    return dict(status=status, reviewed_expected_value=expected,
                reviewed_actual_value=actual, **extra)


class MatchingTests(unittest.TestCase):
    def test_false_is_value(self):
        self.assertFalse(empty(False))
        self.assertEqual(compare_field("deadline_detected", True, False), "incorrect")
        self.assertEqual(compare_field("deadline_detected", False, 0), "incorrect")

    def test_false_missing(self):
        self.assertEqual(compare_field("deadline_detected", False, ABSENT,
                                      review(False, False)), "missing")

    def test_dates(self):
        self.assertEqual(compare_field("deadline_date", "2026-11-10", "10.11.2026"), "correct")
        self.assertEqual(compare_field("deadline_date", "2026-11-10", "11.11.2026"), "incorrect")

    def test_stale_correct_not_reused(self):
        self.assertEqual(compare_field("authority", "BAMF", "Other",
                                      review("BAMF", "BAMF")), "incorrect")

    def test_stale_missing_not_reused(self):
        self.assertEqual(compare_field("legal_procedure", "Dublin III", "Dublin III",
                                      review("Dublin III", None, "missing")), "correct")

    def test_new_text_needs_review(self):
        self.assertEqual(compare_field("topic", "Expected", "New",
                                      review("Expected", "Old")), "unreviewed")

    def test_unbound_review_ignored(self):
        self.assertEqual(compare_field("authority", "BAMF", "Other", {"status": "correct"}),
                         "incorrect")

    def test_changed_reference_invalidates_review(self):
        self.assertEqual(compare_field("topic", "New expected", "Old answer",
                                      review("Old expected", "Old answer")), "unreviewed")

    def test_absent_and_extra(self):
        self.assertEqual(compare_field("authority", "BAMF", None), "missing")
        self.assertEqual(compare_field("authority", None, "BAMF"), "extra")
        self.assertEqual(compare_field("authority", None, None), "correct")

    def test_permuted_list_recomputed(self):
        r = review(["A", "B"], ["alpha", "beta"], matches=[[0, 0], [1, 1]])
        self.assertEqual(compare_field("consequences", ["A", "B"], ["beta", "alpha"], r), "correct")
        self.assertEqual(list_scores("consequences", ["A", "B"], ["beta", "new"], r),
                         {"tp": 1, "fp": 1, "fn": 1})
        self.assertEqual(compare_field("consequences", ["A", "B"], ["beta", "new"], r),
                         "unreviewed")

    def test_duplicates_one_to_one(self):
        self.assertEqual(list_scores("consequences", ["A", "A"], ["A"], {}),
                         {"tp": 1, "fp": 0, "fn": 1})

    def test_invalid_pairs_rejected(self):
        r = review(["A"], ["a"], matches=[[0, 0], [0, 0]])
        with self.assertRaises(ValueError):
            list_scores("consequences", ["A"], ["b"], r)

    def test_wrong_classification_report_continues(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ("expected", "responses", "reviews"):
                (root / name).mkdir()
            source = BASE
            for name in ("compare.py", "matching.py"):
                shutil.copy2(source / name, root / name)
            (root / "expected" / "x.json").write_text(json.dumps({
                "document_id": "X", "classification": {"type": "A"},
                "extracted_data": {"deadline_detected": True, "authority": "BAMF", "topic": "Known"}
            }))
            (root / "responses" / "x.json").write_text(json.dumps({
                "classification": {"type": "B"},
                "extracted_data": {"deadline_detected": False, "authority": None, "topic": "Unseen"}
            }))
            result = subprocess.run([sys.executable, str(root / "compare.py")],
                                    capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = (root / "reports" / "pilot_report.md").read_text()
            self.assertIn("- Error rate: 1.0000", report)
            self.assertIn("- Evaluation coverage: 2/3", report)
            self.assertIn("- Missing: 1", report)
            self.assertIn("- Incorrect: 1", report)
            self.assertIn("- Unreviewed: 1", report)


if __name__ == "__main__":
    unittest.main()
