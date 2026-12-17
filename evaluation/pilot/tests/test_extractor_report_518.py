"""Exercise the real comparator on miniature, offline datasets in the pilot layout."""
import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "compare.py"


class ExtractorReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("reports", "expected", "responses", "reviews"):
            (self.root / name).mkdir()
        self.queue = self.root / "reports/review_queue.csv"
        self.queue.write_text("document_id,review_status\n", encoding="utf-8")

    def case(self, doc, expected, actual, status="approved", review=None):
        with self.queue.open("a", newline="", encoding="utf-8") as stream:
            csv.writer(stream).writerow([doc, status])
        for folder, fields in [("expected", expected), ("responses", actual)]:
            payload = {"document_id": doc, "classification": {"type": "A"}, "extracted_data": fields}
            (self.root / folder / f"{doc}.json").write_text(json.dumps(payload))
        if review:
            payload = {"review_status": "verified", "extraction": review}
            (self.root / "reviews" / f"{doc}.json").write_text(json.dumps(payload))

    def report(self):
        dest = self.root / "result"
        subprocess.run(
            [sys.executable, str(SCRIPT), "--dataset", str(self.root), "--output", str(dest)],
            check=True, capture_output=True, text=True,
        )
        with (dest / "errors.csv").open(newline="") as stream:
            errors = {r["document_id"]: r for r in csv.DictReader(stream)}
        return (dest / "pilot_report.md").read_text(), errors

    def test_deadline_confusion_matrix_and_micro_metrics(self):
        for i, (expected, actual) in enumerate([(True, True), (False, False),
                                                (True, False), (False, True)]):
            self.case(str(i), {"deadline_detected": expected}, {"deadline_detected": actual})
        report, _ = self.report()
        section = report.split("## 2. Extraction")[1].split("### List-item")[0]
        self.assertIn("TP=1, FP=1, FN=1, TN=1", section)
        for metric in ("Precision", "Recall", "F1", "Error rate"):
            self.assertIn(f"- {metric}: 0.5000", section)

    def test_one_of_two_items_is_partial(self):
        self.case("list", {"requested_documents": ["Passport", "Form"]},
                  {"requested_documents": ["Passport"]})
        report, errors = self.report()
        self.assertEqual(errors["list"]["status"], "partial")
        self.assertIn("| list | requested_documents | 1 | 0 | 1 |", report)
        self.assertIn("- Error rate: 1.0000", report)

    def test_explicit_null_missing_key_and_failed_stage(self):
        for doc, actual in [("null", {"appointment": None}), ("absent", {"topic": "X"}),
                            ("failed", {})]:
            self.case(doc, {"appointment": None}, actual)
        report, errors = self.report()
        self.assertNotIn("null", errors)
        self.assertEqual(errors["absent"]["actual"], "<absent>")
        self.assertEqual(errors["absent"]["status"], "missing")
        self.assertEqual(errors["failed"]["status"], "unusable_extraction")
        self.assertIn("- Evaluation coverage: 2/3", report)
        self.assertIn("- Correct: 1\n", report)

    def test_draft_with_matching_answer_gets_no_score(self):
        fields = {"authority": "Example"}
        self.case("draft", fields, fields, status="pending")
        report, _ = self.report()
        self.assertIn("approved: 0; not approved: 1", report)
        self.assertIn("No scored extraction fields", report)
        self.assertIn("- Checked fields: 0", report)

    def test_uncertain_and_unreviewed_excluded(self):
        self.case("unclear", {"topic": "A"}, {"topic": "B"}, review={
            "topic": {"status": "uncertain", "reviewed_expected_value": "A",
                          "reviewed_actual_value": "B"}})
        self.case("new", {"topic": "A"}, {"topic": "C"})
        report, errors = self.report()
        self.assertEqual(errors["unclear"]["status"], "uncertain")
        self.assertEqual(errors["new"]["status"], "unreviewed")
        self.assertIn("- Evaluation coverage: 0/2", report)
