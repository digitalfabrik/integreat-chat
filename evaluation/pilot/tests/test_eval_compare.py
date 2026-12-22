"""Offline tests for the S5 generic comparison and checked value reviews (#518).

Synthetic data only: hand-built result envelopes of an invented dataset
("toy") with independently calculated expected values, and the non-pilot
``fixtures/synthetic_v1`` dataset for end-to-end and value-review tests.
No model requests.
"""
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dataset_spec as dsp
import eval_compare as ecmp
import eval_migrate as em
import eval_ocr as eo
import eval_results as er
import eval_stats as st
import eval_store as es
import evaluate
import ocr_quality_analysis as oqa

EVALUATION = Path(__file__).resolve().parents[2]
FIXTURE = EVALUATION / "fixtures" / "synthetic_v1"
RUNS = EVALUATION / "fixtures" / "synthetic_v1_runs"

DS = {"dataset_id": "toy", "version": "1", "reference_version": "r1",
      "dataset_fingerprint": "d" * 64, "reference_fingerprint": "f" * 64}
STORE = {"path": "store", "log_fingerprint": "L1", "versions": 1, "assessment_rules": "toy-r",
         "value_reviews": "checked", "value_review_rules": ["toy-r"], "store_layers": []}
FAST = {"bootstrap": {"resamples": 200}}


# --------------------------------------------------------------------------
# Hand-built result sets
# --------------------------------------------------------------------------

def ext(doc, rep, field, outcome, actual="a", expected="e", *, execution="success",
        eligibility="eligible", pending=None, ref_fp="R", rules_fp="Q"):
    """One extraction record; ``outcome`` None -> unresolved (or pending)."""
    scored = eligibility == "eligible" and execution == "success"
    basis = ("not_scored" if not scored else "automatic" if outcome
             else "pending_assessment" if pending else "unresolved")
    assessment = er.no_assessment()
    if pending:
        assessment = {"status": "pending", "source": "toy", "proposed_outcome": pending,
                      "provenance": {"assessment_id": "A-p", "decision_kind": "ai_proposal"}}
    details = {"field_type": "string", "matching": "exact",
               "matcher_status": outcome or "unreviewed"}
    if scored:
        details["binding"] = {"reference_fingerprint": ref_fp, "actual_fingerprint": actual,
                              "rules": {"matching_version": 1}, "rules_fingerprint": rules_fp,
                              "context": None}
    return er.record("extraction", doc, rep, {"field": field}, expected=expected,
                     actual=actual if scored else None, expected_normalized=expected,
                     actual_normalized=actual if scored else None, execution_status=execution,
                     eligibility=eligibility, automatic_outcome=outcome if scored else None,
                     outcome=outcome if scored else None, outcome_basis=basis,
                     assessment=assessment,
                     error="timeout" if execution == "technical_failure" else None,
                     details=details)


def env(component, records, *, dataset=DS, config=None, sources=None):
    base = {"classification": {"evaluator": "eval_classification", "format_version": 1,
                               "cohort": None, "model_configuration": {"model": "m1"}},
            "extraction": {"evaluator": "eval_extraction", "format_version": 1,
                           "scope": "extraction_only", "cohort": None,
                           "run_configurations": [{"model": "m1", "prompt_template_sha256": "p1"}],
                           "assessment_store": STORE},
            "ocr": {"evaluator": "eval_ocr", "format_version": 1, "cohort": None,
                    "reliability_rule": {}, "model_char_limit": 100, "critical_fields": [],
                    "ocr_configuration": {"pipeline": "p1"}}}[component]
    cfg = {**base, **(config or {})}
    return er.envelope(component, dataset, cfg, sources or {"batch": "b"}, records)


def extraction_pair(base_outcomes, cand_outcomes, cand_config=None):
    """Two runs over docs D1..Dn, one field per (doc, rep); outcomes per unit."""
    def build(outcomes):
        recs = []
        for (doc, rep, field), out in sorted(outcomes.items()):
            recs.append(ext(doc, rep, field, out, actual=f"{out}-{doc}-{rep}"))
        return recs
    return (env("extraction", build(base_outcomes)),
            env("extraction", build(cand_outcomes), config=cand_config))


def cls(doc, rep, expected, predicted, execution="success"):
    scored = execution in ("success", "invalid_output")
    out = ("correct" if predicted == expected else "incorrect") if scored else None
    return er.record("classification", doc, rep, {}, expected=expected, actual=predicted,
                     expected_normalized=expected, actual_normalized=predicted,
                     execution_status=execution, eligibility="eligible",
                     automatic_outcome=out, outcome=out,
                     outcome_basis="automatic" if scored else "not_scored",
                     details={"effective_label": predicted, "effective_outcome": out,
                              "confidence": 1.0, "attempts": 1, "technical_failures": 0,
                              "truncated": False, "production_path": None,
                              "group": "supported"})


REF = ("Das ist ein kurzer Testtext fuer die Seite eins mit genug Zeichen damit alles "
       "zuverlaessig bewertet wird und mehr als hundert Zeichen hat.")


def page(doc, n, hyp):
    details = {"reference_kind": "independent_transcription", "duration_s": 1.0,
               "empty_page": False, "fallback_html": False, "variant": "scan",
               **oqa.page_metrics(REF, hyp)}
    details["char_ops"] = eo.char_operations(REF, oqa.collapse(hyp))
    details["word_ops"] = eo.word_operations(REF, oqa.collapse(hyp))
    return er.record("ocr", doc, None, {"page": n}, execution_status="success",
                     eligibility="eligible", automatic_outcome="scored", outcome="scored",
                     outcome_basis="automatic", details=details)


def critical(doc, i, outcome, value="2030-01-15"):
    return er.record("ocr", doc, None, {"critical": i}, execution_status="success",
                     eligibility="eligible", automatic_outcome=outcome, outcome=outcome,
                     outcome_basis="automatic", expected=value,
                     details={"reference_kind": "independent_transcription", "kind": "date",
                              "status": outcome})


