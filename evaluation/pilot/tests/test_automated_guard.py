"""A changed answer must be evaluated, without reusing an obsolete review."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]


class AutomatedComparisonTests(unittest.TestCase):
    def test_changed_answer_reaches_report(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ("expected", "responses/automated", "reviews"):
                (root / name).mkdir(parents=True)
            for name in ("compare.py", "matching.py", "compare_automated.py"):
                shutil.copy2(BASE / name, root / name)
            expected = {"document_id": "TEST", "classification": {"type": "A"},
                        "extracted_data": {"authority": "BAMF", "topic": "Expected"}}
            old = {"classification": {"type": "A"},
                   "extracted_data": {"authority": "BAMF", "topic": "Reviewed paraphrase"}}
            new = {"classification": {"type": "unsupported"},
                   "extracted_data": {"authority": "Other", "topic": "New unreviewed phrase"}}
            review = {"review_status": "verified", "extraction": {
                name: {"status": "correct",
                       "reviewed_expected_value": expected["extracted_data"][name],
                       "reviewed_actual_value": old["extracted_data"][name]}
                for name in ("authority", "topic")
            }}
            for path, value in (
                ("expected/test.json", expected), ("responses/test.json", old),
                ("responses/automated/test_001.json", new), ("reviews/test.json", review),
            ):
                (root / path).write_text(json.dumps(value), encoding="utf-8")
            result = subprocess.run([sys.executable, str(root / "compare_automated.py"), "--all"],
                                    text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = (root / "reports/automated/pilot_report.md").read_text()
            self.assertIn("- Error rate: 1.0000", report)
            self.assertIn("- Incorrect: 1", report)
            self.assertIn("- Unreviewed: 1", report)
            self.assertIn("- Correct: 0", report)
            self.assertIn("- Evaluation coverage: 1/2", report)
            self.assertEqual(json.loads((root / "responses/test.json").read_text()), old)


if __name__ == "__main__":
    unittest.main()
