"""Staging annotations as review drafts: exclusions transfer, nothing is approved."""
import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import stage_review_drafts as srd


class StageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("reports", "expected", "expected_drafts", "independent_annotations"):
            (self.root / name).mkdir()
        with (self.root / "reports/review_queue.csv").open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["document_id", "filename", "expected_type", "review_status",
                        "approved_for_evaluation"])
            w.writerow(["DOC", "DOC.pdf", "t", "pending", "false"])
            w.writerow(["OLD", "OLD.pdf", "t", "approved", "true"])
        (self.root / "expected_drafts/DOC.json").write_text('{"model": "draft"}')
        fields = {f: None for f in srd.FIELDS}
        fields["consequences"] = ["a", "b"]
        self.annotation = {
            "document_id": "DOC", "classification": {"type": "t"}, "extracted_data": fields,
            "annotation_notes": {
                "field_status": {"appointment": "undeterminable"},
                "scoring_exclusions_proposed": {
                    "not_evaluated": {"appointment": "page missing"},
                    "extractor_only": {"consequences": {"items": [1], "reason": "cut"}}}}}
        self.write_annotation()

    def write_annotation(self):
        (self.root / "independent_annotations/DOC.json").write_text(json.dumps(self.annotation))

    def test_dry_run_changes_nothing(self):
        self.assertEqual(srd.stage(self.root, ["DOC"], write=False), 0)
        self.assertEqual((self.root / "expected_drafts/DOC.json").read_text(), '{"model": "draft"}')

    def test_write_archives_model_draft_and_transfers_exclusions(self):
        self.assertEqual(srd.stage(self.root, ["DOC"], write=True), 0)
        draft = json.loads((self.root / "expected_drafts/DOC.json").read_text())
        self.assertEqual(draft["scoring_exclusions"]["extractor_only"]["consequences"]["items"], [1])
        self.assertEqual(draft["filename"], "DOC.pdf")
        self.assertEqual(
            (self.root / "expected_drafts_history/DOC.model_draft.json").read_text(),
            '{"model": "draft"}')
        self.assertEqual(list((self.root / "expected").iterdir()), [])
        with (self.root / "reports/review_queue.csv").open() as f:
            self.assertEqual(next(csv.DictReader(f))["review_status"], "pending")

    def test_refuses_type_mismatch_and_bad_exclusions(self):
        self.annotation["classification"]["type"] = "other"
        self.annotation["annotation_notes"]["scoring_exclusions_proposed"]["extractor_only"] = {
            "consequences": {"items": [5]}}
        self.write_annotation()
        self.assertEqual(srd.stage(self.root, ["DOC"], write=True), 1)
        self.assertEqual((self.root / "expected_drafts/DOC.json").read_text(), '{"model": "draft"}')

    def test_skips_approved_documents(self):
        self.assertEqual(srd.stage(self.root, ["OLD"], write=True), 0)
        self.assertFalse((self.root / "expected_drafts/OLD.json").exists())


if __name__ == "__main__":
    unittest.main()