def unit(art, doc, rep, field):
    return next(u for u in art["changes"]["units"]
                if u["document_id"] == doc and u["repetition"] == rep
                and u["unit"] == {"field": field})


def metric(art, name, units="mutually_resolved"):
    return next(m for m in art["metrics"]["paired"][units]["metrics"] if m["metric"] == name)


# --------------------------------------------------------------------------
# Extraction comparisons
# --------------------------------------------------------------------------

class TestExtractionComparison(unittest.TestCase):

    def test_identical_runs(self):
        outs = {("D1", 1, "f"): "correct", ("D1", 2, "f"): "partial",
                ("D2", 1, "f"): "correct", ("D2", 2, "f"): "missing"}
        b, c = extraction_pair(outs, outs)
        art = ecmp.compare(b, c, FAST)
        self.assertEqual(art["status"], "compatible")
        self.assertEqual(art["changes"]["summary"], {"unchanged": 4})
        acc = metric(art, "strict_accuracy")
        self.assertEqual((acc["baseline"], acc["candidate"], acc["difference"]), (0.5, 0.5, 0.0))
        self.assertEqual(acc["change"], "no_change")
        est = art["statistics"]["estimates"]["accuracy"]
        self.assertEqual((est["difference"], est["low"], est["high"]), (0.0, 0.0, 0.0))

    def test_improved_and_degraded_runs_give_known_deltas(self):
        # Baseline 2/6 correct, candidate 4/6: +2/6 = 33.33 pp; one regression.
        base = {("D1", 1, "f"): "correct", ("D1", 1, "g"): "partial",
                ("D2", 1, "f"): "missing", ("D2", 1, "g"): "correct",
                ("D3", 1, "f"): "incorrect", ("D3", 1, "g"): "extra"}
        cand = {("D1", 1, "f"): "correct", ("D1", 1, "g"): "correct",
                ("D2", 1, "f"): "correct", ("D2", 1, "g"): "partial",
                ("D3", 1, "f"): "missing", ("D3", 1, "g"): "correct"}
        b, c = extraction_pair(base, cand)
        art = ecmp.compare(b, c, FAST)
        acc = metric(art, "strict_accuracy")
        self.assertEqual(acc["numerator"], {"baseline": 2, "candidate": 4})
        self.assertEqual(acc["denominator"], {"baseline": 6, "candidate": 6})
        self.assertAlmostEqual(acc["difference"], 2 / 6, places=6)
        self.assertEqual(acc["difference_pp"], 33.33)
        self.assertEqual(acc["change"], "improvement")
        err = metric(art, "strict_error_rate")
        self.assertEqual((err["direction"], err["change"]), ("lower is better", "improvement"))
        self.assertEqual(art["changes"]["summary"],
                         {"improved": 3, "regressed": 1, "changed_error": 1, "unchanged": 1})
        # Reverse direction: the same deltas with the opposite sign.
        rev = ecmp.compare(c, b, FAST)
        self.assertAlmostEqual(metric(rev, "strict_accuracy")["difference"], -2 / 6, places=6)
        self.assertEqual(rev["changes"]["summary"]["regressed"], 3)

    def test_outcome_transitions_and_matrix(self):
        base = {("D1", 1, "a"): "partial", ("D1", 1, "b"): "correct",
                ("D1", 1, "c"): "missing", ("D1", 1, "d"): "extra"}
        cand = {("D1", 1, "a"): "correct", ("D1", 1, "b"): "partial",
                ("D1", 1, "c"): "incorrect", ("D1", 1, "d"): "correct"}
        b, c = extraction_pair(base, cand)
        art = ecmp.compare(b, c, FAST)
        self.assertEqual(unit(art, "D1", 1, "a")["category"], "improved")
        self.assertEqual(unit(art, "D1", 1, "b")["category"], "regressed")
        self.assertEqual(unit(art, "D1", 1, "c")["category"], "changed_error")
        self.assertEqual(unit(art, "D1", 1, "d")["category"], "improved")
        tm = art["changes"]["transition_matrix"]
        cell = {(r, col): tm["matrix"][i][j] for i, r in enumerate(tm["states"])
                for j, col in enumerate(tm["states"])}
        self.assertEqual(cell[("partial", "correct")], 1)
        self.assertEqual(cell[("correct", "partial")], 1)
        self.assertEqual(cell[("missing", "incorrect")], 1)
        self.assertEqual(cell[("extra", "correct")], 1)
        self.assertEqual(sum(map(sum, tm["matrix"])), 4)

    def test_changed_output_without_changed_correctness(self):
        b = env("extraction", [ext("D1", 1, "f", "correct", actual="x")])
        c = env("extraction", [ext("D1", 1, "f", "correct", actual="y")])
        art = ecmp.compare(b, c, FAST)
        self.assertEqual(art["changes"]["summary"], {"unchanged_output_changed": 1})
        u = art["changes"]["units"][0]
        self.assertEqual((u["baseline_actual"], u["candidate_actual"]), ("x", "y"))
        for key in ("document_id", "filename", "component", "unit", "repetition", "expected",
                    "baseline_outcome", "candidate_outcome", "category",
                    "baseline_provenance", "candidate_provenance", "evidence",
                    "verified_causes", "hypotheses"):
            self.assertIn(key, u)

    def test_pending_assessments_are_never_correct_or_incorrect(self):
        b = env("extraction", [ext("D1", 1, "f", "correct"), ext("D1", 1, "g", "correct"),
                               ext("D2", 1, "f", "incorrect"), ext("D2", 1, "g", "correct")])
        c = env("extraction", [ext("D1", 1, "f", None, pending="correct"),
                               ext("D1", 1, "g", "correct"),
                               ext("D2", 1, "f", None),
                               ext("D2", 1, "g", "correct")])
        art = ecmp.compare(b, c, FAST)
        self.assertEqual(art["changes"]["summary"], {"unchanged": 2, "newly_unresolved": 2})
        self.assertEqual(unit(art, "D1", 1, "f")["candidate_outcome"], "pending")
        self.assertEqual(unit(art, "D2", 1, "f")["candidate_outcome"], "unresolved")
        p = art["pairing"]
        self.assertEqual((p["common_eligible_units"], p["common_resolved_units"]), (4, 2))
        self.assertEqual((p["candidate"]["pending"], p["candidate"]["unresolved_without_proposal"]),
                         (1, 1))
        # Accuracy only on mutually resolved units (2/2 both sides).
        acc = metric(art, "strict_accuracy")
        self.assertEqual((acc["baseline"], acc["candidate"]), (1.0, 1.0))
        # Bounds over the 4 common units: baseline 3/4 fixed; candidate [2/4, 4/4].
        ub = art["unresolved_bounds"]
        self.assertEqual((ub["baseline"]["lower"], ub["baseline"]["upper"]), (0.75, 0.75))
        self.assertEqual((ub["candidate"]["lower"], ub["candidate"]["upper"]), (0.5, 1.0))
        self.assertEqual(ub["difference_range"], [-0.25, 0.25])
        self.assertTrue(any("mutually resolved" in x for x in art["limitations"]))
        lb = metric(art, "lower_bound", "common_eligible")
        self.assertEqual(lb["numerator"], {"baseline": 3, "candidate": 2})

    def test_provisional_view_is_labelled_and_separate(self):
        b = env("extraction", [ext("D1", 1, "f", "incorrect")])
        c = env("extraction", [ext("D1", 1, "f", None, pending="correct")])
        art = ecmp.compare(b, c, {**FAST, "provisional": True})
        self.assertEqual(art["changes"]["summary"], {"newly_unresolved": 1})
        self.assertIn("PROVISIONAL", art["provisional"]["label"])
        self.assertEqual(art["provisional"]["changes"]["summary"], {"improved": 1})

    def test_unequal_execution_coverage_and_technical_failures(self):
        b = env("extraction", [ext("D1", 1, "f", "correct"), ext("D1", 2, "f", "correct"),
                               ext("D2", 1, "f", None, execution="technical_failure")])
        c = env("extraction", [ext("D1", 1, "f", "correct"),
                               ext("D1", 2, "f", None, execution="technical_failure"),
                               ext("D2", 1, "f", "correct")])
        art = ecmp.compare(b, c, FAST)
        self.assertEqual(art["changes"]["summary"], {"unchanged": 1, "new_technical_failure": 1,
                                                     "technical_failure_resolved": 1})
        p = art["pairing"]
        self.assertEqual((p["baseline"]["technical_failures"],
                          p["candidate"]["technical_failures"]), (1, 1))
        self.assertEqual((p["common_executed_units"], p["common_resolved_units"]), (1, 1))
        tf = metric(art, "technical_failure_rate", "common_eligible")
        self.assertEqual(tf["numerator"], {"baseline": 1, "candidate": 1})
        # Technical failures count as not correct in the bounds.
        ub = art["unresolved_bounds"]
        self.assertEqual((ub["baseline"]["upper"], ub["candidate"]["upper"]),
                         (round(2 / 3, 4), round(2 / 3, 4)))

    def test_missing_records_and_eligibility_changes(self):
        b = env("extraction", [ext("D1", 1, "f", "correct"), ext("D1", 1, "g", "correct"),
                               ext("D2", 1, "f", "correct")])
        c = env("extraction", [ext("D1", 1, "f", "correct"),
                               ext("D1", 1, "g", None, eligibility="excluded"),
                               ext("D3", 1, "f", "correct")])
        art = ecmp.compare(b, c, FAST)
        p = art["pairing"]
        self.assertEqual((p["only_in_baseline"], p["only_in_candidate"]), (1, 1))
        self.assertEqual(p["eligibility_differs"], 1)
        self.assertEqual(art["changes"]["summary"],
                         {"unchanged": 1, "eligibility_changed": 1, "only_in_baseline": 1,
                          "only_in_candidate": 1})
        self.assertIn("excluded: None", json.dumps(p["candidate"]["excluded"]))
        self.assertTrue(any("Unmatched units" in x for x in art["limitations"]))

    def test_duplicate_records_are_refused(self):
        b = env("extraction", [ext("D1", 1, "f", "correct")])
        c = env("extraction", [ext("D1", 1, "f", "correct")])
        c["records"].append(dict(c["records"][0]))
        art = ecmp.compare(b, c, FAST)
        self.assertEqual(art["status"], "refused")
        self.assertIn("duplicate", " ".join(art["compatibility"]["incompatibilities"]))
        self.assertNotIn("metrics", art)

    def test_repeated_predictions_are_clustered_by_document(self):
        # Two documents x 3 repetitions; the bootstrap counts 2 documents.
        base = {(d, r, "f"): "correct" if d == "D1" else "incorrect"
                for d in ("D1", "D2") for r in (1, 2, 3)}
        cand = {(d, r, "f"): "correct" for d in ("D1", "D2") for r in (1, 2, 3)}
        b, c = extraction_pair(base, cand)
        art = ecmp.compare(b, c, FAST)
        est = art["statistics"]["estimates"]["accuracy"]
        self.assertEqual((est["documents"], est["paired_units"]), (2, 6))
        self.assertTrue(est["small_sample"])
        rows = {r["document_id"]: r for r in art["changes"]["per_document"]}
        self.assertEqual(rows["D2"]["repetitions"], 3)
        self.assertEqual(rows["D2"]["correct_difference"], 3)
        self.assertEqual(rows["D1"]["correct_difference"], 0)

    def test_annotations_keep_verified_causes_apart_from_hypotheses(self):
        b, c = extraction_pair({("D1", 1, "f"): "correct"}, {("D1", 1, "f"): "missing"})
        notes = [{"document_id": "D1", "repetition": 1, "unit": {"field": "f"},
                  "cause": "input cut off", "status": "verified", "source": "review R1"},
                 {"document_id": "D1", "repetition": 1, "unit": {"field": "f"},
                  "cause": "OCR noise", "status": "hypothesis", "source": "heuristic"}]
        u = ecmp.compare(b, c, {**FAST, "annotations": notes})["changes"]["units"][0]
        self.assertEqual([n["cause"] for n in u["verified_causes"]], ["input cut off"])
        self.assertEqual([n["cause"] for n in u["hypotheses"]], ["OCR noise"])
        bare = ecmp.compare(b, c, FAST)["changes"]["units"][0]
        self.assertEqual((bare["verified_causes"], bare["hypotheses"]), ([], []))


