"""Batch orchestration tests with a fake submitter; no server or LLM needed."""

import csv
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PILOT = Path(__file__).resolve().parents[1]
FAKE_SUBMIT = '''import json
import time
from pathlib import Path
BASE = Path(__file__).resolve().parent

def submit(document, region):
    if document.startswith("fail"):
        raise RuntimeError("Simulated service failure")
    if document == "slow":
        time.sleep(2)
    expected = json.loads((BASE / "expected" / (document + ".json")).read_text())
    result = {
        "document_id": expected["document_id"],
        "classification": {"type": "type_a"},
        "extracted_data": {"authority": "BAMF"},
    }
    if document == "invalid":
        result = None
    folder = BASE / "responses" / "automated"
    folder.mkdir(parents=True)
    (folder / (document + "_new.json")).write_text(json.dumps(result))
'''


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name in ("run_batch.py", "compare.py", "matching.py"):
            shutil.copy2(PILOT / name, self.root / name)
        (self.root / "submit.py").write_text(FAKE_SUBMIT, encoding="utf-8")
        for folder in ("expected", "documents", "reviews", "responses/automated"):
            (self.root / folder).mkdir(parents=True)

    def document(self, stem, with_file=True):
        expected = {"document_id": stem.upper(), "filename": stem + ".pdf",
                    "classification": {"type": "type_a"},
                    "extracted_data": {"authority": "BAMF"}}
        (self.root / "expected" / f"{stem}.json").write_text(json.dumps(expected))
        if with_file:
            (self.root / "documents" / f"{stem}.pdf").write_bytes(b"test fixture")

    def execute(self, *stems, timeout=10):
        command = [sys.executable, str(self.root / "run_batch.py"),
                   "--region", "test-region", "--timeout", str(timeout)]
        if stems:
            for stem in stems:
                command.extend(["--document", stem])
        else:
            command.append("--all")
        result = subprocess.run(command, capture_output=True, text=True, timeout=20, check=False)
        runs = sorted((self.root / "runs").glob("batch_*"))
        self.assertTrue(runs, result.stdout + result.stderr)
        run = runs[-1]
        return result, run, json.loads((run / "manifest.json").read_text())

    def test_two_successes_are_saved_and_evaluated(self):
        for stem in ("first", "second"):
            self.document(stem)
        result, run, manifest = self.execute()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([r["status"] for r in manifest["documents"]], ["success", "success"])
        self.assertEqual(manifest["evaluation_status"], "success")
        report = (run / "evaluation/reports/pilot_report.md").read_text()
        self.assertIn("Documents evaluated: 2", report)
        self.assertTrue((run / "jobs/first/documents/first.pdf").exists())
        self.assertTrue((run / "code/compare.py").exists())
        self.assertEqual(list((self.root / "responses/automated").glob("*.json")), [])

    def test_failure_continues_without_reusing_old_response(self):
        for stem in ("fail_first", "good"):
            self.document(stem)
        stale = self.root / "responses/automated/fail_first_old.json"
        stale.write_text('{"sentinel": "old response"}')
        result, run, manifest = self.execute("fail_first", "good")
        self.assertEqual(result.returncode, 1)
        self.assertEqual([r["status"] for r in manifest["documents"]], ["failed", "success"])
        self.assertEqual(manifest["evaluation_status"], "success")
        self.assertFalse((run / "evaluation/expected/fail_first.json").exists())
        self.assertFalse((run / "evaluation/responses/fail_first.json").exists())
        self.assertIn("Documents evaluated: 1", (run / "evaluation/reports/pilot_report.md").read_text())
        with (run / "failures.csv").open(newline="") as file:
            rows = list(csv.DictReader(file))
        self.assertEqual(rows[0]["document"], "fail_first")
        self.assertIn("Simulated service failure", (run / "jobs/fail_first/submit.log").read_text())
        self.assertEqual(json.loads(stale.read_text()), {"sentinel": "old response"})

    def test_all_failed_has_no_quality_metrics(self):
        self.document("fail_only")
        result, run, manifest = self.execute()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(manifest["evaluation_status"], "no_responses")
        self.assertFalse((run / "evaluation/reports/pilot_report.md").exists())
        self.assertIn("Quality metrics were not calculated", (run / "summary.md").read_text())

    def test_missing_file_and_invalid_response_do_not_stop_batch(self):
        self.document("missing", with_file=False)
        self.document("invalid")
        self.document("good")
        result, _run, manifest = self.execute("missing", "invalid", "good")
        self.assertEqual(result.returncode, 1)
        self.assertEqual([r["status"] for r in manifest["documents"]], ["failed", "failed", "success"])
        self.assertEqual(manifest["evaluation_status"], "success")

    def test_timeout_continues_to_next_document(self):
        self.document("slow")
        self.document("good")
        result, _run, manifest = self.execute("slow", "good", timeout=0.5)
        self.assertEqual(result.returncode, 1)
        self.assertEqual([r["status"] for r in manifest["documents"]], ["failed", "success"])
        self.assertIn("TimeoutExpired", manifest["documents"][0]["error"])

    def test_new_run_keeps_previous_run_unchanged(self):
        self.document("good")
        first_result, first, _ = self.execute()
        before = {p.relative_to(first): p.read_bytes() for p in first.rglob("*") if p.is_file()}
        second_result, second, _ = self.execute()
        self.assertEqual(first_result.returncode, 0)
        self.assertEqual(second_result.returncode, 0)
        self.assertNotEqual(first, second)
        self.assertEqual(before, {p.relative_to(first): p.read_bytes() for p in first.rglob("*") if p.is_file()})

    def test_comparison_failure_is_reported(self):
        self.document("good")
        (self.root / "compare.py").write_text('raise RuntimeError("Broken comparator")\n')
        result, run, manifest = self.execute()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(manifest["documents"][0]["status"], "success")
        self.assertEqual(manifest["evaluation_status"], "failed")
        self.assertIn("Broken comparator", (run / "evaluation.log").read_text())
        self.assertNotIn("[Classification and extraction report]", (run / "summary.md").read_text())


if __name__ == "__main__":
    unittest.main()
