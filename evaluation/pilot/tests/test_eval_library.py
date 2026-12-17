"""Offline tests for the S3 evaluation library (#518).

The synthetic fixture (``fixtures/synthetic_v1`` + ``fixtures/synthetic_v1_runs``)
is evaluated without code changes and compared with metrics computed by hand
(``synthetic_v1_runs/expected_metrics.json``, with derivations).
"""
import csv
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import ClassVar

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dataset_spec as dsp
import eval_assessments as ea
import eval_classification as ec
import eval_extraction as ex
import eval_ocr as eo
import eval_results as er
import eval_stats as st
import evaluate
import matching
import score_corrections as sc

EVALUATION = Path(__file__).resolve().parents[2]
FIXTURE = EVALUATION / "fixtures" / "synthetic_v1"
RUNS = EVALUATION / "fixtures" / "synthetic_v1_runs"
EXPECTED = json.loads((RUNS / "expected_metrics.json").read_text(encoding="utf-8"))
# synthetic_v1 keeps its decisions in files: an explicit legacy reproduction.
CONFIG = {"approved": "assessments/approved.csv", "proposals": "assessments/proposals.json",
          "legacy_reproduction": True}


def subset(actual: dict, expected: dict) -> dict:
    return {k: actual.get(k) for k in expected}


