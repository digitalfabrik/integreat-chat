"""Offline tests for the classifier baseline runner and analysis (#518).

The production classifier is replaced by a scripted fake; no model is called.
"""
import asyncio
import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import classifier_baseline_analysis as cba
import run_classifier_batch as rcb

ALLOWED = frozenset({"type-a", "type-b", "unsupported"})


def safe_json(content):
    try:
        value = json.loads(content)
    except (json.JSONDecodeError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


class FakeClassifier:
    """Mimics classify_bescheid plus the chat_prompt trace.

    Script entries: ("ok", content) | ("llm_error",) | ("raise",)
    """

    def __init__(self, script):
        self.script = list(script)
        self.trace = []
        self.calls = 0

    async def classify(self, text):
        self.calls += 1
        step = self.script.pop(0)
        request = {"model": "mock", "messages": [{"role": "user", "content": f"P {text} P"}]}
        if step[0] == "llm_error":
            self.trace.append({"request": request, "error": {"type": "LlmClientError",
                                                             "message": "HTTP 502"}})
            return {"type": "unsupported", "confidence": 0.0, "reason": "server error"}
        if step[0] == "raise":
            self.trace.append({"request": request, "error": {"type": "ClientConnectorError",
                                                             "message": "DNS"}})
            raise OSError("DNS")
        content = step[1]
        self.trace.append({"request": request,
                           "response": {"choices": [{"message": {"content": content}}]}})
        parsed = safe_json(content)
        raw_type = (parsed.get("type") or "").strip()
        return {"type": raw_type if raw_type in ALLOWED else "unsupported",
                "confidence": parsed.get("confidence", 0.0), "reason": ""}

    def take(self):
        out, self.trace = self.trace, []
        return out

    def bundle(self, fingerprint="f1"):
        return rcb.Classifier(
            classify=self.classify, prepare_text=lambda t: " ".join(t.split())[:50],
            parse_content=safe_json, max_chars=50, allowed_types=ALLOWED,
            fingerprint={"prompt_template_sha256": fingerprint},
            config_files={"prompt_template.txt": "P {0} P"}, take_trace=self.take)


def ok(t, c=0.9):
    return ("ok", json.dumps({"type": t, "confidence": c}))


def make_dataset(root: Path, docs: dict[str, str]) -> Path:
    for folder in ("expected", "b1_text", "reports"):
        (root / folder).mkdir(parents=True)
    with (root / "reports" / "review_queue.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["document_id", "filename", "expected_type", "review_status",
                    "approved_for_evaluation"])
        for doc_id, doc_type in docs.items():
            w.writerow([doc_id, f"{doc_id}.pdf", doc_type, "approved", "true"])
    for doc_id, doc_type in docs.items():
        (root / "expected" / f"{doc_id}.json").write_text(json.dumps(
            {"document_id": doc_id, "filename": f"{doc_id}.pdf",
             "classification": {"type": doc_type}}), encoding="utf-8")
        body = "x " * (40 if doc_id == "D2" else 5)
        (root / "b1_text" / f"{doc_id}.txt").write_text(
            f"=== PAGE 1 ===\n{doc_id} {body}", encoding="utf-8")
    return root


