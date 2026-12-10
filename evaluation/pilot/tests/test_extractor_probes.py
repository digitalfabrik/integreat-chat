"""Probe file and checker for the Extractor regression probes (no model calls)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import run_extractor as rx
import run_extractor_probes as rp


class CheckTests(unittest.TestCase):
    def test_operations(self):
        data = {"appointment": "12.03.2027 um 09:30 Uhr", "deadline_date": None,
                "deadline_detected": True, "requested_documents": ["Meldebescheinigung"],
                "consequences": [("Antrag gilt als zurückgenommen, wenn Sie nicht erscheinen; "
                                 "Ausnahme bei Nachweis")],
                "legal_procedure": "Anhörung; mögliches Dublin-Verfahren"}
        cases = [
            ({"field": "appointment", "op": "contains", "value": "12.03.2027"}, True),
            ({"field": "deadline_date", "op": "is_null"}, True),
            ({"field": "deadline_detected", "op": "is_true"}, True),
            ({"field": "requested_documents", "op": "no_item_contains", "value": "heirat"}, True),
            ({"field": "requested_documents", "op": "any_item_contains", "value": "heirat"}, False),
            ({"field": "consequences", "op": "any_item_contains_all",
              "value": ["zurückgenommen", "nachweis"]}, True),
            ({"field": "legal_procedure", "op": "term_only_qualified",
              "value": {"term": "Dublin", "qualifiers": ["möglich"]}}, True),
            ({"field": "legal_procedure", "op": "term_only_qualified",
              "value": {"term": "Dublin", "qualifiers": ["geprüft"]}}, False),
        ]
        for rule, expected in cases:
            with self.subTest(rule=rule):
                self.assertIs(rp.check(data, rule), expected)

    def test_unknown_operation_rejected(self):
        with self.assertRaises(ValueError):
            rp.check({}, {"field": "x", "op": "bogus"})


class ProbeFileTests(unittest.TestCase):
    def test_probe_file_is_valid_and_covers_required_cases(self):
        probes = rp.load_probes()
        ids = {p["id"] for p in probes}
        for required in ("appointment_without_deadline", "deadline_coincides_with_appointment",
                         "immediate_action", "completed_hearing",
                         "completed_hearing_with_continuing_obligation",
                         "completed_hearing_with_future_appointment",
                         "checkbox_selected_and_unselected", "condition_and_exception",
                         "procedure_and_remedy", "hypothetical_procedure",
                         "operative_consequences_complete", "nothing_to_extract",
                         "unconditional_consequence_unchanged"):
            self.assertIn(required, ids)
        self.assertNotIn("{", json.dumps([p["text"] for p in probes]))

    def test_base_probe_file_is_unchanged_and_additions_are_separate(self):
        base = rp.load_probes()
        self.assertEqual(len(base), 15)
        self.assertEqual(rx.sha256(rp.PROBES.read_text(encoding="utf-8"))[:12], "c7f8cee9d230")
        extra = rp.PROBES.parent / "extractor_probes_v2_2_additions.json"
        probes = rp.load_probes(extra_files=(extra,))
        self.assertEqual([p["id"] for p in probes[:15]], [p["id"] for p in base])
        self.assertEqual({p["id"] for p in probes[15:]},
                         {"optional_right_event_deadline",
                          "appointment_with_immediate_notification"})
        for probe in probes[15:]:
            for rule in probe["checks"]:
                self.assertIn(rule["op"], rp.OPS)

    def test_duplicate_ids_across_files_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            dup = Path(tmp) / "dup.json"
            dup.write_text(json.dumps({"probes": [rp.load_probes()[0]]}), encoding="utf-8")
            with self.assertRaises(ValueError):
                rp.load_probes(extra_files=(dup,))

    def test_run_records_results_without_real_model(self):
        async def fake_extract(document_text, bescheid_type, model):
            return {"appointment": None, "deadline_detected": False, "deadline_date": None,
                    "requested_documents": [], "consequences": [], "legal_procedure": None}

        known = frozenset(p["type"] for p in rp.load_probes())
        extractor = rx.Extractor(extract=fake_extract, prepare_text=lambda t: t,
                                 max_chars=20000, model="fake", known_types=known,
                                 fingerprint={"prompt_template_sha256": "x"})
        with tempfile.TemporaryDirectory() as tmp:
            out = rp.run(extractor, 1, Path(tmp), log=lambda *_: None)
            data = json.loads((out / "results.json").read_text())
        self.assertEqual(data["model"], "fake")
        by_id = {r["probe"]: r for r in data["results"]}
        self.assertTrue(by_id["nothing_to_extract"]["passed"])
        self.assertFalse(by_id["appointment_without_deadline"]["passed"])


if __name__ == "__main__":
    unittest.main()
