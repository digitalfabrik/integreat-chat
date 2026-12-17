"""Offline tests for the extractor-only B1 runner; the extractor is mocked."""
import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import run_extractor

REFERENCE_MARKER = "REFERENCE-ONLY-VALUE-7f3a"
FIELDS = {"authority": "BAMF", "topic": "Abschiebungsverbot", "requested_documents": []}


def prepare_text(text, max_chars=50):
    text = " ".join(text.split())
    return text[:max_chars] + " …" if len(text) > max_chars else text


class FakeExtractor:
    def __init__(self, result=None, error=None):
        self.calls = []
        self.result = dict(FIELDS) if result is None else result
        self.error = error

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.result

    def bundle(self):
        return run_extractor.Extractor(
            extract=self, prepare_text=prepare_text, max_chars=50, model="mock-model",
            known_types=frozenset({"type-a", "type-b"}),
            fingerprint={"commit": "test", "production_code_dirty": False},
        )


class RunExtractorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dataset = Path(tmp.name)
        for name in ("expected", "responses", "reviews", "reports"):
            (self.dataset / name).mkdir()
        self.text = self.dataset / "input.txt"
        self.text.write_text("Bundesamt für Migration\nBescheid", encoding="utf-8")
        self.existing = self.dataset / "responses" / "DOC.json"
        self.existing.write_text('{"untouched": true}', encoding="utf-8")

    def reference(self, status="approved", fields=None):
        with (self.dataset / "reports" / "review_queue.csv").open(
                "w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(["document_id", "review_status", "approved_for_evaluation"])
            writer.writerow(["DOC", status, str(status == "approved").lower()])
        expected = {"document_id": "DOC", "classification": {"type": "type-a"},
                    "extracted_data": fields or dict(FIELDS)}
        (self.dataset / "expected" / "DOC.json").write_text(
            json.dumps(expected, ensure_ascii=False), encoding="utf-8")

    def run_once(self, fake, doc_type="type-a"):
        run = run_extractor.run_extractor("DOC", self.text, doc_type, fake.bundle(), self.dataset)
        return run, json.loads((run / "run.json").read_text(encoding="utf-8"))

    def test_calls_extractor_with_text_type_and_model_only(self):
        self.reference(fields={**FIELDS, "topic": REFERENCE_MARKER})
        fake = FakeExtractor()
        self.run_once(fake)
        self.assertEqual(fake.calls, [{"document_text": self.text.read_text(),
                                       "bescheid_type": "type-a", "model": "mock-model"}])
        self.assertNotIn(REFERENCE_MARKER, json.dumps(fake.calls))

    def test_saves_inputs_metadata_and_keeps_existing_responses(self):
        fake = FakeExtractor()
        run, meta = self.run_once(fake)
        self.assertEqual((run / "input.txt").read_text(), self.text.read_text())
        self.assertEqual((run / "model_input.txt").read_text(),
                         "Bundesamt für Migration Bescheid")
        self.assertEqual(meta["document_type"], "type-a")
        self.assertEqual(meta["document_type_source"], "supplied_verified_input")
        self.assertEqual(meta["model"], "mock-model")
        self.assertFalse(meta["truncated"])
        response = json.loads((run / "response.json").read_text())
        self.assertEqual(response["extracted_data"], FIELDS)
        self.assertNotIn("classification", response)
        self.assertEqual(self.existing.read_text(), '{"untouched": true}')
        self.assertEqual(sorted(p.name for p in (self.dataset / "responses").iterdir()),
                         ["DOC.json"])
        second, _ = self.run_once(fake)
        self.assertNotEqual(run, second)

    def test_records_truncation(self):
        self.text.write_text("x " * 100, encoding="utf-8")
        _, meta = self.run_once(FakeExtractor())
        self.assertTrue(meta["truncated"])
        self.assertEqual(meta["input_chars"], 200)
        self.assertEqual(meta["model_input_chars"], 52)

    def test_unapproved_reference_is_not_scored(self):
        self.reference(status="pending")
        run, meta = self.run_once(FakeExtractor())
        self.assertEqual(meta["scoring"]["status"], "not_scored")
        self.assertIn("pending", meta["scoring"]["reason"])
        self.assertFalse((run / "report").exists())

    def test_missing_reference_is_not_scored(self):
        _run, meta = self.run_once(FakeExtractor())
        self.assertEqual(meta["scoring"],
                         {"status": "not_scored", "reason": "document not in review_queue.csv"})

    def test_approved_reference_scores_extraction_only(self):
        self.reference(fields={**FIELDS, "topic": "Anderes Thema"})
        run, meta = self.run_once(FakeExtractor(), doc_type="type-a")
        self.assertEqual(meta["scoring"]["status"], "scored")
        self.assertEqual(meta["reference_type"], "type-a")
        report = (run / "report" / "pilot_report.md").read_text()
        self.assertIn("Not evaluated: the document type was supplied", report)
        self.assertNotIn("Confusion matrix", report)
        self.assertIn("- Correct: 2\n", report)
        self.assertIn("- Unreviewed: 1\n", report)
        with (run / "report" / "errors.csv").open(newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual([(r["section"], r["field"]) for r in rows], [("extraction", "topic")])

    def test_type_mismatch_saves_response_but_is_not_scored(self):
        self.reference()
        fake = FakeExtractor()
        run, meta = self.run_once(fake, doc_type="type-b")
        self.assertEqual(fake.calls[0]["bescheid_type"], "type-b")
        self.assertEqual(meta["document_type"], "type-b")
        self.assertEqual(meta["reference_type"], "type-a")
        self.assertEqual(meta["extraction_status"], "success")
        self.assertEqual(meta["scoring"],
                         {"status": "not_scored", "reason": "document_type_mismatch"})
        response = json.loads((run / "response.json").read_text())
        self.assertEqual(response["extracted_data"], FIELDS)
        self.assertFalse((run / "report").exists())
        self.assertFalse((run / "evaluation").exists())

    def test_empty_response_is_extraction_failure(self):
        self.reference()
        run, meta = self.run_once(FakeExtractor(result={}))
        self.assertEqual(meta["extraction_status"], "extraction_failure")
        report = (run / "report" / "pilot_report.md").read_text()
        self.assertIn("- Unusable or missing extraction responses: 1", report)
        with (run / "report" / "errors.csv").open(newline="") as stream:
            self.assertEqual(next(csv.DictReader(stream))["status"], "unusable_extraction")

    def test_exception_is_recorded_as_extraction_failure(self):
        _, meta = self.run_once(FakeExtractor(error=RuntimeError("LLM down")))
        self.assertEqual(meta["extraction_status"], "extraction_failure")
        self.assertEqual(meta["extraction_error"], "RuntimeError: LLM down")

    def test_rejects_unknown_type_and_empty_text(self):
        with self.assertRaises(ValueError):
            self.run_once(FakeExtractor(), doc_type="guessed")
        self.text.write_text("  \n", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.run_once(FakeExtractor())
        self.assertFalse((self.dataset / "runs").exists())


if __name__ == "__main__":
    unittest.main()


class GitStateTests(unittest.TestCase):
    def test_records_production_diff_fingerprint(self):
        state = run_extractor.git_state()
        self.assertEqual(set(state), {"commit", "production_code_dirty", "production_diff_sha256"})
        self.assertEqual(len(state["production_diff_sha256"]), 64)
