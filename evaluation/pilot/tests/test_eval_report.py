"""Offline tests for the S7 report generator (#518).

The golden report is generated from the synthetic fixture
(``fixtures/synthetic_v1`` + ``synthetic_v1_runs``; invented content only) and
compared byte for byte with ``fixtures/synthetic_v1_runs/report_golden/``.
After an intended change of the report format, regenerate the golden files
with ``REPORT_GOLDEN_UPDATE=1 pytest evaluation/pilot/tests/test_eval_report.py``
and review the diff.
"""

from __future__ import annotations

import csv
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import ClassVar

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dataset_spec as dsp
import eval_compare as ecmp
import eval_report as rep
import eval_results as er
import evaluate

EVALUATION = Path(__file__).resolve().parents[2]
FIXTURE = EVALUATION / "fixtures" / "synthetic_v1"
RUNS = EVALUATION / "fixtures" / "synthetic_v1_runs"
GOLDEN = RUNS / "report_golden"
# synthetic_v1 keeps its decisions in files: an explicit legacy reproduction.
CONFIG = {"approved": "assessments/approved.csv", "proposals": "assessments/proposals.json",
          "legacy_reproduction": True}
REPORT_FILES = ("REPORT.md", "report.json", "errors.csv", "pending.csv",
                "technical_failures.csv", "coverage.csv")
SHAREABLE_FILES = ("REPORT.md", "report.json", "error_summary.csv", "coverage.csv")
CANARY = "sk-canary-credential-0123456789"
# Invented end-to-end summary (format of eval_e2e.summarise); no real run.
E2E_SUMMARY = {
    "execution_id": "e2e_synthetic", "execution_mode": "end_to_end",
    "input_variant": "original", "modified_input": False,
    "planned_slots": 3, "slots_run": 3, "run_complete": True,
    "run_states": {"complete": 3},
    "processing": {"completed": 1, "ocr_failed": 1, "upload_rejected": 1},
    "final_outcomes": {"not_processed": 1, "prediction": 1, "technical_failure": 1},
    "coverage": {"completed": 1, "planned": 3, "rate": 0.3333},
    "production_rejections": ["SYN-C1 r1: upload_rejected"],
    "technical_failures": ["SYN-B1 r1: ocr_failed (no_llm)"],
    "classification_outcomes": {"prediction": 1}, "extraction_outcomes": {"success": 1},
    "durations_s": {"end_to_end_median": 12.5, "end_to_end_max": 12.5,
                    "stages_median": {"classification": 4.0, "extraction": 6.0, "ocr": 2.5}},
    "limits": {"documents_beyond_page_limit": 0, "text_truncated_slots": 0,
               "upload_rejected_slots": 1},
    "degraded": {"explanation": 1}, "anomalies": [], "attempts": 3,
    "llm_requests_by_purpose": {"classification": 1, "extraction": 1}, "llm_requests": 2,
    "quality": "see the classification and extraction envelopes of this run",
    "not_observable": ["OCR confidence and layout analysis internals"],
}


