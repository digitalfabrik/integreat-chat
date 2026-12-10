import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class ListItemTests(unittest.TestCase):
    def test_metrics_and_errors(self):
        BASE = Path(__file__).resolve().parents[1]

        expected = {
            "document_id": "TEST_LIST_001",
            "classification": {"type": "dublin_decision"},
            "extracted_data": {
                "consequences": [
                    "Abschiebung nach Schweden",
                    "Einreiseverbot"
                ]
            }
        }

        actual = {
            "classification": {"type": "dublin_decision"},
            "extracted_data": {
                "consequences": [
                    "Abschiebung nach Schweden",
                    "Termin erforderlich"
                ]
            }
        }

        review = {
            "extraction": {
                "consequences": {
                    "status": "incorrect",
                    "matches": [[0, 0]]
                }
            }
        }

        review["review_status"] = "verified"
        for field, item in review["extraction"].items():
            item["reviewed_expected_value"] = expected["extracted_data"][field]
            item["reviewed_actual_value"] = actual["extracted_data"][field]

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            for folder in ("expected", "responses", "reviews"):
                (root / folder).mkdir()

            shutil.copy2(BASE / "compare.py", root / "compare.py")
            shutil.copy2(BASE / "matching.py", root / "matching.py")

            datasets = {
                "expected": expected,
                "responses": actual,
                "reviews": review
            }

            for folder, data in datasets.items():
                path = root / folder / "test_list_001.json"
                path.write_text(
                    json.dumps(data, ensure_ascii=False),
                    encoding="utf-8"
                )

            result = subprocess.run(
                [sys.executable, str(root / "compare.py")],
                capture_output=True,
                text=True,
                check=False
            )

            self.assertEqual(result.returncode, 0, msg=result.stdout + "\n" + result.stderr)
            output = result.stdout

            assert "List-item TP: 1" in output
            assert "List-item FP: 1" in output
            assert "List-item FN: 1" in output
            assert "List-item precision: 0.5" in output
            assert "List-item recall: 0.5" in output
            assert "List-item F1: 0.5" in output


if __name__ == "__main__":
    unittest.main()
