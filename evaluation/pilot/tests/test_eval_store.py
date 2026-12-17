"""Offline tests for the S4 assessment store, migration and review workflow (#518).

Synthetic data only (``fixtures/synthetic_v1`` + run overlay, a non-pilot
dataset). No model requests.
"""
import csv
import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import ClassVar

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dataset_spec as dsp
import eval_extraction as ex
import eval_migrate as em
import eval_results as er
import eval_review as ev
import eval_store as es
import evaluate
import matching
import score_corrections as sc

EVALUATION = Path(__file__).resolve().parents[2]
FIXTURE = EVALUATION / "fixtures" / "synthetic_v1"
RUNS = EVALUATION / "fixtures" / "synthetic_v1_runs"
RULES = "syn-rules-1"
CONFIG = {"store": "store", "assessment_rules": RULES, "value_reviews": "checked"}
OWNER = {"id": "tester", "role": "dataset owner"}
DAY = "2026-12-04"


class StoreCase(unittest.TestCase):
    """Private copy of synthetic_v1 with the run overlay and an empty store."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "ds"
        shutil.copytree(FIXTURE, self.root)
        shutil.copytree(RUNS / "overlay", self.root, dirs_exist_ok=True)
        self.relock()
        self.store = es.AssessmentStore.create(self.root / "store", "synthetic_v1")

    def relock(self):
        dsp.write_lock(dsp.load(self.root))
        self.ds = dsp.load(self.root)

    def edit_run(self, name, response=None, **run):
        folder = self.root / "runs" / "extractor_b1" / name
        if response:
            data = json.loads((folder / "response.json").read_text(encoding="utf-8"))
            data["extracted_data"].update(response)
            (folder / "response.json").write_text(json.dumps(data), encoding="utf-8")
        if run:
            data = json.loads((folder / "run.json").read_text(encoding="utf-8"))
            data.update(run)
            (folder / "run.json").write_text(json.dumps(data), encoding="utf-8")

    def assessment(self, field="subject", actual="Erinnerung an Zahlung",
                   reference="Zahlungserinnerung", rules=RULES, key="k1", **values):
        base = {"context": es.context_spec("none", None, "test"), "status": "approved",
                "decision_kind": "human_decision", "approved_outcome": "correct",
                "reviewer": OWNER, "created_at": DAY, "approved_at": DAY,
                "source": {"kind": "test", "key": key}}
        base.update(values)
        return em.build(self.ds, "SYN-A1", field, reference, actual, scope="extraction_only",
                        assessment_rules=rules, **base)

    def confirm(self, rec):
        """Import ``rec`` (an approved claim) and let the owner confirm it in the
        store; returns the confirmed, eligible version."""
        self.store.import_assessment(rec)
        res = self.store.correct(rec["assessment_id"], rec["approved_outcome"], OWNER, DAY,
                                 "confirmed by the owner")
        return self.store.by_id[res["assessment_id"]]

    def proposal(self, **values):
        return self.assessment(**{"status": "pending", "decision_kind": "ai_proposal",
                                  "approved_outcome": None, "proposed_outcome": "correct",
                                  "reviewer": None, "approved_at": None, "key": "p1",
                                  **values})

    def evaluate(self, config=CONFIG):
        return evaluate.evaluate_extraction(self.ds, ["batch_syn_ext"], config=config)

    @staticmethod
    def slot(env, record_id):
        return next(r for r in env["records"] if r["record_id"] == record_id)


SUBJECT = "extraction/SYN-A1/r2/field=subject"
SUBJECT_R1 = "extraction/SYN-A1/r1/field=subject"
ITEMS = "extraction/SYN-A1/r2/field=items"


# --------------------------------------------------------------------------
# Lifecycle
# --------------------------------------------------------------------------

class TestLifecycle(StoreCase):
    def test_pending_then_approve_keeps_history(self):
        p = self.proposal()
        self.assertEqual(self.store.import_assessment(p)["result"], "added")
        res = self.store.approve(p["assessment_id"], OWNER, DAY)
        new = self.store.by_id[res["assessment_id"]]
        self.assertEqual(new["status"], "approved")
        self.assertEqual(new["approved_outcome"], "correct")
        self.assertEqual(new["decision_kind"], "ai_proposal_human_approved")
        self.assertEqual(self.store.status(p["assessment_id"]), "superseded")
        self.assertEqual([v["assessment_id"] for v in self.store.history(p["assessment_id"])],
                         [p["assessment_id"], new["assessment_id"]])
        reloaded = es.AssessmentStore(self.store.root)
        self.assertEqual(reloaded.status(new["assessment_id"]), "approved")

    def test_approval_with_changed_outcome_is_a_human_decision(self):
        p = self.proposal()
        self.store.import_assessment(p)
        res = self.store.approve(p["assessment_id"], OWNER, DAY, outcome="partial")
        new = self.store.by_id[res["assessment_id"]]
        self.assertEqual((new["decision_kind"], new["approved_outcome"],
                          new["action_reason"]),
                         ("human_decision", "partial", "changed from proposal"))

    def test_reject(self):
        p = self.proposal()
        self.store.import_assessment(p)
        res = self.store.reject(p["assessment_id"], OWNER, DAY, "wrong reading")
        self.assertEqual(self.store.status(res["assessment_id"]), "rejected")
        with self.assertRaises(es.AssessmentError):
            self.store.approve(res["assessment_id"], OWNER, DAY)  # rejected is final

    def test_correct_supersedes_and_old_version_cannot_be_acted_on(self):
        a = self.assessment()
        self.store.import_assessment(a)
        res = self.store.correct(a["assessment_id"], "partial", OWNER, DAY, "date missing")
        self.assertEqual(self.store.status(a["assessment_id"]), "superseded")
        self.assertEqual(self.store.by_id[res["assessment_id"]]["approved_outcome"], "partial")
        with self.assertRaises(es.AssessmentError):
            self.store.correct(a["assessment_id"], "incorrect", OWNER, DAY, "again")
        with self.assertRaises(es.AssessmentError):
            self.store.correct(res["assessment_id"], "partial", OWNER, DAY, "")  # no reason

    def test_flag_returns_decision_to_review(self):
        a = self.assessment()
        self.store.import_assessment(a)
        res = self.store.flag(a["assessment_id"], OWNER, DAY, "reference questioned")
        self.assertEqual(self.store.status(res["assessment_id"]), "needs_review")
        res2 = self.store.approve(res["assessment_id"], OWNER, DAY, outcome="correct")
        self.assertEqual(self.store.status(res2["assessment_id"]), "approved")
        self.assertEqual(len(self.store.history(a["assessment_id"])), 3)

    def test_ai_proposal_never_approved_without_a_human(self):
        with self.assertRaisesRegex(es.AssessmentError, "AI proposal"):
            self.store.import_assessment(self.assessment(decision_kind="ai_proposal"))
        p = self.proposal()
        self.store.import_assessment(p)
        for reviewer in (None, {"id": "gpt", "role": "llm"}, {"id": "", "role": "owner"}):
            with self.assertRaises(es.AssessmentError):
                self.store.approve(p["assessment_id"], reviewer, DAY)
        self.assertEqual(self.store.status(p["assessment_id"]), "pending")

    def test_modified_or_branching_log_is_detected(self):
        a = self.assessment()
        self.store.import_assessment(a)
        log = self.store.root / es.LOG
        text = log.read_text(encoding="utf-8")
        log.write_text(text.replace('"correct"', '"partial"'), encoding="utf-8")
        with self.assertRaises(es.AssessmentError):
            es.AssessmentStore(self.store.root)
        log.write_text(text, encoding="utf-8")
        first = self.store.correct(a["assessment_id"], "partial", OWNER, DAY, "one")
        branch = dict(self.store.by_id[first["assessment_id"]])
        branch.pop("assessment_id")
        for k in ("rules_fingerprint", "context_fingerprint"):
            branch.pop(k)
        branch.update(approved_outcome="incorrect", action_reason="two")
        rec = es.new_assessment(**branch)
        with log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(rec) + "\n")
        with self.assertRaisesRegex(es.AssessmentError, "already superseded"):
            es.AssessmentStore(self.store.root)


# --------------------------------------------------------------------------
# Import
# --------------------------------------------------------------------------

class TestImport(StoreCase):
    def test_import_is_idempotent(self):
        a = self.assessment()
        self.assertEqual(self.store.import_assessment(a)["result"], "added")
        self.assertEqual(self.store.import_assessment(dict(a))["result"], "duplicate")
        self.assertEqual(len(es.AssessmentStore(self.store.root).records), 1)

    def test_conflicting_approved_decision_is_refused_and_reported(self):
        self.store.import_assessment(self.assessment())
        other = self.assessment(approved_outcome="incorrect", key="k2")
        res = self.store.import_assessment(other)
        self.assertEqual(res["result"], "conflict")
        self.assertEqual(len(self.store.records), 1)
        summary = em.migrate(self.store, [{"name": "x", "format": "test", "files": [],
                                           "assessments": [other], "problems": []}])
        self.assertEqual(len(summary["sources"][0]["conflicts"]), 1)

    def test_changed_source_entry_is_reported(self):
        self.store.import_assessment(self.assessment())
        res = self.store.import_assessment(self.assessment(rationale="edited later"))
        self.assertEqual(res["result"], "source_changed")

    def test_decision_record_adapter_keeps_provenance_and_gaps(self):
        path = self.tmp / "record.csv"
        with path.open("w", encoding="utf-8", newline="") as stream:
            w = csv.writer(stream)
            w.writerow(["id", "document_id", "field", "actual_response", "scored_reference",
                        "final_assessment", "approval_status", "explicit_human_approval",
                        "rationale", "record_date", "approval_date", "approved_by", "kind"])
            w.writerow(["r1", "SYN-A1", "subject", '"Erinnerung an Zahlung"',
                        '"Zahlungserinnerung"', "correct", "approved", "yes", "same",
                        DAY, DAY, "owner", "human"])
            w.writerow(["r2", "SYN-A1", "items", '["Rechnung 1", "Rechnung 1"]',
                        '["Rechnung 1"]', "partial", "approved", "yes", "dup", "", "",
                        "", "ai"])
            w.writerow(["r3", "SYN-A3", "sender", '"Irgendwer"', '"Firma"', "correct",
                        "pending", "no", "not approved", DAY, "", "", "ai"])
            w.writerow(["r4", "SYN-A1", "nonexistent", '"x"', '"y"', "correct",
                        "approved", "yes", "", DAY, DAY, "owner", "human"])
        policy = {"scope": "extraction_only", "assessment_rules": RULES, "key_column": "id",
                  "kind_for": lambda r: {"human": "human_decision",
                                         "ai": "ai_proposal_human_approved"}[r["kind"]],
                  "reviewer_for": lambda r: ({"id": r["approved_by"], "role": "owner"}
                                             if r["approved_by"] else None),
                  "context_for": lambda r: es.context_spec("none"),
                  "runs_for": lambda r: []}
        recs, problems = em.decision_record_csv(self.ds, path, policy)
        by_key = {r["source"]["key"].rsplit("#", 1)[1]: r for r in recs}
        self.assertEqual(by_key["r1"]["provenance_gaps"], [])
        self.assertEqual(by_key["r1"]["decision_kind"], "human_decision")
        self.assertEqual(set(by_key["r2"]["provenance_gaps"]),
                         {"approval date", "creation date", "reviewer"})
        self.assertEqual(by_key["r2"]["status"], "approved")
        self.assertEqual(by_key["r3"]["status"], "pending")  # no explicit approval
        self.assertIn("no explicit approval in the source row", by_key["r3"]["provenance_gaps"])
        self.assertEqual(len(problems), 1)  # undeclared field: not migrated
        summary = em.migrate(self.store, [{"name": "rec", "format": "decision_record_csv",
                                           "files": [path.name], "assessments": recs,
                                           "problems": problems}])
        s = summary["sources"][0]
        self.assertEqual((s["imported"], s["incomplete_provenance"],
                          len(s["not_migrated_reliably"])), (3, 2, 1))

    def test_proposals_adapter_imports_pending_only(self):
        path = RUNS / "overlay" / "assessments" / "proposals.json"
        policy = {"scope": "extraction_only", "assessment_rules": RULES,
                  "kind": "ai_proposal", "author_gap": "author not recorded",
                  "reference_for": lambda p: ["Rechnung 1"],
                  "context_for": lambda p: es.context_spec("input_text", {
                      "input_sha256": "syn", "truncated": False}),
                  "runs_for": lambda p: []}
        recs, problems = em.proposals_json(self.ds, path, policy)
        self.assertEqual(problems, [])
        self.assertEqual([(r["status"], r["approved_outcome"], r["proposed_outcome"])
                          for r in recs], [("pending", None, "partial")])
        self.assertEqual(recs[0]["provenance_gaps"], ["author not recorded"])

    def test_value_review_with_item_decisions_round_trips(self):
        review = {"status": "partial", "note": "item 2 is a duplicate",
                  "reviewed_expected_value": ["Rechnung 1"],
                  "reviewed_actual_value": ["Rechnung 1", "Rechnung 1"],
                  "matches": [[0, 0]]}
        folder = self.tmp / "reviews"
        folder.mkdir()
        (folder / "SYN-A1.json").write_text(json.dumps(
            {"document_id": "SYN-A1", "review_status": "verified",
             "extraction": {"items": review}}), encoding="utf-8")
        (folder / "SYN-A2.json").write_text(json.dumps(
            {"document_id": "SYN-A2", "review_status": "draft", "extraction": {}}),
            encoding="utf-8")
        recs, problems = em.value_review_json(self.ds, folder, {
            "scope": "extraction_only", "assessment_rules": RULES, "kind": "unknown",
            "gaps": ["reviewer"]})
        self.assertEqual(len(problems), 1)  # draft review skipped and reported
        self.assertEqual(recs[0]["item_decisions"], {"kind": "value_review",
                                                     "matches": [[0, 0]]})
        self.store.import_assessment(recs[0])
        self.assertEqual(es.value_reviews(self.store, "SYN-A1"), {})  # unconfirmed import
        self.store.correct(recs[0]["assessment_id"], "partial", OWNER, DAY, "confirmed")
        self.assertEqual(es.value_reviews(self.store, "SYN-A1"), {"items": review})
        self.assertEqual(es.value_reviews(self.store, "SYN-A2"), {})


# --------------------------------------------------------------------------
# Compatibility and reuse
# --------------------------------------------------------------------------

class TestReuse(StoreCase):
    def test_compatible_decision_is_reused(self):
        a = self.confirm(self.assessment())
        env, met = self.evaluate()
        rec = self.slot(env, SUBJECT)
        self.assertEqual((rec["outcome"], rec["outcome_basis"]),
                         ("correct", "approved_assessment"))
        self.assertEqual(rec["assessment"]["provenance"]["assessment_id"], a["assessment_id"])
        res = rec["details"]["assessment_resolution"]
        self.assertEqual(res["verdict"], "reused")
        self.assertEqual(res["candidates"][0]["reasons"],
                         ["decision does not depend on the input context"])
        cov = met["approved"]["assessments"]
        self.assertEqual((cov["semantic_slots"], cov["approved"], cov["pending"],
                          cov["unresolved"]), (2, 1, 0, 1))
        self.assertEqual(env["configuration"]["assessment_store"]["log_fingerprint"],
                         self.store.log_fingerprint())

    def test_changed_reference_is_not_reused(self):
        self.store.import_assessment(self.assessment(reference="Mahnung"))
        env, _ = self.evaluate()
        rec = self.slot(env, SUBJECT)
        self.assertIsNone(rec["outcome"])
        res = rec["details"]["assessment_resolution"]
        self.assertEqual(res["verdict"], "returned_to_review")
        self.assertEqual(res["candidates"][0]["verdict"], "incompatible")
        self.assertIn("reference value changed", res["candidates"][0]["reasons"][0])

    def test_other_rules_are_not_reused(self):
        self.store.import_assessment(self.assessment(rules="syn-rules-0"))
        env, _ = self.evaluate()
        res = self.slot(env, SUBJECT)["details"]["assessment_resolution"]
        self.assertEqual(res["candidates"][0]["verdict"], "incompatible")
        self.assertIn("assessment_rules", res["candidates"][0]["reasons"][0])
        old = self.assessment()
        old["rules"] = dict(old["rules"], matching_version=matching.MATCHING_VERSION - 1)
        verdict, reasons = es.compatibility(es.new_assessment(
            **{k: v for k, v in old.items()
               if k not in ("assessment_id", "rules_fingerprint", "context_fingerprint")}),
            es.slot_query(self.slot(env, SUBJECT)))
        self.assertEqual(verdict, "incompatible")
        self.assertIn("matching_version", reasons[0])

    def test_input_bound_decision_and_changed_input(self):
        ctx = {"input_sha256": "syn", "truncated": False}
        self.confirm(self.assessment(
            context=es.context_spec("input_text", ctx, "made on this input")))
        env, _ = self.evaluate()
        self.assertEqual(self.slot(env, SUBJECT)["outcome"], "correct")
        self.edit_run("SYN-A1_r2", input_text_sha256="other")
        env, _ = self.evaluate()
        rec = self.slot(env, SUBJECT)
        self.assertIsNone(rec["outcome"])
        self.assertEqual(rec["details"]["assessment_resolution"]["candidates"][0]["reasons"],
                         ["decision depends on the exact input; the input differs"])

    def test_truncation_dependent_decision(self):
        ctx = {"input_sha256": "prepared", "truncated": False}
        self.confirm(self.assessment(
            context=es.context_spec("input_truncation", ctx, "depends on the cut-off")))
        env, _ = self.evaluate()  # other input, both untruncated -> compatible
        self.assertEqual(self.slot(env, SUBJECT)["outcome"], "correct")
        self.edit_run("SYN-A1_r2", truncated=True)
        env, _ = self.evaluate()
        self.assertIsNone(self.slot(env, SUBJECT)["outcome"])

    def test_uncertain_context_goes_to_review(self):
        self.store.import_assessment(self.assessment(
            context=es.context_spec("unknown", None, "not recorded")))
        env, _ = self.evaluate()
        res = self.slot(env, SUBJECT)["details"]["assessment_resolution"]
        self.assertEqual((res["verdict"], res["candidates"][0]["verdict"]),
                         ("returned_to_review", "uncertain"))

    def test_reuse_across_model_configurations(self):
        self.confirm(self.assessment(
            context=es.context_spec("input_text", {"input_sha256": "syn", "truncated": False})))
        self.edit_run("SYN-A1_r2", model="another-model", prompt_template_sha256="x")
        env, _ = self.evaluate()
        rec = self.slot(env, SUBJECT)
        self.assertEqual(rec["details"]["run_configuration"]["model"], "another-model")
        self.assertEqual(rec["outcome"], "correct")

    def test_several_slots_share_one_assessment(self):
        self.edit_run("SYN-A1_r1", response={"subject": "Erinnerung an Zahlung"})
        a = self.confirm(self.assessment())
        env, _ = self.evaluate()
        ids = {self.slot(env, r)["assessment"]["provenance"]["assessment_id"]
               for r in (SUBJECT, SUBJECT_R1)}
        self.assertEqual(ids, {a["assessment_id"]})

    def test_list_value_decision(self):
        self.confirm(self.assessment(
            field="items", actual=["Rechnung 1", "Rechnung 1"], reference=["Rechnung 1"],
            approved_outcome="partial", key="k-items"))
        env, met = self.evaluate()
        rec = self.slot(env, ITEMS)
        self.assertEqual((rec["outcome"], rec["outcome_basis"]),
                         ("partial", "approved_assessment"))
        # Whole-value decision: no item-level decision is invented.
        self.assertEqual(met["approved"]["value_level"]["slots_not_determinable"], 1)

    def test_conflicting_decisions_leave_slot_unresolved(self):
        a = self.assessment(context=es.context_spec(
            "input_text", {"input_sha256": "syn", "truncated": False}))
        b = self.assessment(approved_outcome="incorrect", key="k2",
                            context=es.context_spec("none"))
        a = self.confirm(a)
        self.assertEqual(self.store.import_assessment(b)["result"], "conflict")
        self.store._append(b, origin="import")  # e.g. merged from another store copy
        self.store.correct(b["assessment_id"], "incorrect", OWNER, DAY, "confirmed")
        self.assertEqual(len(self.store.conflicts()), 1)
        env, met = self.evaluate()
        rec = self.slot(env, SUBJECT)
        self.assertIsNone(rec["outcome"])
        self.assertEqual(rec["details"]["assessment_resolution"]["verdict"], "conflict")
        self.assertEqual(met["approved"]["assessments"]["conflicts"], 1)

    # -- layer assessments are manual score corrections (P1 regression) -------
    LAYER_CONFIG: ClassVar[dict] = {**CONFIG, "store_layers": ["correction"]}

    def layer_run(self):
        env, met = evaluate.evaluate_extraction(self.ds, ["batch_syn_ext"],
                                                config=self.LAYER_CONFIG)
        return env, met, met["layers"]["correction"]

    def layer_proposal(self, **values):
        return self.proposal(layer="correction", proposed_outcome="partial", key="layer",
                             rationale="partial: one fact missing", **values)

    def assert_no_effect(self, met, lay, reason):
        self.assertEqual(lay["applied"], 0)
        self.assertEqual(lay["not_applied"], {reason: 1})
        self.assertEqual(lay["overall"], met["approved"]["overall"])

    def test_layer_human_approval_in_the_store_is_applied(self):
        self.confirm(self.assessment())
        p = self.layer_proposal()
        self.store.import_assessment(p)
        self.store.approve(p["assessment_id"], OWNER, DAY)
        env, met, lay = self.layer_run()
        self.assertEqual(self.slot(env, SUBJECT)["outcome"], "correct")  # record unchanged
        self.assertEqual((lay["applied"], lay["assessment_status"], lay["not_applied"]),
                         (1, {"approved": 1}, {}))
        self.assertEqual(lay["label"], "separate layer; approved assessments only")
        self.assertEqual(lay["overall"]["partial"], met["approved"]["overall"]["partial"] + 1)
        layered, _ = es.layer_records(env["records"], self.store, "correction")
        detail = self.slot({"records": layered}, SUBJECT)["details"]["layers"][0]["assessment"]
        self.assertEqual((detail["reviewer"], detail["approved_at"]), (OWNER, DAY))
        self.assertIn("(action approve)", detail["source"])

    def test_layer_pending_and_rejected_do_not_affect_scores(self):
        self.confirm(self.assessment())
        p = self.layer_proposal()
        self.store.import_assessment(p)
        _, met, lay = self.layer_run()
        self.assert_no_effect(met, lay, "pending")
        self.store.reject(p["assessment_id"], OWNER, DAY, "not a partial")
        _, met, lay = self.layer_run()
        self.assert_no_effect(met, lay, "rejected")

    def test_layer_imported_approval_is_not_authenticated(self):
        # Approval metadata arriving with an import is a claim: never applied,
        # whatever it says (complete human metadata, AI reviewer, or nothing).
        claims = {
            "human metadata": {"reviewer": OWNER, "approved_at": DAY},
            "ai reviewer": {"reviewer": {"id": "model-x", "role": "assistant"},
                            "approved_at": DAY},
            "missing approval information": {"reviewer": None, "approved_at": None},
        }
        for i, (label, claim) in enumerate(claims.items()):
            with self.subTest(label):
                shutil.rmtree(self.root / "store")  # fresh, empty store per claim
                self.store = es.AssessmentStore.create(self.root / "store", "synthetic_v1")
                self.confirm(self.assessment())
                rec = self.assessment(layer="correction", approved_outcome="partial",
                                      key=f"claim{i}", rationale="imported", **claim)
                self.assertEqual(rec["action"], "import")
                self.assertEqual(self.store.import_assessment(rec)["result"], "added")
                _, met, lay = self.layer_run()
                self.assert_no_effect(met, lay, "imported_unconfirmed")
                with self.assertRaises(sc.CorrectionError):
                    es.layer_correction(self.store, rec)

    def test_layer_imported_approval_counts_after_human_confirmation(self):
        self.confirm(self.assessment())
        rec = self.assessment(layer="correction", approved_outcome="partial", key="claim",
                              rationale="imported")
        self.store.import_assessment(rec)
        self.store.correct(rec["assessment_id"], "partial", OWNER, DAY, "confirmed by owner")
        _, _, lay = self.layer_run()
        self.assertEqual((lay["applied"], lay["not_applied"]), (1, {}))

    def test_layer_ai_reviewer_cannot_approve(self):
        self.confirm(self.assessment())
        p = self.layer_proposal()
        self.store.import_assessment(p)
        for role in ("assistant", "AI", "model", "system"):
            with self.subTest(role), self.assertRaises(es.AssessmentError):
                self.store.approve(p["assessment_id"], {"id": "bot", "role": role}, DAY)
        _, met, lay = self.layer_run()
        self.assert_no_effect(met, lay, "pending")

    def test_layer_missing_approval_information_prevents_application(self):
        self.confirm(self.assessment())
        p = self.layer_proposal()
        self.store.import_assessment(p)
        approved = self.store.approve(p["assessment_id"], OWNER, DAY)
        current = self.store.by_id[approved["assessment_id"]]
        self.assertTrue(es.layer_correction(self.store, current))
        broken = {"no reviewer": {"reviewer": None},
                  "ai reviewer": {"reviewer": {"id": "bot", "role": "llm"}},
                  "no approval date": {"approved_at": None},
                  "no reason": {"rationale": None, "action_reason": None},
                  "not approved": {"status": "pending"}}
        for label, change in broken.items():
            with self.subTest(label), self.assertRaises(sc.CorrectionError):
                es.layer_correction(self.store, {**current, **change})

    def test_store_and_files_are_exclusive(self):
        with self.assertRaises(ValueError):
            self.evaluate({**CONFIG, "approved": "assessments/approved.csv"})


# --------------------------------------------------------------------------
# Review workflow and recalculation
# --------------------------------------------------------------------------

class TestReviewWorkflow(StoreCase):
    def setUp(self):
        super().setUp()
        self.edit_run("SYN-A1_r1", response={"subject": "Erinnerung an Zahlung"})
        self.p = self.proposal()
        self.store.import_assessment(self.p)
        self.store.import_assessment(self.assessment(
            field="items", actual=["Rechnung 1", "Rechnung 1"], reference=["Rechnung 9"],
            approved_outcome="partial", key="k-items"))
        self.env, self.met = self.evaluate()

    def test_pending_is_excluded_from_approved_metrics(self):
        a, p = self.met["approved"]["overall"], self.met["provisional"]["overall"]
        self.assertEqual(a["pending_slots"], 2)
        self.assertEqual(p["correct"], a["correct"] + 2)
        for rid in (SUBJECT, SUBJECT_R1):
            rec = self.slot(self.env, rid)
            self.assertIsNone(rec["outcome"])
            self.assertEqual(rec["assessment"]["proposed_outcome"], "correct")

    def test_queue_groups_slots_and_lists_outdated_decisions(self):
        queue = ev.build_queue([self.env], self.store)
        self.assertEqual(queue["summary"]["items"], 2)
        subject = next(i for i in queue["items"] if i["field"] == "subject")
        self.assertEqual(sorted(s["repetition"] for s in subject["slots"]), [1, 2])
        self.assertEqual(subject["proposals"][0]["assessment_id"], self.p["assessment_id"])
        items = next(i for i in queue["items"] if i["field"] == "items")
        self.assertEqual(items["state"], "returned_to_review")
        self.assertEqual(len(queue["summary"]["outdated_decisions"]), 1)
        out = self.tmp / "queue"
        ev.write_queue(queue, out)
        self.assertTrue((out / "queue.md").read_text(encoding="utf-8").count("## Q-") == 2)
        with (out / "decisions.csv").open(encoding="utf-8") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(tuple(rows[0]), ev.DECISION_COLUMNS)
        with self.assertRaises(FileExistsError):
            ev.write_queue(queue, out)

    def test_approval_then_rescore_without_rerun(self):
        queue = ev.build_queue([self.env], self.store)
        subject = next(i for i in queue["items"] if i["field"] == "subject")
        items = next(i for i in queue["items"] if i["field"] == "items")
        rows = [{"item_id": subject["item_id"], "action": "approve",
                 "assessment_id": self.p["assessment_id"], "outcome": "", "reviewer": "tester",
                 "reviewer_role": "dataset owner", "date": DAY, "rationale": ""},
                {"item_id": items["item_id"], "action": "decide", "assessment_id": "",
                 "outcome": "incorrect", "reviewer": "tester", "reviewer_role": "owner",
                 "date": DAY, "rationale": "new reference"}]
        report = ev.apply_decisions(self.store, rows, queue)
        self.assertEqual(report["by_result"], {"added": 2})
        again = ev.apply_decisions(es.AssessmentStore(self.store.root), rows, queue)
        self.assertEqual(again["by_result"], {"duplicate": 2})
        new_env, new_met = evaluate.rescore_extraction(self.env, self.store, CONFIG, self.ds)
        self.assertEqual(self.slot(new_env, SUBJECT)["outcome"], "correct")
        self.assertEqual(self.slot(new_env, ITEMS)["outcome"], "incorrect")
        self.assertEqual(new_met["approved"]["overall"]["pending_slots"], 0)
        self.assertEqual(new_met["approved"]["overall"]["correct"],
                         self.met["approved"]["overall"]["correct"] + 2)
        self.assertNotEqual(new_env["run_id"], self.env["run_id"])
        self.assertEqual(new_env["configuration"]["rescored_from"], self.env["run_id"])
        # Deterministic outcomes untouched.
        auto = [(r["record_id"], r["outcome"]) for r in self.env["records"]
                if not ex.needs_assessment(r)]
        self.assertEqual(auto, [(r["record_id"], r["outcome"]) for r in new_env["records"]
                                if not ex.needs_assessment(r)])
        self.assertEqual(ev.build_queue([new_env], self.store)["summary"]["items"], 0)

    def test_decisions_need_reviewer_and_known_action(self):
        rows = [{"item_id": "x", "action": "approve", "assessment_id": self.p["assessment_id"],
                 "outcome": "", "reviewer": "", "reviewer_role": "", "date": DAY,
                 "rationale": ""},
                {"item_id": "x", "action": "auto-approve", "assessment_id": "",
                 "outcome": "", "reviewer": "a", "reviewer_role": "", "date": DAY,
                 "rationale": ""}]
        report = ev.apply_decisions(self.store, rows, {"items": []})
        self.assertEqual(report["by_result"], {"error": 2})
        self.assertEqual(self.store.status(self.p["assessment_id"]), "pending")

    def test_cli_review_and_rescore(self):
        cfg = self.tmp / "config.json"
        cfg.write_text(json.dumps(CONFIG), encoding="utf-8")
        out = self.tmp / "eval"
        evaluate.write_outputs(out, self.env, self.met)
        args = ["--dataset", str(self.root), "--config", str(cfg)]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(evaluate.main(["review-queue", str(out / "results.json"), *args,
                                            "--out", str(self.tmp / "q")]), 0)
        queue = json.loads((self.tmp / "q" / "queue.json").read_text(encoding="utf-8"))
        item = next(i for i in queue["items"] if i["field"] == "subject")
        path = self.tmp / "q" / "decisions.csv"
        with path.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        for row in rows:
            if row["item_id"] == item["item_id"]:
                row.update(action="approve", reviewer="tester", reviewer_role="owner",
                           date=DAY)
        with path.open("w", encoding="utf-8", newline="") as stream:
            w = csv.DictWriter(stream, ev.DECISION_COLUMNS)
            w.writeheader()
            w.writerows(rows)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(evaluate.main(["review-apply", str(path), "--queue",
                                            str(self.tmp / "q" / "queue.json"), *args]), 0)
            self.assertEqual(evaluate.main(["rescore", str(out / "results.json"), *args,
                                            "--out", str(self.tmp / "re")]), 0)
        env = er.read(self.tmp / "re" / "results.json")
        self.assertEqual(self.slot(env, SUBJECT)["outcome"], "correct")


if __name__ == "__main__":
    unittest.main()
