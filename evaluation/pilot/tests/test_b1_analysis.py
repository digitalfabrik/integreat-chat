"""B1 analysis helpers: exclusions mirror compare.py, diagnostics never touch references."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import b1_analysis as ba

REF = {
    "document_id": "DOC", "classification": {"type": "t"},
    "extracted_data": {"consequences": ["a", "b", "c"], "deadline_detected": True,
                       "deadline_date": None, "deadline_text": "umgehend",
                       "required_action": "x; y", "appointment": None},
    "scoring_exclusions": {"not_evaluated": {"appointment": "page missing"},
                           "extractor_only": {"consequences": {"items": [2]}}},
}


class ExclusionTests(unittest.TestCase):
    def test_matches_compare_rules(self):
        fields, excluded = ba.apply_exclusions(REF)
        self.assertNotIn("appointment", fields)
        self.assertEqual(fields["consequences"], ["a", "b"])
        self.assertEqual(excluded, {"appointment": "field", "consequences": [2]})


class LeafletDiagnosticTests(unittest.TestCase):
    def test_copy_only_and_index_remap(self):
        with mock.patch.object(ba, "reference", return_value=REF):
            ref, changes, removed = ba.without_leaflet("DOC", [
                {"field": "consequences", "items": [0]},
                {"field": "deadline_text", "items": None},
                {"field": "required_action", "items": None, "scalar_part": "y"}])
        self.assertEqual(ref["extracted_data"]["consequences"], ["b", "c"])
        self.assertEqual(ref["scoring_exclusions"]["extractor_only"]["consequences"]["items"], [1])
        self.assertEqual(removed, {"consequences": ["a"]})
        for field in ("deadline_text", "deadline_detected", "deadline_date", "required_action"):
            self.assertIn(field, ref["scoring_exclusions"]["not_evaluated"])
        self.assertEqual(len(changes), 4)
        # The approved reference object itself is unchanged.
        self.assertEqual(REF["extracted_data"]["consequences"], ["a", "b", "c"])
        self.assertEqual(REF["scoring_exclusions"]["not_evaluated"], {"appointment": "page missing"})

    def test_leaflet_items_in_response_are_not_penalised(self):
        response = {"extracted_data": {"consequences": ["a ", "b", "z"]}}
        out = ba.strip_leaflet_items(response, {"consequences": ["a"]})
        self.assertEqual(out["extracted_data"]["consequences"], ["b", "z"])
        self.assertEqual(response["extracted_data"]["consequences"], ["a ", "b", "z"])


    def test_paraphrased_leaflet_items_dropped_via_review_pairs(self):
        response = {"extracted_data": {"consequences": ["paraphrase of a", "b"]}}
        out = ba.strip_leaflet_items(response, {"consequences": ["a"]}, {"consequences": {0}})
        self.assertEqual(out["extracted_data"]["consequences"], ["b"])


class SummaryTests(unittest.TestCase):
    def test_coverage_excludes_unreviewed_from_checked(self):
        rows = [{"status": s, "excluded_items": ""} for s in
                ("correct", "correct", "partial", "unreviewed", "excluded")]
        out = ba.summarize(rows)
        self.assertEqual(out["checked"], 3)
        self.assertEqual(out["coverage_of_scored"], "3/4")
        self.assertEqual(out["accuracy_on_checked"], round(2 / 3, 4))


if __name__ == "__main__":
    unittest.main()
