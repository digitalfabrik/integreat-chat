"""One approval policy for every assessment entry point (#518, P1 regression).

Entry points that let a stored assessment change a result:

- primary metrics (``StoreResolver`` through ``evaluate_extraction``);
- value reviews, checked mode (``ValueReviewGate``);
- correction layers (``layer_records``);
- rescoring of saved responses (``rescore_extraction``).

Each is tested against forged actions, missing approval metadata, AI
reviewers, pending and rejected records, stores without an origins log, and
valid approvals that a person recorded in the store. File-based and
self-declared approvals are refused outside an explicitly identified legacy
reproduction, which is labelled and never compared with validated results.
"""
import json
import sys
import unittest
from pathlib import Path
from typing import ClassVar

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_eval_store import CONFIG, DAY, OWNER, RULES, SUBJECT, StoreCase

import eval_store as es
import evaluate

AI = {"id": "model-x", "role": "assistant"}
VALUE_REVIEW = {"item_decisions": {"kind": "value_review"}}
PATHS = {
    # name: (config, values of the tested record, how a slot shows the effect)
    "primary": (CONFIG, {}, "approved_assessment"),
    "value_review_checked": ({**CONFIG, "value_reviews": "checked",
                              "value_review_rules": [RULES]}, VALUE_REVIEW, "value_review"),
    "layer": ({**CONFIG, "store_layers": ["correction"]},
              {"layer": "correction", "approved_outcome": "partial"}, "layer"),
    "rescore": (CONFIG, {}, "approved_assessment"),
}


