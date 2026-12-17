"""Migration of previously human-approved decisions into validated metrics (#518).

Procedure (README section 7), exercised end to end on ``synthetic_v1``, whose
decisions live in a historical decision record (CSV):

1. legacy reproduction from the file (labelled, not validated);
2. import of the same record into the assessment store (provenance kept);
3. validated evaluation: the imports do not count yet;
4. confirmation sheet: only imported approved decisions, nothing pre-authorised;
5. the owner confirms rows explicitly; only those become store actions;
6. validated evaluation equals the legacy reproduction once all are confirmed.
"""
import csv
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_eval_store import DAY, OWNER, RULES, StoreCase

import eval_migrate as em
import eval_review as ev
import eval_store as es
import evaluate

PILOT = Path(__file__).resolve().parents[1]
LEGACY = {"approved": "assessments/approved.csv", "legacy_reproduction": True}
VALIDATED = {"store": "store", "assessment_rules": RULES}


def nonzero(**counts):
    return {k: v for k, v in counts.items() if v}


class TestMigrationProcedure(StoreCase):

    def evaluate_(self, config):
        return evaluate.evaluate_extraction(self.ds, ["batch_syn_ext"], config=config)

    def import_decision_record(self, legacy_env):
        """Dataset-specific driver: the historical CSV plus the scored reference of
        each decided slot (taken from the legacy evaluation), imported as is."""
        expected = {(r["document_id"], r["unit"]["field"]): r["expected"]
                    for r in legacy_env["records"]}
        src = self.root / "assessments" / "approved.csv"
        rows = list(csv.DictReader(src.open(encoding="utf-8", newline="")))
        path = self.root / "assessments" / "approved_for_migration.csv"
        with path.open("w", encoding="utf-8", newline="") as stream:
            w = csv.DictWriter(stream, [*rows[0], "scored_reference", "id"])
            w.writeheader()
            for n, row in enumerate(rows, 1):
                ref = expected.get((row["document_id"], row["field"]))
                w.writerow({**row, "id": f"r{n}", "scored_reference": json.dumps(ref)})
        policy = {"scope": "extraction_only", "assessment_rules": RULES, "key_column": "id",
                  "kind_for": lambda r: "human_decision",
                  "reviewer_for": lambda r: None,  # the record names no reviewer
                  "context_for": lambda r: es.context_spec("none"),
                  "runs_for": lambda r: []}
        recs, problems = em.decision_record_csv(self.ds, path, policy)
        self.assertEqual(problems, [])
        em.migrate(self.store, [{"name": "decision record", "format": "decision_record_csv",
                                 "files": [path.name], "assessments": recs,
                                 "problems": problems}])
        return recs

    def test_procedure_reaches_the_legacy_figures_only_after_owner_confirmation(self):
        legacy_env, legacy = self.evaluate_(LEGACY)
        recs = self.import_decision_record(legacy_env)
        approved = [r for r in recs if r["status"] == "approved"]
        pending = [r for r in recs if r["status"] == "pending"]
        self.assertTrue(approved)
        self.assertTrue(pending)

        before_env, before = self.evaluate_(VALIDATED)
        verdicts = {r["details"].get("assessment_resolution", {}).get("verdict")
                    for r in before_env["records"]}
        self.assertIn("unconfirmed_approval", verdicts)
        self.assertLess(before["approved"]["overall"]["correct"],
                        legacy["approved"]["overall"]["correct"])

        sheet = ev.confirmation_sheet(self.store)
        self.assertEqual({r["assessment_id"] for r in sheet},
                         {r["assessment_id"] for r in approved})  # never pending ones
        self.assertTrue(all(r["confirm"] == "" for r in sheet))  # nothing pre-authorised
        self.assertTrue(all("reviewer" in r["provenance_gaps"] for r in sheet))

        # Unfilled sheet: nothing happens.
        report = ev.apply_confirmations(self.store, sheet)
        self.assertEqual(report["by_result"], {"skipped": len(sheet)})

        # Owner confirms the first row only.
        rows = [dict(r) for r in sheet]
        rows[0].update(confirm="yes", reviewer=OWNER["id"], reviewer_role=OWNER["role"],
                       date=DAY)
        report = ev.apply_confirmations(self.store, rows)
        self.assertEqual(report["by_result"], nonzero(added=1, skipped=len(sheet) - 1))
        confirmed = self.store.by_id[report["rows"][0]["assessment_id"]]
        self.assertEqual(confirmed["supersedes"], rows[0]["assessment_id"])
        self.assertEqual(confirmed["source"], self.store.by_id[rows[0]["assessment_id"]]["source"])
        self.assertIn("owner confirmation of an imported decision", confirmed["action_reason"])
        self.assertEqual(self.store.eligibility(confirmed), (True, "eligible"))

        # The rest, then validated == legacy (headline figures).
        for row in rows[1:]:
            row.update(confirm="yes", reviewer=OWNER["id"], reviewer_role=OWNER["role"],
                       date=DAY)
        report = ev.apply_confirmations(self.store, rows[1:])
        self.assertEqual(report["by_result"], nonzero(added=len(rows) - 1))
        after_env, after = self.evaluate_(VALIDATED)
        self.assertEqual(after["approved"]["overall"], legacy["approved"]["overall"])
        self.assertEqual(
            {r["record_id"]: r["outcome"] for r in after_env["records"]},
            {r["record_id"]: r["outcome"] for r in legacy_env["records"]})
        self.assertEqual(after_env["configuration"]["approval_policy"]["mode"], "validated")
        self.assertEqual(ev.confirmation_sheet(self.store), [])

    def test_confirmation_rows_are_checked(self):
        legacy_env, _ = self.evaluate_(LEGACY)
        self.import_decision_record(legacy_env)
        row = ev.confirmation_sheet(self.store)[0]
        filled = {**row, "confirm": "yes", "reviewer": "owner", "reviewer_role": "owner",
                  "date": DAY}
        bad = {
            "other confirm value": {**filled, "confirm": "ok"},
            "no reviewer": {**filled, "reviewer": ""},
            "no date": {**filled, "date": ""},
            "ai reviewer": {**filled, "reviewer_role": "assistant"},
            "unknown assessment": {**filled, "assessment_id": "A-unknown"},
        }
        for label, r in bad.items():
            report = ev.apply_confirmations(self.store, [r])
            self.assertEqual(report["by_result"], {"error": 1}, label)
        pending = next(a for a in self.store.current() if a["status"] == "pending")
        report = ev.apply_confirmations(self.store, [{**filled,
                                                      "assessment_id": pending["assessment_id"]}])
        self.assertEqual(report["by_result"], {"error": 1})  # pending is never approved here
        ev.apply_confirmations(self.store, [filled])
        report = ev.apply_confirmations(self.store, [filled])  # now superseded
        self.assertEqual(report["by_result"], {"error": 1})

    def test_command_line(self):
        legacy_env, _ = self.evaluate_(LEGACY)
        self.import_decision_record(legacy_env)
        cfg = self.tmp / "evaluation.json"
        cfg.write_text(json.dumps(VALIDATED), encoding="utf-8")
        out = self.tmp / "confirm"
        cmd = [sys.executable, str(PILOT / "bceval.py"), "review"]
        res = subprocess.run([*cmd, "confirmations", "--dataset", str(self.root),
                              "--config", str(cfg), "--out", str(out)],
                             capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr)
        sheet = out / "confirmations.csv"
        self.assertEqual(sheet.stat().st_mode & 0o777, 0o600)
        rows = ev.read_confirmations(sheet)
        for r in rows:
            r.update(confirm="yes", reviewer="owner", reviewer_role="owner", date=DAY)
        with sheet.open("w", encoding="utf-8", newline="") as stream:
            w = csv.DictWriter(stream, ev.CONFIRMATION_COLUMNS)
            w.writeheader()
            w.writerows(rows)
        res = subprocess.run([*cmd, "confirm", str(sheet), "--dataset", str(self.root),
                              "--config", str(cfg)], capture_output=True, text=True,
                             check=False)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout)["by_result"], {"added": len(rows)})
        res = subprocess.run([*cmd, "confirmations", "--dataset", str(self.root),
                              "--config", str(cfg), "--out", str(out)],
                             capture_output=True, text=True, check=False)
        self.assertNotEqual(res.returncode, 0)  # never overwrites a sheet