def build_workspace(tmp: Path) -> Path:
    """Synthetic dataset copy, saved result sets and report settings; returns settings."""
    root = tmp / "ds"
    shutil.copytree(FIXTURE, root)
    shutil.copytree(RUNS / "overlay", root, dirs_exist_ok=True)
    dsp.write_lock(dsp.load(root))
    ds = dsp.load(root)
    out = tmp / "saved"
    sets = {
        "extraction": evaluate.evaluate_extraction(ds, ["batch_syn_ext"], config=CONFIG),
        "classification": evaluate.evaluate_classification(
            ds, root / "runs" / "classifier_batches" / "batch_syn_cls"),
        "ocr": evaluate.evaluate_ocr(ds, "ocr_syn"),
    }
    # a second extraction configuration (without the pending proposals) and a real
    # comparison of the two (declared variable: assessments)
    sets["extraction_no_proposals"] = evaluate.evaluate_extraction(
        ds, ["batch_syn_ext"], config={"approved": CONFIG["approved"],
                                       "legacy_reproduction": True})
    for name, (env, met) in sets.items():
        evaluate.write_outputs(out / name, env, met)
    art = evaluate.compare_results(sets["extraction_no_proposals"][0], sets["extraction"][0],
                                   {"variables": ["assessments"]}, ds)
    ecmp.write(art, out / "comparison")
    (out / "e2e_summary.json").write_text(json.dumps(E2E_SUMMARY, indent=1), encoding="utf-8")
    annotations = [
        {"document_id": "SYN-A1", "repetition": 2, "unit": {"field": "sender"},
         "cause": "sender line split across two lines (synthetic)", "status": "verified",
         "source": "synthetic note",
         "downstream_impact": "reply addressed to the wrong office (synthetic)",
         "proposed_correction": "join wrapped sender lines (synthetic)",
         "resolution_status": "open"},
        {"section": "Extraction", "document_id": "SYN-A3", "repetition": 2,
         "unit": {"field": "due_date"}, "cause": "possibly the relative date (synthetic)",
         "status": "hypothesis", "source": "synthetic note"},
    ]
    (tmp / "annotations.json").write_text(json.dumps(annotations), encoding="utf-8")
    (tmp / "NOTES.md").write_text("Synthetic analyst note.\n", encoding="utf-8")
    settings = {
        "title": "Synthetic report", "report_id": "synthetic-v1",
        "description": "Invented fixture; every figure is checked in test_eval_library.",
        "dataset": "ds", "critical": {"fields": ["due_date"]},
        "annotations": "annotations.json", "notes": ["NOTES.md"],
        "comparisons": ["saved/comparison/comparison.json"],
        "shareable_description": "Synthetic aggregate figures.",
        "shareable_limitations": ["Synthetic data only."],
        "sections": [
            {"name": "Classification", "component": "classification",
             "results": "saved/classification/results.json",
             "metrics": "saved/classification/metrics.json"},
            {"name": "Extraction", "component": "extraction",
             "results": "saved/extraction/results.json",
             "metrics": "saved/extraction/metrics.json"},
            {"name": "Extraction without proposals", "component": "extraction",
             "results": "saved/extraction_no_proposals/results.json",
             "metrics": "saved/extraction_no_proposals/metrics.json"},
            {"name": "OCR", "component": "ocr", "results": "saved/ocr/results.json",
             "metrics": "saved/ocr/metrics.json"},
            {"name": "End to end", "component": "end_to_end",
             "summary": "saved/e2e_summary.json"},
        ],
        "limitations": ["Synthetic data; figures say nothing about real documents."],
    }
    path = tmp / "report_settings.json"
    path.write_text(json.dumps(settings, indent=1), encoding="utf-8")
    return path


def without_input_hashes(text: str) -> dict:
    """report.json with the input sha256 values removed (they hash path-bearing files)."""
    data = json.loads(text)
    data["inputs"] = [{k: v for k, v in i.items() if k != "sha256"} for i in data["inputs"]]
    return data


class ReportCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.settings_path = build_workspace(self.tmp)

    def settings(self, **changes) -> dict:
        raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
        raw.update(changes)
        return rep.normalise_settings(raw, self.tmp)

    def render(self, **changes) -> dict[str, str]:
        return rep.render(self.settings(**changes), secrets=[CANARY])


class TestGoldenReport(ReportCase):
    def test_golden_report(self):
        for mode, names in (("private", REPORT_FILES), ("shareable", SHAREABLE_FILES)):
            files = self.render(mode=mode)
            folder = GOLDEN / mode
            if os.environ.get("REPORT_GOLDEN_UPDATE"):
                folder.mkdir(parents=True, exist_ok=True)
                for name, text in files.items():
                    (folder / name).write_text(text, encoding="utf-8")
            self.assertEqual(sorted(files), sorted(names), mode)
            for name in names:
                golden = (folder / name).read_text(encoding="utf-8")
                if name == "report.json":
                    self.assertEqual(without_input_hashes(files[name]),
                                     without_input_hashes(golden), mode)
                else:
                    self.assertEqual(files[name], golden, f"{mode}/{name}")

    def test_no_absolute_path_in_any_file(self):
        for name, text in self.render().items():
            self.assertNotIn(str(self.tmp), text, name)

    def test_required_sections_in_order(self):
        md = self.render()["REPORT.md"]
        positions = [md.index(f". {title}\n") for title in rep.SECTIONS]
        self.assertEqual(positions, sorted(positions))

    def test_report_figures_equal_saved_metrics(self):
        data = json.loads(self.render()["report.json"])
        for sec in data["sections"]:
            if "metrics" in sec:
                folder = {"Extraction without proposals": "extraction_no_proposals"}.get(
                    sec["name"], sec["component"])
                saved = json.loads((self.tmp / "saved" / folder /
                                    "metrics.json").read_text(encoding="utf-8"))
                self.assertEqual(sec["metrics"], saved, sec["name"])


