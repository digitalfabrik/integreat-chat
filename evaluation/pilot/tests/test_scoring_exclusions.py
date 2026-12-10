"""Scoring exclusions: undeterminable fields and facts outside the extractor input."""
import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "compare.py"


class ScoringExclusionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("reports", "expected", "responses", "reviews"):
            (self.root / name).mkdir()
        (self.root / "reports/review_queue.csv").write_text(
            "document_id,review_status\nDOC,approved\n", encoding="utf-8")
        expected = {
            "document_id": "DOC", "classification": {"type": "A"},
            "extracted_data": {"authority": "BAMF", "appointment": None,
                               "consequences": ["Eins.", "Zwei.", "Drei."]},
            "scoring_exclusions": {
                "not_evaluated": {"appointment": "page 2 missing (undeterminable)"},
                "extractor_only": {"consequences": {"items": [2],
                                                    "reason": "beyond 20,000 characters"}}},
        }
        (self.root / "expected/DOC.json").write_text(json.dumps(expected), encoding="utf-8")
        actual = {"document_id": "DOC", "classification": {"type": "A"},
                  "extracted_data": {"authority": "BAMF", "appointment": "10:00",
                                     "consequences": ["Eins.", "Zwei."]}}
        (self.root / "responses/DOC.json").write_text(json.dumps(actual), encoding="utf-8")

    def run_compare(self, *extra):
        dest = self.root / f"out{len(extra)}"
        subprocess.run([sys.executable, str(SCRIPT), "--dataset", str(self.root),
                        "--output", str(dest), *extra],
                       check=True, capture_output=True, text=True)
        with (dest / "errors.csv").open(newline="") as stream:
            errors = list(csv.DictReader(stream))
        return errors, (dest / "pilot_report.md").read_text(encoding="utf-8")

    def test_extractor_only_drops_item_and_undeterminable_field(self):
        errors, report = self.run_compare("--extraction-only")
        self.assertEqual(errors, [])  # appointment not scored, item 3 not expected
        self.assertIn("- Excluded from scoring: 2", report)
        self.assertIn("DOC consequences (items [2]): beyond 20,000 characters", report)

    def test_end_to_end_keeps_items_but_not_undeterminable_field(self):
        errors, report = self.run_compare()
        self.assertEqual([(e["field"], e["status"]) for e in errors],
                         [("consequences", "partial")])
        self.assertNotIn("appointment", {e["field"] for e in errors})
        self.assertIn("- Excluded from scoring: 1", report)


if __name__ == "__main__":
    unittest.main()
