"""Offline tests for the dataset description, loader and validator (#518, S2)."""
import csv
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dataset_spec as dsp
import historical_profile as hp
import matching
import run_extractor_batch as rb

EVALUATION = Path(__file__).resolve().parents[2]
FIXTURE = EVALUATION / "fixtures" / "synthetic_v1"
# Historical dataset of the completed experiments (local profile; skipped without it).
HISTORICAL = hp.dataset()
LOCAL = "local_tests.dataset_spec"


def codes(diagnostics, level=None):
    return {(d.code, d.document_id) for d in diagnostics if level is None or d.level == level}


class FixtureCase(unittest.TestCase):
    """Each test works on a private copy of the synthetic fixture."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "ds"
        shutil.copytree(FIXTURE, self.root)

    def spec(self) -> dict:
        return json.loads((self.root / "dataset.json").read_text(encoding="utf-8"))

    def write_spec(self, spec: dict) -> None:
        (self.root / "dataset.json").write_text(json.dumps(spec, ensure_ascii=False),
                                                encoding="utf-8")

    def ref(self, doc: str) -> dict:
        return json.loads((self.root / "annotations" / f"{doc}.json").read_text(encoding="utf-8"))

    def write_ref(self, doc: str, ref: dict) -> None:
        (self.root / "annotations" / f"{doc}.json").write_text(
            json.dumps(ref, ensure_ascii=False), encoding="utf-8")

    def errors(self, mode="structure"):
        return codes(dsp.validate(self.root, mode, check_lock=False), "error")


class TestValidDataset(FixtureCase):
    def test_synthetic_fixture_is_valid_in_every_mode(self):
        for mode in dsp.MODES:
            diagnostics = dsp.validate(FIXTURE, mode)
            self.assertEqual([d for d in diagnostics if d.level == "error"], [], mode)

    def test_eligibility_and_reasons(self):
        ds = dsp.load(FIXTURE)
        self.assertEqual(ds.eligibility("classifier")[0], ["SYN-A1", "SYN-A2", "SYN-A3"])
        self.assertEqual(ds.eligibility("ocr")[0], ["SYN-A1", "SYN-A2", "SYN-A3", "SYN-A5"])
        skipped = {s["document_id"]: s["reason"] for s in ds.eligibility("extractor")[1]}
        self.assertEqual(skipped, {"SYN-A4": "classification reference unresolved",
                                   "SYN-A5": "state is 'pending'"})

    def test_absent_unannotated_and_permitted_levels(self):
        diagnostics = dsp.validate(FIXTURE)
        self.assertIn(("field_unannotated", "SYN-A3"), codes(diagnostics, "permitted"))
        self.assertIn(("classification_unresolved", "SYN-A4"), codes(diagnostics, "permitted"))
        self.assertIn(("reference_not_approved", "SYN-A5"), codes(diagnostics, "warning"))
        # false is a value; null and [] are absent (6: A2 date, A3 sender/items/date,
        # A4 items, A5 date); A3 subject is unannotated.
        summary = dsp.summary(dsp.load(FIXTURE))
        self.assertEqual(summary["field_values"], {"present": 18, "absent": 6, "unannotated": 1})

    def test_provenance_and_fingerprints_are_stable(self):
        ds = dsp.load(FIXTURE)
        prov = ds.provenance("SYN-A1")
        self.assertEqual(prov["approval"], {"state": "approved", "annotator": "synthetic"})
        self.assertEqual(len(prov["reference_sha256"]), 64)
        lock = json.loads((FIXTURE / dsp.LOCK).read_text(encoding="utf-8"))
        self.assertEqual(ds.fingerprints()["dataset_fingerprint"], lock["dataset_fingerprint"])

    def test_cli(self):
        self.assertEqual(dsp.main(["validate", str(FIXTURE), "--mode", "extractor",
                                   "--quiet"]), 0)
        (self.root / "sources" / "SYN-A1.pdf").unlink()
        self.assertEqual(dsp.main(["validate", str(self.root), "--quiet"]), 1)


class TestInvalidDescriptions(FixtureCase):
    def test_unreadable_or_incomplete_description(self):
        (self.root / "dataset.json").write_text("{broken", encoding="utf-8")
        self.assertEqual(self.errors(), {("description_invalid", None)})
        spec = json.loads((FIXTURE / "dataset.json").read_text(encoding="utf-8"))
        self.write_spec({**spec, "format_version": 99})
        message = dsp.validate(self.root)[0].message
        self.assertIn("version 99", message)
        del spec["labels"]
        self.write_spec(spec)
        self.assertIn("missing required keys: labels", dsp.validate(self.root)[0].message)
        (self.root / "dataset.json").unlink()
        self.assertIn("not found", dsp.validate(self.root)[0].message)

    def test_duplicate_and_unknown_ids(self):
        with (self.root / "index.csv").open("a", encoding="utf-8") as stream:
            stream.write("SYN-A1,SYN-A1.pdf,reminder\n")
        with (self.root / "approvals.csv").open("a", encoding="utf-8") as stream:
            stream.write("SYN-Z9,approved,reminder,synthetic\n")
        errors = self.errors()
        self.assertIn(("document_id_duplicate", "SYN-A1"), errors)
        self.assertIn(("approval_unknown_document", "SYN-Z9"), errors)
        message = next(d.message for d in dsp.validate(self.root, check_lock=False)
                       if d.code == "document_id_duplicate")
        self.assertEqual(message, "duplicate ID in manifest (lines 2 and 7)")

    def test_missing_files(self):
        (self.root / "sources" / "SYN-A2.pdf").unlink()
        (self.root / "annotations" / "SYN-A1.json").unlink()
        errors = self.errors()
        self.assertIn(("missing_file", "SYN-A2"), errors)
        self.assertIn(("reference_missing", "SYN-A1"), errors)
        shutil.rmtree(self.root / "transcripts")
        self.assertIn(("text_input_missing", None), self.errors())

    def test_invalid_and_inconsistent_references(self):
        ref = self.ref("SYN-A1")
        ref["classification"]["type"] = "letter"
        self.write_ref("SYN-A1", ref)
        ref = self.ref("SYN-A2")
        ref["filename"] = "other.pdf"
        self.write_ref("SYN-A2", ref)
        rows = list(csv.DictReader((self.root / "approvals.csv").open(encoding="utf-8")))
        rows[2]["type"] = "invoice"  # SYN-A3 reference says "other"
        with (self.root / "approvals.csv").open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        errors = self.errors()
        self.assertIn(("reference_type_invalid", "SYN-A1"), errors)
        self.assertIn(("reference_inconsistent", "SYN-A2"), errors)
        self.assertIn(("reference_inconsistent", "SYN-A3"), errors)

    def test_field_definitions_and_value_types(self):
        spec = self.spec()
        spec["fields"]["sender"] = {"type": "text"}
        self.write_spec(spec)
        self.assertIn(("field_type", None), self.errors())
        spec["fields"]["sender"] = {"type": "string", "matching": "fuzzy"}
        self.write_spec(spec)
        self.assertIn(("field_matching", None), self.errors())

    def test_values_absent_versus_unannotated(self):
        ref = self.ref("SYN-A1")
        ref["extracted_data"].update(items="Rechnung 1", reply_required=None,
                                     due_date="15.13.2030", sender="")
        ref["extracted_data"]["extra_field"] = "x"
        del ref["extracted_data"]["subject"]
        self.write_ref("SYN-A1", ref)
        errors = {(c, d) for c, d in self.errors() if d == "SYN-A1"}
        self.assertEqual(errors, {("field_value_type", "SYN-A1"), ("field_unknown", "SYN-A1"),
                                  ("field_missing", "SYN-A1")})
        messages = [d.message for d in dsp.validate(self.root, check_lock=False)
                    if d.document_id == "SYN-A1" and d.level == "error"]
        self.assertIn("subject: missing; use null/[] for an absent value or declare it in "
                      "scoring_exclusions.not_evaluated", messages)
        self.assertEqual(len([m for m in messages if m.startswith(("items", "reply_required",
                                                                   "due_date", "sender"))]), 4)
        # Declaring the missing field as unannotated makes it permitted.
        ref["scoring_exclusions"] = {"not_evaluated": {"subject": "not legible"}}
        self.write_ref("SYN-A1", ref)
        self.assertNotIn("field_missing", {c for c, _ in self.errors()})

    def test_invalid_exclusions(self):
        ref = self.ref("SYN-A2")
        ref["scoring_exclusions"] = {
            "not_evaluated": {"unknown": "x", "sender": ""},
            "extractor_only": {"items": {"items": [5], "reason": "beyond"},
                               "subject": {"items": [0], "reason": "x"},
                               "due_date": {"reason": ""}},
            "other_rule": {}}
        self.write_ref("SYN-A2", ref)
        self.assertIn(("exclusion_invalid", "SYN-A2"), self.errors())
        del ref["scoring_exclusions"]["other_rule"]
        self.write_ref("SYN-A2", ref)
        messages = sorted(d.message for d in dsp.validate(self.root, check_lock=False)
                          if d.code == "exclusion_invalid")
        self.assertEqual(messages, [
            "extractor_only.due_date: a reason is required",
            "extractor_only.items: items must be unique indexes 0..2",
            "extractor_only.subject: items require a list field with a list value",
            "not_evaluated.sender: a reason is required",
            "not_evaluated.unknown: unknown field"])

    def test_declarations(self):
        spec = self.spec()
        spec["classification_references"]["SYN-A4"] = {"status": "unresolved"}
        spec["classification_references"]["SYN-ZZ"] = {"status": "resolved"}
        spec["cohorts"]["main"]["exclude"]["SYN-A1"] = " "
        spec["acknowledged"] = [{"code": "collection_type_differs", "document_id": "SYN-A1",
                                 "reason": "x"}, {"code": "x", "document_id": "SYN-A2"}]
        self.write_spec(spec)
        diagnostics = dsp.validate(self.root, check_lock=False)
        errors = codes(diagnostics, "error")
        self.assertIn(("classification_status", "SYN-A4"), errors)
        self.assertIn(("declaration_unknown_document", "SYN-ZZ"), errors)
        self.assertIn(("cohort_reason", "SYN-A1"), errors)
        self.assertIn(("acknowledgement_invalid", "SYN-A2"), errors)
        self.assertIn(("acknowledgement_unused", "SYN-A1"), codes(diagnostics, "warning"))

    def test_acknowledged_warning_becomes_permitted(self):
        rows = (self.root / "index.csv").read_text(encoding="utf-8").replace(
            "SYN-A1,SYN-A1.pdf,reminder", "SYN-A1,SYN-A1.pdf,invoice")
        (self.root / "index.csv").write_text(rows, encoding="utf-8")
        self.assertIn(("collection_type_differs", "SYN-A1"),
                      codes(dsp.validate(self.root, check_lock=False), "warning"))
        spec = self.spec()
        spec["acknowledged"] = [{"code": "collection_type_differs", "document_id": "SYN-A1",
                                 "reason": "relabelled during review"}]
        self.write_spec(spec)
        self.assertIn(("collection_type_differs", "SYN-A1"),
                      codes(dsp.validate(self.root, check_lock=False), "permitted"))

    def test_incompatible_modes(self):
        spec = self.spec()
        spec["components"]["classifier"] = {}
        spec["components"]["ocr"] = {}
        spec["fields"] = {}
        self.write_spec(spec)
        self.assertIn(("mode_incompatible", None), self.errors("classifier"))
        self.assertIn(("mode_incompatible", None), self.errors("end_to_end"))
        ocr = codes(dsp.validate(self.root, "ocr", check_lock=False), "warning")
        self.assertIn(("mode_incomplete", None), ocr)
        spec = json.loads((FIXTURE / "dataset.json").read_text(encoding="utf-8"))
        spec["cohorts"]["main"]["exclude"] = {d: "x" for d in
                                              ("SYN-A1", "SYN-A2", "SYN-A3", "SYN-A4")}
        self.write_spec(spec)
        message = next(d.message for d in dsp.validate(self.root, "extractor", check_lock=False)
                       if d.level == "error")
        self.assertEqual(message, "extractor: no eligible documents")
        self.assertIn(("cohort_unknown", None),
                      codes(dsp.validate(self.root, "extractor", "nope", check_lock=False)))
        with self.assertRaises(ValueError):
            dsp.validate(self.root, "translation")

    def test_lock_detects_changed_added_and_missing_files(self):
        self.assertEqual(codes(dsp.validate(self.root), "error"), set())
        ref = self.ref("SYN-A1")
        ref["extracted_data"]["sender"] = "Andere Stadtwerke"
        self.write_ref("SYN-A1", ref)
        (self.root / "transcripts" / "SYN-A2.txt").unlink()
        diagnostics = dsp.validate(self.root)
        self.assertIn(("integrity_changed", None), codes(diagnostics, "error"))
        self.assertIn(("integrity_missing", None), codes(diagnostics, "error"))
        ds = dsp.load(self.root)
        dsp.write_lock(ds)
        (self.root / "transcripts" / "SYN-A2.txt").write_text("new", encoding="utf-8")
        self.assertIn(("integrity_added", None), codes(dsp.validate(self.root), "error"))
        (self.root / dsp.LOCK).unlink()
        self.assertIn(("lock_missing", None), codes(dsp.validate(self.root), "warning"))


class TestRunnerCohorts(FixtureCase):
    def test_cohort_exclusions_for_runners(self):
        excluded, cohort = dsp.cohort_exclusions_for(FIXTURE, "extractor")
        self.assertEqual((excluded, cohort), ({"SYN-A4": "classification reference unresolved"},
                                              "main"))
        (self.root / "dataset.json").unlink()
        self.assertEqual(dsp.cohort_exclusions_for(self.root, "classifier"), ({}, None))
        (self.root / "dataset.json").write_text("{", encoding="utf-8")
        with self.assertRaises(dsp.DatasetError):
            dsp.cohort_exclusions_for(self.root, "classifier")

    def test_extractor_eligibility_honours_exclusions(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        (root / "reports").mkdir()
        (root / "expected").mkdir()
        (root / "b1_text").mkdir()
        with (root / "reports" / "review_queue.csv").open("w", encoding="utf-8") as stream:
            stream.write("document_id,review_status,approved_for_evaluation\n"
                         "D1,approved,true\nD2,approved,true\n")
        for doc in ("D1", "D2"):
            (root / "expected" / f"{doc}.json").write_text(
                json.dumps({"classification": {"type": "t"}}), encoding="utf-8")
            (root / "b1_text" / f"{doc}.txt").write_text("text", encoding="utf-8")
        eligible, skipped = rb.eligible_documents(root, ["B1"], frozenset({"t"}),
                                                  excluded={"D2": "outside cohort"})
        self.assertEqual([d["document_id"] for d in eligible], ["D1"])
        self.assertEqual(skipped, [{"document_id": "D2", "reason": "outside cohort"}])


@unittest.skipUnless((HISTORICAL / dsp.DESCRIPTION).is_file(),
                     "protected historical dataset not available")
class TestHistoricalDataset(unittest.TestCase):
    """Local only: the historical description reproduces the completed experiments.

    Plan files and expected reference decisions come from the local profile
    (``local_tests.dataset_spec``), so no dataset identifier is in the code.
    """

    @classmethod
    def setUpClass(cls):
        cls.ds = dsp.load(HISTORICAL)

    def expectation(self, key):
        value = hp.get(f"{LOCAL}.{key}")
        if not value:
            self.skipTest(f"local profile has no {LOCAL}.{key}")
        return value

    def test_validates_without_errors_in_every_mode(self):
        for mode in dsp.MODES:
            diagnostics = dsp.validate(self.ds, mode)
            self.assertEqual([str(d) for d in diagnostics if d.level in ("error", "warning")],
                             [], mode)

    def test_eligibility_reproduces_completed_batch_plans(self):
        plans = self.expectation("plans")
        for mode, path in plans.items():
            plan = json.loads((HISTORICAL / path).read_text(encoding="utf-8"))
            self.assertEqual(self.ds.eligibility(mode)[0],
                             sorted(d["document_id"] for d in plan["documents"]), mode)
        classifier_plan = json.loads((HISTORICAL / plans["classifier"])
                                     .read_text(encoding="utf-8"))
        self.assertEqual({s["document_id"]: s["reason"] for s in classifier_plan["skipped"]},
                         self.ds.cohort_exclusions(mode="classifier"))

    def test_references_and_decisions_preserved(self):
        for doc in self.expectation("unresolved_classification"):
            self.assertEqual(self.ds.classification_reference(doc)["status"], "unresolved")
        for doc, doc_type in self.expectation("reference_types").items():
            self.assertEqual(self.ds.reference_type(doc), doc_type)
        lock = json.loads((HISTORICAL / dsp.LOCK).read_text(encoding="utf-8"))
        self.assertEqual(self.ds.fingerprints()["reference_fingerprint"],
                         lock["reference_fingerprint"])

    def test_field_matching_kinds_agree_with_matching_module(self):
        kinds = {name: spec["matching"] for name, spec in self.ds.fields.items()}
        self.assertEqual({n for n, k in kinds.items() if k == "free_text"}, matching.FREE_TEXT)
        self.assertEqual({n for n, k in kinds.items() if k == "date"}, matching.DATES)


if __name__ == "__main__":
    unittest.main()