class TestGoldenAgainstHandComputed(unittest.TestCase):
    """The golden report shows the hand-computed figures of expected_metrics.json."""

    def test_headline_figures(self):
        expected = json.loads((RUNS / "expected_metrics.json").read_text(encoding="utf-8"))
        data = json.loads((GOLDEN / "private" / "report.json").read_text(encoding="utf-8"))
        secs = {s["name"]: s for s in data["sections"]}
        overall = secs["Extraction"]["metrics"]["approved"]["overall"]
        for key, value in expected["extraction"]["overall"].items():
            self.assertEqual(overall[key], value, key)
        raw = secs["Classification"]["metrics"]["raw"]
        e = expected["classification"]["raw"]
        self.assertEqual((raw["correct"], raw["units"]["scored_slots"], raw["accuracy"]),
                         (e["correct"], e["scored_slots"], e["accuracy"]))
        pages = secs["OCR"]["metrics"]["all_scored_pages"]
        for key, value in expected["ocr"]["all_scored_pages"].items():
            self.assertEqual(pages[key], value, key)
        md = (GOLDEN / "private" / "REPORT.md").read_text(encoding="utf-8")
        self.assertIn("| Extraction | strict field accuracy (approved only) | 15/22 (0.6818) |",
                      md)
        self.assertIn("| Classification | accuracy (raw view) | 3/5 (0.6000) |", md)
        self.assertEqual(secs["Extraction"]["derived"]["pending_units"],
                         expected["extraction"]["overall"]["pending_slots"])


class TestIdempotence(ReportCase):
    def test_regeneration_is_identical_and_refuses_changes(self):
        out = self.tmp / "report"
        self.assertEqual(rep.write(self.render(), out), "written")
        first = {n: (out / n).read_bytes() for n in REPORT_FILES}
        self.assertEqual(rep.write(self.render(), out), "unchanged")
        self.assertEqual(first, {n: (out / n).read_bytes() for n in REPORT_FILES})
        with self.assertRaises(FileExistsError):
            rep.write(self.render(title="Another title"), out)
        self.assertEqual(first, {n: (out / n).read_bytes() for n in REPORT_FILES})

    def test_cli(self):
        out = self.tmp / "cli"
        self.assertEqual(rep.main(["--settings", str(self.settings_path), "--out", str(out)]), 0)
        self.assertEqual(rep.main(["--settings", str(self.settings_path), "--out", str(out)]), 0)
        (out / "REPORT.md").write_text("edited by hand\n", encoding="utf-8")
        self.assertEqual(rep.main(["--settings", str(self.settings_path), "--out", str(out)]), 1)


