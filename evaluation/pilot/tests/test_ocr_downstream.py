"""Offline tests for the OCR downstream analysis helpers (#518)."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ocr_downstream_analysis as oda


def row(doc="D1", field="topic", status="unreviewed", actual="Wert", rep="1"):
    return {"document_id": doc, "field": field, "status": status, "repetition": rep,
            "actual": json.dumps(actual), "expected_scored": json.dumps("Ref"), "group": "supported"}


class TestFinalize(unittest.TestCase):
    def setUp(self):
        key = oda.v2a.value_key(row())
        self.record = {key: {"final_assessment": "correct", "rationale": "Plain match.",
                             "queue_row": "7"}}
        self.ctx = {key: {"final_assessment": "correct", "queue_row": "8",
                          "rationale": "Equals the input-supported reference."}}
        self.untrunc = {"D1": {"prepared_truncated": False, "ocr_truncated": False}}
        self.trunc = {"D1": {"prepared_truncated": True, "ocr_truncated": False}}

    def test_reuse_identical_value(self):
        out, pending = oda.finalize([row()], self.record, self.trunc, {})
        self.assertEqual((out[0]["status"], out[0]["decision_basis"]),
                         ("correct", "reused_approved_assessment"))
        self.assertEqual(pending, [])

    def test_context_dependent_only_reused_when_context_same(self):
        out, pending = oda.finalize([row()], self.ctx, self.trunc, {})
        self.assertEqual(out[0]["status"], "pending")
        self.assertEqual(pending[0]["reason"], "context_dependent_assessment")
        out, _ = oda.finalize([row()], self.ctx, self.untrunc, {})
        self.assertEqual(out[0]["status"], "correct")

    def test_new_value_pending_and_proposal_and_automatic_kept(self):
        out, pending = oda.finalize([row(actual="Neu", rep="1"), row(actual="Neu", rep="2"),
                                     row(status="missing")], self.record, self.trunc, {})
        self.assertEqual([o["status"] for o in out], ["pending", "pending", "missing"])
        self.assertEqual((len(pending), pending[0]["repetitions"]), (1, "1 2"))
        vk = json.dumps(list(oda.v2a.value_key(row(actual="Neu"))), ensure_ascii=False)
        props = {vk: {"assessment": "partial", "justification": "x"}}
        out, pending = oda.finalize([row(actual="Neu")], self.record, self.trunc, props)
        self.assertEqual((out[0]["status"], pending[0]["approval_status"]),
                         ("partial", "pending"))

    def test_compare_slot(self):
        self.assertEqual(oda.compare_slot("correct", "partial"), "worse_on_ocr")
        self.assertEqual(oda.compare_slot("missing", "correct"), "better_on_ocr")
        self.assertEqual(oda.compare_slot("missing", "incorrect"), "different_error")
        self.assertTrue(oda.compare_slot("correct", "pending").startswith("not_comparable"))


if __name__ == "__main__":
    unittest.main()