class TestApprovalEligibility(StoreCase):

    # -- how a record enters the store ------------------------------------------
    def forged_decide(self, values):
        rec = self.assessment(action="decide", key="forged", **values)
        self.assertEqual(self.store.import_assessment(rec)["result"], "added")

    def forged_import_human_metadata(self, values):
        self.store.import_assessment(self.assessment(key="forged", **values))

    def missing_approval_metadata(self, values):
        self.store.import_assessment(self.assessment(
            key="bare", reviewer=None, approved_at=None, created_at=None, **values))

    def ai_reviewer_import(self, values):
        self.store.import_assessment(self.assessment(key="ai", reviewer=AI, **values))

    def ai_reviewer_approve(self, values):
        p = self.pending(values)
        with self.assertRaises(es.AssessmentError):
            self.store.approve(p["assessment_id"], AI, DAY)

    def pending(self, values):
        outcome = values.get("approved_outcome", "correct")
        rest = {k: v for k, v in values.items() if k != "approved_outcome"}
        p = self.proposal(key="pending", proposed_outcome=outcome,
                          rationale="proposed decision", **rest)
        self.store.import_assessment(p)
        return p

    def rejected(self, values):
        p = self.pending(values)
        self.store.reject(p["assessment_id"], OWNER, DAY, "not accepted")

    def legacy_store_without_origins(self, values):
        self.confirmed_correct(values)
        (self.store.root / es.ORIGINS).unlink()
        self.store = es.AssessmentStore(self.store.root)

    def confirmed_correct(self, values):
        self.confirm(self.assessment(key="claim", rationale="decision", **values))

    def confirmed_approve(self, values):
        p = self.pending(values)
        self.store.approve(p["assessment_id"], OWNER, DAY)

    def confirmed_decide(self, values):
        if values.get("layer") or values.get("item_decisions"):
            # decide records primary decisions, not layers or value reviews
            raise unittest.SkipTest("decide does not apply to this path")
        template = self.assessment(key="tmpl", **values)
        res = self.store.decide(template, "correct", OWNER, DAY, "decided on review")
        self.assertEqual(res["result"], "added")

    NOT_ELIGIBLE: ClassVar[dict] = {
        "forged_decide": "imported_unconfirmed",
        "forged_import_human_metadata": "imported_unconfirmed",
        "missing_approval_metadata": "imported_unconfirmed",
        "ai_reviewer_import": "imported_unconfirmed",
        "ai_reviewer_approve": "pending",
        "pending": "pending",
        "rejected": "rejected",
        "legacy_store_without_origins": "origin_unrecorded",
    }
    ELIGIBLE = ("confirmed_correct", "confirmed_approve", "confirmed_decide")

    # -- how a path shows the effect ---------------------------------------------
    def effect(self, path, add):
        config, values, marker = PATHS[path]
        if path == "layer":  # a layer corrects a resolved slot only
            self.confirm(self.assessment())
        before = None
        if path == "rescore":
            before, _ = evaluate.evaluate_extraction(self.ds, ["batch_syn_ext"], config=config)
            self.assertIsNone(self.slot(before, SUBJECT)["outcome"])
        add(values)
        self.store = es.AssessmentStore(self.store.root)
        if path == "rescore":
            env, met = evaluate.rescore_extraction(before, self.store, config, self.ds)
        else:
            env, met = evaluate.evaluate_extraction(self.ds, ["batch_syn_ext"], config=config)
        if marker == "layer":
            return met["layers"]["correction"]["applied"] == 1
        return self.slot(env, SUBJECT)["outcome_basis"] == marker

    def test_not_eligible_records_change_no_result(self):
        for path in PATHS:
            for case, reason in self.NOT_ELIGIBLE.items():
                with self.subTest(path=path, case=case):
                    self.setUp()
                    self.assertFalse(self.effect(path, getattr(self, case)))
                    tested = [a for a in self.store.current()
                              if not (path == "layer" and not a["layer"])]
                    self.assertTrue(tested)
                    for a in tested:
                        self.assertEqual(self.store.eligibility(a), (False, reason))

    def test_human_confirmed_records_apply(self):
        for path in PATHS:
            for case in self.ELIGIBLE:
                with self.subTest(path=path, case=case):
                    self.setUp()
                    try:
                        self.assertTrue(self.effect(path, getattr(self, case)))
                    except unittest.SkipTest:
                        continue
                    trusted = [a for a in self.store.current() if a["status"] == "approved"]
                    self.assertTrue(all(self.store.eligibility(a)[0] for a in trusted))

    def test_ai_reviewer_cannot_record_a_decide_action(self):
        rec = self.assessment(action="decide", reviewer=AI, key="ai-decide")
        with self.assertRaises(es.AssessmentError):
            self.store.import_assessment(rec)

    def test_origin_is_recorded_by_the_store_not_by_the_record(self):
        rec = self.assessment(action="decide", key="forged")
        self.store.import_assessment(rec)
        self.assertEqual(self.store.origin_of(rec["assessment_id"]), "import")
        self.assertNotIn("origin", rec)
        lines = (self.store.root / es.ORIGINS).read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        confirmed = self.store.correct(rec["assessment_id"], "correct", OWNER, DAY, "confirmed")
        self.assertEqual(self.store.origin_of(confirmed["assessment_id"]), "store_action")
        reloaded = es.AssessmentStore(self.store.root)
        self.assertEqual(reloaded.origin, self.store.origin)
        with self.assertRaises(TypeError):
            self.store._append(rec)  # the origin is never implied

    def test_store_configuration_records_the_origins_log(self):
        self.confirm(self.assessment())
        env, _ = evaluate.evaluate_extraction(self.ds, ["batch_syn_ext"], config=CONFIG)
        cfg = env["configuration"]["assessment_store"]
        self.assertEqual(cfg["origins_fingerprint"], self.store.origins_fingerprint())
        self.assertEqual(env["configuration"]["approval_policy"]["mode"], "validated")
        self.assertIn("action of the assessment store",
                      env["configuration"]["approval_policy"]["label"])


if __name__ == "__main__":
    unittest.main()