class TestRefusals(ReportCase):
    def test_metrics_not_matching_results_are_refused(self):
        path = self.tmp / "saved" / "extraction" / "metrics.json"
        met = json.loads(path.read_text(encoding="utf-8"))
        met["approved"]["overall"]["correct"] += 1
        path.write_text(json.dumps(met), encoding="utf-8")
        with self.assertRaisesRegex(rep.ReportError, "differs from the recomputation"):
            self.render()

    def test_metrics_written_before_a_new_metric_are_refused_with_a_hint(self):
        path = self.tmp / "saved" / "extraction" / "metrics.json"
        met = json.loads(path.read_text(encoding="utf-8"))
        del met["approved"]["overall"]["not_run_slots"]  # older metric definitions
        path.write_text(json.dumps(met), encoding="utf-8")
        with self.assertRaisesRegex(rep.ReportError, "predates the current metric "
                                    "definitions.*evaluate metrics"):
            self.render()
        met["approved"]["overall"]["technical_failure_slots"] += 1  # and a changed figure
        path.write_text(json.dumps(met), encoding="utf-8")
        with self.assertRaisesRegex(rep.ReportError, "'approved' differs from the "
                                    "recomputation"):
            self.render()

    def test_metrics_of_another_run_are_refused(self):
        src = self.tmp / "saved" / "ocr" / "metrics.json"
        shutil.copy(src, self.tmp / "saved" / "extraction" / "metrics.json")
        with self.assertRaisesRegex(rep.ReportError, "metrics belong to"):
            self.render()

    def test_component_run_cannot_be_reported_as_end_to_end(self):
        raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
        raw["sections"][1]["chain"] = "end_to_end"
        with self.assertRaisesRegex(rep.ReportError, "cannot be reported as end to end"):
            rep.render(rep.normalise_settings(raw, self.tmp))

    def test_end_to_end_results_must_be_declared(self):
        path = self.tmp / "saved" / "extraction" / "results.json"
        env = er.read(path)
        cfg = json.loads(json.dumps(env["configuration"]))
        for rc in cfg["run_configurations"]:
            rc["execution_mode"] = "end_to_end"
        new = er.envelope("extraction", env["dataset"], cfg, env["sources"], env["records"])
        path.unlink()
        er.write(new, path)
        met_path = self.tmp / "saved" / "extraction" / "metrics.json"
        met = json.loads(met_path.read_text(encoding="utf-8"))
        met["result_run_id"] = new["run_id"]
        met_path.write_text(json.dumps(met), encoding="utf-8")
        with self.assertRaisesRegex(rep.ReportError, "declare chain 'end_to_end'"):
            self.render()

    def test_unknown_settings_and_sections(self):
        with self.assertRaises(rep.ReportError):
            self.render(colour="blue")
        with self.assertRaises(rep.ReportError):
            self.render(sections=[{"name": "x", "component": "translation"}])
        bad = [{"section": "Nope", "document_id": "SYN-A1", "repetition": 1,
                "unit": {"field": "sender"}, "cause": "c", "status": "verified"}]
        (self.tmp / "annotations.json").write_text(json.dumps(bad), encoding="utf-8")
        with self.assertRaisesRegex(rep.ReportError, "unknown section"):
            self.render()

    def test_other_dataset_is_refused(self):
        path = self.tmp / "saved" / "ocr" / "results.json"
        env = json.loads(path.read_text(encoding="utf-8"))
        env["dataset"]["dataset_id"] = "another"
        path.write_text(json.dumps(env), encoding="utf-8")
        with self.assertRaisesRegex(rep.ReportError, "belong to dataset"):
            self.render()


