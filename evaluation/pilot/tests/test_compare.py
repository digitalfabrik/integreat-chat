import csv
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class ComparisonTests(unittest.TestCase):
    def test_metrics_and_errors(self):
        project = Path(__file__).resolve().parents[1]

        expected = {
            "document_id": "TEST_001",
            "classification": {"type": "type_a"},
            "extracted_data": {
                "authority": "BAMF",
                "topic": "Expected topic",
                "legal_procedure": None,
                "consequences": ["Deportation"]
            }
        }

        actual = {
            "classification": {"type": "type_b"},
            "extracted_data": {
                "authority": "BAMF",
                "topic": "Wrong topic",
                "legal_procedure": "Unexpected procedure",
                "consequences": []
            }
        }

        review = {
            "extraction": {
                "authority": {"status": "correct"},
                "topic": {"status": "incorrect"},
                "legal_procedure": {"status": "extra"},
                "consequences": {"status": "missing"}
            }
        }

        review["review_status"] = "verified"
        for field, item in review["extraction"].items():
            item["reviewed_expected_value"] = expected["extracted_data"][field]
            item["reviewed_actual_value"] = actual["extracted_data"][field]

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            for folder in ("expected", "responses", "reviews"):
                (base / folder).mkdir()

            shutil.copy2(project / "compare.py", base / "compare.py")
            shutil.copy2(project / "matching.py", base / "matching.py")

            for folder, data in [
                ("expected", expected),
                ("responses", actual),
                ("reviews", review),
            ]:
                (base / folder / "test_001.json").write_text(
                    json.dumps(data), encoding="utf-8"
                )

            result = subprocess.run(
                [sys.executable, str(base / "compare.py")],
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertEqual(result.returncode, 0, msg=result.stdout + "\n" + result.stderr)
            output = result.stdout

            assert "Classification accuracy: 0.0" in output
            assert "Extraction checked fields: 4" in output
            assert "Extraction precision: 0.3333" in output
            assert "Extraction recall: 0.3333" in output
            assert "Extraction F1: 0.3333" in output
            assert "Extraction error rate: 0.75" in output

            with (base / "reports/errors.csv").open(
                encoding="utf-8", newline=""
            ) as file:
                errors = list(csv.DictReader(file))

            assert len(errors) == 4

            assert {
                (row["section"], row["field"], row["status"])
                for row in errors
            } == {
                ("classification", "type", "incorrect"),
                ("extraction", "topic", "incorrect"),
                ("extraction", "legal_procedure", "extra"),
                ("extraction", "consequences", "missing"),
            }


if __name__ == "__main__":
    unittest.main()