class TestValidatedAndLegacyModes(StoreCase):
    """File-based approvals: refused when validated, labelled when legacy."""

    LEGACY: ClassVar[dict] = {**CONFIG, "legacy_reproduction": True}

    def run_(self, config):
        return evaluate.evaluate_extraction(self.ds, ["batch_syn_ext"], config=config)

    def test_validated_mode_refuses_file_based_and_self_declared_approvals(self):
        layer = {"match": {"document_id": "SYN-A1"}, "to": "correct", "reason": "r",
                 "assessment": {"status": "approved", "reviewer": OWNER,
                                "approved_at": DAY, "source": "config"}}
        refused = {
            "approved csv": {"approved": "assessments/approved.csv"},
            "proposals file": {"proposals": "assessments/proposals.json"},
            "reuse rule": {"reuse_rule": {"pattern": "x"}},
            "inline layer": {**CONFIG, "layers": {"l": [layer]}},
            "store value reviews": {**CONFIG, "value_reviews": "store"},
            "dataset value reviews": {**CONFIG, "value_reviews": "dataset"},
        }
        for label, config in refused.items():
            with self.subTest(label), self.assertRaisesRegex(ValueError, "legacy_reproduction"):
                self.run_(config)
        with self.assertRaisesRegex(ValueError, "true or false"):
            self.run_({**CONFIG, "legacy_reproduction": "yes"})

    def test_validated_mode_ignores_review_files_of_the_dataset(self):
        import json
        spec = json.loads((self.root / "dataset.json").read_text(encoding="utf-8"))
        spec["files"]["value_reviews"] = "reviews"  # declare a review folder
        (self.root / "dataset.json").write_text(json.dumps(spec), encoding="utf-8")
        folder = self.root / "reviews"
        folder.mkdir()
        (folder / "SYN-A1.json").write_text(json.dumps({
            "document_id": "SYN-A1", "review_status": "verified", "extraction": {"subject": {
                "status": "correct", "reviewed_expected_value": "Zahlungserinnerung",
                "reviewed_actual_value": "Erinnerung an Zahlung"}}}), encoding="utf-8")
        self.relock()
        validated, _ = self.run_({})
        legacy, met = self.run_({"legacy_reproduction": True})
        self.assertIsNone(self.slot(validated, SUBJECT)["outcome"])
        self.assertEqual(self.slot(legacy, SUBJECT)["outcome_basis"], "value_review")
        self.assertEqual(validated["configuration"]["approval_policy"]["mode"], "validated")
        self.assertEqual(met["approval_policy"]["mode"], "legacy_reproduction")

    def test_legacy_reproduction_uses_recorded_approvals_and_is_labelled(self):
        self.store.import_assessment(self.assessment())  # recorded, not confirmed
        validated, vmet = self.run_(CONFIG)
        legacy, lmet = self.run_(self.LEGACY)
        self.assertIsNone(self.slot(validated, SUBJECT)["outcome"])
        self.assertNotIn("approval_policy", vmet)
        rec = self.slot(legacy, SUBJECT)
        self.assertEqual((rec["outcome"], rec["outcome_basis"]),
                         ("correct", "approved_assessment"))
        self.assertIn("LEGACY REPRODUCTION", lmet["approval_policy"]["label"])

    def test_legacy_reproduction_never_applies_unconfirmed_layers(self):
        self.store.import_assessment(self.assessment())
        self.store.import_assessment(self.assessment(
            layer="correction", approved_outcome="partial", key="layer", rationale="r"))
        _, met = self.run_({**self.LEGACY, "store_layers": ["correction"]})
        self.assertEqual(met["layers"]["correction"]["applied"], 0)
        self.assertEqual(met["layers"]["correction"]["not_applied"],
                         {"imported_unconfirmed": 1})

    def test_rescore_keeps_the_approval_mode(self):
        self.store.import_assessment(self.assessment())
        legacy, _ = self.run_(self.LEGACY)
        validated, _ = self.run_(CONFIG)
        with self.assertRaisesRegex(ValueError, "same approval mode"):
            evaluate.rescore_extraction(legacy, self.store, CONFIG, self.ds)
        with self.assertRaisesRegex(ValueError, "same approval mode"):
            evaluate.rescore_extraction(validated, self.store, self.LEGACY, self.ds)
        env, _ = evaluate.rescore_extraction(legacy, self.store, self.LEGACY, self.ds)
        self.assertEqual(env["configuration"]["approval_policy"]["mode"], "legacy_reproduction")
        self.assertEqual(self.slot(env, SUBJECT)["outcome"], "correct")
        # Results saved before the policy existed are legacy reproductions.
        old = {**legacy, "configuration": {k: v for k, v in legacy["configuration"].items()
                                           if k != "approval_policy"}}
        self.assertEqual(evaluate.result_approval_mode(old), "legacy_reproduction")


