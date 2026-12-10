"""Offline tests for the OCR quality analysis (#518)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_ocr_batch import FakeBackend, make_dataset

import ocr_quality_analysis as oqa
import run_ocr_batch as rob


def slow_lev(a, b):
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


class TestEditDistance(unittest.TestCase):
    def test_matches_reference_implementation(self):
        import random

        rnd = random.Random(1)
        for _ in range(200):
            a = "".join(rnd.choice("abcä ") for _ in range(rnd.randint(0, 12)))
            b = "".join(rnd.choice("abcä ") for _ in range(rnd.randint(0, 12)))
            self.assertEqual(oqa.levenshtein(a, b)[0], slow_lev(a, b), (a, b))

    def test_gap_makes_insertions_free(self):
        ref, gaps = oqa.reference_string("Datum [REDACTED] Uhr")
        self.assertEqual(gaps, 1)
        chars, free = oqa.strip_gaps(ref)
        self.assertEqual(chars, "DatumUhr")
        self.assertEqual(oqa.levenshtein(chars, "Datum 01.02.2020 Uhr", free)[0], 0)
        self.assertEqual(oqa.levenshtein(chars, "DatumUhr", free)[0], 0)
        # Without the gap the inserted text costs.
        self.assertGreater(oqa.levenshtein("DatumUhr", "Datum 01.02.2020 Uhr")[0], 0)

    def test_gap_inside_word(self):
        r = oqa.error_rate("Geschäftszeiche[REDACTED] KVB", "Geschäftszeichen 12345-678 KVB",
                           lower=False)
        self.assertEqual(r["char_edits"], 0)
        self.assertEqual(r["word_edits"], 0)

    def test_semi_global_search(self):
        sim, end = oqa.find("24.02.2021", "Termin am 24.O2.2021 um")
        self.assertEqual(sim, 0.9)
        self.assertEqual(end, len("Termin am 24.O2.2021"))
        self.assertEqual(oqa.find("abc", "xxabcxx"), (1.0, 5))


class TestPageMetrics(unittest.TestCase):
    def test_perfect_page_and_checkbox_gap(self):
        ref = "Kopf\n[x] Option eins gewählt\n[ ] Option zwei\nEnde"
        m = oqa.page_metrics(ref, "Kopf\nX Option eins gewählt\nOption zwei\nEnde")
        self.assertEqual((m["cer"], m["wer"]), (0.0, 0.0))
        self.assertEqual(m["token_recall"], 1.0)

    def test_missing_duplicated_and_order(self):
        lines = [f"Zeile nummer {w} mit genug text" for w in
                 ("eins", "zwei", "drei", "vier", "fünf", "sechs")]
        ref = "\n".join(lines)
        swapped = "\n".join(lines[3:] + lines[:3])
        m = oqa.page_metrics(ref, swapped)
        self.assertEqual(m["token_recall"], 1.0)
        self.assertGreater(m["cer"], 0.05)
        self.assertEqual(m["matched_lines"], 6)
        self.assertEqual(m["lines_out_of_order"], 3)
        self.assertLess(m["kendall_tau"], 0.5)
        self.assertGreater(m["order_excess"], 0.1)
        dup = oqa.page_metrics(ref, ref + "\n" + lines[0])
        self.assertGreaterEqual(dup["duplicated_5gram_excess"], 1)
        short = oqa.page_metrics(ref, "\n".join(lines[:3]))
        self.assertAlmostEqual(short["token_recall"], 0.5, places=2)
        self.assertEqual(short["order_excess"], 0.0)

    def test_garbled_lines(self):
        self.assertEqual(oqa.garbled_lines("Sur e r u u g en na g di g die\nGanz normale Zeile hier"), 1)

    def test_reliability_flag(self):
        self.assertFalse(oqa.page_metrics("kurz", "kurz")["reliable"])
        long = "wort " * 60
        self.assertTrue(oqa.page_metrics(long, long)["reliable"])
        redacted = "wort [REDACTED] " * 30
        self.assertFalse(oqa.page_metrics(redacted, "wort " * 30)["reliable"])


class TestCheckboxesAndCritical(unittest.TestCase):
    def test_checkbox_states(self):
        items = oqa.checkbox_items({1: "[x] Ich beantrage Asyl\n[ ] Ich verzichte darauf"})
        self.assertEqual([i["checked"] for i in items], [True, False])
        res = oqa.checkbox_analysis(items, {1: "X Ich beantrage Asyl\nIch verzichte darauf"})
        self.assertEqual([r["state_signal"] for r in res], ["checked_glyph", "no_state_glyph"])
        self.assertEqual([r["state_recoverable"] for r in res], [True, False])
        res = oqa.checkbox_analysis(items, {1: "nichts"})
        self.assertEqual(res[0]["state_signal"], "option_missing")

    def test_critical_items_and_status(self):
        ref = {1: "Termin am 24.02.2021 um 10:30 Uhr nach § 25 Abs. 4 AsylG.\n"
                  "Sie müssen innerhalb von zwei Wochen unverzüglich handeln."}
        expected = {"extracted_data": {"appointment": "24.02.2021 um 10:30 Uhr",
                                       "deadline_text": "innerhalb einer Woche ausreisen"}}
        items = oqa.critical_items(ref, expected)
        kinds = {(i["kind"], i["value"]) for i in items}
        self.assertIn(("date", "24.02.2021"), kinds)
        self.assertIn(("time", "10:30 Uhr"), kinds)
        self.assertIn(("section_reference", "§ 25 Abs. 4 AsylG"), kinds)
        self.assertIn(("duration", "innerhalb von zwei Wochen"), kinds)
        self.assertIn(("immediacy", "unverzüglich"), kinds)
        ocr = "Termin am 24.O2.2021 um 10:30Uhr nach §25 Abs.4 AsylG. Sie müssen " \
              "innerhalb von zwei Wochen handeln."
        res = {(r["kind"], r["value"]): r for r in oqa.critical_analysis(items, ocr, ref[1])}
        self.assertEqual(res[("date", "24.02.2021")]["status"], "corrupted")
        anchored = {(r["kind"], r["value"]): r for r in oqa.critical_analysis(
            items, ocr, ref[1], ref, {1: ocr})}
        self.assertEqual(anchored[("date", "24.02.2021")]["anchored_ocr"][:10], "24.O2.2021")
        self.assertEqual(anchored[("date", "24.02.2021")]["status"], "corrupted")
        self.assertEqual(anchored[("immediacy", "unverzüglich")]["status"],
                         "missing_or_garbled")
        self.assertEqual(res[("time", "10:30 Uhr")]["status"], "exact")
        self.assertEqual(res[("section_reference", "§ 25 Abs. 4 AsylG")]["status"], "exact")
        self.assertEqual(res[("immediacy", "unverzüglich")]["status"], "missing")
        week = res[("duration", "innerhalb einer Woche")]
        self.assertFalse(week["in_reference_text_p1_10"])
        self.assertEqual(week["status"], "not_in_reference_text_p1_10")
        self.assertEqual(week["reference_fields"], "deadline_text")


class TestAnalyseBatch(unittest.TestCase):
    def test_end_to_end_on_fake_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            ds = make_dataset(Path(tmp) / "ds")
            (ds / "b1_text").mkdir()
            (ds / "ocr_text").mkdir()
            (ds / "b1_text" / "D1.txt").write_text(
                "=== PAGE 1 ===\ntext 1\n=== PAGE 2 ===\ntext 2\n=== PAGE 3 ===\ntext 3")
            (ds / "ocr_text" / "D1.txt").write_text("text 1\n\ntext 2\n\ntext 3")
            (ds / "ocr_text" / "D2.txt").write_text("other")
            backend = FakeBackend().bundle()
            batch = rob.create_batch(ds, backend, batch_id="b")
            rob.execute(batch, ds, backend, log=lambda m: None)
            m = oqa.analyse(ds, "b", Path(tmp) / "out")
            self.assertEqual(m["pages_converted"], 7)
            self.assertEqual(m["all_scored_pages"]["pages"], 3)
            self.assertEqual(m["all_scored_pages"]["cer_micro"], 0.0)
            self.assertEqual(m["historical"]["identical"], 1)
            self.assertEqual(m["historical"]["content_differs"], 1)
            docs = (Path(tmp) / "out" / "documents.csv").read_text()
            self.assertIn("prepared_copy", docs)
            self.assertTrue(json.loads((Path(tmp) / "out" / "metrics.json").read_text()))


if __name__ == "__main__":
    unittest.main()
