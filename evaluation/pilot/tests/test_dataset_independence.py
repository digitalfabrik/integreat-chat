"""Dataset independence and approved score corrections (#518).

- Manual score corrections need an approved assessment with provenance
  (``score_corrections``); nothing else changes a score.
- The historical scripts take every dataset-specific value from the local
  profile (``historical_profile``), and the supported module never reads it.
- The published implementation and documentation name no document, batch or
  folder of a real dataset.
- The same code evaluates two unrelated synthetic datasets.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PILOT = Path(__file__).resolve().parents[1]
EVALUATION = PILOT.parent
sys.path.insert(0, str(PILOT))

import historical_profile as hp
import ocr_downstream_analysis as oda
import score_corrections as sc

APPROVED = {"status": "approved", "reviewer": {"id": "owner-1", "role": "owner"},
            "approved_at": "2026-12-15", "source": "decision log entry 7"}
CORRECTION = {"match": {"document_id": "D1", "field": "authority"}, "from": "incorrect",
              "to": "correct", "reason": "equivalent authority name", "assessment": APPROVED}


class TestScoreCorrections(unittest.TestCase):
    def test_approved_correction_is_accepted_and_applied(self):
        self.assertIs(sc.validate(CORRECTION), CORRECTION)
        unit = {"document_id": "D1", "field": "authority", "repetition": "1"}
        self.assertEqual(sc.corrected("incorrect", unit, [CORRECTION]),
                         ("correct", CORRECTION))
        # ``from`` restricts the correction to that outcome; other units unchanged.
        self.assertEqual(sc.corrected("partial", unit, [CORRECTION]), ("partial", None))
        self.assertEqual(sc.corrected("incorrect", {**unit, "document_id": "D2"},
                                      [CORRECTION]), ("incorrect", None))
        self.assertEqual(sc.provenance(CORRECTION)["source"], "decision log entry 7")

    def test_anything_but_an_approved_human_assessment_is_refused(self):
        def variant(**assessment):
            return {**CORRECTION, "assessment": {**APPROVED, **assessment}}
        cases = {
            "no assessment": {k: v for k, v in CORRECTION.items() if k != "assessment"},
            "pending": variant(status="pending"),
            "rejected": variant(status="rejected"),
            "no reviewer": variant(reviewer=None),
            "reviewer without role": variant(reviewer={"id": "x"}),
            "ai reviewer": variant(reviewer={"id": "x", "role": "AI"}),
            "model reviewer": variant(reviewer={"id": "x", "role": "model"}),
            "no date": variant(approved_at=""),
            "not a date": variant(approved_at="yesterday"),
            "no source": variant(source=" "),
            "no reason": {**CORRECTION, "reason": ""},
            "no target outcome": {**CORRECTION, "to": None},
            "empty match": {**CORRECTION, "match": {}},
        }
        for label, correction in cases.items():
            with self.subTest(label), self.assertRaises(sc.CorrectionError):
                sc.validate(correction)

    def test_same_human_rule_as_the_assessment_store(self):
        import eval_store as es
        self.assertIs(es.NON_HUMAN_ROLES, sc.NON_HUMAN_ROLES)

    def test_correction_file_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "corrections.json"
            path.write_text(json.dumps({"format": sc.FORMAT, "version": sc.VERSION,
                                        "corrections": [CORRECTION]}), encoding="utf-8")
            self.assertEqual(sc.load(path), [CORRECTION])
            path.write_text(json.dumps({"format": sc.FORMAT, "version": sc.VERSION,
                                        "corrections": [{**CORRECTION, "assessment": {
                                            **APPROVED, "status": "pending"}}]}),
                            encoding="utf-8")
            with self.assertRaises(sc.CorrectionError):
                sc.load(path)
            path.write_text(json.dumps({"corrections": []}), encoding="utf-8")
            with self.assertRaises(sc.CorrectionError):
                sc.load(path)


class TestOcrDownstreamCorrections(unittest.TestCase):
    """The historical OCR analysis applies corrections only when approved."""

    @staticmethod
    def row(status):
        return {"document_id": "D1", "field": "authority", "status": status, "repetition": "1",
                "actual": json.dumps("Amt"), "expected_scored": json.dumps("Behoerde"),
                "group": "supported"}

    def test_no_correction_without_an_approved_assessment(self):
        out, _ = oda.finalize([self.row("incorrect")], {}, {}, {})
        self.assertEqual(out[0]["status"], "incorrect")
        out, _ = oda.finalize([self.row("incorrect")], {}, {}, {}, [CORRECTION])
        self.assertEqual((out[0]["status"], out[0]["decision_basis"]),
                         ("correct", "approved_score_correction"))
        pending = {**CORRECTION, "assessment": {**APPROVED, "status": "pending"}}
        with self.assertRaises(sc.CorrectionError):
            oda.finalize([self.row("incorrect")], {}, {}, {}, [pending])

    def test_code_contains_no_document_specific_correction(self):
        source = Path(oda.__file__).read_text(encoding="utf-8")
        self.assertNotIn("authority_fix", source)
        self.assertIsNone(re.search(r'== *"[A-Z][A-Za-z0-9]*_\d+"', source))


class TestHistoricalProfile(unittest.TestCase):
    def profile(self, data):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "profile.json"
        if data is not None:
            path.write_text(json.dumps(data), encoding="utf-8")
        patcher = mock.patch.dict(os.environ, {"BCEVAL_HISTORICAL_PROFILE": str(path)})
        patcher.start()
        self.addCleanup(patcher.stop)
        return Path(tmp.name)

    def test_without_profile_nothing_is_configured(self):
        self.profile(None)
        self.assertEqual(hp.load(), {})
        self.assertEqual(hp.dataset(), hp.NOT_CONFIGURED)
        self.assertFalse(hp.dataset().exists())
        self.assertEqual(hp.get("b1.main_batches", {}), {})
        with self.assertRaises(hp.ProfileError):
            hp.require("b1.main_batches")

    def test_profile_values_and_dataset_location(self):
        tmp = self.profile({"format": hp.FORMAT, "dataset": "set_a",
                            "b1": {"historical_batch": "run-1"}})
        self.assertEqual(hp.dataset(), EVALUATION / "datasets" / "set_a")
        self.assertEqual(hp.require("b1.historical_batch"), "run-1")
        self.profile({"format": hp.FORMAT, "dataset": str(tmp / "elsewhere")})
        self.assertEqual(hp.dataset(), tmp / "elsewhere")
        self.profile({"format": "something else"})
        with self.assertRaises(hp.ProfileError):
            hp.load()

    def test_historical_scripts_import_without_profile_and_refuse_to_run(self):
        code = (
            "import sys; sys.path.insert(0, sys.argv[1])\n"
            "import historical_profile as hp\n"
            "import b1_analysis, build_review_table, extractor_v2_2_full_analysis, "
            "extractor_v2_2_focused_analysis, ocr_downstream_analysis, run_extractor, "
            "stage_review_drafts\n"
            "assert run_extractor.DEFAULT_DATASET == hp.NOT_CONFIGURED\n"
            "assert b1_analysis.MAIN == {} and extractor_v2_2_full_analysis.FOCUSED == set()\n"
            "try:\n"
            "    b1_analysis.main()\n"
            "except hp.ProfileError:\n"
            "    print('refused')\n")
        env = {**os.environ, "BCEVAL_HISTORICAL_PROFILE": str(EVALUATION / "no-such-profile")}
        res = subprocess.run([sys.executable, "-c", code, str(PILOT)], env=env,
                             capture_output=True, text=True, check=False)
        self.assertEqual((res.returncode, res.stdout.strip()), (0, "refused"), res.stderr)


class TestSupportedModuleIsDatasetIndependent(unittest.TestCase):
    def test_supported_evaluation_never_reads_the_profile(self):
        # Two unrelated synthetic datasets (own IDs, folders, columns, fields),
        # evaluated by the same code while any profile access fails.
        code = (
            "import sys; sys.path.insert(0, sys.argv[1])\n"
            "import historical_profile as hp\n"
            "def fail(*a, **k):\n"
            "    raise AssertionError('supported path read the historical profile')\n"
            "hp.load = fail\n"
            "from pathlib import Path\n"
            "import dataset_spec, evaluate, eval_runner, eval_report, eval_e2e\n"
            "fx = Path(sys.argv[1]).parent / 'fixtures'\n"
            "for name in ('synthetic_v1', 'synthetic_v2'):\n"
            "    ds = dataset_spec.load(fx / name)\n"
            "    errors = [d for d in dataset_spec.validate(ds, 'extractor')"
            " if d.level == 'error']\n"
            "    assert not errors, (name, errors)\n"
            "    print(name, ds.dataset_id, len(ds.eligibility('extractor')[0]))\n")
        res = subprocess.run([sys.executable, "-c", code, str(PILOT)],
                             capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr)
        lines = res.stdout.split("\n")
        self.assertTrue(lines[0].startswith("synthetic_v1 "), res.stdout)
        self.assertTrue(lines[1].startswith("synthetic_v2 "), res.stdout)
        self.assertNotEqual(lines[0].split()[1], lines[1].split()[1])


# Built from parts so this file itself names no identifier of a real dataset.
FORBIDDEN = {
    "document id of the pilot dataset": re.compile("E2" + r"_\d{3}"),
    "pilot dataset folder": re.compile("e2" + "_28"),
    "run id of a real batch": re.compile(r"\b(?:batch|ocr)_20\d{6}T\d{6,}Z"),
}


class TestPublishedFilesNameNoRealDataset(unittest.TestCase):
    def test_implementation_tests_and_documentation(self):
        files = [*PILOT.glob("*.py"), *PILOT.glob("tests/*.py"), *PILOT.glob("*.md"),
                 EVALUATION / "README.md", EVALUATION / "datasets" / "README.md"]
        hits = []
        for path in files:
            text = path.read_text(encoding="utf-8")
            for label, pattern in FORBIDDEN.items():
                hits += [f"{path.relative_to(EVALUATION)}: {label} {m.group(0)!r}"
                         for m in pattern.finditer(text)]
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