# --------------------------------------------------------------------------
# Compatibility
# --------------------------------------------------------------------------

class TestCompatibility(unittest.TestCase):

    def base(self, **cand):
        return extraction_pair({("D1", 1, "f"): "correct", ("D2", 1, "f"): "correct"},
                               {("D1", 1, "f"): "correct", ("D2", 1, "f"): "partial"}, **cand)

    def verdicts(self, art):
        return {c["check"]: c["verdict"] for c in art["compatibility"]["checks"]}

    def test_model_and_prompt_differences_are_intentional_when_declared(self):
        b, c = self.base(cand_config={"run_configurations": [
            {"model": "m2", "prompt_template_sha256": "p2"}]})
        art = ecmp.compare(b, c, {**FAST, "variables": ["model", "prompt"]})
        v = self.verdicts(art)
        self.assertEqual(art["status"], "compatible")
        self.assertEqual((v["experimental.model"], v["experimental.prompt"]),
                         ("intentional", "intentional"))
        undeclared = ecmp.compare(b, c, {**FAST, "variables": ["model"]})
        self.assertEqual(undeclared["status"], "compatible")
        self.assertEqual(self.verdicts(undeclared)["experimental.prompt"], "undeclared")
        self.assertTrue(any("Undeclared" in x for x in undeclared["limitations"]))
        strict = ecmp.compare(b, c, {**FAST, "variables": ["model"], "strict_variables": True})
        self.assertEqual(strict["status"], "refused")

    def test_run_configuration_without_values_is_not_a_difference(self):
        # A record without a readable run.json carries a run configuration whose
        # values are all None; it is no second configuration of the run.
        missing = {"model": None, "prompt_template_sha256": None}
        b, c = self.base(cand_config={"run_configurations": [
            {"model": "m2", "prompt_template_sha256": "p1"}, missing]})
        art = ecmp.compare(b, c, {**FAST, "variables": ["model"], "strict_variables": True})
        v = self.verdicts(art)
        self.assertEqual(art["status"], "compatible")
        self.assertEqual(v["experimental.model"], "intentional")
        self.assertNotIn("experimental.prompt", v)
        self.assertEqual(v["run_configuration_records.candidate"], "warning")
        self.assertNotIn("run_configuration_records.baseline", v)
        self.assertTrue(any("without recorded values" in w
                            for w in art["compatibility"]["warnings"]))
        self.assertEqual(ecmp.missing_run_configurations(c), 1)
        self.assertEqual(ecmp.missing_run_configurations(b), 0)

    def test_partially_recorded_run_configuration_is_still_compared(self):
        # Only entries without any value are ignored: a recorded difference next
        # to a missing value is still refused under strict variables.
        b, c = self.base(cand_config={"run_configurations": [
            {"model": "m1", "prompt_template_sha256": "p1"},
            {"model": None, "prompt_template_sha256": "p2"}]})
        art = ecmp.compare(b, c, {**FAST, "variables": ["model"], "strict_variables": True})
        self.assertEqual(art["status"], "refused")
        self.assertIn("experimental.prompt", " ".join(art["compatibility"]["incompatibilities"]))
        self.assertEqual(ecmp.missing_run_configurations(c), 0)

    def test_declared_variable_not_recorded_rests_on_the_declaration(self):
        b, c = self.base()
        art = ecmp.compare(b, c, {**FAST, "variables": ["input"], "declared": {
            "input": {"baseline": "prepared text", "candidate": "OCR text"}}})
        self.assertEqual(self.verdicts(art)["experimental.input"], "declared_not_recorded")

    def test_input_fingerprints_are_detected(self):
        b, c = self.base()
        for r in c["records"]:
            r["input_ref"] = {"sha256": "other"}
        for r in b["records"]:
            r["input_ref"] = {"sha256": "same"}
        art = ecmp.compare(b, c, {**FAST, "variables": ["input"]})
        self.assertEqual(self.verdicts(art)["experimental.input"], "intentional")

    def test_incompatible_references_are_refused(self):
        b, c = self.base()
        c2 = env("extraction", c["records"], dataset={**DS, "reference_fingerprint": "x" * 64})
        art = ecmp.compare(b, c2, FAST)
        self.assertEqual(art["status"], "refused")
        msg = " ".join(art["compatibility"]["incompatibilities"])
        self.assertIn("dataset_fingerprints", msg)
        self.assertIn("matched_subset", msg)
        self.assertNotIn("metrics", art)

    def test_incompatible_evaluation_rules_are_refused(self):
        b, c = self.base(cand_config={"scope": "full_document"})
        self.assertIn("evaluation_mode.scope",
                      " ".join(ecmp.compare(b, c, FAST)["compatibility"]["incompatibilities"]))
        b, c = self.base(cand_config={"assessment_store": {**STORE, "assessment_rules": "x"}})
        art = ecmp.compare(b, c, {**FAST, "variables": ["assessments"]})
        self.assertIn("assessment_rules", " ".join(art["compatibility"]["incompatibilities"]))
        b, c = self.base()
        for r in c["records"]:
            r["details"]["matching"] = "free_text"
        c = env("extraction", c["records"])
        self.assertIn("field_definitions",
                      " ".join(ecmp.compare(b, c, FAST)["compatibility"]["incompatibilities"]))

    def test_component_mismatch_is_refused(self):
        b, _ = self.base()
        c = env("classification", [cls("D1", 1, "x", "x")])
        art = ecmp.compare(b, c, FAST)
        self.assertEqual(art["status"], "refused")
        self.assertIn("component", art["compatibility"]["incompatibilities"][0])

    def test_assessment_snapshots_need_rescoring_or_declaration(self):
        b, c = self.base(cand_config={"assessment_store": {**STORE, "log_fingerprint": "L2"}})
        refused = ecmp.compare(b, c, FAST)
        self.assertEqual(refused["status"], "refused")
        self.assertIn("rescore", " ".join(refused["compatibility"]["incompatibilities"]))
        ok = ecmp.compare(b, c, {**FAST, "variables": ["assessments"]})
        self.assertEqual(self.verdicts(ok)["assessment_state"], "intentional")

    def test_historical_value_review_binding_is_flagged(self):
        b, c = self.base(cand_config={"assessment_store": {**STORE, "value_reviews": "store"}})
        art = ecmp.compare(b, c, {**FAST, "variables": ["assessments"]})
        self.assertEqual(self.verdicts(art)["value_review_binding.candidate"], "warning")
        self.assertTrue(any("historical matcher binding" in x for x in art["limitations"]))

    def test_matched_subset_pairs_only_demonstrably_equal_units(self):
        b = env("extraction", [ext("D1", 1, "f", "correct", ref_fp="R1"),
                               ext("D1", 1, "g", "correct", ref_fp="R2"),
                               ext("D2", 1, "f", "incorrect", ref_fp="R3", rules_fp="Q")])
        c = env("extraction", [ext("D1", 1, "f", "incorrect", ref_fp="R1"),
                               ext("D1", 1, "g", "correct", ref_fp="CHANGED"),
                               ext("D2", 1, "f", "correct", ref_fp="R3", rules_fp="Q2")],
                dataset={**DS, "reference_version": "r2", "reference_fingerprint": "g" * 64})
        self.assertEqual(ecmp.compare(b, c, FAST)["status"], "refused")
        art = ecmp.compare(b, c, {**FAST, "mode": "matched_subset"})
        self.assertEqual(art["status"], "matched_subset")
        self.assertIn("MATCHED-SUBSET", art["label"])
        self.assertEqual(art["pairing"]["matched_subset_exclusions"],
                         {"reference value differs": 1, "evaluation rules differ": 1})
        self.assertEqual(art["pairing"]["common_eligible_units"], 1)
        acc = metric(art, "strict_accuracy")
        self.assertEqual(acc["denominator"], {"baseline": 1, "candidate": 1})
        self.assertEqual(acc["difference"], -1.0)
        self.assertEqual(unit(art, "D1", 1, "g")["category"], "not_comparable")
        self.assertTrue(any("Matched-subset" in x for x in art["limitations"]))

    def test_invalid_envelope_is_refused(self):
        b, c = self.base()
        c["format_version"] = 99
        art = ecmp.compare(b, c, FAST)
        self.assertEqual(art["status"], "refused")
        self.assertIn("valid result envelope", art["compatibility"]["incompatibilities"][0])

    def test_unknown_settings_are_rejected(self):
        b, c = self.base()
        with self.assertRaises(ecmp.ComparisonError):
            ecmp.compare(b, c, {"variables": ["weather"]})
        with self.assertRaises(ecmp.ComparisonError):
            ecmp.compare(b, c, {"mode": "loose"})