class TestRescoreEqualsFreshEvaluation(StoreCase):
    """Rescore re-scores the saved responses through the fresh-evaluation path."""

    CHECKED: ClassVar[dict] = {**CONFIG, "value_reviews": "checked",
                               "value_review_rules": [RULES]}

    def fresh(self):
        return evaluate.evaluate_extraction(self.ds, ["batch_syn_ext"], config=self.CHECKED)

    def assert_same_as_fresh(self, rescored):
        env, met = rescored
        fresh_env, fresh_met = self.fresh()
        self.assertEqual(env["records"], fresh_env["records"])
        self.assertEqual(met["approved"], fresh_met["approved"])
        self.assertEqual(met["documents"], fresh_met["documents"])

    def test_revoked_value_review_no_longer_counts(self):
        review = self.confirm(self.assessment(item_decisions={"kind": "value_review"},
                                              key="vr", rationale="same meaning"))
        saved, _ = self.fresh()
        self.assertEqual(self.slot(saved, SUBJECT)["outcome_basis"], "value_review")
        self.store.flag(review["assessment_id"], OWNER, DAY, "approval revoked")
        rescored = evaluate.rescore_extraction(saved, self.store, self.CHECKED, self.ds)
        rec = self.slot(rescored[0], SUBJECT)
        self.assertIsNone(rec["outcome"])
        self.assertNotEqual(rec["outcome_basis"], "value_review")
        self.assertEqual(rec["details"]["value_review_resolution"]["verdict"], "not_applied")
        self.assert_same_as_fresh(rescored)

    def test_revoked_decision_no_longer_counts(self):
        decision = self.confirm(self.assessment())
        saved, _ = self.fresh()
        self.assertEqual(self.slot(saved, SUBJECT)["outcome"], "correct")
        self.store.flag(decision["assessment_id"], OWNER, DAY, "approval revoked")
        rescored = evaluate.rescore_extraction(saved, self.store, self.CHECKED, self.ds)
        self.assertIsNone(self.slot(rescored[0], SUBJECT)["outcome"])
        self.assert_same_as_fresh(rescored)

    def test_unchanged_state_gives_the_fresh_result(self):
        self.confirm(self.assessment(item_decisions={"kind": "value_review"}, key="vr",
                                     rationale="same meaning"))
        saved, _ = self.fresh()
        self.assert_same_as_fresh(
            evaluate.rescore_extraction(saved, self.store, self.CHECKED, self.ds))

    def test_changed_dataset_refuses_rescore(self):
        saved, _ = self.fresh()
        ref = next((self.root / "annotations").glob("*.json"))
        data = json.loads(ref.read_text(encoding="utf-8"))
        data["annotation_notes"] = "edited after the evaluation"
        ref.write_text(json.dumps(data), encoding="utf-8")
        self.relock()
        with self.assertRaisesRegex(ValueError, "changed since the evaluation"):
            evaluate.rescore_extraction(saved, self.store, self.CHECKED, self.ds)
