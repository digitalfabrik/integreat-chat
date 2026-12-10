"""Offline tests for the consolidated annotation review table."""
import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import build_review_table as brt


class ReviewTableTests(unittest.TestCase):
    def test_rows_per_field_with_uncertainty_and_no_model_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            dataset = Path(tmp)
            (dataset / "reports").mkdir()
            (dataset / "independent_annotations").mkdir()
            (dataset / "responses").mkdir()
            (dataset / "responses" / "DOC.json").write_text('{"MODEL": "OUTPUT-7f3a"}')
            with (dataset / "reports" / "review_queue.csv").open("w", newline="") as stream:
                csv.writer(stream).writerows([["document_id", "review_status"],
                                              ["DOC", "pending"]])
            fields = {f: None for f in brt.FIELDS}
            fields.update(consequences=["A.", "B."], deadline_detected=False)
            (dataset / "independent_annotations" / "DOC.json").write_text(json.dumps({
                "document_id": "DOC", "classification": {"type": "type-a"},
                "extracted_data": fields,
                "annotation_notes": {
                    "sources": {"consequences": "p.1"},
                    "field_status": {"appointment": "undeterminable"},
                    "uncertain_fields": {"appointment": "page 2 missing"},
                    "classification_check": {"agrees_with_document": "uncertain"}}}))
            rows = brt.build(dataset)
        self.assertEqual(len(rows), 11)
        by_field = {r["field"]: r for r in rows}
        self.assertEqual(by_field["consequences"]["proposed_value"], "A. | B.")
        self.assertEqual(by_field["deadline_detected"]["proposed_value"], "false")
        self.assertEqual(by_field["appointment"]["uncertain"], "yes")
        self.assertEqual(by_field["appointment"]["field_status"], "undeterminable")
        self.assertEqual(by_field["(document)"]["uncertain"], "yes")
        self.assertEqual(by_field["topic"]["review_status"], "pending")
        self.assertNotIn("OUTPUT-7f3a", json.dumps(rows))


class ReviewOrderTests(unittest.TestCase):
    def test_documents_without_unresolved_fields_come_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            dataset = Path(tmp)
            (dataset / "reports").mkdir()
            (dataset / "independent_annotations").mkdir()
            with (dataset / "reports" / "review_queue.csv").open("w", newline="") as stream:
                csv.writer(stream).writerows([["document_id", "review_status"],
                                              ["A1", "pending"], ["B2", "pending"]])
            fields = {f: None for f in brt.FIELDS}
            notes = {"A1": {"uncertain_fields": {"legal_procedure": "composition?"},
                            "field_status": {}},
                     "B2": {"uncertain_fields": {"appointment": "page missing"},
                            "field_status": {"appointment": "undeterminable"}}}
            for doc, note in notes.items():
                (dataset / "independent_annotations" / f"{doc}.json").write_text(json.dumps({
                    "document_id": doc, "classification": {"type": "t"},
                    "extracted_data": fields, "annotation_notes": note}))
            rows = brt.build(dataset)
        self.assertEqual([r["document_id"] for r in rows[:1]], ["B2"])
        self.assertEqual(rows[0]["unresolved_in_document"], 0)
        groups = {(r["document_id"], r["field"]): r["issue_group"] for r in rows}
        self.assertTrue(groups[("B2", "appointment")].startswith("undeterminable"))
        self.assertEqual(groups[("A1", "legal_procedure")], "legal_procedure composition")


if __name__ == "__main__":
    unittest.main()
