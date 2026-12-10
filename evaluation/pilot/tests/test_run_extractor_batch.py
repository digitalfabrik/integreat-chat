"""Offline tests for the extractor batch runner; extractor and classifier are mocked."""
import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import run_extractor as rx
import run_extractor_batch as rb

FIELDS = {"authority": "BAMF", "topic": "Abschiebungsverbot", "requested_documents": []}


class FakeExtractor:
    def __init__(self, fail_on=()):
        self.calls = []
        self.fail_on = set(fail_on)

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if len(self.calls) in self.fail_on:
            raise RuntimeError("LLM down")
        return dict(FIELDS)

    def bundle(self, prompt="p1"):
        return rx.Extractor(
            extract=self, prepare_text=lambda t: " ".join(t.split()), max_chars=1000,
            model="mock-model", known_types=frozenset({"type-a", "type-b"}),
            fingerprint={"prompt_template_sha256": prompt, "commit": "test",
                         "production_code_dirty": False})


class FakeClassifier:
    def __init__(self, predicted="type-b"):
        self.calls = []
        self.predicted = predicted

    async def __call__(self, text):
        self.calls.append(text)
        return {"type": self.predicted, "confidence": 0.9, "reason": "mock"}

    def bundle(self):
        return rb.Classifier(classify=self, fingerprint={"classifier_model": "mock-cls"})


class BatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dataset = Path(tmp.name)
        for name in ("expected", "reviews", "reports", "b1_text", "ocr_text"):
            (self.dataset / name).mkdir()
        rows = [("DOC1", "approved"), ("DOC2", "approved"), ("DOC3", "pending")]
        with (self.dataset / "reports" / "review_queue.csv").open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["document_id", "review_status", "approved_for_evaluation"])
            for doc, status in rows:
                writer.writerow([doc, status, str(status == "approved").lower()])
        for doc in ("DOC1", "DOC2", "DOC3"):
            (self.dataset / "expected" / f"{doc}.json").write_text(json.dumps(
                {"document_id": doc, "classification": {"type": "type-a"},
                 "extracted_data": FIELDS}), encoding="utf-8")
            (self.dataset / "ocr_text" / f"{doc}.txt").write_text("raw ocr", encoding="utf-8")
        (self.dataset / "b1_text" / "DOC1.txt").write_text(
            "=== PAGE 1 ===\nBescheid\n=== PAGE 2 ===\n[x] Option", encoding="utf-8")

    def status(self, batch):
        return rb.read_status(batch)

    def test_eligibility_requires_approval_and_input(self):
        eligible, skipped = rb.eligible_documents(self.dataset, ["B1"],
                                                  frozenset({"type-a"}))
        self.assertEqual([d["document_id"] for d in eligible], ["DOC1"])
        reasons = {s["document_id"]: s["reason"] for s in skipped}
        self.assertIn("missing input", reasons["DOC2"])
        self.assertIn("pending", reasons["DOC3"])
        eligible, _ = rb.eligible_documents(self.dataset, ["B-OCR"], frozenset({"type-a"}))
        self.assertEqual([d["document_id"] for d in eligible], ["DOC1", "DOC2"])

    def test_repetitions_page_markers_and_metadata(self):
        fake = FakeExtractor()
        extractor = fake.bundle()
        batch = rb.create_batch(self.dataset, ["B1"], 3, extractor, None)
        counts = rb.execute(batch, self.dataset, extractor, None, log=lambda _: None)
        self.assertEqual(counts["success"], 3)
        self.assertEqual(len(fake.calls), 3)
        self.assertNotIn("=== PAGE", fake.calls[0]["document_text"])
        self.assertIn("[x] Option", fake.calls[0]["document_text"])
        rows = self.status(batch)
        self.assertEqual([r["repetition"] for r in rows], ["1", "2", "3"])
        run = self.dataset / rows[0]["run_dir"]
        meta = json.loads((run / "run.json").read_text())
        self.assertEqual(meta["batch_id"], batch.name)
        self.assertEqual(meta["page_markers_removed"], 2)
        self.assertEqual(meta["experiment"], "B1_extractor_only")
        self.assertIn("=== PAGE 1 ===", (run / "input.txt").read_text())
        self.assertNotIn("=== PAGE", (run / "model_input.txt").read_text())
        self.assertEqual(meta["scoring"]["status"], "scored")
        plan = json.loads((batch / "plan.json").read_text())
        self.assertEqual(plan["fingerprint"]["prompt_template_sha256"], "p1")

    def test_resume_skips_done_and_retries_errors(self):
        fake = FakeExtractor(fail_on={2})
        extractor = fake.bundle()
        batch = rb.create_batch(self.dataset, ["B1"], 2, extractor, None)
        first = rb.execute(batch, self.dataset, extractor, None, log=lambda _: None)
        self.assertEqual((first["success"], first["extraction_failure"]), (1, 1))
        again = rb.execute(batch, self.dataset, extractor, None, log=lambda _: None)
        self.assertEqual(again["skipped_done"], 2)
        self.assertEqual(len(fake.calls), 2)
        retried = rb.execute(batch, self.dataset, extractor, None, retry_failures=True,
                             log=lambda _: None)
        self.assertEqual((retried["skipped_done"], retried["success"]), (1, 1))
        statuses = [r["status"] for r in self.status(batch)]
        self.assertEqual(statuses, ["success", "extraction_failure", "success"])

    def test_runner_error_is_recorded_and_retried(self):
        fake = FakeExtractor()
        extractor = fake.bundle()
        batch = rb.create_batch(self.dataset, ["B1"], 1, extractor, None)
        broken = rx.Extractor(**{**extractor.__dict__, "known_types": frozenset()})
        counts = rb.execute(batch, self.dataset, broken, None, log=lambda _: None)
        self.assertEqual(counts["error"], 1)
        self.assertIn("Unknown document type", self.status(batch)[0]["error"])
        counts = rb.execute(batch, self.dataset, extractor, None, log=lambda _: None)
        self.assertEqual(counts["success"], 1)

    def test_resume_refuses_changed_prompt(self):
        batch = rb.create_batch(self.dataset, ["B1"], 1, FakeExtractor().bundle("p1"), None)
        with self.assertRaisesRegex(RuntimeError, "prompt_template_sha256"):
            rb.execute(batch, self.dataset, FakeExtractor().bundle("p2"), None,
                       log=lambda _: None)
        self.assertEqual(self.status(batch), [])

    def test_resume_refuses_changed_input(self):
        extractor = FakeExtractor().bundle()
        batch = rb.create_batch(self.dataset, ["B1"], 1, extractor, None)
        (self.dataset / "b1_text" / "DOC1.txt").write_text("changed", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "Input changed"):
            rb.execute(batch, self.dataset, extractor, None, log=lambda _: None)

    def test_b2_uses_one_cached_prediction_and_scores_mismatch(self):
        fake, classifier = FakeExtractor(), FakeClassifier("type-b")
        extractor = fake.bundle()
        batch = rb.create_batch(self.dataset, ["B1", "B2"], 2, extractor,
                                classifier.bundle())
        counts = rb.execute(batch, self.dataset, extractor, classifier.bundle(),
                            log=lambda _: None)
        self.assertEqual(counts["success"], 4)
        self.assertEqual(len(classifier.calls), 1)
        self.assertNotIn("=== PAGE", classifier.calls[0])
        b2 = [r for r in self.status(batch) if r["experiment"] == "B2"]
        self.assertEqual({r["document_type"] for r in b2}, {"type-b"})
        meta = json.loads((self.dataset / b2[0]["run_dir"] / "run.json").read_text())
        self.assertEqual(meta["document_type_source"], "classifier_prediction")
        self.assertEqual(meta["scoring"]["status"], "scored")  # mismatch is the point of B2
        self.assertIn("extractor_b2", b2[0]["run_dir"])
        b1 = [r for r in self.status(batch) if r["experiment"] == "B1"]
        self.assertEqual({r["document_type"] for r in b1}, {"type-a"})

    def test_b2_requires_classifier(self):
        with self.assertRaises(ValueError):
            rb.create_batch(self.dataset, ["B2"], 1, FakeExtractor().bundle(), None)

    def test_bocr_uses_raw_ocr_and_verified_type(self):
        fake = FakeExtractor()
        batch = rb.create_batch(self.dataset, ["B-OCR"], 1, fake.bundle(), None)
        rb.execute(batch, self.dataset, fake.bundle(), None, log=lambda _: None)
        self.assertEqual({c["document_text"] for c in fake.calls}, {"raw ocr"})
        self.assertEqual({c["bescheid_type"] for c in fake.calls}, {"type-a"})
        self.assertTrue(all("extractor_bocr" in r["run_dir"] for r in self.status(batch)))

    def test_bocr_input_folder_option(self):
        alt = self.dataset / "runs" / "ocr" / "document_text"
        alt.mkdir(parents=True)
        (alt / "DOC1.txt").write_text("fresh ocr", encoding="utf-8")
        fake = FakeExtractor()
        batch = rb.create_batch(self.dataset, ["B-OCR"], 1, fake.bundle(), None,
                                folders={"B-OCR": "runs/ocr/document_text"})
        plan = json.loads((batch / "plan.json").read_text())
        self.assertEqual(plan["input_folders"], {"B-OCR": "runs/ocr/document_text"})
        self.assertEqual([d["document_id"] for d in plan["documents"]], ["DOC1"])
        rb.execute(batch, self.dataset, fake.bundle(), None, log=lambda _: None)
        self.assertEqual({c["document_text"] for c in fake.calls}, {"fresh ocr"})

    def test_bocr_pred_runs_only_listed_slots_with_their_type(self):
        fake = FakeExtractor()
        slots = {"DOC1:2": {"type": "type-b", "source_batch": "cls"}}
        batch = rb.create_batch(self.dataset, ["B-OCR-PRED"], 3, fake.bundle(), None,
                                slot_types=slots)
        counts = rb.execute(batch, self.dataset, fake.bundle(), None, log=lambda _: None)
        self.assertEqual(counts["success"], 1)
        row = self.status(batch)[0]
        self.assertEqual((row["document_id"], row["repetition"], row["document_type"]),
                         ("DOC1", "2", "type-b"))
        self.assertIn("extractor_bocr_pred", row["run_dir"])
        meta = json.loads((self.dataset / row["run_dir"] / "run.json").read_text())
        self.assertEqual(meta["document_type_source"], "classifier_prediction")
        self.assertEqual(meta["classifier_prediction"]["source_batch"], "cls")


if __name__ == "__main__":
    unittest.main()