class TestCategorize(unittest.TestCase):
    def cat(self, trace, final, raised=None):
        return rcb.categorize(trace, final, raised, ALLOWED, safe_json)

    def resp(self, content):
        return [{"request": {}, "response": {"choices": [{"message": {"content": content}}]}}]

    def test_genuine_unsupported_is_a_prediction(self):
        r = self.cat(self.resp('{"type": "unsupported", "confidence": 0.8}'),
                     {"type": "unsupported"})
        self.assertEqual((r["outcome"], r["raw_type"]), ("prediction", "unsupported"))
        self.assertEqual(r["production_path"], "returned_unchanged")

    def test_type_outside_allowlist_is_invalid_and_replaced(self):
        r = self.cat(self.resp('{"type": "dublin", "confidence": 0.8}'),
                     {"type": "unsupported"})
        self.assertEqual((r["outcome"], r["invalid_reason"]), ("invalid_output",
                                                               "type_not_allowed"))
        self.assertEqual(r["production_path"], "replaced_with_unsupported")

    def test_unparseable_and_missing_type(self):
        self.assertEqual(self.cat(self.resp("no json"), {"type": "unsupported"})
                         ["invalid_reason"], "unparseable_json")
        self.assertEqual(self.cat(self.resp('{"confidence": 1}'), {"type": "unsupported"})
                         ["invalid_reason"], "missing_type")

    def test_regex_salvage_is_still_invalid(self):
        r = self.cat(self.resp('type: "type-a"'), {"type": "type-a"})
        self.assertEqual((r["outcome"], r["production_path"]),
                         ("invalid_output", "salvaged_by_regex"))

    def test_technical_failures(self):
        err = [{"request": {}, "error": {"type": "LlmClientError"}}]
        r = self.cat(err, {"type": "unsupported"})
        self.assertEqual((r["outcome"], r["production_path"]),
                         ("technical_failure", "classify_bescheid_llm_error_fallback"))
        r = self.cat(err, None, {"type": "OSError"})
        self.assertEqual(r["production_path"], "view_exception_handler")
        self.assertEqual(self.cat([], None, {"type": "OSError"})["outcome"],
                         "technical_failure")

    def test_reply_that_crashes_production_is_invalid_not_technical(self):
        r = self.cat([{"request": {}, "response": {"choices": [{"message": {}}]}}],
                     None, {"type": "TypeError"})
        self.assertEqual((r["outcome"], r["invalid_reason"]),
                         ("invalid_output", "reply_not_processable"))


