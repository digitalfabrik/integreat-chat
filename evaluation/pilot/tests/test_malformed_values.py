"""Malformed-value detector of the v2.1 focused analysis (no model calls)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import extractor_v2_1_focused_analysis as fa


class MalformedTests(unittest.TestCase):
    def test_detects_json_structure_in_text(self):
        for value, reason in [
            (", [alle erforderlichen Angaben]", "leading_json_fragment"),
            (",", "leading_json_fragment"),
            (":{", "leading_json_fragment"),
            ('["Anhörung am 12.03.2027", "unverzüglich"]', "json_encoded_list"),
            ('{"date": "2027-03-12", "time": null}', "json_encoded_dict"),
        ]:
            with self.subTest(value=value):
                self.assertEqual(fa.malformed(value), reason)

    def test_accepts_readable_text_and_placeholders(self):
        for value in ("Asylverfahren; Klage", "24.02.2021 um 10:30 Uhr",
                      "[REDACTED]", "[UNREADABLE] Augsburg", "2021-02-15",
                      "erneuten Asylantrag (Folgeantrag)"):
            with self.subTest(value=value):
                self.assertEqual(fa.malformed(value), "")

    def test_scans_scalar_and_list_fields(self):
        found = fa.malformed_values({
            "required_action": ",", "appointment": "12.03.2027",
            "consequences": ["ok", '["a"]'], "deadline_detected": True})
        self.assertEqual([(m["field"], m["reason"]) for m in found],
                         [("required_action", "leading_json_fragment"),
                          ("consequences", "json_encoded_list")])


if __name__ == "__main__":
    unittest.main()