class TestContent(ReportCase):
    def setUp(self):
        super().setUp()
        self.files = self.render()
        self.data = json.loads(self.files["report.json"])

    def rows(self, name: str) -> list[dict]:
        return list(csv.DictReader(io.StringIO(self.files[name])))

    def test_pending_units_are_never_errors(self):
        pending = self.rows("pending.csv")
        self.assertTrue(pending)
        keys = {(r["section"], r["document_id"], r["repetition"], r["unit"]) for r in pending}
        errors = {(r["section"], r["document_id"], r["repetition"], r["unit"])
                  for r in self.rows("errors.csv")}
        self.assertFalse(keys & errors)

    def test_technical_failures_are_not_errors(self):
        tech = self.rows("technical_failures.csv")
        self.assertTrue(tech)
        errors = {(r["section"], r["document_id"], r["repetition"], r["unit"])
                  for r in self.rows("errors.csv")}
        self.assertFalse({(r["section"], r["document_id"], r["repetition"], r["unit"])
                          for r in tech} & errors)

    def test_critical_only_on_a_recorded_basis(self):
        for r in self.rows("errors.csv"):
            if r["critical"] == "yes":
                self.assertTrue(r["critical_basis"])
                if r["component"] == "extraction":
                    self.assertEqual(r["unit"], "field=due_date")
            else:
                self.assertEqual(r["critical"], "not assessed")

    def test_causes_only_from_annotations(self):
        rows = self.rows("errors.csv")
        verified = [r for r in rows if r["verified_cause"]]
        hypotheses = [r for r in rows if r["hypothesis"]]
        self.assertEqual({(r["document_id"], r["unit"]) for r in verified},
                         {("SYN-A1", "field=sender")})
        self.assertEqual({(r["document_id"], r["unit"]) for r in hypotheses},
                         {("SYN-A3", "field=due_date")})
        for r in verified + hypotheses:
            self.assertEqual(r["annotation_source"], "synthetic note")
        for r in rows:
            if not (r["verified_cause"] or r["hypothesis"]):
                self.assertEqual(r["annotation_source"], "")

    def test_consolidated_error_columns(self):
        rows = self.rows("errors.csv")
        self.assertEqual(list(rows[0]), rep.ERROR_COLUMNS)
        sender = next(r for r in rows if r["document_id"] == "SYN-A1"
                      and r["unit"] == "field=sender" and r["section"] == "Extraction")
        self.assertEqual(sender["downstream_impact"],
                         "reply addressed to the wrong office (synthetic)")
        self.assertEqual(sender["proposed_correction"], "join wrapped sender lines (synthetic)")
        self.assertEqual(sender["resolution_status"], "open")
        # without an annotation nothing is invented
        other = [r for r in rows if r["document_id"] == "SYN-A3"]
        self.assertTrue(all(r["proposed_correction"] == "" for r in other))
        self.assertTrue(all(r["resolution_status"] == "not recorded" for r in other))
        # the candidate run of the included comparison carries both sides
        self.assertTrue(sender["comparison_id"])
        self.assertEqual((sender["baseline_outcome"], sender["candidate_outcome"],
                          sender["change"]), ("incorrect", "incorrect", "unchanged"))
        self.assertEqual(sender["baseline_value"], sender["candidate_value"])
        classification = next(r for r in rows if r["component"] == "classification")
        self.assertEqual(classification["change"], "no included comparison covers this run")

    def test_unique_errors_repetitions_and_configurations(self):
        rows = self.rows("errors.csv")
        by_id: dict[str, list[dict]] = {}
        for r in rows:
            by_id.setdefault(r["error_id"], []).append(r)
        self.assertEqual(len({r["observation_id"] for r in rows}), len(rows))
        multi = [v for v in by_id.values() if len({r["section"] for r in v}) > 1]
        self.assertTrue(multi)  # the same error in both extraction configurations
        for group in by_id.values():
            self.assertEqual({int(r["observations_of_error"]) for r in group}, {len(group)})
        stats = self.data["counts"]["error_statistics"]
        self.assertEqual(stats["observations"], len(rows))
        self.assertEqual(stats["unique_errors"], len(by_id))
        self.assertEqual(stats["in_multiple_configurations"], len(multi))
        # stable: identical IDs when regenerated
        again = {r["observation_id"]: r["error_id"]
                 for r in csv.DictReader(io.StringIO(self.render()["errors.csv"]))}
        self.assertEqual(again, {r["observation_id"]: r["error_id"] for r in rows})

    def test_end_to_end_kept_apart_from_quality(self):
        md = self.files["REPORT.md"]
        self.assertIn("processing success (completed / planned) | 1/3 (0.3333)", md)
        self.assertIn("production end to end (original document through the view)", md)
        self.assertIn("controlled component run", md)


class TestShareable(ReportCase):
    """The shareable report holds aggregate figures only."""

    def setUp(self):
        super().setUp()
        self.files = self.render(mode="shareable")
        self.text = "\n".join(self.files.values())
        self.ds = dsp.load(self.tmp / "ds")

    def test_files_are_the_aggregate_set(self):
        self.assertEqual(sorted(self.files), sorted(SHAREABLE_FILES))

    def test_no_identifiers_filenames_paths_or_values(self):
        for doc_id, doc in self.ds.documents.items():
            self.assertNotIn(doc_id, self.text)
            self.assertNotIn(doc.filename, self.text)
        self.assertNotIn(str(self.tmp), self.text)
        self.assertNotIn(str(Path.home()), self.text)
        private = rep.render(self.settings(), secrets=[CANARY])
        # Classification labels and the invalid-output marker are aggregate
        # vocabulary (confusion matrix); document values must not appear.
        values = {r[k] for name in ("errors.csv", "pending.csv")
                  for r in csv.DictReader(io.StringIO(private[name]))
                  if r.get("component", "") != "classification"
                  for k in ("expected", "actual") if len(r[k]) >= 12}
        values -= {rep.ec.INVALID}
        self.assertTrue(values)
        for v in values:
            self.assertNotIn(v, self.text)
        for note in ("sender line split", "possibly the relative date", "wrong office",
                     "Synthetic analyst note", "NOTES.md", "synthetic timeout",
                     "Invented fixture"):  # annotation, note, error text, private description
            self.assertNotIn(note, self.text)

    def test_allowlisted_figures_are_present(self):
        data = json.loads(self.files["report.json"])
        self.assertEqual(data["mode"], "shareable")
        ext = next(s for s in data["sections"] if s["name"] == "Extraction")
        self.assertEqual(ext["metrics"]["approved"]["overall"]["correct"], 15)
        self.assertNotIn("documents", ext["metrics"])
        self.assertTrue(all("path" not in i for i in data["inputs"]))
        self.assertIn("Synthetic aggregate figures.", self.files["REPORT.md"])
        self.assertIn("Declared in the report settings: Synthetic data only.",
                      self.files["REPORT.md"])
        self.assertEqual(len(data["comparisons"]), 1)
        self.assertNotIn("units", json.dumps(data["comparisons"][0]["changes"]))

    def test_leak_in_settings_text_is_refused(self):
        raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
        raw["mode"] = "shareable"
        raw["sections"][0]["name"] = "Classification of SYN-A1"
        with self.assertRaisesRegex(rep.ReportError, "document identifier"):
            rep.render(rep.normalise_settings(raw, self.tmp), secrets=[CANARY])
        raw["sections"][0]["name"] = "Classification"
        raw["shareable_description"] = "Sender was Stadtwerke Musterstadt"
        with self.assertRaisesRegex(rep.ReportError, "extracted or reference value"):
            rep.render(rep.normalise_settings(raw, self.tmp), secrets=[CANARY])

    def test_credential_is_refused_in_both_modes(self):
        for mode in ("private", "shareable"):
            with self.assertRaisesRegex(rep.ReportError, "credential"):
                self.render(mode=mode, title=f"Report {CANARY}")