# --------------------------------------------------------------------------
# Classification and OCR
# --------------------------------------------------------------------------

class TestClassificationComparison(unittest.TestCase):

    def test_label_changes(self):
        b = env("classification", [cls("D1", 1, "x", "x"), cls("D1", 2, "x", "x"),
                                   cls("D2", 1, "y", "z"), cls("D2", 2, "y", "y")])
        c = env("classification", [cls("D1", 1, "x", "y"), cls("D1", 2, "x", "x"),
                                   cls("D2", 1, "y", "x"), cls("D2", 2, "y", "y")])
        art = ecmp.compare(b, c, FAST, taxonomies=(["x", "y", "z"], ["x", "y", "z"]))
        self.assertEqual(art["changes"]["summary"],
                         {"regressed": 1, "unchanged_output_changed": 1, "unchanged": 2})
        acc = metric(art, "accuracy")
        self.assertEqual((acc["numerator"], acc["denominator"]),
                         ({"baseline": 3, "candidate": 2}, {"baseline": 4, "candidate": 4}))
        self.assertEqual(acc["difference_pp"], -25.0)
        self.assertEqual(acc["change"], "deterioration")
        rows = {r["document_id"]: r for r in art["changes"]["per_document"]}
        self.assertEqual(rows["D1"]["regressed"], 1)

    def test_taxonomy_difference_is_refused(self):
        b = env("classification", [cls("D1", 1, "x", "x")])
        c = env("classification", [cls("D1", 1, "x", "x")])
        art = ecmp.compare(b, c, FAST, taxonomies=(["x", "y"], ["x", "z"]))
        self.assertIn("taxonomy", art["compatibility"]["incompatibilities"][0])

    def test_effective_view(self):
        b = env("classification", [cls("D1", 1, "x", "x")])
        rec = cls("D1", 1, "x", "y")
        rec["details"].update(effective_label="x", effective_outcome="correct")
        c = env("classification", [rec])
        self.assertEqual(ecmp.compare(b, c, FAST)["changes"]["summary"], {"regressed": 1})
        eff = ecmp.compare(b, c, {**FAST, "view": "effective"})
        self.assertEqual(eff["changes"]["summary"], {"unchanged": 1})


