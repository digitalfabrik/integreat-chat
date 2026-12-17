"""S8: the complete workflow on the second synthetic dataset (synthetic_v2).

Executes every ``bceval`` line of ``fixtures/synthetic_v2/walkthrough/
walkthrough.sh`` through the unified command line (same arguments, same
expected exit codes) on a temporary copy of the dataset, then checks the
results against ``expected_results.json`` (derived by hand before the first
run). Model and OCR are the scripted offline adapters (``eval_offline``); the
production classifier, extractor, OCR path and Bescheid-Check view run
unchanged; no network connection leaves the machine.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import shlex
import shutil
import socket
import sys
from pathlib import Path

import pytest

PILOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PILOT))

import bceval
import eval_offline

FIXTURE = PILOT.parent / "fixtures" / "synthetic_v2"
SCRIPT = FIXTURE / "walkthrough" / "walkthrough.sh"
EXPECTED = json.loads((FIXTURE / "walkthrough" / "expected_results.json")
                      .read_text(encoding="utf-8"))


def tree_hash(root: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts:
            h.update(str(p.relative_to(root)).encode() + b"\0" + p.read_bytes())
    return h.hexdigest()


def steps(work: Path) -> list[tuple[list[str], int]]:
    """``bceval`` lines of the walkthrough with ``$W``/``$S`` resolved."""
    out = []
    for line in SCRIPT.read_text(encoding="utf-8").splitlines():
        if not line.startswith("bceval ") or line.startswith("bceval()"):
            continue
        code = 0
        m = re.search(r"\|\| test \$\? -eq (\d+)\s*$", line)
        if m:
            code, line = int(m.group(1)), line[:m.start()]
        line = line.replace("$S", str(work / "walkthrough")).replace("$W", str(work))
        out.append((shlex.split(line)[1:], code))
    return out


def metrics(work: Path, name: str) -> dict:
    return json.loads((work / "results" / name / "metrics.json").read_text(encoding="utf-8"))


def rows(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


@pytest.fixture(scope="module")
def work(tmp_path_factory):
    before = tree_hash(FIXTURE)
    gai = socket.getaddrinfo
    work = tmp_path_factory.mktemp("s8") / "walkthrough_v2"
    shutil.copytree(FIXTURE, work, ignore=shutil.ignore_patterns("__pycache__"))
    executed = []
    for args, code in steps(work):
        got = bceval.main(args)
        executed.append(args[0])
        assert got == code, f"bceval {' '.join(args)} -> exit {got}, expected {code}"
        assert eval_offline.installed() is None  # restored after every command
    assert socket.getaddrinfo is gai  # network guard removed again
    assert tree_hash(FIXTURE) == before  # the fixture itself is never written
    assert len(executed) >= 25
    return work


def test_every_workflow_stage_ran(work):
    for folder in ("runs/classifier_batches/cls_a", "runs/batches/ext_a", "runs/batches/ext_b",
                   "runs/ocr_batches/ocr_a", "runs/e2e_batches/e2e_a"):
        plan = json.loads((work / folder / "plan.json").read_text(encoding="utf-8"))
        assert plan["offline"]["sha256"] == eval_offline.script_identity(
            FIXTURE / "walkthrough" / "offline_script.json")["sha256"]
    for name in ("classifier", "extractor_a", "extractor_a_rescored", "extractor_b", "ocr",
                 "e2e_classification", "e2e_extraction"):
        assert (work / "results" / name / "results.json").is_file()
    assert (work / "comparisons/model_a_vs_b/comparison.json").is_file()
    assert (work / "reports/private/errors.csv").is_file()
    assert (work / "reports/shareable/error_summary.csv").is_file()


def test_classification(work):
    exp, m = EXPECTED["classification"], metrics(work, "classifier")["raw"]
    assert m["correct"] == exp["correct"] and m["accuracy"] == exp["accuracy"]
    assert m["units"]["scored_slots"] == exp["scored_slots"]
    assert m["units"]["eligible_slots"] == exp["eligible_slots"]
    assert m["units"]["unresolved_reference_documents"] == list(exp["excluded"])
    assert m["attempts"] == exp["attempts"]
    assert m["technical_failure_rate_attempts"] == exp["technical_failure_rate"]
    assert m["micro"]["f1"] == exp["micro_f1"] and m["macro"]["f1"] == exp["macro_f1"]


@pytest.mark.parametrize("name", ["extraction_a", "extraction_a_rescored", "extraction_b"])
def test_extraction(work, name):
    folder = {"extraction_a": "extractor_a", "extraction_a_rescored": "extractor_a_rescored",
              "extraction_b": "extractor_b"}[name]
    got = metrics(work, folder)["approved"]["overall"]
    exp = {k: v for k, v in EXPECTED[name].items() if k not in ("derivation", "eligible_slots")}
    assert {k: got[k] for k in exp} == exp
    assert got["resolved_slots"] + got["unresolved_slots"] + \
        got["technical_failure_slots"] == EXPECTED[name]["eligible_slots"]


def test_review_queue_and_decisions(work):
    queue = json.loads((work / "review/round1/queue.json").read_text(encoding="utf-8"))
    assert queue["summary"]["items"] == EXPECTED["review"]["queue_items"]
    store = (work / "assessments" / "assessments.jsonl").read_text(encoding="utf-8")
    assert len([x for x in store.splitlines() if x.strip()]) == \
        EXPECTED["review"]["decisions_added"]


def test_comparisons(work):
    exp = EXPECTED["comparison_a_rescored_vs_b"]
    art = json.loads((work / "comparisons/model_a_vs_b/comparison.json")
                     .read_text(encoding="utf-8"))
    assert art["status"] == exp["status"]
    assert art["changes"]["summary"] == exp["categories"]
    und = json.loads((work / "comparisons/undeclared/comparison.json")
                     .read_text(encoding="utf-8"))
    assert und["status"] == exp["without_declared_variable"]["status"]
    assert und["compatibility"]["undeclared"] == exp["without_declared_variable"]["undeclared"]
    strict = json.loads((work / "comparisons/strict/comparison.json")
                        .read_text(encoding="utf-8"))
    assert strict["status"] == exp["with_strict_variables_and_no_declared_variable"]


def test_ocr(work):
    exp, m = EXPECTED["ocr"], metrics(work, "ocr")
    assert m["pages"]["scored"] == exp["scored_pages"] == m["pages"]["reliable"]
    assert m["reliable_pages"]["cer_micro"] == exp["cer_micro"]
    assert m["reliable_pages"]["wer_micro"] == exp["wer_micro"]
    assert len(m["limits"]["upload_rejected"]) == exp["upload_rejected_documents"]
    env = json.loads((work / "results/ocr/results.json").read_text(encoding="utf-8"))
    pages = [r for r in env["records"] if "page" in r["unit"] and r["outcome_basis"] != "not_scored"]
    assert sum(r["details"]["char_edits"] for r in pages) == exp["char_edits"]
    assert sum(r["details"]["ref_chars"] for r in pages) == exp["ref_chars"]
    assert sum(r["details"]["word_edits"] for r in pages) == exp["word_edits"]
    assert sum(r["details"]["ref_words"] for r in pages) == exp["ref_words"]


def test_end_to_end(work):
    exp = EXPECTED["end_to_end"]
    summary = json.loads((work / "results/e2e_summary.json").read_text(encoding="utf-8"))
    assert summary["coverage"] == {"completed": exp["completed"], "planned": exp["planned"],
                                   "rate": exp["coverage_rate"]}
    assert summary["production_rejections"] == exp["production_rejections"]
    assert summary["llm_requests_by_purpose"] == exp["llm_requests_by_purpose"]
    m = metrics(work, "e2e_classification")["effective"]
    assert m["correct"] == exp["classification_effective_correct"]
    assert m["units"]["scored_slots"] == exp["classification_effective_scored"]
    x = metrics(work, "e2e_extraction")["approved"]
    ex = exp["extraction"]
    assert {k: x["overall"][k] for k in ex["overall"]} == ex["overall"]
    assert {k: x["end_to_end"][k] for k in ex["end_to_end_view"]} == ex["end_to_end_view"]
    # Component result sets never carry the end-to-end view.
    assert "end_to_end" not in metrics(work, "extractor_b")["approved"]


def test_reports(work):
    exp = EXPECTED["reports"]
    private = work / "reports" / "private"

    def by_section(name: str) -> dict:
        out: dict = {}
        for r in rows(private / name):
            out[r["section"]] = out.get(r["section"], 0) + 1
        return out

    assert by_section("errors.csv") == exp["errors_by_section"]
    assert by_section("pending.csv") == exp["pending_by_section"]
    assert by_section("technical_failures.csv") == exp["technical_failures_by_section"]
    states: dict = {}
    for r in rows(private / "technical_failures.csv"):
        sec = states.setdefault(r["section"], {})
        sec[r["execution_status"]] = sec.get(r["execution_status"], 0) + 1
    assert states == exp["technical_failures_by_section_and_state"]
    counts = json.loads((private / "report.json").read_text(encoding="utf-8"))["counts"]
    assert counts["critical"] == exp["critical"]
    ocr = [r for r in rows(private / "technical_failures.csv") if r["section"] == "OCR"]
    assert [r["execution_status"] for r in ocr] == ["not_run"]
    assert "upload rejected" in ocr[0]["error"]
    # Shareable: no document identifier, filename or path; the leak scan passed.
    text = "\n".join(p.read_text(encoding="utf-8")
                     for p in (work / "reports" / "shareable").iterdir())
    for doc in ("MB-101", "MB-102", "MB-103", "MB-104", "MB-105", "brief_", str(work)):
        assert doc not in text
    assert private.stat().st_mode & 0o777 == 0o700


def test_deterministic(work, tmp_path):
    """Same inputs, same outputs: evaluation and report regenerated byte-identically."""
    ds, cfg = str(work), str(work / "walkthrough" / "evaluation.json")
    assert bceval.main(["evaluate", "extraction", ds, "--batches", "ext_b", "--config", cfg,
                        "--out", str(tmp_path / "again")]) == 0
    for name in ("results.json", "metrics.json"):
        assert (tmp_path / "again" / name).read_bytes() == \
            (work / "results" / "extractor_b" / name).read_bytes()
    assert bceval.main(["report", "--settings", str(work / "walkthrough/report_private.json"),
                        "--out", str(tmp_path / "report")]) == 0
    for p in (work / "reports" / "private").iterdir():
        assert (tmp_path / "report" / p.name).read_bytes() == p.read_bytes()


def test_no_dataset_specific_code():
    """The reusable modules know nothing about synthetic_v2 (no code change needed)."""
    for path in PILOT.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        for needle in ("synthetic_v2", "MB-10", "walkthrough_v2", "offline-a", "offline-b"):
            assert needle not in text, f"{path.name} mentions {needle}"


class TestCommandLine:
    def test_usage_and_exit_codes(self, capsys):
        assert bceval.main([]) == 2
        assert bceval.main(["--help"]) == 0
        assert "exit codes" in capsys.readouterr().out
        assert bceval.main(["unknown"]) == 2
        assert bceval.main(["run"]) == 2  # missing --config
        assert bceval.main(["evaluate", "nothing"]) == 2
        assert bceval.main(["review"]) == 2
        for cmd in (["dataset", "--help"], ["run", "--help"], ["evaluate", "ocr", "--help"],
                    ["review", "queue", "--help"], ["review", "init", "--help"],
                    ["compare", "--help"], ["report", "--help"], ["status", "--help"]):
            assert bceval.main(cmd) == 0, cmd

    def test_meaningful_errors(self, tmp_path, capsys):
        assert bceval.main(["dataset", "describe", str(tmp_path / "missing")]) == 1
        captured = capsys.readouterr()
        assert "dataset description not found" in captured.out + captured.err
        bad = tmp_path / "bad.json"
        bad.write_text('{"component": "unknown"}', encoding="utf-8")
        assert bceval.main(["run", "--config", str(bad), "--dry-run"]) == 1
        assert "component must be one of" in capsys.readouterr().err
        assert bceval.main(["report", "--settings", str(tmp_path / "none.json"),
                            "--out", str(tmp_path / "r")]) == 1

    def test_validation_errors_exit_1(self, tmp_path):
        ds = tmp_path / "ds"
        shutil.copytree(FIXTURE, ds, ignore=shutil.ignore_patterns("__pycache__"))
        (ds / "gold" / "MB-101.json").unlink()
        assert bceval.main(["dataset", "validate", str(ds), "--mode", "extractor"]) == 1

    def test_offline_resume_rules(self, work, tmp_path):
        script = str(FIXTURE / "walkthrough" / "offline_script.json")
        run = str(work / "runs" / "batches" / "ext_b")
        assert bceval.main(["resume", run]) == 1  # offline run without its script
        other = tmp_path / "other.json"
        data = json.loads(Path(script).read_text(encoding="utf-8"))
        data["description"] = "changed"
        other.write_text(json.dumps(data), encoding="utf-8")
        assert bceval.main(["resume", run, "--offline", str(other)]) == 1
        assert bceval.main(["resume", run, "--offline", script]) == 0