class TestPrivateStorage(ReportCase):
    def git(self, *args: str) -> None:
        subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)

    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        (self.repo / ".gitignore").write_text("protected/\n", encoding="utf-8")

    def test_private_report_refused_in_a_trackable_location(self):
        with self.assertRaisesRegex(rep.ReportError, "private report refused"):
            rep.write(self.render(), self.repo / "reports" / "r1")
        self.assertFalse((self.repo / "reports").exists())

    def test_private_report_in_ignored_storage_is_owner_only(self):
        out = self.repo / "protected" / "r1"
        self.assertEqual(rep.write(self.render(), out), "written")
        self.assertEqual(out.stat().st_mode & 0o777, 0o700)
        self.assertTrue(all((out / n).stat().st_mode & 0o777 == 0o600 for n in REPORT_FILES))

    def test_existing_private_report_readable_by_others_is_refused(self):
        out = self.repo / "protected" / "r2"
        files = self.render()
        self.assertEqual(rep.write(files, out), "written")
        self.assertEqual(rep.write(files, out), "unchanged")
        name = min(REPORT_FILES)
        (out / name).chmod(0o644)
        with self.assertRaisesRegex(rep.ReportError, "readable by group or others"):
            rep.write(files, out)
        self.assertEqual((out / name).stat().st_mode & 0o777, 0o644)  # not changed silently
        (out / name).chmod(0o600)
        out.chmod(0o755)
        with self.assertRaisesRegex(rep.ReportError, "readable by group or others"):
            rep.write(files, out)
        out.chmod(0o700)
        self.assertEqual(rep.write(files, out), "unchanged")

    def test_private_files_are_created_owner_only_whatever_the_umask(self):
        old = os.umask(0)
        try:
            out = self.repo / "protected" / "r3"
            self.assertEqual(rep.write(self.render(), out), "written")
        finally:
            os.umask(old)
        self.assertEqual(out.stat().st_mode & 0o777, 0o700)
        self.assertTrue(all((out / n).stat().st_mode & 0o777 == 0o600 for n in REPORT_FILES))

    def test_shareable_report_may_be_written_anywhere(self):
        out = self.repo / "reports" / "share"
        self.assertEqual(rep.write(self.render(mode="shareable"), out, private=False),
                         "written")

    def test_cli_uses_the_mode_of_the_settings(self):
        raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
        self.settings_path.write_text(json.dumps(raw), encoding="utf-8")
        self.assertEqual(rep.main(["--settings", str(self.settings_path),
                                   "--out", str(self.repo / "reports" / "cli")]), 1)


class TestCompleteness(ReportCase):
    def test_unknown_metric_block_is_refused(self):
        path = self.tmp / "saved" / "ocr" / "metrics.json"
        met = json.loads(path.read_text(encoding="utf-8"))
        met["new_metric"] = 1
        path.write_text(json.dumps(met), encoding="utf-8")
        with self.assertRaisesRegex(rep.ReportError, "unknown to the report"):
            self.render()

    def test_every_section_states_metric_availability(self):
        md = self.render()["REPORT.md"]
        self.assertEqual(md.count("Metric availability:"), 5)
        self.assertIn("end-to-end latency p90", md)
        self.assertIn("fact-level metrics (", md)
        self.assertIn("reliable-page CER/WER (no reliable pages)", md)

    def test_comparison_metrics_with_denominators(self):
        md = self.render()["REPORT.md"]
        self.assertIn("| strict_accuracy | mutually_resolved |", md)
        self.assertIn("Baseline n/d", md)