class SyntheticCase(unittest.TestCase):
    """A private copy of synthetic_v1 with the run overlay, re-locked."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "ds"
        shutil.copytree(FIXTURE, self.root)
        shutil.copytree(RUNS / "overlay", self.root, dirs_exist_ok=True)
        dsp.write_lock(dsp.load(self.root))
        self.ds = dsp.load(self.root)

    def extraction(self, config=CONFIG):
        env, met = evaluate.evaluate_extraction(self.ds, ["batch_syn_ext"], config=config)
        return env, met


# --------------------------------------------------------------------------
# Extraction
# --------------------------------------------------------------------------

class TestExtractionSynthetic(SyntheticCase):
    def setUp(self):
        super().setUp()
        self.env, self.met = self.extraction()
        self.m = self.met["approved"]
        self.exp = EXPECTED["extraction"]

    def test_dataset_valid_after_overlay(self):
        errors = [d for d in dsp.validate(self.ds, "extractor") if d.level == "error"]
        self.assertEqual(errors, [])

    def test_units_and_eligibility(self):
        self.assertEqual(subset(self.m["units"], self.exp["units"]), self.exp["units"])

    def test_overall_counts_and_rates(self):
        self.assertEqual(self.m["overall"], self.exp["overall"])

    def test_absences_and_present_values_separate(self):
        self.assertEqual(self.m["absence"], self.exp["absence"])

    def test_field_level_prf(self):
        self.assertEqual(self.m["field_level"], self.exp["field_level"])

    def test_value_level_prf(self):
        self.assertEqual(self.m["value_level"], self.exp["value_level"])

    def test_boolean_false_is_a_value(self):
        self.assertEqual(self.m["boolean_fields"], self.exp["boolean_fields"])
        a2 = self.record("SYN-A2", 1, "reply_required")
        self.assertEqual((a2["expected_normalized"], a2["outcome"]), (False, "correct"))
        self.assertFalse(matching.empty(a2["expected_normalized"]))

    def test_per_repetition_and_stability(self):
        for rep, values in self.exp["per_repetition"].items():
            self.assertEqual(subset(self.m["per_repetition"][rep], values), values)
        self.assertEqual(self.m["stability"], self.exp["stability"])

    def test_per_field_and_documents(self):
        e = self.exp["per_field_sender"]
        self.assertEqual(subset(self.m["per_field"]["sender"], e), e)
        docs = {d["document_id"]: d for d in self.met["documents"]}
        for doc, values in self.exp["documents"].items():
            self.assertEqual(subset(docs[doc], values), values)

    def test_provisional_is_separate(self):
        e = self.exp["provisional_overall"]
        self.assertEqual(subset(self.met["provisional"]["overall"], e), e)
        self.assertIn("PROVISIONAL", self.met["provisional"]["label"])
        rec = self.record("SYN-A1", 2, "items")
        self.assertIsNone(rec["outcome"])
        self.assertEqual(rec["assessment"]["status"], "pending")
        self.assertEqual(rec["assessment"]["proposed_outcome"], "partial")

    def test_fact_level_not_available(self):
        self.assertFalse(self.m["fact_level"]["available"])

    def test_states_are_not_conflated(self):
        failed = self.record("SYN-A2", 2, "sender")
        self.assertEqual((failed["execution_status"], failed["eligibility"], failed["outcome"]),
                         ("technical_failure", "eligible", None))
        self.assertEqual(failed["details"]["attempts"], 2)
        unannotated = self.record("SYN-A3", 1, "subject")
        self.assertEqual((unannotated["execution_status"], unannotated["eligibility"],
                          unannotated["outcome"]), ("success", "unannotated", None))
        self.assertEqual(self.record("SYN-A4", 1, "sender")["eligibility"],
                         "unresolved_reference")
        self.assertEqual(self.record("SYN-A5", 1, "sender")["eligibility"], "no_reference")
        approved = self.record("SYN-A1", 2, "subject")
        self.assertEqual((approved["outcome"], approved["outcome_basis"],
                          approved["assessment"]["status"], approved["automatic_outcome"]),
                         ("correct", "approved_assessment", "approved", None))
        self.assertEqual(approved["details"]["matcher_status"], "unreviewed")

    def test_unannotated_field_is_never_a_correct_absence(self):
        # A3 subject is null in the reference but not_evaluated: not scored.
        rec = self.record("SYN-A3", 2, "subject")
        self.assertEqual((rec["eligibility"], rec["outcome"]), ("unannotated", None))

    def test_excluded_list_item_is_not_scored(self):
        rec = self.record("SYN-A2", 1, "items")
        self.assertEqual(rec["expected_normalized"], ["Posten A", "Posten B"])
        self.assertEqual(rec["details"]["excluded_items"], [2])
        self.assertEqual(rec["outcome"], "partial")

    def test_duplicate_list_items_are_matched_one_to_one(self):
        rec = self.record("SYN-A1", 2, "items")
        self.assertEqual(rec["details"]["list_counts"], {"tp": 1, "fp": 1, "fn": 0})

    def test_unapproved_assessment_is_ignored(self):
        rec = self.record("SYN-A3", 1, "sender")
        self.assertEqual((rec["outcome"], rec["outcome_basis"]), ("extra", "automatic"))
        kinds = matching.kinds_for(self.ds.fields)
        approved = ea.load_approved_csv(self.root / "assessments/approved.csv", kinds)
        self.assertEqual(len(approved), 1)
        self.assertEqual(ea.load_approved_csv.ignored, 1)

    OVERRIDE: ClassVar[dict] = {"match": {"document_id": "SYN-A3", "repetition": 2, "field": "reply_required"},
                "from": "incorrect", "to": "correct", "reason": "synthetic override",
                "assessment": {"status": "approved",
                               "reviewer": {"id": "synthetic-owner", "role": "owner"},
                               "approved_at": "2026-12-15", "source": "test fixture"}}

    def test_layer_is_separate_and_keeps_records(self):
        cfg = {**CONFIG, "layers": {"test_override": [self.OVERRIDE]}}
        env, met = self.extraction(cfg)
        e = self.exp["layer_overall"]
        self.assertEqual(subset(met["layers"]["test_override"]["overall"], e), e)
        self.assertEqual(met["approved"]["overall"]["correct"], 15)
        rec = next(r for r in env["records"]
                   if r["record_id"] == "extraction/SYN-A3/r2/field=reply_required")
        self.assertEqual(rec["outcome"], "incorrect")
        layered = er.apply_layer(env["records"], "test_override", [self.OVERRIDE])
        rec = next(r for r in layered
                   if r["record_id"] == "extraction/SYN-A3/r2/field=reply_required")
        self.assertEqual(rec["outcome"], "correct")
        self.assertEqual(rec["details"]["layers"][0]["assessment"]["reviewer"]["id"],
                         "synthetic-owner")

    def test_layer_without_approved_assessment_is_refused(self):
        broken = {
            "no assessment": {k: v for k, v in self.OVERRIDE.items() if k != "assessment"},
            "pending": {**self.OVERRIDE, "assessment": {**self.OVERRIDE["assessment"],
                                                        "status": "pending"}},
            "ai reviewer": {**self.OVERRIDE, "assessment": {
                **self.OVERRIDE["assessment"], "reviewer": {"id": "x", "role": "assistant"}}},
            "no source": {**self.OVERRIDE, "assessment": {**self.OVERRIDE["assessment"],
                                                          "source": ""}},
            "no date": {**self.OVERRIDE, "assessment": {**self.OVERRIDE["assessment"],
                                                        "approved_at": "soon"}},
        }
        for label, override in broken.items():
            with self.subTest(label), self.assertRaises(sc.CorrectionError):
                self.extraction({**CONFIG, "layers": {"bad": [override]}})

    def test_context_rule_blocks_reuse(self):
        kinds = matching.kinds_for(self.ds.fields)
        approved = ea.load_approved_csv(self.root / "assessments/approved.csv", kinds)
        for entry in approved.values():
            entry["rationale"] = "decided on the truncated input"
        slots = ex.select_runs(self.ds, ["batch_syn_ext"])
        blocked = ex.build_records(self.ds, slots, approved=approved,
                                   compatible=ea.context_rule("truncat", lambda r: False))
        allowed = ex.build_records(self.ds, slots, approved=approved,
                                   compatible=ea.context_rule("truncat", lambda r: True))
        key = "extraction/SYN-A1/r2/field=subject"
        b = next(r for r in blocked if r["record_id"] == key)
        a = next(r for r in allowed if r["record_id"] == key)
        self.assertEqual((b["outcome"], b["outcome_basis"]), (None, "unresolved"))
        self.assertIn("approved_assessment_not_reused", b["details"])
        self.assertEqual(a["outcome"], "correct")

    def test_bounds_without_assessments(self):
        _, met = self.extraction({})
        o = met["approved"]["overall"]
        # The approved free-text value is now unresolved as well: U = 2.
        self.assertEqual((o["correct"], o["unresolved_slots"], o["pending_slots"]), (14, 2, 0))
        self.assertEqual((o["lower_bound"], o["upper_bound"]),
                         (round(14 / 28, 4), round(16 / 28, 4)))

    def test_cli_writes_versioned_results_and_recomputes_metrics(self):
        out = self.tmp / "out"
        cfg = self.tmp / "cfg.json"
        cfg.write_text(json.dumps(CONFIG), encoding="utf-8")
        rc = evaluate.main(["extraction", str(self.root), "--batches", "batch_syn_ext",
                            "--config", str(cfg), "--out", str(out)])
        self.assertEqual(rc, 0)
        env = er.read(out / "results.json")
        self.assertEqual(env["dataset"]["dataset_id"], "synthetic_v1")
        self.assertEqual(env["run_id"], self.env["run_id"])  # deterministic
        saved = json.loads((out / "metrics.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["approved"]["overall"], self.exp["overall"])
        recomputed = evaluate.extraction_metrics(env, CONFIG)
        self.assertEqual(recomputed["approved"], saved["approved"])
        with self.assertRaises(FileExistsError):
            evaluate.main(["extraction", str(self.root), "--batches", "batch_syn_ext",
                           "--out", str(out)])

    def record(self, doc, rep, field):
        return next(r for r in self.env["records"]
                    if r["record_id"] == f"extraction/{doc}/r{rep}/field={field}")


class TestRunSelection(SyntheticCase):
    def test_retry_and_failure(self):
        slots = {(s["document_id"], s["repetition"]): s
                 for s in ex.select_runs(self.ds, ["batch_syn_ext"])}
        self.assertEqual(slots[("SYN-A2", 2)]["status"], "extraction_failure")
        self.assertEqual(slots[("SYN-A2", 2)]["attempts"], 2)
        self.assertEqual(slots[("SYN-A1", 1)]["status"], "success")

    def test_earlier_batch_wins(self):
        batches = self.root / "runs" / "batches"
        shutil.copytree(batches / "batch_syn_ext", batches / "batch_later")
        path = batches / "batch_later" / "status.csv"
        rows = list(csv.DictReader(path.open(encoding="utf-8")))
        for r in rows:
            r["run_dir"] = r["run_dir"] + "_later"
        with path.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
        slots = ex.select_runs(self.ds, ["batch_syn_ext", "batch_later"])
        a1 = next(s for s in slots if s["document_id"] == "SYN-A1" and s["repetition"] == 1)
        self.assertEqual(a1["batch_id"], "batch_syn_ext")
        a2 = next(s for s in slots if s["document_id"] == "SYN-A2" and s["repetition"] == 2)
        self.assertEqual(a2["status"], "extraction_failure")


# --------------------------------------------------------------------------
# Classification
# --------------------------------------------------------------------------

class TestClassificationSynthetic(SyntheticCase):
    def setUp(self):
        super().setUp()
        self.env, self.met = evaluate.evaluate_classification(
            self.ds, self.root / "runs" / "classifier_batches" / "batch_syn_cls")
        self.exp = EXPECTED["classification"]

    def test_raw_view(self):
        m, e = self.met["raw"], self.exp["raw"]
        self.assertEqual(m["correct"], e["correct"])
        self.assertEqual(m["units"]["scored_slots"], e["scored_slots"])
        self.assertEqual(m["units"]["eligible_slots"], e["eligible_slots"])
        for k in ("accuracy", "error_rate", "invalid_outputs", "invalid_output_rate",
                  "technical_failure_slots", "coverage", "attempts",
                  "technical_failure_rate_attempts", "examples_per_class"):
            self.assertEqual(m[k], e[k], k)
        rows = {r["label"]: [r["tp"], r["fp"], r["fn"], r["precision"], r["recall"], r["f1"]]
                for r in m["per_label"]}
        self.assertEqual(rows, e["per_label"])
        self.assertEqual(subset(m["macro"], e["macro"]), e["macro"])
        self.assertEqual(m["micro"], e["micro"])
        self.assertEqual(subset(m["unsupported_detection"], e["detection"]), e["detection"])
        self.assertEqual({k: [v["scored"], v["correct"]] for k, v in m["per_repetition"].items()},
                         e["per_repetition"])
        self.assertEqual(m["units"]["eligibility_documents"], e["eligibility_documents"])
        self.assertEqual(m["documents"]["stable"], e["stable_documents"])

    def test_effective_view(self):
        m, e = self.met["effective"], self.exp["effective"]
        self.assertEqual((m["correct"], m["accuracy"], m["macro"]["f1"]),
                         (e["correct"], e["accuracy"], e["macro_f1"]))

    def test_invalid_output_is_scored_not_a_label(self):
        rec = next(r for r in self.env["records"]
                   if r["document_id"] == "SYN-A3" and r["repetition"] == 2)
        self.assertEqual((rec["execution_status"], rec["outcome"], rec["actual"]),
                         ("invalid_output", "incorrect", ec.INVALID))
        self.assertNotIn(ec.INVALID, {r["label"] for r in self.met["raw"]["per_label"]})

    def test_declared_label_rule_lists_all_labels(self):
        labels = [r["label"] for r in self.met["raw"]["per_label_declared"]]
        self.assertEqual(labels, sorted(self.ds.labels))


# --------------------------------------------------------------------------
# OCR
# --------------------------------------------------------------------------

class TestOcrSynthetic(SyntheticCase):
    def setUp(self):
        super().setUp()
        self.env, self.met = evaluate.evaluate_ocr(self.ds, "ocr_syn")
        self.exp = EXPECTED["ocr"]

    def test_pages(self):
        self.assertEqual(subset(self.met["pages"], self.exp["pages"]), self.exp["pages"])

    def test_error_rates_and_aggregation(self):
        e = self.exp["all_scored_pages"]
        self.assertEqual(subset(self.met["all_scored_pages"], e), e)
        self.assertEqual(self.met["reliable_pages"], {"pages": 0})

    def test_limits_kept_apart(self):
        self.assertEqual(subset(self.met["limits"], self.exp["limits"]), self.exp["limits"])
        self.assertEqual(self.met["completeness"], self.exp["completeness"])
        self.assertEqual(self.met["duration"], self.exp["duration"])

    def test_upload_rejection_is_a_production_outcome(self):
        # Rejected by the production upload rules: not run, with the reason; never
        # a technical failure (same state as an end-to-end upload rejection).
        limits = {r["document_id"]: r for r in self.env["records"]
                  if r["unit"] == {"document": "limits"}}
        self.assertEqual(limits["SYN-A3"]["execution_status"], "not_run")
        self.assertIn("upload rejected", limits["SYN-A3"]["error"])
        self.assertTrue(all(r["execution_status"] != "not_run"
                            for d, r in limits.items() if d != "SYN-A3"))

    def test_reference_kind(self):
        # synthetic_v1 declares its transcripts independent ground truth.
        self.assertEqual(self.met["reference_kind"], ["independent_transcription"])


class TestEditOperations(unittest.TestCase):
    def test_kitten_sitting(self):
        ops = eo.edit_operations("kitten", "sitting")
        self.assertEqual(subset(ops, {"distance": 3, "substitutions": 2, "insertions": 1,
                                      "deletions": 0}),
                         {"distance": 3, "substitutions": 2, "insertions": 1, "deletions": 0})

    def test_deletion_and_identity(self):
        self.assertEqual(eo.edit_operations("abc", "ac")["deletions"], 1)
        self.assertEqual(eo.edit_operations("abc", "abc")["distance"], 0)
        self.assertEqual(eo.edit_operations("", "ab")["insertions"], 2)
        self.assertEqual(eo.edit_operations("ab", "")["deletions"], 2)

    def test_gap_insertions_are_free(self):
        ops = eo.edit_operations("ab", "aXYb", [False, True, False])
        self.assertEqual((ops["distance"], ops["free_insertions"], ops["insertions"]),
                         (0, 2, 0))

    def test_word_operations(self):
        ops = eo.word_operations("eins zwei drei", "eins drei vier fünf")
        self.assertEqual(ops["distance"], 3)
        self.assertEqual(ops["insertions"] + ops["deletions"] + ops["substitutions"], 3)


# --------------------------------------------------------------------------
# Format, statistics, matching kinds
# --------------------------------------------------------------------------

FORMAT_DS = {"dataset_id": "x", "version": "1", "reference_version": "r",
             "dataset_fingerprint": "a" * 64, "reference_fingerprint": "b" * 64}


class TestResultFormat(unittest.TestCase):

    def rec(self, **kw):
        base = {"execution_status": "success", "eligibility": "eligible",
                "outcome": "correct", "automatic_outcome": "correct",
                "outcome_basis": "automatic"}
        return er.record("extraction", "D1", 1, {"field": "f"}, **{**base, **kw})

    def test_valid_envelope_and_deterministic_id(self):
        a = er.envelope("extraction", FORMAT_DS, {"c": 1}, {"s": 1}, [self.rec()])
        b = er.envelope("extraction", FORMAT_DS, {"c": 1}, {"s": 1}, [self.rec()])
        self.assertEqual(a["run_id"], b["run_id"])
        c = er.envelope("extraction", FORMAT_DS, {"c": 2}, {"s": 1}, [self.rec()])
        self.assertNotEqual(a["run_id"], c["run_id"])

    def test_rejects_conflated_states(self):
        bad = [self.rec(execution_status="technical_failure"),
               self.rec(eligibility="unannotated"),
               self.rec(outcome="correct", assessment={"status": "pending", "source": "x",
                                                       "proposed_outcome": "partial",
                                                       "provenance": {}}),
               self.rec(outcome="unreviewed")]
        for r in bad:
            with self.assertRaises(er.ResultFormatError):
                er.envelope("extraction", FORMAT_DS, {}, {}, [r])

    def test_rejects_duplicates_and_tampered_configuration(self):
        with self.assertRaises(er.ResultFormatError):
            er.envelope("extraction", FORMAT_DS, {}, {}, [self.rec(), self.rec()])
        env = er.envelope("extraction", FORMAT_DS, {"c": 1}, {}, [self.rec()])
        env["configuration"]["c"] = 2
        with self.assertRaises(er.ResultFormatError):
            er.validate(env)

    def test_layer_without_match_raises(self):
        with self.assertRaises(er.ResultFormatError):
            er.apply_layer([self.rec()], "x", [{
                "match": {"document_id": "nope"}, "to": "correct", "reason": "r",
                "assessment": {"status": "approved", "reviewer": {"id": "o", "role": "owner"},
                               "approved_at": "2026-12-15", "source": "test"}}])


class TestStats(unittest.TestCase):
    def test_ratio_and_prf(self):
        self.assertIsNone(st.ratio(1, 0))
        self.assertEqual(st.prf(2, 1, 1), {"tp": 2, "fp": 1, "fn": 1, "precision": 0.6667,
                                           "recall": 0.6667, "f1": 0.6667})

    def test_cluster_bootstrap_resamples_documents(self):
        recs = [{"document_id": f"D{i}", "ok": i % 2} for i in range(10) for _ in range(3)]
        ci = st.cluster_bootstrap(recs, lambda rs: sum(r["ok"] for r in rs), len)
        self.assertEqual((ci["estimate"], ci["documents"]), (0.5, 10))
        self.assertLessEqual(ci["low"], 0.5)
        self.assertGreaterEqual(ci["high"], 0.5)
        again = st.cluster_bootstrap(recs, lambda rs: sum(r["ok"] for r in rs), len)
        self.assertEqual(ci, again)
        # Identical documents: no between-document variation.
        same = [{"document_id": f"D{i}", "ok": 1} for i in range(5)]
        self.assertEqual(st.cluster_bootstrap(same, lambda rs: 1, len)["low"], 1.0)


class TestMatchingKinds(unittest.TestCase):
    def test_kinds_from_description(self):
        spec = json.loads((FIXTURE / "dataset.json").read_text(encoding="utf-8"))
        kinds = matching.kinds_for(spec["fields"])
        self.assertEqual(kinds.free_text, {"subject"})
        self.assertEqual(kinds.dates, {"due_date"})
        self.assertEqual(kinds.prose, {"subject", "items"})
        # Legacy defaults still apply to pilot field names without kinds.
        self.assertEqual(matching.compare_field("topic", "A", "B"), "unreviewed")
        self.assertEqual(matching.compare_field("subject", "A", "B"), "incorrect")
        self.assertEqual(matching.compare_field("subject", "A", "B", kinds=kinds), "unreviewed")
        self.assertEqual(matching.compare_field("due_date", "2030-01-15", "15.01.2030",
                                                kinds=kinds), "correct")


class TestStripAdditive(unittest.TestCase):
    """S6 additive record keys: dropped only where the old record lacks them."""

    OLD: ClassVar[dict] = {"component": "ocr", "outcome": "correct",
                           "input_ref": {"document_id": "SYN-1"}, "details": {"cer": 0.1}}

    def new(self) -> dict:
        return {"component": "ocr", "outcome": "correct",
                "input_ref": {"document_id": "SYN-1", "reference_sha256": "r",
                              "input_sha256": "i"},
                "details": {"cer": 0.1, "reference_quality": "reliable"}}

    def test_drops_additive_keys_the_old_record_lacks(self):
        counts: dict = {}
        out = er.strip_additive(self.new(), self.OLD, counts=counts)
        self.assertEqual(out, self.OLD)
        self.assertEqual(counts, {"S6:ocr.input_ref.reference_sha256": 1,
                                  "S6:ocr.input_ref.input_sha256": 1,
                                  "S6:ocr.details.reference_quality": 1})

    def test_input_not_modified(self):
        new = self.new()
        er.strip_additive(new, self.OLD)
        self.assertEqual(new, self.new())

    def test_key_present_in_both_is_kept_so_value_changes_are_seen(self):
        old = {**self.OLD, "details": {"cer": 0.1, "reference_quality": "reliable"}}
        new = self.new()
        new["details"]["reference_quality"] = "unreliable"
        out = er.strip_additive(new, old)
        self.assertEqual(out["details"]["reference_quality"], "unreliable")
        self.assertNotEqual(out, er.strip_additive(self.new(), old))

    def test_non_additive_changes_survive(self):
        for key, value in (("outcome", "incorrect"), ("new_key", 1)):
            new = {**self.new(), key: value}
            self.assertNotEqual(er.strip_additive(new, self.OLD), self.OLD)
        new = self.new()
        new["input_ref"]["unlisted"] = "x"
        self.assertIn("unlisted", er.strip_additive(new, self.OLD)["input_ref"])

    def test_other_component_keys_not_dropped(self):
        new = {"component": "extraction", "input_ref": {"sha256": "s"}}
        out = er.strip_additive(new, {"component": "extraction", "input_ref": {}})
        self.assertEqual(out, new)