class TestOcrComparison(unittest.TestCase):

    def test_lower_error_rate_is_an_improvement(self):
        one_error = REF.replace("kurzer", "kurzar")
        two_errors = one_error.replace("Seite", "Seita")
        b = env("ocr", [page("D1", 1, two_errors), page("D2", 1, REF),
                        critical("D1", 1, "corrupted"), critical("D2", 1, "exact")])
        c = env("ocr", [page("D1", 1, one_error), page("D2", 1, REF),
                        critical("D1", 1, "exact"), critical("D2", 1, "exact")],
                config={"ocr_configuration": {"pipeline": "p2"}})
        art = ecmp.compare(b, c, {**FAST, "variables": ["component_configuration"]})
        self.assertEqual(art["status"], "compatible")
        cer = metric(art, "cer_micro")
        n = 2 * len(REF)  # reference characters of both pages
        self.assertEqual((cer["baseline"], cer["candidate"]), (round(2 / n, 4), round(1 / n, 4)))
        self.assertEqual(cer["direction"], "lower is better")
        self.assertEqual(cer["change"], "improvement")
        crit = metric(art, "critical_exact_rate[date]")
        self.assertEqual((crit["baseline"], crit["candidate"], crit["change"]),
                         (0.5, 1.0, "improvement"))
        cats = {(u["document_id"], json.dumps(u["unit"])): u["category"]
                for u in art["changes"]["units"]}
        self.assertEqual(cats[("D1", '{"page": 1}')], "improved")
        self.assertEqual(cats[("D2", '{"page": 1}')], "unchanged")
        self.assertEqual(cats[("D1", '{"critical": 1}')], "improved")
        est = art["statistics"]["estimates"]["cer_micro"]
        self.assertAlmostEqual(est["difference"], -1 / n, places=4)
        rev = ecmp.compare(c, b, {**FAST, "variables": ["component_configuration"]})
        self.assertEqual(metric(rev, "cer_micro")["change"], "deterioration")