class TestMissingRunConfiguration(ReportCase):
    """Regression: a result set with a record whose run folder has no readable
    run.json (run configuration values all None) crashed the scope section."""

    def setUp(self):
        super().setUp()
        ds_root = self.tmp / "ds"
        batches = ds_root / "runs" / "batches"
        shutil.copytree(batches / "batch_syn_ext", batches / "batch_syn_missing")
        status = batches / "batch_syn_missing" / "status.csv"
        rows = list(csv.DictReader(io.StringIO(status.read_text(encoding="utf-8"))))
        rows[0]["run_dir"] = "runs/extractor_b1/missing_attempt"
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
        status.write_text(out.getvalue(), encoding="utf-8")
        env, met = evaluate.evaluate_extraction(dsp.load(ds_root), ["batch_syn_missing"],
                                                config=CONFIG)
        configs = env["configuration"]["run_configurations"]
        self.assertTrue(any(all(v is None for v in rc.values()) for rc in configs))
        self.assertTrue(any(rc.get("model") for rc in configs))
        evaluate.write_outputs(self.tmp / "saved" / "extraction_missing", env, met)
        raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
        self.sections = [s for s in raw["sections"] if s["name"] != "Extraction"] + [
            {"name": "Extraction", "component": "extraction",
             "results": "saved/extraction_missing/results.json",
             "metrics": "saved/extraction_missing/metrics.json"}]

    def test_both_modes_render_without_the_empty_configuration(self):
        for mode in ("private", "shareable"):
            md = self.render(sections=self.sections, mode=mode)["REPORT.md"]
            table = md.split("Recorded run configurations:", 1)[1].split("\n\n", 2)[1]
            rows = [r for r in table.splitlines() if r.startswith("| Extraction |")]
            self.assertTrue(rows, mode)
            self.assertFalse([r for r in rows if "| None |" in r], mode)


class TestCriticalFromLedger(unittest.TestCase):
    class Store:
        def __init__(self, versions):
            self.by_id = {v["assessment_id"]: v for v in versions}
            self.versions = versions

        def history(self, aid):
            return self.versions

    RULE: ClassVar[dict] = {"critical": {"fields": [], "legal_significance": ["high"]}}

    def test_legal_significance_from_the_store(self):
        store = self.Store([{"assessment_id": "A-1", "provenance": {}},
                            {"assessment_id": "A-2", "provenance": {
                                "legal_significance": "high", "error_type": "omission"}}])
        ledger = rep._ledger(store, "A-2")
        self.assertEqual(ledger, {"legal_significance": "high", "error_type": "omission"})
        rec = {"component": "extraction", "unit": {"field": "x"}, "details": {}}
        self.assertEqual(rep.critical(rec, ledger, self.RULE)[0], "yes")
        self.assertEqual(rep.critical(rec, {"legal_significance": "medium"}, self.RULE)[0],
                         "no")
        self.assertEqual(rep.critical(rec, {}, self.RULE), ("not assessed", ""))
        self.assertEqual(rep._ledger(store, None), {})
        self.assertEqual(rep._ledger(None, "A-2"), {})


if __name__ == "__main__":
    unittest.main()