class TestRunner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dataset = make_dataset(Path(self.tmp.name) / "ds", {
            "D1": "type-a", "D2": "type-b", "D3": "unsupported", "D4": "type-a"})

    def tearDown(self):
        self.tmp.cleanup()

    def test_plan_excludes_truncates_and_records_inputs(self):
        fake = FakeClassifier([])
        batch = rcb.create_batch(self.dataset, fake.bundle(), 3,
                                 {"D4": "undecided"}, batch_id="b")
        plan = json.loads((batch / "plan.json").read_text())
        self.assertEqual([d["document_id"] for d in plan["documents"]], ["D1", "D2", "D3"])
        self.assertEqual(plan["planned_requests"], 9)
        self.assertEqual(plan["skipped"], [{"document_id": "D4", "reason": "undecided"}])
        d2 = plan["documents"][1]
        self.assertTrue(d2["truncated"])
        self.assertEqual(d2["page_markers_removed"], 1)
        self.assertEqual(plan["documents"][2]["group"], "unsupported")
        self.assertEqual((batch / "inputs" / "D1.txt").read_text(), "D1 x x x x x")
        self.assertTrue((batch / "config" / "prompt_template.txt").is_file())

    def test_execute_retry_policy_and_analysis(self):
        script = [ok("type-a"), ok("type-a"), ("llm_error",),            # D1
                  ok("type-a", 0.6), ok("type-b"), ("ok", '{"type": "x"}'),  # D2
                  ok("unsupported"), ("raise",), ok("unsupported")]       # D3
        fake = FakeClassifier(script)
        bundle = fake.bundle()
        batch = rcb.create_batch(self.dataset, bundle, 3, {"D4": "undecided"}, batch_id="b")
        counts = asyncio.run(rcb.execute(batch, self.dataset, bundle))
        self.assertEqual(counts["requests"], 9)
        # Without --retry-technical nothing is re-run; invalid outputs are never re-run.
        counts = asyncio.run(rcb.execute(batch, self.dataset, bundle))
        self.assertEqual(counts["requests"], 0)
        self.assertEqual(counts["skipped_failed_no_retry"], 2)
        fake.script = [ok("type-a"), ("llm_error",)]
        counts = asyncio.run(rcb.execute(batch, self.dataset, bundle, retry_technical=True))
        self.assertEqual(counts["requests"], 2)
        # A second retry is refused (max 2 attempts per slot).
        counts = asyncio.run(rcb.execute(batch, self.dataset, bundle, retry_technical=True))
        self.assertEqual((counts["requests"], counts["skipped_failed_max"]), (0, 1))
        self.assertEqual(fake.calls, 11)

        status = rcb.read_status(batch)
        self.assertEqual(len(status), 11)
        self.assertTrue((batch / "attempts" / "D1_r3_a2" / "request.json").is_file())

        out = Path(self.tmp.name) / "out"
        m = cba.analyse(self.dataset, "b", out)
        ex = m["execution"]
        self.assertEqual((ex["actual_model_requests"], ex["retries"]), (11, 2))
        self.assertEqual((ex["slots_evaluated"], ex["slots_unresolved_technical"]), (8, 1))
        self.assertEqual(ex["invalid_output_slots"], 1)
        raw, eff = m["raw"], m["effective"]
        # D1: a,a,a ; D2: a,b,<invalid> ; D3: unsupported, (tech), unsupported
        self.assertEqual((raw["correct"], raw["slots_evaluated"]), (6, 8))
        self.assertEqual(eff["correct"], 6)
        labels = {r["label"]: r for r in raw["per_label"]}
        self.assertNotIn(cba.INVALID, labels)
        self.assertEqual((labels["type-a"]["tp"], labels["type-a"]["fp"]), (3, 1))
        self.assertEqual((labels["type-b"]["tp"], labels["type-b"]["fn"]), (1, 2))
        eff_labels = {r["label"]: r for r in eff["per_label"]}
        self.assertEqual(eff_labels["unsupported"]["fp"], 1)
        self.assertEqual(eff["detection_unsupported"]["fp"], 1)
        self.assertEqual(raw["detection_unsupported"]["fp"], 0)
        self.assertEqual(raw["majority_vote_correct"], 2)  # D1, D3; D2 has no majority
        self.assertEqual(raw["documents_without_majority"], 1)
        self.assertEqual(raw["stable_documents"], 1)  # D3 has only 2 evaluated slots
        self.assertEqual(raw["supported"]["slots_evaluated"], 6)
        self.assertEqual(raw["unsupported"]["correct"], 2)
        confusion = (out / "confusion_raw.csv").read_text()
        self.assertIn(cba.INVALID, confusion)

    def test_input_folder_option(self):
        alt = self.dataset / "runs" / "ocr" / "document_text"
        alt.mkdir(parents=True)
        for doc_id in ("D1", "D2"):
            (alt / f"{doc_id}.txt").write_text(f"ocr {doc_id}", encoding="utf-8")
        fake = FakeClassifier([])
        batch = rcb.create_batch(self.dataset, fake.bundle(), 2, {"D4": "undecided"},
                                 batch_id="ocr", input_folder="runs/ocr/document_text",
                                 purpose="OCR")
        plan = json.loads((batch / "plan.json").read_text())
        self.assertEqual(plan["input_folder"], "runs/ocr/document_text")
        self.assertEqual(plan["purpose"], "OCR")
        self.assertEqual([d["document_id"] for d in plan["documents"]], ["D1", "D2"])
        self.assertIn({"document_id": "D3", "reason": "missing input D3.txt"}, plan["skipped"])
        self.assertEqual(plan["documents"][0]["input_path"], "runs/ocr/document_text/D1.txt")
        self.assertEqual((batch / "inputs" / "D1.txt").read_text(), "ocr D1")
        self.assertEqual(len(plan["input_manifest_sha256"]), 64)

    def test_resume_refuses_changed_configuration(self):
        fake = FakeClassifier([])
        batch = rcb.create_batch(self.dataset, fake.bundle("f1"), 1, {}, batch_id="b")
        plan = json.loads((batch / "plan.json").read_text())
        with self.assertRaises(ValueError):
            rcb.check_resumable(batch, plan, self.dataset, fake.bundle("f2"))
        rcb.check_resumable(batch, plan, self.dataset, fake.bundle("f1"))


class TestMetrics(unittest.TestCase):
    def test_macro_counts_predicted_only_labels(self):
        rows = cba.per_label([("a", "a"), ("a", "c"), ("b", "b")])
        by = {r["label"]: r for r in rows}
        self.assertTrue(by["c"]["predicted_only"])
        self.assertEqual(by["c"]["precision"], 0.0)
        self.assertIsNone(by["c"]["recall"])
        m = cba.macro(rows)
        self.assertEqual(m["labels"], 3)
        self.assertAlmostEqual(m["precision"], round((1 + 1 + 0) / 3, 4))
        self.assertAlmostEqual(m["recall"], round((0.5 + 1 + 0) / 3, 4))


if __name__ == "__main__":
    unittest.main()