# --------------------------------------------------------------------------
# Statistics
# --------------------------------------------------------------------------

class TestPairedBootstrap(unittest.TestCase):

    def test_constant_difference_gives_a_degenerate_interval(self):
        parts = [(f"D{i}", 1, 2, 2, 2) for i in range(12)]
        r = st.paired_cluster_bootstrap(parts, resamples=300)
        self.assertEqual((r["difference"], r["low"], r["high"]), (0.5, 0.5, 0.5))
        self.assertFalse(r["small_sample"])
        self.assertTrue(r["interval_excludes_zero"])

    def test_documents_are_resampled_with_their_units(self):
        parts = [("D1", 10, 10, 10, 10), ("D2", 0, 10, 10, 10), ("D3", 5, 10, 5, 10)]
        r = st.paired_cluster_bootstrap(parts, resamples=500, seed=1)
        self.assertEqual(r["documents"], 3)
        self.assertAlmostEqual(r["difference"], 10 / 30, places=4)
        # A resample can only contain whole documents: differences are k/3 * 1.0
        # for k = number of draws of D2; the interval lies within [0, 1].
        self.assertTrue(0 <= r["low"] <= r["difference"] <= r["high"] <= 1)
        self.assertEqual(r, st.paired_cluster_bootstrap(parts, resamples=500, seed=1))

    def test_small_and_undefined_samples(self):
        one = st.paired_cluster_bootstrap([("D1", 1, 2, 2, 2)])
        self.assertEqual((one["low"], one["high"]), (None, None))
        self.assertIn("fewer than two", one["reason"])
        none = st.paired_cluster_bootstrap([])
        self.assertIsNone(none["difference"])
        self.assertIn("undefined", none["reason"])
        # Candidate denominator 0 in one document: resamples of only that
        # document are undefined and counted.
        r = st.paired_cluster_bootstrap([("D1", 1, 1, 0, 0), ("D2", 1, 1, 1, 1)],
                                        resamples=400, seed=3)
        self.assertGreater(r["undefined_resamples"], 0)
        self.assertTrue(r["small_sample"])


# --------------------------------------------------------------------------
# Determinism and artifacts
# --------------------------------------------------------------------------

class TestArtifacts(unittest.TestCase):

    def test_deterministic_output(self):
        b, c = extraction_pair({("D1", 1, "f"): "correct", ("D2", 1, "f"): "partial",
                                ("D3", 1, "f"): "missing"},
                               {("D1", 1, "f"): "partial", ("D2", 1, "f"): "correct",
                                ("D3", 1, "f"): "correct"})
        a1, a2 = ecmp.compare(b, c, FAST), ecmp.compare(b, c, FAST)
        self.assertEqual(er.canonical(a1), er.canonical(a2))
        self.assertTrue(a1["comparison_id"].startswith("C-"))
        with tempfile.TemporaryDirectory() as tmp:
            ecmp.write(a1, Path(tmp) / "one")
            ecmp.write(a2, Path(tmp) / "two")
            for name in ("comparison.json", "COMPARISON.md"):
                self.assertEqual((Path(tmp) / "one" / name).read_bytes(),
                                 (Path(tmp) / "two" / name).read_bytes())
            with self.assertRaises(FileExistsError):
                ecmp.write(a1, Path(tmp) / "one")
        self.assertEqual(a1["format"], ecmp.COMPARISON_FORMAT)
        for key in ("baseline", "candidate", "compatibility", "pairing", "metrics", "changes",
                    "statistics", "limitations", "settings"):
            self.assertIn(key, a1)

    def test_library_has_no_dataset_specific_identifiers(self):
        source = (Path(ecmp.__file__)).read_text(encoding="utf-8")
        # Built from parts so this test file itself names no dataset identifier.
        for needle in ("E2" + "_", "e2" + "_28", "batch_" + "2026", "verdi" + "gado"):
            self.assertNotIn(needle, source)