class TestConfiguredSecrets(unittest.TestCase):
    """Credentials come from the configuration files: no Django, no network."""

    def test_no_django_setup_and_no_network(self):
        pilot = Path(rep.__file__).resolve().parent
        code = (
            "import socket, sys\n"
            "def refuse(*a, **k):\n"
            "    raise SystemExit('network access: ' + repr(a[:1]))\n"
            "socket.getaddrinfo = refuse\n"
            "socket.socket.connect = refuse\n"
            f"sys.path.insert(0, {str(pilot)!r})\n"
            "import eval_report\n"
            "eval_report.configured_secrets()\n"
            "assert 'integreat_chat.core.settings' not in sys.modules, 'settings imported'\n"
            "assert 'django.conf' not in sys.modules or not __import__('django.conf')"
            ".conf.settings.configured, 'django configured'\n"
            "print('ok')\n")
        env = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                              env=env, check=False)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "ok"), done.stderr)

    def test_both_files_placeholders_and_errors(self):
        import eval_credentials as ecr

        with tempfile.TemporaryDirectory() as tmp:
            etc, repo = Path(tmp) / "etc.ini", Path(tmp) / "repo.ini"
            etc.write_text(f"[LiteLLM]\nAPI_KEY = {CANARY}\n", encoding="utf-8")
            repo.write_text("[LiteLLM]\nAPI_KEY = changeme\n[OPENSEARCH]\n"
                            "PASSWORD = other-secret-value\nUSER = admin\n",
                            encoding="utf-8")
            self.assertEqual(ecr.configured_credentials([etc, repo]),
                             sorted([CANARY, "other-secret-value"]))
            self.assertEqual(ecr.configured_credentials([Path(tmp) / "absent.ini"]), [])
            broken = Path(tmp) / "broken.ini"
            broken.write_text(f"API_KEY = {CANARY}\n", encoding="utf-8")  # no section
            with self.assertRaises(ecr.CredentialConfigError) as caught:
                ecr.configured_credentials([broken])
            self.assertNotIn(CANARY, str(caught.exception))
            etc.chmod(0)
            try:
                if os.access(etc, os.R_OK):
                    self.skipTest("running with privileges that ignore file modes")
                with self.assertRaises(ecr.CredentialConfigError):
                    ecr.configured_credentials([etc])
            finally:
                etc.chmod(0o600)


class TestLegacyIdentification(ReportCase):
    """Results without approval-policy metadata (written before the policy) are
    legacy reproductions in every report file; validated ones are not."""

    def pre_policy_section(self, name):
        saved = self.tmp / "saved"
        env = er.read(saved / "extraction" / "results.json")
        met = json.loads((saved / "extraction" / "metrics.json").read_text(encoding="utf-8"))
        cfg = {k: v for k, v in env["configuration"].items() if k != "approval_policy"}
        old = er.envelope("extraction", env["dataset"], cfg, env["sources"], env["records"])
        old_met = {k: v for k, v in met.items() if k != "approval_policy"}
        old_met["result_run_id"] = old["run_id"]
        evaluate.write_outputs(saved / name, old, old_met)
        return {"name": "Pre-policy extraction", "component": "extraction",
                "results": f"saved/{name}/results.json", "metrics": f"saved/{name}/metrics.json"}

    def validated_section(self):
        ds = dsp.load(self.tmp / "ds")
        env, met = evaluate.evaluate_extraction(ds, ["batch_syn_ext"], config={})
        evaluate.write_outputs(self.tmp / "saved" / "validated", env, met)
        return {"name": "Validated extraction", "component": "extraction",
                "results": "saved/validated/results.json",
                "metrics": "saved/validated/metrics.json"}

    def test_pre_policy_artifacts_are_identified_as_legacy_everywhere(self):
        sections = [self.pre_policy_section("pre_policy"), self.validated_section()]
        (self.tmp / "no_annotations.json").write_text("[]", encoding="utf-8")
        for mode in ("private", "shareable"):
            files = self.render(mode=mode, sections=sections, comparisons=[],
                                annotations="no_annotations.json")
            md = files["REPORT.md"]
            self.assertIn("Pre-policy extraction: LEGACY REPRODUCTION", md, mode)
            self.assertIn("**Approval policy:** LEGACY REPRODUCTION", md, mode)
            self.assertNotIn("Validated extraction: LEGACY", md, mode)
            data = json.loads(files["report.json"])
            policy = {s["name"]: s.get("approval_policy", {}).get("mode")
                      for s in data["sections"]}
            self.assertEqual(policy, {"Pre-policy extraction": "legacy_reproduction",
                                      "Validated extraction": "validated"}, mode)

    def test_metrics_naming_another_policy_are_refused(self):
        section = self.validated_section()
        (self.tmp / "no_annotations.json").write_text("[]", encoding="utf-8")
        path = self.tmp / section["metrics"]
        met = json.loads(path.read_text(encoding="utf-8"))
        met["approval_policy"] = {"mode": "legacy_reproduction", "label": "x"}
        path.write_text(json.dumps(met), encoding="utf-8")
        with self.assertRaisesRegex(rep.ReportError, "approval policy"):
            self.render(sections=[section], comparisons=[], annotations="no_annotations.json")