# --------------------------------------------------------------------------
# Synthetic dataset (non-pilot): checked value reviews, rescoring, CLI
# --------------------------------------------------------------------------

RULES = "syn-rules-1"
VR_RULES = "syn-value-reviews-1"
OWNER = {"id": "tester", "role": "dataset owner"}
DAY = "2026-12-04"
SUBJECT = "extraction/SYN-A1/r2/field=subject"
CHECKED = {"store": "store", "assessment_rules": RULES, "value_reviews": "checked",
           "value_review_rules": [VR_RULES]}


class SyntheticCase(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "ds"
        shutil.copytree(FIXTURE, self.root)
        shutil.copytree(RUNS / "overlay", self.root, dirs_exist_ok=True)
        dsp.write_lock(dsp.load(self.root))
        self.ds = dsp.load(self.root)
        self.store = es.AssessmentStore.create(self.root / "store", "synthetic_v1")

    def review(self, actual="Erinnerung an Zahlung", reference="Zahlungserinnerung",
               rules=VR_RULES, scope="extraction_only", item_decisions=None, **values):
        base = {"context": es.context_spec("none", None, "bound to the reviewed value"),
                "status": "approved", "decision_kind": "unknown", "approved_outcome": "correct",
                "provenance_gaps": ["reviewer"], "source": {"kind": "test", "key": actual},
                "item_decisions": {"kind": "value_review", **(item_decisions or {})}}
        base.update(values)
        rec = em.build(self.ds, "SYN-A1", "subject", reference, actual, scope=scope,
                       assessment_rules=rules, **base)
        self.store.import_assessment(rec)
        if rec["status"] != "approved":
            return rec
        # An imported approval is a claim; the owner confirms it in the store.
        res = self.store.correct(rec["assessment_id"], rec["approved_outcome"], OWNER, DAY,
                                 "confirmed by the owner")
        return self.store.by_id[res["assessment_id"]]

    def evaluate(self, config=CHECKED):
        store = es.AssessmentStore(self.root / "store")
        self.store = store
        return evaluate.evaluate_extraction(self.ds, ["batch_syn_ext"], config=config)

    def slot(self, env_, rid=SUBJECT):
        return next(r for r in env_["records"] if r["record_id"] == rid)


class TestCheckedValueReviews(SyntheticCase):

    def test_compatible_review_applies_to_the_exact_value(self):
        rec = self.review()
        env_, met = self.evaluate()
        s = self.slot(env_)
        self.assertEqual((s["outcome"], s["outcome_basis"]), ("correct", "value_review"))
        res = s["details"]["value_review_resolution"]
        self.assertEqual((res["verdict"], res["applied"], res["scope"]),
                         ("applied", rec["assessment_id"], "exact_value"))
        self.assertEqual(res["candidates"][0]["provenance_gaps"], ["reviewer"])
        self.assertEqual(env_["configuration"]["assessment_store"]["value_review_rules"],
                         [VR_RULES])
        self.assertNotIn("value_reviews", met)  # checked mode carries no warning label

    def test_approved_variant_applies_only_to_the_identical_variant(self):
        self.review(actual="Mahnung", item_decisions={
            "approved_actual_variants": ["Erinnerung an Zahlung"]})
        s = self.slot(self.evaluate()[0])
        self.assertEqual((s["outcome"], s["outcome_basis"]), ("correct", "value_review"))
        self.assertEqual(s["details"]["value_review_resolution"]["scope"], "value_items")
        # r1 equals the reference after normalisation: automatic, review not needed.
        other = self.slot(self.evaluate()[0], "extraction/SYN-A1/r1/field=subject")
        self.assertEqual((other["outcome"], other["outcome_basis"]), ("correct", "automatic"))

    def assert_not_applied(self, reason):
        s = self.slot(self.evaluate()[0])
        res = s["details"]["value_review_resolution"]
        self.assertEqual(res["verdict"], "not_applied")
        self.assertIn(reason, " ".join(res["candidates"][0]["reasons"]))
        self.assertIsNone(s["outcome"])  # semantic decision needed again
        self.assertEqual(s["outcome_basis"], "unresolved")

    def test_changed_reference_blocks_reuse(self):
        self.review(reference="Alte Zahlungserinnerung")
        self.assert_not_applied("reference value changed")

    def test_rule_set_not_accepted_blocks_reuse(self):
        self.review(rules="another-rule-set")
        self.assert_not_applied("not accepted")

    def test_other_scope_blocks_reuse(self):
        self.review(scope="full_document")
        self.assert_not_applied("scope")

    def test_input_bound_review_needs_the_same_input(self):
        self.review(context=es.context_spec("input_text", {"input_sha256": "different",
                                                           "truncated": False}, "test"))
        self.assert_not_applied("input differs")

    def test_input_bound_review_on_the_same_input_applies(self):
        self.review(context=es.context_spec("input_text", {"input_sha256": "syn",
                                                           "truncated": False}, "test"))
        s = self.slot(self.evaluate()[0])
        self.assertEqual(s["details"]["value_review_resolution"]["verdict"], "applied")

    def test_pending_review_is_not_applied(self):
        self.review(status="pending", approved_outcome=None, proposed_outcome="correct")
        s = self.slot(self.evaluate()[0])
        self.assertEqual(s["details"]["value_review_resolution"]["candidates"][0]["verdict"],
                         "not_approved")
        self.assertIsNone(s["outcome"])

    def test_conflicting_reviews_are_not_applied(self):
        self.review()
        # A contradicting review of the same value is refused by the store ...
        clash = em.build(self.ds, "SYN-A1", "subject", "Zahlungserinnerung",
                         "Erinnerung an Zahlung", scope="extraction_only",
                         assessment_rules=VR_RULES, approved_outcome="partial",
                         status="approved", decision_kind="unknown",
                         context=es.context_spec("none", None, "test"),
                         item_decisions={"kind": "value_review"},
                         source={"kind": "test", "key": "second"})
        self.assertEqual(self.store.import_assessment(clash)["result"], "conflict")
        # ... a second compatible review of another value that also covers the
        # slot (approved variant) makes the slot ambiguous: neither applies.
        self.review(actual="Mahnung", item_decisions={
            "approved_actual_variants": ["Erinnerung an Zahlung"]})
        s = self.slot(self.evaluate()[0])
        self.assertEqual(s["details"]["value_review_resolution"]["verdict"], "conflict")
        self.assertIsNone(s["outcome"])

    def test_historical_binding_bypasses_the_rules_check_and_is_labelled(self):
        self.review(rules="another-rule-set")
        historical = {**CHECKED, "value_reviews": "store", "legacy_reproduction": True}
        env_, met = self.evaluate(historical)
        s = self.slot(env_)
        self.assertEqual(s["outcome_basis"], "value_review")  # S4 behaviour, reproduction only
        self.assertIn("HISTORICAL", met["value_reviews"]["label"])
        checked_env = self.evaluate()[0]
        self.assertIsNone(self.slot(checked_env)["outcome"])
        self.assertIn("LEGACY REPRODUCTION", met["approval_policy"]["label"])
        # A legacy reproduction is never compared with validated results.
        art = ecmp.compare(env_, checked_env, {**FAST, "variables": ["assessments"]})
        self.assertEqual(art["status"], "refused")
        checks = {c["check"]: c for c in art["compatibility"]["checks"]}
        self.assertEqual(checks["approval_policy"]["verdict"], "incompatible")
        self.assertIn("value_review_binding.baseline", checks)

    def test_default_accepts_only_the_assessment_rule_set(self):
        self.review()
        default = {"store": "store", "assessment_rules": RULES}
        s = self.slot(self.evaluate(default)[0])
        self.assertEqual(s["details"]["value_review_resolution"]["verdict"], "not_applied")


class TestSyntheticEndToEnd(SyntheticCase):

    def proposal(self):
        rec = em.build(self.ds, "SYN-A1", "subject", "Zahlungserinnerung",
                       "Erinnerung an Zahlung", scope="extraction_only", assessment_rules=RULES,
                       context=es.context_spec("none", None, "test"), status="pending",
                       decision_kind="ai_proposal", proposed_outcome="correct",
                       source={"kind": "test", "key": "p1"})
        return self.store.import_assessment(rec)

    def test_rescoring_with_a_common_snapshot(self):
        prop = self.proposal()
        before, _ = self.evaluate(CHECKED)
        self.store.approve(prop["assessment_id"], OWNER, DAY)
        after, _ = self.evaluate(CHECKED)
        self.assertEqual(ecmp.compare(before, after, FAST)["status"], "refused")
        # Before/after semantic review as the compared variable.
        review = ecmp.compare(before, after, {**FAST, "variables": ["assessments"]})
        self.assertEqual(unit(review, "SYN-A1", 2, "subject")["category"], "newly_resolved")
        # Both rescored with the current store: one common snapshot, no change.
        art = evaluate.compare_results(before, after, FAST, self.ds, rescore_config=CHECKED)
        self.assertEqual(art["status"], "compatible")
        self.assertEqual(art["baseline"]["assessment_state"],
                         art["candidate"]["assessment_state"])
        self.assertFalse(set(art["changes"]["summary"]) & {
            "improved", "regressed", "changed_error", "newly_resolved", "newly_unresolved"})
        self.assertEqual(unit(art, "SYN-A1", 2, "subject")["category"], "unchanged")
        self.assertEqual(art["baseline"]["rescored_from"], before["run_id"])
        self.assertEqual(art["changes"]["units"][0]["filename"],
                         self.ds.documents[art["changes"]["units"][0]["document_id"]].filename)

    def test_cli_compare_and_refusal(self):
        env_, _ = self.evaluate(CHECKED)
        out = self.tmp / "eval"
        evaluate.write_outputs(out, env_, {})
        settings = self.tmp / "settings.json"
        settings.write_text(json.dumps(FAST), encoding="utf-8")
        with redirect_stdout(StringIO()):
            code = evaluate.main(["compare", str(out / "results.json"), str(out / "results.json"),
                                  "--out", str(self.tmp / "cmp"), "--settings", str(settings),
                                  "--dataset", str(self.root)])
        self.assertEqual(code, 0)
        art = json.loads((self.tmp / "cmp" / "comparison.json").read_text(encoding="utf-8"))
        self.assertEqual(art["status"], "compatible")
        self.assertIn("unchanged", art["changes"]["summary"])
        self.assertTrue((self.tmp / "cmp" / "COMPARISON.md").is_file())
        other = er.read(out / "results.json")
        other = er.envelope("extraction", {**other["dataset"], "reference_fingerprint": "x"},
                            other["configuration"], other["sources"], other["records"])
        er.write(other, self.tmp / "other" / "results.json")
        err = StringIO()
        with redirect_stdout(StringIO()), redirect_stderr(err):
            code = evaluate.main(["compare", str(out / "results.json"),
                                  str(self.tmp / "other" / "results.json"),
                                  "--out", str(self.tmp / "refused")])
        self.assertEqual(code, 2)
        self.assertIn("dataset_fingerprints", err.getvalue())
        refused = json.loads((self.tmp / "refused" / "comparison.json").read_text("utf-8"))
        self.assertEqual(refused["status"], "refused")

    def test_classification_of_the_synthetic_dataset(self):
        env_, _ = evaluate.evaluate_classification(
            self.ds, self.root / "runs" / "classifier_batches" / "batch_syn_cls")
        art = evaluate.compare_results(env_, env_, FAST, self.ds)
        self.assertEqual(art["status"], "compatible")
        self.assertEqual(metric(art, "accuracy")["difference"], 0.0)


if __name__ == "__main__":
    unittest.main()
