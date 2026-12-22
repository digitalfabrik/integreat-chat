"""Report generator (#518, stage S7).

Builds one evaluation report from *saved* artifacts only: result envelopes
(``results.json``), their metrics (``metrics.json``), end-to-end summaries
(``e2e_summary.json``), comparison artifacts (``comparison.json``), the
assessment store (read only) and optional cause annotations. No model, OCR or
network request is made and no input is changed.

Before anything is rendered, every ``metrics.json`` is checked against its
``results.json``: the run ID must match and every block that can be
recomputed from the records (extraction ``approved``, ``documents`` and
``provisional``; classification ``raw`` and ``effective``; all OCR metrics)
must be identical. An inconsistent pair is refused.

Two modes (settings ``mode``):

- ``private`` (default): document-level evidence. Written only outside Git or
  to a Git-ignored path (protected storage), with owner-only permissions.
  Files: ``REPORT.md``; ``report.json`` (every figure, input files with
  sha256); ``errors.csv`` (consolidated error table, one row per observation
  with stable error and observation IDs); ``pending.csv``;
  ``technical_failures.csv``; ``coverage.csv``.
- ``shareable``: an explicit allowlist of aggregate figures only (no document
  contents, extracted values, document identifiers, filenames, paths, raw
  responses or credentials). Files: ``REPORT.md``, ``report.json``,
  ``error_summary.csv``, ``coverage.csv``. Before anything is written, every
  file is scanned for document identifiers, filenames, paths, reference and
  extracted values, annotation texts and exclusion reasons; any hit refuses
  the report.

In both modes the files are scanned for configured credentials (read from
the configuration files by ``eval_credentials``: no Django, no network). An
existing output folder is accepted only if every file would be byte-identical,
so regeneration is idempotent; an existing private report must also have
owner-only permissions. Every metric block produced by the libraries must
be registered in ``METRIC_BLOCKS`` (shown, in ``report.json`` only, or
identification); an unknown block refuses the report, and each section lists
what is only in ``report.json`` and what is not available.

Rules (see METRICS.md section 9):

- headline figures are approved-only; pending proposals never count as
  decisions; provisional figures and layers are shown separately and labelled;
- ``critical`` is ``yes`` only on a recorded basis: a field declared critical
  in the report settings, a reviewer-recorded legal significance listed as
  critical in the settings (assessment store), or an OCR critical item;
  otherwise ``not assessed``;
- causes come only from supplied annotations (``verified`` apart from
  ``hypothesis``); none are inferred;
- composed chains and end-to-end runs are labelled; component runs are never
  reported as end-to-end.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import dataset_spec
import eval_classification as ec
import eval_compare as ecmp
import eval_credentials
import eval_extraction as ex
import eval_ocr as eo
import eval_results as er
import eval_store as es
import evaluate

REPORT_FORMAT = "bescheidcheck-evaluation-report"
REPORT_VERSION = 1
COMPONENTS = ("classification", "extraction", "ocr", "end_to_end")
CHAINS = ("component", "composed", "end_to_end")
SECTIONS = ("Scope and provenance", "Summary", "Classification", "Extraction", "OCR",
            "End to end", "Individual errors", "Technical failures", "Coverage and exclusions",
            "Pending items", "Comparisons", "Analyst notes", "Limitations")
GOOD_OUTCOMES = {"correct", "exact", "recoverable", "scored"}
ERROR_COLUMNS = ["error_id", "observation_id", "section", "component", "document_id",
                 "filename", "repetition", "page", "unit", "expected", "actual", "status",
                 "assessment_status", "decision_basis", "assessment_id", "critical",
                 "critical_basis", "ledger_error_type", "comparison_id", "baseline_value",
                 "baseline_outcome", "candidate_value", "candidate_outcome", "change",
                 "verified_cause", "hypothesis", "annotation_source", "downstream_impact",
                 "proposed_correction", "resolution_status", "observations_of_error",
                 "configurations_of_error", "evidence"]
ERROR_SUMMARY_COLUMNS = ["section", "component", "unit", "status", "critical", "observations",
                         "unique_errors"]
MODES = ("private", "shareable")
ANNOTATION_TEXT = ("cause", "downstream_impact", "proposed_correction", "resolution_status")
# Every metric block the libraries produce, and how the report uses it:
# "shown" (Markdown and report.json), "json" (report.json only, private mode),
# "meta" (identification). A block not listed here makes the report fail, so
# a new library metric cannot be dropped silently.
METRIC_BLOCKS = {
    "extraction_top": {"approved": "shown", "provisional": "shown", "layers": "shown",
                       "documents": "json", "value_reviews": "shown", "approval_policy": "shown",
                       "component": "meta",
                       "result_run_id": "meta"},
    "extraction": {"overall": "shown", "absence": "shown", "field_level": "shown",
                   "value_level": "shown", "per_field": "shown", "per_repetition": "shown",
                   "stability": "shown", "uncertainty": "shown", "units": "shown",
                   "boolean_fields": "shown", "fact_level": "shown", "assessments": "shown",
                   "end_to_end": "shown", "label": "meta", "applied": "shown", "assessment_status": "shown",
                   "source": "meta", "overrides": "json"},
    "classification_top": {"raw": "shown", "effective": "shown", "component": "meta",
                           "result_run_id": "meta"},
    "classification": {"accuracy": "shown", "attempts": "shown", "confusion": "shown",
                       "correct": "shown", "coverage": "shown", "documents": "shown",
                       "error_rate": "shown", "examples_per_class": "json",
                       "invalid_output_rate": "shown", "invalid_outputs": "shown",
                       "label_rule": "shown", "macro": "shown", "micro": "shown",
                       "not_run_slots": "shown", "per_label": "shown",
                       "per_label_declared": "json", "per_repetition": "shown",
                       "technical_failure_rate_attempts": "shown",
                       "technical_failure_slots": "shown", "uncertainty": "shown",
                       "units": "shown", "unsupported_detection": "shown",
                       "unsupported_reference_slots": "shown", "view": "meta"},
    "ocr": {"all_scored_pages": "shown", "checkboxes": "shown", "completeness": "shown",
            "critical": "shown", "duration": "shown", "limits": "shown", "pages": "shown",
            "reference_kind": "shown", "reliable_pages": "shown", "component": "meta",
            "result_run_id": "meta"},
    "ocr_pages": {"cer_micro": "shown", "wer_micro": "shown", "cer_macro": "shown",
                  "cer_median": "shown", "wer_macro": "shown", "wer_median": "shown",
                  "cer_document_macro": "shown", "wer_document_macro": "shown",
                  "token_recall_micro": "shown", "token_precision_micro": "shown",
                  "cer_uncertainty": "shown", "pages": "shown", "documents": "shown",
                  "cer_ci_micro": "json", "wer_ci_micro": "json", "char_deletions": "json",
                  "char_free_insertions": "json", "char_insertions": "json",
                  "char_reference_units": "json", "char_substitutions": "json",
                  "duplicated_5gram_excess": "json", "extra_tokens": "json",
                  "garbled_lines": "json", "missing_tokens": "json", "reading_order": "json",
                  "word_deletions": "json", "word_free_insertions": "json",
                  "word_insertions": "json", "word_reference_units": "json",
                  "word_substitutions": "json"},
    "end_to_end": {"anomalies": "shown", "attempts": "shown",
                   "classification_outcomes": "shown", "coverage": "shown",
                   "degraded": "shown", "durations_s": "shown", "execution_id": "meta",
                   "execution_mode": "meta", "extraction_outcomes": "shown",
                   "final_outcomes": "shown", "input_variant": "shown", "limits": "shown",
                   "llm_requests": "shown", "llm_requests_by_purpose": "shown",
                   "modified_input": "shown", "not_observable": "shown",
                   "planned_slots": "shown", "processing": "shown",
                   "production_rejections": "shown", "quality": "shown",
                   "run_complete": "shown", "run_states": "shown", "slots_run": "shown",
                   "technical_failures": "shown"},
}
PENDING_COLUMNS = ["section", "component", "document_id", "filename", "repetition", "unit",
                   "expected", "actual", "state", "proposed_outcome", "assessment_id",
                   "assessment_source"]
TECHNICAL_COLUMNS = ["section", "component", "document_id", "filename", "repetition", "unit",
                     "execution_status", "error", "attempts", "evidence"]
COVERAGE_COLUMNS = ["section", "state", "units"]
MD_VALUE_LIMIT = 120


class ReportError(ValueError):
    pass


# --------------------------------------------------------------------------
# Settings and inputs
# --------------------------------------------------------------------------

def load_settings(path: Path) -> dict:
    """Read report settings; relative paths resolve against the settings file."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    return normalise_settings(raw, path.resolve().parent)


def normalise_settings(raw: dict, base: Path) -> dict:
    unknown = set(raw) - {"title", "report_id", "dataset", "sections", "store", "critical",
                          "annotations", "comparisons", "notes", "limitations",
                          "description", "mode", "shareable_description",
                          "shareable_limitations"}
    if unknown:
        raise ReportError(f"unknown settings {sorted(unknown)}")
    for key in ("title", "report_id", "dataset", "sections"):
        if not raw.get(key):
            raise ReportError(f"settings need {key!r}")

    def resolve(p: str | None) -> Path | None:
        if p is None:
            return None
        q = Path(p)
        return q if q.is_absolute() else (base / q)

    s = {"title": raw["title"], "report_id": raw["report_id"],
         "description": raw.get("description", ""), "base": base,
         "dataset": resolve(raw["dataset"]), "store": resolve(raw.get("store")),
         "annotations": resolve(raw.get("annotations")),
         "comparisons": [resolve(p) for p in raw.get("comparisons", [])],
         "notes": [resolve(p) for p in raw.get("notes", [])],
         "limitations": list(raw.get("limitations", [])),
         "mode": raw.get("mode", "private"),
         "shareable_description": raw.get("shareable_description", ""),
         "shareable_limitations": list(raw.get("shareable_limitations", []))}
    if s["mode"] not in MODES:
        raise ReportError(f"mode must be one of {MODES}")
    crit = dict(raw.get("critical") or {})
    unknown = set(crit) - {"fields", "legal_significance"}
    if unknown:
        raise ReportError(f"unknown critical settings {sorted(unknown)}")
    s["critical"] = {"fields": sorted(crit.get("fields", [])),
                     "legal_significance": sorted(crit.get("legal_significance", []))}
    names = set()
    sections = []
    for sec in raw["sections"]:
        sec = dict(sec)
        if sec.get("component") not in COMPONENTS:
            raise ReportError(f"section component must be one of {COMPONENTS}")
        if not sec.get("name") or sec["name"] in names:
            raise ReportError("every section needs a unique name")
        names.add(sec["name"])
        chain = sec.get("chain", "end_to_end" if sec["component"] == "end_to_end"
                        else "component")
        if chain not in CHAINS:
            raise ReportError(f"section {sec['name']!r}: chain must be one of {CHAINS}")
        out = {"name": sec["name"], "component": sec["component"], "chain": chain,
               "description": sec.get("description", ""),
               "view": sec.get("view", "raw")}
        if sec["component"] == "end_to_end":
            out["summary"] = resolve(sec.get("summary"))
            if out["summary"] is None:
                raise ReportError(f"section {sec['name']!r} needs 'summary'")
        else:
            out["results"] = resolve(sec.get("results"))
            out["metrics"] = resolve(sec.get("metrics"))
            if out["results"] is None or out["metrics"] is None:
                raise ReportError(f"section {sec['name']!r} needs 'results' and 'metrics'")
        if out["view"] not in ("raw", "effective"):
            raise ReportError(f"section {sec['name']!r}: view must be raw or effective")
        sections.append(out)
    s["sections"] = sections
    return s


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_json(path: Path) -> object:
    if not path.is_file():
        raise ReportError(f"missing input {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _rel(path: Path, base: Path) -> str:
    """Path relative to the settings folder (no absolute paths in the report)."""
    return Path(os.path.relpath(path.resolve(), base.resolve())).as_posix()


def section_approval_policy(env: dict, met: dict) -> dict | None:
    """Approval policy of an extraction section, from its *results*.

    Results that record no policy were evaluated before it existed: legacy
    reproductions (``evaluate.result_approval_mode``), whatever the saved
    metrics say. A metrics file that names another policy is refused.
    """
    if env["component"] != "extraction":
        return None
    policy = evaluate.approval_policy(evaluate.result_approval_mode(env))
    saved = (met.get("approval_policy") or {}).get("mode")
    if saved is not None and saved != policy["mode"]:
        raise ReportError(f"metrics name approval policy {saved!r}, the results "
                          f"{policy['mode']!r}")
    return policy


def is_legacy(sec: dict) -> bool:
    return (sec.get("approval_policy") or {}).get("mode") == evaluate.LEGACY


def metric_mismatches(env: dict, met: dict, dataset: dataset_spec.Dataset) -> list[str]:
    """Blocks of ``metrics.json`` that differ from a recomputation on the records."""
    out = []
    if met.get("result_run_id") != env["run_id"]:
        return [f"metrics belong to {met.get('result_run_id')!r}, results are {env['run_id']!r}"]
    if met.get("component") != env["component"]:
        return ["component differs between metrics and results"]
    recs = env["records"]

    def norm(v: object) -> object:
        return json.loads(json.dumps(v))

    if env["component"] == "extraction":
        checks = {"approved": ex.metrics(recs), "documents": ex.document_results(recs)}
        if "provisional" in met:
            checks["provisional"] = {"label": met["provisional"].get("label"),
                                     **ex.metrics(ex.provisional(recs))}
    elif env["component"] == "classification":
        labels = sorted(dataset.labels)
        checks = {v: ec.metrics(recs, labels, dataset.unsupported_label, v)
                  for v in ("raw", "effective")}
    else:
        checks = {k: v for k, v in eo.metrics(recs).items()}
    for key, value in checks.items():
        saved, current = norm(met.get(key)), norm(value)
        if saved == current:
            continue
        if saved is not None and _prune(current, saved) == saved:
            # Same figures, fewer keys: written before a metric was added. Still
            # refused (the report renders from the saved file); never patched here.
            out.append(f"metrics block {key!r} predates the current metric definitions "
                       "(its figures agree, newer metrics are missing): recompute it "
                       "from the saved records, without model requests, with `bceval "
                       "evaluate metrics <results.json> [--config C] [--dataset D] > "
                       "<new folder>/metrics.json` and point the section's `metrics` there")
        else:
            out.append(f"metrics block {key!r} differs from the recomputation")
    return out


def _prune(current: object, saved: object) -> object:
    """``current`` restricted to the dictionary keys present in ``saved`` (recursive)."""
    if isinstance(current, dict) and isinstance(saved, dict):
        return {k: _prune(current[k], saved[k]) for k in saved if k in current}
    if isinstance(current, list) and isinstance(saved, list) and len(current) == len(saved):
        return [_prune(c, v) for c, v in zip(current, saved, strict=True)]
    return current


def load_inputs(settings: dict) -> dict:
    """Read and check every input; returns the loaded artifacts."""
    dataset = dataset_spec.load(settings["dataset"])
    inputs: list[dict] = []
    base = settings["base"]

    def note(kind: str, path: Path) -> None:
        inputs.append({"kind": kind, "path": _rel(path, base), "sha256": sha256_file(path)})

    sections = []
    for sec in settings["sections"]:
        if sec["component"] == "end_to_end":
            summary = _read_json(sec["summary"])
            note("e2e_summary", sec["summary"])
            sections.append({**sec, "summary_data": summary})
            gaps = registry_gaps(sections[-1])
            if gaps:
                raise ReportError(f"section {sec['name']!r}: summary fields unknown to the "
                                  f"report {gaps}; register them in METRIC_BLOCKS")
            continue
        if not sec["results"].is_file():
            raise ReportError(f"missing input {sec['results']}")
        env = er.read(sec["results"])
        met = _read_json(sec["metrics"])
        note("results", sec["results"])
        note("metrics", sec["metrics"])
        if env["component"] != sec["component"]:
            raise ReportError(f"section {sec['name']!r}: results are {env['component']!r}")
        if env["dataset"]["dataset_id"] != dataset.dataset_id:
            raise ReportError(f"section {sec['name']!r}: results belong to dataset "
                              f"{env['dataset']['dataset_id']!r}")
        bad = metric_mismatches(env, met, dataset)
        if bad:
            raise ReportError(f"section {sec['name']!r}: " + "; ".join(bad))
        modes = ecmp.execution_modes(env)
        if "end_to_end" in modes and sec["chain"] != "end_to_end":
            raise ReportError(f"section {sec['name']!r}: results come from an end-to-end run; "
                              "declare chain 'end_to_end'")
        if sec["chain"] == "end_to_end" and modes != ["end_to_end"]:
            raise ReportError(f"section {sec['name']!r}: component results cannot be "
                              "reported as end to end")
        policy = section_approval_policy(env, met)
        sections.append({**sec, "env": env, "met": met, "modes": modes,
                         "approval_policy": policy})
        gaps = registry_gaps(sections[-1])
        if gaps:
            raise ReportError(f"section {sec['name']!r}: metric blocks unknown to the report "
                              f"{gaps}; register them in METRIC_BLOCKS")
    store = None
    if settings["store"] is not None:
        store = es.AssessmentStore(settings["store"])
        note("assessment_store_log", settings["store"] / "assessments.jsonl")
    annotations: list[dict] = []
    if settings["annotations"] is not None:
        annotations = _read_json(settings["annotations"])
        note("annotations", settings["annotations"])
    comparisons = []
    for path in settings["comparisons"]:
        comparisons.append({"path": path, "art": _read_json(path)})
        note("comparison", path)
    notes = []
    for path in settings["notes"]:
        if not path.is_file():
            raise ReportError(f"missing note {path}")
        note("analyst_note", path)
        notes.append(path)
    return {"dataset": dataset, "sections": sections, "store": store,
            "annotations": annotations, "comparisons": comparisons, "notes": notes,
            "inputs": inputs}


# --------------------------------------------------------------------------
# Unit tables
# --------------------------------------------------------------------------

def unit_label(rec: dict) -> str:
    unit = rec["unit"]
    if not unit:
        return "document type"
    return ", ".join(f"{k}={v}" for k, v in sorted(unit.items()))


def page_of(rec: dict) -> str:
    d = rec["details"]
    if "page" in rec["unit"]:
        return str(rec["unit"]["page"])
    if d.get("page") is not None:
        return str(d["page"])
    pages = d.get("pages")
    if isinstance(pages, list) and pages:
        return " ".join(str(p) for p in pages)
    return ""


def _value(v: object) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    return json.dumps(v, ensure_ascii=False, sort_keys=True)


def _expected(rec: dict) -> object:
    return rec["expected_normalized"] if rec["expected_normalized"] is not None \
        else rec["expected"]


def _ledger(store: es.AssessmentStore | None, aid: str | None) -> dict:
    """Reviewer-recorded provenance of an assessment (latest version that has it)."""
    if store is None or not aid or aid not in store.by_id:
        return {}
    found: dict = {}
    for version in store.history(aid):
        prov = version.get("provenance") or {}
        for key in ("legal_significance", "legal_category", "error_type"):
            if prov.get(key):
                found[key] = prov[key]
    return found


def critical(rec: dict, ledger: dict, settings: dict) -> tuple[str, str]:
    """(``yes`` / ``no`` / ``not assessed``, basis) on a recorded basis only."""
    crit = settings["critical"]
    if rec["component"] == "ocr" and "critical" in rec["unit"]:
        return "yes", f"OCR critical item ({rec['details'].get('kind', 'unknown kind')})"
    field = rec["unit"].get("field")
    if field is not None and field in crit["fields"]:
        return "yes", "field declared critical in the report settings"
    sig = ledger.get("legal_significance")
    if sig:
        if sig in crit["legal_significance"]:
            return "yes", f"legal significance {sig!r} (assessment store)"
        return "no", f"legal significance {sig!r} (assessment store)"
    return "not assessed", ""


def annotation_index(annotations: list[dict], section_names: set[str]) -> dict:
    """(section or None, unit key) -> annotations; nothing is inferred."""
    out: dict[tuple, list] = {}
    for a in annotations:
        if a.get("status") not in ("verified", "hypothesis"):
            raise ReportError("annotation status must be 'verified' or 'hypothesis'")
        if not any(a.get(k) for k in ANNOTATION_TEXT):
            raise ReportError(f"annotation needs one of {ANNOTATION_TEXT}")
        if a.get("section") is not None and a["section"] not in section_names:
            raise ReportError(f"annotation names unknown section {a['section']!r}")
        key = (a.get("section"), (a["document_id"], -1 if a.get("repetition") is None
                                  else a["repetition"], er.canonical(a["unit"])))
        out.setdefault(key, []).append(a)
    return out


def comparison_index(comparisons: list[dict]) -> list[dict]:
    """Per included comparison: run IDs and its unit changes by unit key."""
    out = []
    for c in comparisons:
        art = c["art"]
        units = {}
        for u in (art.get("changes") or {}).get("units") or []:
            units[(u["document_id"], -1 if u["repetition"] is None else u["repetition"],
                   er.canonical(u["unit"]))] = u
        out.append({"id": art.get("comparison_id"),
                    "baseline": (art.get("baseline") or {}).get("run_id"),
                    "candidate": (art.get("candidate") or {}).get("run_id"),
                    "units": units})
    return out


def _change(comparisons: list[dict], run_id: str, key: tuple) -> dict:
    """Baseline/candidate view of a unit from the first comparison that covers the run."""
    for side in ("candidate", "baseline"):
        for c in comparisons:
            if c[side] == run_id and key in c["units"]:
                u = c["units"][key]
                return {"comparison_id": c["id"], "baseline_value": _value(u["baseline_actual"]),
                        "baseline_outcome": u["baseline_outcome"],
                        "candidate_value": _value(u["candidate_actual"]),
                        "candidate_outcome": u["candidate_outcome"], "change": u["category"]}
    return {"comparison_id": "", "baseline_value": "", "baseline_outcome": "",
            "candidate_value": "", "candidate_outcome": "",
            "change": "no included comparison covers this run"}


def _short_id(prefix: str, *parts: object) -> str:
    text = json.dumps(parts, ensure_ascii=False, sort_keys=True)
    return prefix + hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _annotated(notes: list[dict], key: str) -> str:
    return "; ".join(("" if n["status"] == "verified" else "(hypothesis) ") + n[key]
                     for n in notes if n.get(key))


def build_tables(loaded: dict, settings: dict) -> dict:
    filenames = {d: doc.filename for d, doc in loaded["dataset"].documents.items()}
    names = {sec["name"] for sec in loaded["sections"]}
    notes = annotation_index(loaded["annotations"], names)
    comparisons = comparison_index(loaded["comparisons"])
    store = loaded["store"]
    errors, pending, technical, coverage = [], [], [], []
    for sec in loaded["sections"]:
        if "env" not in sec:
            continue
        view = sec["view"]
        run_id = sec["env"]["run_id"]
        states: Counter = Counter()
        for rec in sec["env"]["records"]:
            state = ecmp.state(rec, view)
            states[state] += 1
            base = {"section": sec["name"], "component": rec["component"],
                    "document_id": rec["document_id"],
                    "filename": filenames.get(rec["document_id"], ""),
                    "repetition": "" if rec["repetition"] is None else rec["repetition"],
                    "unit": unit_label(rec)}
            ref = rec["result_ref"] or {}
            evidence = ref.get("run_dir") or ref.get("attempts") or ""
            if state in ("technical_failure", "not_run") and rec["eligibility"] == "eligible":
                technical.append({**base, "execution_status": state,
                                  "error": _value(rec["error"]),
                                  "attempts": rec["details"].get("attempts", ""),
                                  "evidence": evidence})
            elif state in ("pending", "unresolved"):
                a = rec["assessment"]
                pending.append({**base, "expected": _value(_expected(rec)),
                                "actual": _value(ecmp.actual(rec, view)), "state": state,
                                "proposed_outcome": a.get("proposed_outcome") or "",
                                "assessment_id": (a.get("provenance") or {}).get(
                                    "assessment_id") or "",
                                "assessment_source": a.get("source") or ""})
            elif rec["eligibility"] == "eligible" and state not in GOOD_OUTCOMES | {
                    "not_scored", "not_eligible"}:
                prov = ecmp._provenance(rec)
                ledger = _ledger(store, prov["assessment_id"])
                crit, basis = critical(rec, ledger, settings)
                key = ecmp.unit_key(rec)
                here = notes.get((None, key), []) + notes.get((sec["name"], key), [])
                expected, actual = _value(_expected(rec)), _value(ecmp.actual(rec, view))
                impact = _annotated(here, "downstream_impact")
                if not impact and ledger.get("legal_category"):
                    impact = (f"legal category: {ledger['legal_category']} "
                              "(assessment store)")
                errors.append({
                    **base,
                    "error_id": _short_id("E-", rec["component"], rec["document_id"],
                                          er.canonical(rec["unit"]), expected, actual, state),
                    "observation_id": _short_id("O-", run_id, rec["record_id"]),
                    "page": page_of(rec), "expected": expected, "actual": actual,
                    "status": state,
                    "assessment_status": prov["assessment_status"] + (
                        f" ({prov['decision_kind']})" if prov.get("decision_kind") else ""),
                    "decision_basis": prov["outcome_basis"],
                    "assessment_id": prov["assessment_id"] or "",
                    "critical": crit, "critical_basis": basis,
                    "ledger_error_type": ledger.get("error_type", ""),
                    **_change(comparisons, run_id, key),
                    "verified_cause": "; ".join(n["cause"] for n in here
                                                if n["status"] == "verified" and n.get("cause")),
                    "hypothesis": "; ".join(n["cause"] for n in here
                                            if n["status"] == "hypothesis" and n.get("cause")),
                    "annotation_source": "; ".join(sorted({n.get("source") or "" for n in here})),
                    "downstream_impact": impact,
                    "proposed_correction": _annotated(here, "proposed_correction"),
                    "resolution_status": _annotated(here, "resolution_status")
                    or "not recorded",
                    "evidence": evidence})
        for state, n in sorted(states.items()):
            coverage.append({"section": sec["name"], "state": state, "units": n})
    groups: dict[str, list[dict]] = {}
    for r in errors:
        groups.setdefault(r["error_id"], []).append(r)
    for rows in groups.values():
        configs = "; ".join(sorted({r["section"] for r in rows}))
        for r in rows:
            r["observations_of_error"] = len(rows)
            r["configurations_of_error"] = configs
    return {"errors": errors, "pending": pending, "technical": technical,
            "coverage": coverage}


def error_statistics(errors: list[dict]) -> dict:
    """Observations vs unique errors, repeated and multi-configuration errors."""
    groups: dict[str, list[dict]] = {}
    for r in errors:
        groups.setdefault(r["error_id"], []).append(r)
    repeated = sum(any(c > 1 for c in Counter(r["section"] for r in rows).values())
                   for rows in groups.values())
    multi = sum(len({r["section"] for r in rows}) > 1 for rows in groups.values())
    return {"observations": len(errors), "unique_errors": len(groups),
            "repeated_within_a_configuration": repeated,
            "in_multiple_configurations": multi,
            "critical": dict(sorted(Counter(r["critical"] for r in errors).items())),
            "change": dict(sorted(Counter(r["change"] for r in errors).items()))}


def error_summary(errors: list[dict]) -> list[dict]:
    """Aggregate error table without document-level content (shareable)."""
    agg: dict[tuple, dict] = {}
    for r in errors:
        unit = r["unit"].split("=")[0] if r["component"] == "ocr" else r["unit"]
        k = (r["section"], r["component"], unit, r["status"], r["critical"])
        a = agg.setdefault(k, {"observations": 0, "ids": set()})
        a["observations"] += 1
        a["ids"].add(r["error_id"])
    return [{"section": k[0], "component": k[1], "unit": k[2], "status": k[3],
             "critical": k[4], "observations": v["observations"],
             "unique_errors": len(v["ids"])} for k, v in sorted(agg.items())]


# --------------------------------------------------------------------------
# Markdown helpers
# --------------------------------------------------------------------------

def _num(v: object) -> str:
    if v is None:
        return "–"
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, float):
        return f"{v:.4f}"
    return str(v)


def _frac(num: object, den: object, rate: object = None) -> str:
    if den in (None, 0):
        return f"{_num(num)}/{_num(den)}"
    if rate is None and isinstance(num, int) and isinstance(den, int):
        rate = num / den
    return f"{num}/{den} ({_num(rate)})"


def _cell(v: object, limit: int = MD_VALUE_LIMIT) -> str:
    text = _value(v) if not isinstance(v, (int, float)) or isinstance(v, bool) else _num(v)
    text = " ".join(text.split()).replace("|", "\\|")
    if len(text) > limit:
        text = text[:limit - 3] + "..."
    return text or "–"


def table(header: list[str], rows: list[list[object]]) -> list[str]:
    out = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    out += ["| " + " | ".join(_cell(c) for c in row) + " |" for row in rows]
    return out + [""]


def _interval(u: dict | None) -> str:
    if not u:
        return "–"
    if u.get("low") is None:
        return f"no interval ({u.get('reason', 'not computed')})"
    return (f"[{_num(u['low'])}, {_num(u['high'])}] ({int(u['level'] * 100)}% "
            f"{u['method']}, {u['documents']} documents, {u['resamples']} resamples, "
            f"seed {u['seed']})")


# --------------------------------------------------------------------------
# Sections
# --------------------------------------------------------------------------

def chain_label(sec: dict) -> str:
    return {"component": "controlled component run",
            "composed": "composed chain of component runs (not production end to end)",
            "end_to_end": "production end to end (original document through the view)",
            }[sec["chain"]]


def scope_section(loaded: dict, settings: dict) -> list[str]:
    ds = loaded["dataset"]
    fp = ds.fingerprints()
    out = [(f"Dataset `{ds.dataset_id}` version {fp.get('version')}, reference version "
           f"{fp.get('reference_version')}; dataset fingerprint "
           f"`{fp['dataset_fingerprint'][:16]}`, reference fingerprint "
           f"`{fp['reference_fingerprint'][:16]}`."), ""]
    rows = []
    for sec in loaded["sections"]:
        if "env" in sec:
            env = sec["env"]
            same = env["dataset"]["dataset_fingerprint"] == fp["dataset_fingerprint"] and \
                env["dataset"]["reference_fingerprint"] == fp["reference_fingerprint"]
            rows.append([sec["name"], sec["component"], chain_label(sec), env["run_id"],
                         env["configuration_fingerprint"][:16],
                         "current" if same else "differs from the current dataset"])
        else:
            s = sec["summary_data"]
            rows.append([sec["name"], "end_to_end", chain_label(sec), s["execution_id"],
                         "–", "see the run's plan.json"])
    out += table(["Section", "Component", "Mode", "Result run", "Configuration",
                  "Dataset / references"], rows)
    models = []
    for sec in loaded["sections"]:
        if "env" not in sec:
            continue
        cfg = sec["env"]["configuration"]
        for rc in cfg.get("run_configurations") or [cfg.get("model_configuration") or {}]:
            if not any(v is not None for v in rc.values()):
                continue  # a record without a readable run.json records no configuration
            row = [sec["name"], rc.get("model"), (rc.get("commit") or "")[:12],
                   (rc.get("prompt_template_sha256") or "")[:12],
                   (rc.get("schema_sha256") or "")[:12],
                   rc.get("experiment") or rc.get("document_type_source") or ""]
            if rc and row not in models:
                models.append(row)
    if models:
        out += ["Recorded run configurations:", ""]
        out += table(["Section", "Model", "Commit", "Prompt", "Schema", ("Experiment / type "
                      "source")], models)
    store = loaded["store"]
    if store is not None:
        current = store.log_fingerprint()
        for sec in loaded["sections"]:
            recorded = ((sec.get("env") or {}).get("configuration", {})
                        .get("assessment_store") or {}).get("log_fingerprint")
            if recorded:
                out += [f"{sec['name']}: assessment store log fingerprint "
                        f"`{recorded[:16]}` recorded at evaluation; current store "
                        + ("identical." if recorded == current else
                           f"`{current[:16]}` DIFFERS (re-evaluate or rescore before "
                           "relying on assessment provenance).") , ""]
    if settings["mode"] == "shareable":
        out += [(f"{len(loaded['inputs'])} input files (sha256 in `report.json`; paths only in "
                "the private report)."), ""]
    else:
        out += ["Inputs (sha256 in `report.json`): " + ", ".join(
            f"`{i['path']}`" for i in loaded["inputs"]) + ".", ""]
    return out


def summary_section(loaded: dict) -> list[str]:
    rows = []
    for sec in loaded["sections"]:
        if sec["component"] == "extraction":
            o = sec["met"]["approved"]["overall"]
            rows.append([sec["name"], "strict field accuracy (approved only)",
                         _frac(o["correct"], o["resolved_slots"]),
                         (f"coverage {_frac(o['resolved_slots'], o['scorable_slots'])}; "
                         f"pending/unresolved {o['unresolved_slots']}; bounds "
                         f"[{_num(o['lower_bound'])}, {_num(o['upper_bound'])}]")])
        elif sec["component"] == "classification":
            m = sec["met"][sec["view"]]
            rows.append([sec["name"], f"accuracy ({sec['view']} view)",
                         _frac(m["correct"], m["units"]["scored_slots"]),
                         f"macro-F1 {_num(m['macro']['f1'])}; coverage {_num(m['coverage'])}"])
        elif sec["component"] == "ocr":
            r = sec["met"]["reliable_pages"]
            a = sec["met"]["all_scored_pages"]
            rows.append([sec["name"], "CER / WER micro, reliable pages",
                         (f"{_num(r.get('cer_micro'))} / {_num(r.get('wer_micro'))} "
                         f"({r.get('pages')} pages)"),
                         (f"all scored pages {_num(a.get('cer_micro'))} / "
                         f"{_num(a.get('wer_micro'))} ({a.get('pages')} pages)")])
        else:
            s = sec["summary_data"]
            c = s["coverage"]
            rows.append([sec["name"], "processing success (completed / planned)",
                         _frac(c["completed"], c["planned"], c["rate"]),
                         (f"technical failures {len(s['technical_failures'])}; production "
                         f"rejections {len(s['production_rejections'])}")])
    return table(["Section", "Headline", "Value", "Context"], rows)


def classification_section(sec: dict, dataset: dataset_spec.Dataset) -> list[str]:
    out = [f"### {sec['name']}", "", f"Mode: {chain_label(sec)}. "
           + (sec["description"] + " " if sec["description"] else "")
           + "Unit: (document, repetition); technical failures reduce coverage, invalid "
           "outputs are scored as wrong.", ""]
    for view in ("raw", "effective"):
        m = sec["met"][view]
        u = m["units"]
        scored = u["scored_slots"]
        label = "raw (model output)" if view == "raw" else \
            "effective (after production fallback = final response)"
        out += [f"**View: {label}**{' (primary)' if view == sec['view'] else ''}", ""]
        out += table(["Metric", "Value"], [
            ["accuracy", _frac(m["correct"], scored, m["accuracy"])],
            ["zero-one loss (error rate)", _num(m["error_rate"])],
            ["micro P / R / F1", (f"{_num(m['micro']['precision'])} / "
             f"{_num(m['micro']['recall'])} / {_num(m['micro']['f1'])}")],
            ["macro P / R / F1", (f"{_num(m['macro']['precision'])} / "
             f"{_num(m['macro']['recall'])} / {_num(m['macro']['f1'])} over "
             f"{m['macro']['labels']} labels (rule: {m['label_rule']['macro']})")],
            ["coverage (scored / eligible)", _frac(scored, u["eligible_slots"], m["coverage"])],
            ["invalid outputs", _frac(m["invalid_outputs"], scored, m["invalid_output_rate"])],
            ["technical-failure slots", m["technical_failure_slots"]],
            ["accuracy 95% interval", _interval((m.get("uncertainty") or {}).get("accuracy"))],
            ["documents stable across repetitions",
             _frac(m["documents"]["stable"], m["documents"]["count"])],
            ["documents correct by majority vote",
             _frac(m["documents"]["majority_correct"], m["documents"]["count"])],
            ["documents correct in all repetitions / without majority",
             (f"{m['documents']['all_correct']} / {m['documents']['without_majority']} of "
             f"{m['documents']['count']}")],
            ["attempts / technical-failure rate per attempt",
             f"{m['attempts']} / {_num(m['technical_failure_rate_attempts'])}"],
            ["not-run slots", m["not_run_slots"]],
            ["slots with reference `unsupported`", m["unsupported_reference_slots"]],
        ])
        if view != sec["view"]:
            continue
        rows = []
        for r in m["per_label"]:
            tn = scored - r["tp"] - r["fp"] - r["fn"]
            rows.append([r["label"], r["support"], r["predicted"], r["tp"], r["fp"], r["fn"],
                         tn, r["precision"], r["recall"], r["f1"]])
        out += ["Per label (TN = scored units − TP − FP − FN):", ""]
        out += table(["Label", "Support", "Predicted", "TP", "FP", "FN", "TN", "Precision",
                      "Recall", "F1"], rows)
        d = m["unsupported_detection"]
        out += [(f"Unsupported detection (`{dataset.unsupported_label}` as positive class): "
                f"TP {d['tp']}, FP {d['fp']}, FN {d['fn']}, TN {d['tn']}; precision "
                f"{_num(d['precision'])}, recall {_num(d['recall'])}, F1 {_num(d['f1'])}, "
                f"specificity {_num(d['specificity'])}."), ""]
        conf = m["confusion"]
        cols = conf["predictions"]
        crow = [[ref] + [conf["matrix"].get(ref, {}).get(p, 0) for p in cols]
                for ref in conf["references"]]
        out += ["Confusion matrix (rows: reference, columns: prediction):", ""]
        out += table(["Reference"] + cols, crow)
        out += ["Per repetition:", ""]
        out += table(["Repetition", "Accuracy"],
                     [[k, _frac(v["correct"], v["scored"], v["accuracy"])]
                      for k, v in sorted(m["per_repetition"].items())])
    return out


def _overall_rows(o: dict, a: dict) -> list[list[object]]:
    return [
        ["strict field accuracy (correct / resolved)",
         _frac(o["correct"], o["resolved_slots"], o["strict_accuracy"])],
        ["error rate", _num(o["strict_error_rate"])],
        ["partial-inclusive accuracy", _num(o["partial_inclusive_accuracy"])],
        ["present-value accuracy (resolved non-empty references)",
         _frac(a["present_correct"], a["present_reference_slots"], a["present_accuracy"])
         + f"; {a['present_reference_unresolved']} unresolved"],
        ["absence accuracy (resolved empty references)",
         _frac(a["correct_absences"], a["absent_reference_slots"], a["absence_accuracy"])
         + f"; {a['absent_reference_unresolved']} unresolved"],
        ["statuses", (f"correct {o['correct']}, partial {o['partial']}, incorrect "
         f"{o['incorrect']}, missing {o['missing']}, extra {o['extra']}")],
        ["coverage (resolved / scorable)",
         _frac(o["resolved_slots"], o["scorable_slots"], o["coverage_resolved"])],
        ["executed / scorable", _frac(o["executed_slots"], o["scorable_slots"],
                                      o["coverage_executed"])],
        ["technical-failure slots", _frac(o["technical_failure_slots"], o["scorable_slots"],
                                          o["technical_failure_rate"])],
        ["invalid-output / not-run slots (not technical)",
         f"{o.get('invalid_output_slots', 'n/a')} / {o.get('not_run_slots', 'n/a')}"],
        ["pending / unresolved slots", (f"{o['pending_slots']} pending, "
         f"{o['unresolved_slots']} without outcome ({o['unresolved_without_proposal']} "
         "without proposal)")],
        ["bounds (pending all wrong / all right)",
         f"[{_num(o['lower_bound'])}, {_num(o['upper_bound'])}]"],
    ]


def by_decision_basis(records: list[dict]) -> dict[str, dict]:
    """Correct / resolved eligible slots per outcome basis."""
    out: dict[str, dict] = {}
    for r in records:
        if r["eligibility"] == "eligible" and r["execution_status"] == "success" \
                and r["outcome"] is not None:
            b = out.setdefault(r["outcome_basis"], {"correct": 0, "resolved": 0})
            b["correct"] += r["outcome"] == "correct"
            b["resolved"] += 1
    return dict(sorted(out.items()))


def extraction_section(sec: dict) -> list[str]:
    met = sec["met"]
    m = met["approved"]
    o, a = m["overall"], m["absence"]
    u = m["units"]
    out = [f"### {sec['name']}", "", f"Mode: {chain_label(sec)}. "
           + (sec["description"] + " " if sec["description"] else "")
           + f"Unit: field slot (document, repetition, field); {u['planned_slots']} planned "
           f"slots, {u['documents']} documents, repetitions {u['repetitions']}; eligibility "
           f"{dict(sorted(u['eligibility'].items()))}; outcome basis "
           f"{dict(sorted(u['outcome_basis'].items()))}.", ""]
    if is_legacy(sec):
        out += [f"**Approval policy:** {sec['approval_policy']['label']}.", ""]
    if "value_reviews" in met:
        out += [(f"Value reviews: {met['value_reviews']['label']} "
                f"(mode `{met['value_reviews']['mode']}`)."), ""]
    out += ["**Approved decisions only (headline):**", ""]
    rows = _overall_rows(o, a)
    fl, vl = m["field_level"], m["value_level"]
    rows += [
        ["field-level P / R / F1", (f"{_num(fl['precision'])} / {_num(fl['recall'])} / "
         f"{_num(fl['f1'])} (TP {fl['tp']}, FP {fl['fp']}, FN {fl['fn']})")],
        ["value-level P / R / F1", (f"{_num(vl['precision'])} / {_num(vl['recall'])} / "
         f"{_num(vl['f1'])} (TP {vl['tp']}, FP {vl['fp']}, FN {vl['fn']}; "
         f"{vl['slots_counted']} slots counted, {vl['slots_not_determinable']} not "
         "determinable)")],
        ["strict accuracy 95% interval", _interval(m["uncertainty"].get("strict_accuracy"))],
        ["lower bound 95% interval", _interval(m["uncertainty"].get("lower_bound"))],
    ]
    s = m["stability"]
    rows.append(["outcome stability across repetitions",
                 _frac(s["outcome_stable_pairs"], s["pairs_all_repetitions_resolved"],
                       s["outcome_stability"])])
    out += table(["Metric", "Value"], rows)
    e2e = m.get("end_to_end")
    if e2e:
        out += [("**End-to-end view** (approved policy: a document attempt without usable "
                 "extracted data scores every eligible field `missing`; separate "
                 "denominator, never mixed with the component headline):"), ""]
        out += table(["Metric", "Value"], [
            ["accuracy (correct / scored)",
             _frac(e2e["correct"], e2e["scored_slots"], e2e["accuracy"])],
            ["scored / end-to-end slots",
             _frac(e2e["scored_slots"], e2e["end_to_end_slots"], e2e["coverage_scored"])],
            ["failure slots scored missing", (
                f"{e2e['failure_missing_slots']} "
                f"{json.dumps(e2e['failure_missing_by_status'], sort_keys=True)}; reference "
                f"present {e2e['failure_missing_reference_present']}, absent "
                f"{e2e['failure_missing_reference_absent']}")],
            ["statuses", (f"correct {e2e['correct']}, partial {e2e['partial']}, incorrect "
                          f"{e2e['incorrect']}, missing {e2e['missing']}, extra "
                          f"{e2e['extra']}; unresolved {e2e['unresolved_slots']}")],
            ["bounds (unresolved all wrong / all right)",
             f"[{_num(e2e['lower_bound'])}, {_num(e2e['upper_bound'])}]"],
        ])
    bf = m.get("boolean_fields") or {}
    if bf:
        out += ["Boolean fields (positive class `true`):", ""]
        out += table(["Field", "TP", "FP", "FN", "TN", "Invalid or missing", "Precision",
                      "Recall", "F1", "Specificity"],
                     [[f, v["tp"], v["fp"], v["fn"], v["tn"], v["invalid_or_missing"],
                       v["precision"], v["recall"], v["f1"], v["specificity"]]
                      for f, v in sorted(bf.items())])
    fact = m.get("fact_level") or {}
    out += [("Fact-level metrics: " + ("available (see `report.json`)" if fact.get("available")
             else f"not available ({fact.get('reason', 'no reason recorded')})") + "."), ""]
    asm = m.get("assessments")
    if asm:
        out += [(f"Semantic assessments: {asm.get('semantic_slots')} slots need one; "
                 f"{asm.get('approved')} approved, {asm.get('pending')} pending, "
                 f"{asm.get('unresolved')} unresolved, {asm.get('conflicts')} conflicts; "
                 f"coverage {_num(asm.get('coverage'))}; by decision kind "
                 f"{json.dumps(asm.get('approved_by_decision_kind', {}), sort_keys=True)}; "
                 f"resolution {json.dumps(asm.get('resolution', {}), sort_keys=True)}."), ""]
    out += ["By decision basis (resolved slots):", ""]
    out += table(["Decision basis", "Correct / resolved"],
                 [[k, _frac(v["correct"], v["resolved"])]
                  for k, v in by_decision_basis(sec["env"]["records"]).items()])
    out += ["Per field:", ""]
    out += table(["Field", "Correct / resolved", "Partial", "Incorrect", "Missing", "Extra",
                  "Pending", "Technical"],
                 [[f, _frac(v["correct"], v["resolved_slots"], v["strict_accuracy"]),
                   v["partial"], v["incorrect"], v["missing"], v["extra"],
                   v["unresolved_slots"], v["technical_failure_slots"]]
                  for f, v in sorted(m["per_field"].items())])
    out += ["Per repetition:", ""]
    out += table(["Repetition", "Correct / resolved", "Pending", "Technical"],
                 [[k, _frac(v["correct"], v["resolved_slots"], v["strict_accuracy"]),
                   v["unresolved_slots"], v["technical_failure_slots"]]
                  for k, v in sorted(m["per_repetition"].items())])
    if "provisional" in met:
        p = met["provisional"]
        out += [f"**{p['label']}** (not a result; for historical comparability only):", ""]
        out += table(["Metric", "Value"], _overall_rows(p["overall"], p["absence"])[:7])
    for name, lay in sorted((met.get("layers") or {}).items()):
        lo = lay["overall"]
        status = lay.get("assessment_status")
        out += [f"**Layer `{name}`** ({lay.get('label', 'separate layer')}; applied to "
                f"{lay['applied']} slots"
                + (f"; assessment status {dict(sorted(status.items()))}" if status else "")
                + "): strict field accuracy "
                f"{_frac(lo['correct'], lo['resolved_slots'], lo['strict_accuracy'])}. Not "
                "part of the headline.", ""]
    return out


def ocr_section(sec: dict) -> list[str]:
    m = sec["met"]
    p = m["pages"]
    out = [f"### {sec['name']}", "", f"Mode: {chain_label(sec)}. "
           + (sec["description"] + " " if sec["description"] else "")
           + f"Reference kind: {', '.join(m['reference_kind'])}. CER and WER measure "
           "agreement with this reference.", ""]
    out += table(["Pages", "Value"], [
        ["planned / converted", f"{p['planned']} / {p['converted']}"],
        ["failed / empty / HTML fallback", (f"{p['failed']} / {p['empty']} / "
         f"{p['fallback_html']}")],
        ["scored / reliable / without reference", (f"{p['scored']} / {p['reliable']} / "
         f"{p['without_reference']}")],
        ["technical-failure rate", _num(p["technical_failure_rate"])],
    ])
    rows = []
    for key, label in (("reliable_pages", "reliable pages"),
                       ("all_scored_pages", "all scored pages")):
        b = m[key]
        if not b.get("pages"):
            rows.append([label, 0, "–", "–", "–", "–", "–", "–"])
            continue
        rows.append([label, b["pages"], b["cer_micro"], b["wer_micro"], b["cer_macro"],
                     b["cer_median"], (f"{_num(b['token_recall_micro'])} / "
                     f"{_num(b['token_precision_micro'])}"), _interval(b.get("cer_uncertainty"))])
    out += table(["Pages", "n", "CER micro", "WER micro", "CER macro", "CER median",
                  "Token recall / precision", "CER 95% interval"], rows)
    comp = m.get("completeness") or {}
    dur = m.get("duration") or {}
    out += [(f"Completeness: {comp.get('complete')}/{comp.get('documents')} documents "
             f"complete. Duration: total {_num(dur.get('total_s'))} s, per page median "
             f"{_num(dur.get('per_page_median_s'))} s, max {_num(dur.get('per_page_max_s'))} "
             "s."), ""]
    wrows = [[label, m[key].get("wer_macro"), m[key].get("wer_median"),
              m[key].get("cer_document_macro"), m[key].get("wer_document_macro"),
              m[key].get("documents")]
             for key, label in (("reliable_pages", "reliable pages"),
                                ("all_scored_pages", "all scored pages"))
             if m[key].get("pages")]
    if wrows:
        out += table(["Pages", "WER macro", "WER median", "CER document macro",
                      "WER document macro", "Documents"], wrows)
    crit = m.get("critical") or {}
    if crit:
        out += ["Critical items:", ""]
        out += table(["Kind", "In scope", "Exact", "Rate", "By status"],
                     [[k, v["in_scope"], v["exact"], v["exact_rate"],
                       json.dumps(v["by_status"], sort_keys=True)]
                      for k, v in sorted(crit.items())])
    cb = m.get("checkboxes")
    if cb:
        rate = _frac(cb["recoverable"], cb["total"], cb["recoverable_rate"])
        out += [f"Checkbox state recoverable: {rate}.", ""]
    lim = m.get("limits") or {}
    if lim:
        out += ["Production limits (reported apart from quality): "
                + "; ".join(f"{k} {_value(v) if not isinstance(v, list) else len(v)}"
                            for k, v in sorted(lim.items())) + ".", ""]
    return out


def e2e_section(sec: dict, share: bool = False) -> list[str]:
    s = sec["summary_data"]
    c = s["coverage"]
    out = [f"### {sec['name']}", "", f"Mode: {chain_label(sec)}. "
           + (sec["description"] + " " if sec["description"] else "")
           + f"Execution `{s['execution_id']}`, input variant `{s['input_variant']}`"
           + (" (modified input: prepared copies)" if s.get("modified_input") else "")
           + f"; run complete: {_num(s['run_complete'])}.", ""]
    d = s["durations_s"]
    out += table(["Processing", "Value"], [
        ["coverage (completed / planned)", _frac(c["completed"], c["planned"], c["rate"])],
        ["processing categories", json.dumps(s["processing"], sort_keys=True)],
        ["production rejections", len(s["production_rejections"])],
        ["technical failures", len(s["technical_failures"])],
        ["attempts / model requests", (f"{s['attempts']} / {s['llm_requests']} "
         f"{json.dumps(s['llm_requests_by_purpose'], sort_keys=True)}")],
        ["end-to-end duration median / max (s)",
         f"{_num(d['end_to_end_median'])} / {_num(d['end_to_end_max'])}"],
        ["stage medians (s)", json.dumps(d["stages_median"], sort_keys=True)],
        ["degraded parts", json.dumps(s["degraded"], sort_keys=True)],
        ["limits", json.dumps(s["limits"], sort_keys=True)],
    ])
    out += [("Quality of the final responses is reported in the classification and "
            "extraction sections of this run (effective view = final response); "
            "processing success, coverage and quality are separate figures."), ""]
    if s["production_rejections"] and not share:
        out += ["Production rejections: " + "; ".join(s["production_rejections"]) + ".", ""]
    if s["anomalies"]:
        out += [f"Anomalies recorded: {len(s['anomalies'])}"
                + ("" if share else " (" + "; ".join(s["anomalies"]) + ")") + ".", ""]
    return out


def comparisons_section(loaded: dict, base: Path, share: bool) -> list[str]:
    if not loaded["comparisons"]:
        return ["No comparison artifacts were included.", ""]
    rows = []
    for c in loaded["comparisons"]:
        art = c["art"]
        md = c["path"].parent / "COMPARISON.md"
        changes = (art.get("changes") or {}).get("summary") or {}
        row = [art.get("comparison_id"), art.get("status"),
               (art.get("baseline") or {}).get("run_id"),
               (art.get("candidate") or {}).get("run_id"),
               ", ".join(art.get("settings", {}).get("variables", [])) or "none",
               json.dumps(changes, sort_keys=True)]
        if not share:
            row.append(_rel(md, base) if md.is_file() else _rel(c["path"], base))
        rows.append(row)
    out = table(["Comparison", "Status", "Baseline", "Candidate", "Declared variables",
                 "Changes"] + ([] if share else ["Details"]), rows)
    for c in loaded["comparisons"]:
        art = c["art"]
        out += [(f"**{art.get('comparison_id')}** ({art.get('component')}, view "
                f"{art.get('view')}, status {art.get('status')}): paired metrics with "
                "numerators and denominators (from the comparison artifact)."), ""]
        mrows = []
        for units in ("mutually_resolved", "common_eligible"):
            blk = ((art.get("metrics") or {}).get("paired") or {}).get(units) or {}
            for m in blk.get("metrics", []):
                num, den = m.get("numerator") or {}, m.get("denominator") or {}
                mrows.append([m["metric"], units, m.get("baseline"), m.get("candidate"),
                              m.get("difference"),
                              f"{_num(num.get('baseline'))}/{_num(den.get('baseline'))}",
                              f"{_num(num.get('candidate'))}/{_num(den.get('candidate'))}",
                              m.get("change")])
        if mrows:
            out += table(["Metric", "Units", "Baseline", "Candidate", "Difference",
                          "Baseline n/d", "Candidate n/d", "Change"], mrows)
        est = ((art.get("statistics") or {}).get("estimates")) or {}
        if est:
            out += table(["Estimate", "Units", "Documents", "Difference", "95% interval"],
                         [[k, v.get("units"), v.get("documents"), v.get("difference"),
                           (f"[{_num(v['low'])}, {_num(v['high'])}]"
                            if v.get("low") is not None else
                            f"not computed ({v.get('reason', 'no reason recorded')})")]
                          for k, v in sorted(est.items())])
        b = art.get("unresolved_bounds") or {}
        if b.get("difference_range"):
            out += [f"Difference range with undecided units: {b['difference_range']}.", ""]
    return out


def registry_gaps(sec: dict) -> list[str]:
    """Metric blocks the report does not know (a new library metric fails the report)."""
    comp = sec["component"]
    gaps: list[str] = []

    def check(block: dict, registry: str) -> None:
        gaps.extend(f"{registry}.{k}" for k in block if k not in METRIC_BLOCKS[registry])

    if comp == "end_to_end":
        check(sec["summary_data"], "end_to_end")
        return sorted(set(gaps))
    met = sec["met"]
    if comp == "extraction":
        check(met, "extraction_top")
        for block in [met["approved"], met.get("provisional") or {},
                      *(met.get("layers") or {}).values()]:
            check(block, "extraction")
    elif comp == "classification":
        check(met, "classification_top")
        for view in ("raw", "effective"):
            check(met[view], "classification")
    else:
        check(met, "ocr")
        for key in ("reliable_pages", "all_scored_pages"):
            check(met[key], "ocr_pages")
    return sorted(set(gaps))


def availability(sec: dict) -> list[str]:
    """Which available metrics are only in report.json, and which are not available."""
    comp = sec["component"]
    json_only: list[str] = []
    missing: list[str] = []

    def intervals(block: dict, label: str) -> None:
        for name, u in sorted((block or {}).items()):
            if isinstance(u, dict) and u.get("low") is None:
                missing.append(f"{label}{name} interval ({u.get('reason', 'not computed')})")

    if comp == "extraction":
        met = sec["met"]
        if "documents" in met:
            json_only.append("per-document results (`documents`)")
        if any("overrides" in lay for lay in (met.get("layers") or {}).values()):
            json_only.append("layer overrides")
        fact = met["approved"].get("fact_level") or {}
        if not fact.get("available"):
            missing.append(f"fact-level metrics ({fact.get('reason', 'not computed')})")
        intervals(met["approved"].get("uncertainty"), "")
        if not met["approved"].get("boolean_fields"):
            missing.append("boolean-field detection (no boolean field in this result set)")
    elif comp == "classification":
        json_only += ["examples per class", "per-label metrics over all declared labels"]
        for view in ("raw", "effective"):
            intervals(sec["met"][view].get("uncertainty"), f"{view} ")
    elif comp == "ocr":
        met = sec["met"]
        json_only += ["character and word edit operations", "reading order",
                      "gap-aware CER/WER variants (`*_ci_micro`)", ("garbled lines and "
                      "duplicated n-grams")]
        if not met["reliable_pages"].get("pages"):
            missing.append("reliable-page CER/WER (no reliable pages)")
        if "independent_transcription" not in met["reference_kind"]:
            missing.append("absolute CER/WER against an independent transcription "
                           f"(reference kind: {', '.join(met['reference_kind'])})")
        for key in ("reliable_pages", "all_scored_pages"):
            u = met[key].get("cer_uncertainty")
            if met[key].get("pages") and (not u or u.get("low") is None):
                missing.append(f"{key} CER interval "
                               f"({(u or {}).get('reason', 'not computed')})")
    else:
        missing += ["end-to-end latency p90 (eval_e2e.summarise reports median and max)",
                    ("end-to-end quality in this block (it comes from the classification "
                    "and extraction envelopes of the same run)")]
    out = []
    if json_only:
        out.append("In `report.json` of the private report only: " + "; ".join(json_only)
                   + ".")
    if missing:
        out.append("Not available: " + "; ".join(missing) + ".")
    return [f"Metric availability: {' '.join(out) or 'all library metrics shown.'}", ""]


def limitations(loaded: dict, tables: dict, settings: dict) -> list[str]:
    out = []
    for sec in loaded["sections"]:
        if sec["component"] == "extraction":
            o = sec["met"]["approved"]["overall"]
            if o["unresolved_slots"]:
                out.append(f"{sec['name']}: {o['unresolved_slots']} slots have no approved "
                           "outcome; the headline is approved-only and the true accuracy lies "
                           f"between the bounds [{_num(o['lower_bound'])}, "
                           f"{_num(o['upper_bound'])}].")
            for name, lay in (sec["met"].get("layers") or {}).items():
                if set(lay.get("assessment_status") or {}) - {"approved"}:
                    out.append(f"{sec['name']}: layer `{name}` contains assessments that are "
                               "not approved; it is shown separately and never in the "
                               "headline.")
            if is_legacy(sec):
                out.append(f"{sec['name']}: {sec['approval_policy']['label']}.")
            if "value_reviews" in sec["met"]:
                out.append(f"{sec['name']}: {sec['met']['value_reviews']['label']}.")
        if sec["component"] == "ocr":
            kinds = sec["met"]["reference_kind"]
            if "independent_transcription" not in kinds:
                out.append(f"{sec['name']}: the OCR reference is not an independent "
                           f"transcription ({', '.join(kinds)}); CER/WER are agreement "
                           "figures, not absolute OCR accuracy.")
        if sec["chain"] == "composed":
            out.append(f"{sec['name']}: composed chain of component runs; it is not a "
                       "production end-to-end measurement.")
        if sec["component"] == "end_to_end":
            out.append(f"{sec['name']}: not observable in end-to-end runs: "
                       + "; ".join(sec["summary_data"].get("not_observable", [])) + ".")
        if "env" in sec:
            docs = len({r["document_id"] for r in sec["env"]["records"]
                        if r["eligibility"] == "eligible"})
            if docs < 10:
                out.append(f"{sec['name']}: only {docs} document(s); intervals are wide "
                           "or not computed.")
    not_assessed = sum(r["critical"] == "not assessed" for r in tables["errors"])
    if not_assessed:
        out.append(f"{not_assessed} of {len(tables['errors'])} errors have no recorded basis "
                   "for criticality (`not assessed`); criticality is never inferred.")
    out.append("Causes are shown only where an annotation was supplied; none are inferred.")
    out.append("Repetitions of the same document are not independent samples; intervals "
               "resample whole documents.")
    declared = settings["shareable_limitations"] if settings["mode"] == "shareable" \
        else settings["limitations"]
    out += [f"Declared in the report settings: {x}" for x in declared]
    return out


# --------------------------------------------------------------------------
# Assembly
# --------------------------------------------------------------------------

def _csv(columns: list[str], rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=columns, lineterminator="\n")
    w.writeheader()
    for r in rows:
        w.writerow({k: r.get(k, "") for k in columns})
    return buf.getvalue()


def _counts(rows: list[dict], *keys: str) -> list[list[object]]:
    c = Counter(tuple(r[k] for k in keys) for r in rows)
    return [[*k, n] for k, n in sorted(c.items(), key=lambda x: tuple(map(str, x[0])))]


def _pending_counts(pend: list[dict]) -> tuple[int, Counter]:
    per: Counter = Counter()
    for name, _aid in {(r["section"], r["assessment_id"]) for r in pend if r["assessment_id"]}:
        per[name] += 1
    return len({r["assessment_id"] for r in pend if r["assessment_id"]}), per


def _errors_markdown(errors: list[dict], settings: dict, share: bool) -> list[str]:
    stats = error_statistics(errors)
    crit = stats["critical"]
    md = [(f"{stats['observations']} observations of wrong outcomes = {stats['unique_errors']} "
           f"unique errors (same component, document, unit, expected and actual value and "
           f"status); {stats['repeated_within_a_configuration']} unique errors repeat within "
           f"a configuration (repetitions), {stats['in_multiple_configurations']} occur in "
           f"more than one configuration. Critical: {crit.get('yes', 0)} yes, "
           f"{crit.get('no', 0)} no, {crit.get('not assessed', 0)} not assessed (rule: fields "
           f"{settings['critical']['fields'] or 'none'}; legal significance "
           f"{settings['critical']['legal_significance'] or 'none'}; OCR critical items). "
           f"Change against an included comparison: "
           f"{json.dumps(stats['change'], sort_keys=True)}."), ""]
    if share:
        md += ["Aggregate only (shareable report; `error_summary.csv`):", ""]
        md += table(["Section", "Component", "Unit", "Status", "Critical", "Observations",
                     "Unique errors"],
                    [[r["section"], r["component"], r["unit"], r["status"], r["critical"],
                      r["observations"], r["unique_errors"]] for r in error_summary(errors)])
        return md
    md += [(f"Values are shortened to {MD_VALUE_LIMIT} characters here; `errors.csv` holds "
            "every column (baseline and candidate values, verified cause, hypothesis, "
            "downstream impact, proposed correction, resolution status, evidence) in full."),
           ""]
    md += table(["Error", "Section", "Document", "Rep.", "Page", "Unit", "Expected", "Actual",
                 "Status", "Critical", "Assessment", "Change", "Cause"],
                [[r["error_id"], r["section"], r["document_id"], r["repetition"], r["page"],
                  r["unit"], r["expected"], r["actual"], r["status"],
                  r["critical"] + (f" ({r['critical_basis']})" if r["critical_basis"] else ""),
                  r["assessment_status"] + (f" {r['assessment_id']}" if r["assessment_id"]
                                            else ""),
                  r["change"],
                  "; ".join(x for x in (
                      f"verified: {r['verified_cause']}" if r["verified_cause"] else "",
                      f"hypothesis: {r['hypothesis']}" if r["hypothesis"] else "") if x)]
                 for r in errors])
    return md


def render(settings: dict, secrets: list[str] | None = None) -> dict[str, str]:
    """All report files (name -> text); deterministic for the same inputs.

    ``secrets``: configured credentials that must not appear in any file
    (default: read from the configuration files, see ``configured_secrets``).
    """
    share = settings["mode"] == "shareable"
    loaded = load_inputs(settings)
    if share:
        for sec in loaded["sections"]:
            sec["description"] = ""
    tables = build_tables(loaded, settings)
    base = settings["base"]
    ds = loaded["dataset"]
    if share:
        intro = ("Shareable aggregate report: built from an allowlist of aggregate figures. "
                 "It contains no document contents, extracted values, document identifiers, "
                 "filenames, paths, raw responses or credentials. Figures: `report.json`; "
                 "aggregates: `error_summary.csv`, `coverage.csv`.")
        description = settings["shareable_description"]
    else:
        intro = ("PRIVATE report: contains document-level evidence; keep it in protected "
                 "storage. Generated from saved artifacts only; regenerate instead of "
                 "editing. Figures: `report.json`; unit tables: `errors.csv`, `pending.csv`, "
                 "`technical_failures.csv`, `coverage.csv`.")
        description = settings["description"]
    md = [f"# {settings['title']}", "",
          f"Report `{settings['report_id']}` (format {REPORT_FORMAT} v{REPORT_VERSION}, "
          f"{settings['mode']}). " + intro, ""]
    if description:
        md += [description, ""]
    md += ["## 1. Scope and provenance", ""] + scope_section(loaded, settings)
    md += ["## 2. Summary", ""] + summary_section(loaded)
    n = 3
    for comp, title in (("classification", "Classification"), ("extraction", "Extraction"),
                        ("ocr", "OCR"), ("end_to_end", "End to end")):
        secs = [s for s in loaded["sections"] if s["component"] == comp]
        md += [f"## {n}. {title}", ""]
        if not secs:
            md += ["Not part of this report.", ""]
        for sec in secs:
            if comp == "classification":
                md += classification_section(sec, ds)
            elif comp == "extraction":
                md += extraction_section(sec)
            elif comp == "ocr":
                md += ocr_section(sec)
            else:
                md += e2e_section(sec, share)
            md += availability(sec)
        n += 1
    errors = tables["errors"]
    md += [f"## {n}. Individual errors", ""] + _errors_markdown(errors, settings, share)
    n += 1
    tech = tables["technical"]
    n_tech = sum(r["execution_status"] == "technical_failure" for r in tech)
    md += [f"## {n}. Technical failures", "", (
        f"{len(tech)} eligible units without a usable response: {n_tech} technical "
        f"failures and {len(tech) - n_tech} not run by production (a production outcome, "
        "for example an upload rejection). Neither is counted as wrong in the component "
        "figures; they reduce coverage."), ""]
    if tech and share:
        md += table(["Section", "State", "Units"], _counts(tech, "section", "execution_status"))
    elif tech:
        md += table(["Section", "Document", "Rep.", "Unit", "State", "Error", "Attempts"],
                    [[r["section"], r["document_id"], r["repetition"], r["unit"],
                      r["execution_status"], r["error"], r["attempts"]] for r in tech])
    n += 1
    md += [f"## {n}. Coverage and exclusions", "", "Unit states per section:", ""]
    md += table(["Section", "State", "Units"],
                [[r["section"], r["state"], r["units"]] for r in tables["coverage"]])
    excl = []
    for sec in loaded["sections"]:
        if "env" in sec:
            c = Counter((r["eligibility"], "" if share else (r["exclusion_reason"] or ""))
                        for r in sec["env"]["records"] if r["eligibility"] != "eligible")
            excl += [[sec["name"], e] + ([] if share else [reason]) + [k]
                     for (e, reason), k in sorted(c.items())]
    if excl:
        md += ["Not eligible:", ""]
        md += table(["Section", "Eligibility"] + ([] if share else ["Reason"]) + ["Units"],
                    excl)
    n += 1
    pend = tables["pending"]
    md += [f"## {n}. Pending items", "", (f"{len(pend)} unit(s) have no outcome. They are "
           "never counted as correct or wrong; an owner decision through the review import "
           "followed by regeneration resolves them"
           + ("." if share else " (`pending.csv` lists each unit).")), ""]
    if pend:
        n_ids, per = _pending_counts(pend)
        if n_ids:
            md += [f"Distinct pending assessments: {n_ids} ("
                   + "; ".join(f"{k}: {v}" for k, v in sorted(per.items())) + ").", ""]
        md += table(["Section", "Unit", "State", "Proposed outcome", "Units"],
                    _counts(pend, "section", "unit", "state", "proposed_outcome"))
    n += 1
    md += [f"## {n}. Comparisons", ""] + comparisons_section(loaded, base, share)
    n += 1
    md += [f"## {n}. Analyst notes", ""]
    if loaded["notes"] and share:
        md += [f"{len(loaded['notes'])} analyst note(s) belong to the private report only.", ""]
    elif loaded["notes"]:
        md += ["Kept separately and not part of the generated figures:", ""]
        md += [f"- `{_rel(p, base)}`" for p in loaded["notes"]] + [""]
    else:
        md += ["None linked.", ""]
    n += 1
    lims = limitations(loaded, tables, settings)
    md += [f"## {n}. Limitations", ""] + [f"- {x}" for x in lims] + [""]
    n_ids, _ = _pending_counts(pend)
    counts = {"errors": len(errors), "pending": len(pend), "technical": len(tech),
              "pending_assessments": n_ids, "error_statistics": error_statistics(errors),
              "critical": dict(sorted(Counter(r["critical"] for r in errors).items()))}
    figures = {"report_id": settings["report_id"], "format": REPORT_FORMAT,
               "format_version": REPORT_VERSION, "mode": settings["mode"],
               "title": settings["title"], "dataset": _dataset_figures(ds, share),
               "critical_rule": settings["critical"], "counts": counts,
               "limitations": lims}
    if share:
        figures["inputs"] = [{"kind": i["kind"], "sha256": i["sha256"]}
                             for i in loaded["inputs"]]
        figures["sections"] = [shareable_section(sec, tables) for sec in loaded["sections"]]
        figures["comparisons"] = [shareable_comparison(c["art"])
                                  for c in loaded["comparisons"]]
        files = {
            "REPORT.md": "\n".join(md).rstrip("\n") + "\n",
            "report.json": json.dumps(figures, ensure_ascii=False, indent=1, sort_keys=True)
            + "\n",
            "error_summary.csv": _csv(ERROR_SUMMARY_COLUMNS, error_summary(errors)),
            "coverage.csv": _csv(COVERAGE_COLUMNS, tables["coverage"]),
        }
        leaks = shareable_leaks(files, loaded, settings)
        if leaks:
            raise ReportError("shareable report would disclose " + ", ".join(leaks)
                              + "; nothing written")
    else:
        figures["inputs"] = loaded["inputs"]
        figures["sections"] = [private_section(sec, tables) for sec in loaded["sections"]]
        files = {
            "REPORT.md": "\n".join(md).rstrip("\n") + "\n",
            "report.json": json.dumps(figures, ensure_ascii=False, indent=1, sort_keys=True)
            + "\n",
            "errors.csv": _csv(ERROR_COLUMNS, errors),
            "pending.csv": _csv(PENDING_COLUMNS, pend),
            "technical_failures.csv": _csv(TECHNICAL_COLUMNS, tech),
            "coverage.csv": _csv(COVERAGE_COLUMNS, tables["coverage"]),
        }
    found = [name for name, text in files.items()
             if any(sec in text for sec in (configured_secrets() if secrets is None
                                            else secrets))]
    if found:
        raise ReportError(f"a configured credential would appear in {sorted(found)}; "
                          "nothing written")
    return files


def _dataset_figures(ds: object, share: bool) -> dict:
    """Dataset fingerprints; the shareable form omits the per-file manifest
    (its keys are document file paths) and keeps only the aggregate hashes."""
    fp = ds.fingerprints()
    if not share:
        return fp
    return {**{k: v for k, v in fp.items() if k != "files"}, "file_count": len(fp["files"])}


def _section_counts(name: str, tables: dict) -> dict:
    errors = [r for r in tables["errors"] if r["section"] == name]
    pend = [r for r in tables["pending"] if r["section"] == name]
    return {"errors": len(errors), "unique_errors": len({r["error_id"] for r in errors}),
            "critical_errors": sum(r["critical"] == "yes" for r in errors),
            "pending_units": len(pend),
            "pending_assessments": len({r["assessment_id"] for r in pend
                                        if r["assessment_id"]}),
            "technical_units": sum(r["section"] == name
                                   and r["execution_status"] == "technical_failure"
                                   for r in tables["technical"]),
            "not_run_units": sum(r["section"] == name and r["execution_status"] == "not_run"
                                 for r in tables["technical"])}


def private_section(sec: dict, tables: dict) -> dict:
    entry = {"name": sec["name"], "component": sec["component"], "chain": sec["chain"]}
    if "env" not in sec:
        return {**entry, "summary": sec["summary_data"]}
    derived = _section_counts(sec["name"], tables)
    if sec["component"] == "extraction":
        derived["by_decision_basis"] = by_decision_basis(sec["env"]["records"])
    if sec.get("approval_policy"):
        entry["approval_policy"] = sec["approval_policy"]
    return {**entry, "run_id": sec["env"]["run_id"], "metrics": sec["met"],
            "derived": derived}


# --------------------------------------------------------------------------
# Shareable mode: allowlist and leak scan
# --------------------------------------------------------------------------

def _pick(block: dict | None, keys: tuple[str, ...]) -> dict:
    return {k: (block or {}).get(k) for k in keys if k in (block or {})}


SHARE_EXTRACTION = ("overall", "absence", "field_level", "value_level", "per_field",
                    "per_repetition", "stability", "uncertainty", "boolean_fields",
                    "fact_level")
SHARE_CLASSIFICATION = ("accuracy", "attempts", "confusion", "correct", "coverage",
                        "error_rate", "examples_per_class", "invalid_output_rate",
                        "invalid_outputs", "macro", "micro", "not_run_slots", "per_label",
                        "per_label_declared", "per_repetition",
                        "technical_failure_rate_attempts", "technical_failure_slots",
                        "uncertainty", "unsupported_detection", "unsupported_reference_slots")
SHARE_CLASSIFICATION_UNITS = ("eligible_documents", "eligible_slots", "planned_slots",
                              "scored_documents", "scored_slots", "eligibility_documents",
                              "repetitions")
SHARE_CLASSIFICATION_DOCUMENTS = ("all_correct", "count", "majority_correct", "stability",
                                  "stable", "without_majority")
SHARE_OCR_PAGES = tuple(k for k, v in METRIC_BLOCKS["ocr_pages"].items())
SHARE_E2E_NUMBERS = ("attempts", "classification_outcomes", "coverage", "degraded",
                     "durations_s", "execution_mode", "extraction_outcomes",
                     "final_outcomes", "input_variant", "limits", "llm_requests",
                     "llm_requests_by_purpose", "modified_input", "planned_slots",
                     "processing", "run_complete", "run_states", "slots_run")


def _assessment_counts(block: dict | None) -> dict:
    return {k: v for k, v in (block or {}).items()
            if isinstance(v, (int, float)) or k in ("approved_by_decision_kind",
                                                    "resolution")}


def shareable_section(sec: dict, tables: dict) -> dict:
    """Allowlisted aggregate figures of one section."""
    entry = {"name": sec["name"], "component": sec["component"], "chain": sec["chain"]}
    if "env" not in sec:
        s = sec["summary_data"]
        return {**entry, "summary": {
            **_pick(s, SHARE_E2E_NUMBERS),
            "production_rejections": len(s.get("production_rejections") or []),
            "technical_failures": len(s.get("technical_failures") or []),
            "anomalies": len(s.get("anomalies") or [])}}
    met = sec["met"]
    entry["run_id"] = sec["env"]["run_id"]
    if sec.get("approval_policy"):
        entry["approval_policy"] = sec["approval_policy"]
    entry["derived"] = _section_counts(sec["name"], tables)
    if sec["component"] == "extraction":
        a = met["approved"]
        units = a["units"]
        out = {"approved": {**_pick(a, SHARE_EXTRACTION),
                            "assessments": _assessment_counts(a.get("assessments")),
                            "units": _pick(units, ("planned_slots", "eligibility", "documents",
                                                   "document_field_pairs", "repetitions",
                                                   "outcome_basis"))}}
        if "provisional" in met:
            out["provisional"] = {"label": met["provisional"].get("label"),
                                  "overall": met["provisional"]["overall"]}
        out["layers"] = {name: {"label": lay.get("label"), "applied": lay.get("applied"),
                                "assessment_status": lay.get("assessment_status"),
                                "overall": lay["overall"]}
                         for name, lay in sorted((met.get("layers") or {}).items())}
        entry["derived"]["by_decision_basis"] = by_decision_basis(sec["env"]["records"])
    elif sec["component"] == "classification":
        out = {}
        for view in ("raw", "effective"):
            m = met[view]
            out[view] = {**_pick(m, SHARE_CLASSIFICATION),
                         "units": _pick(m["units"], SHARE_CLASSIFICATION_UNITS),
                         "documents": _pick(m["documents"], SHARE_CLASSIFICATION_DOCUMENTS)}
    else:
        pages = dict(met["pages"])
        pages["unreliable"] = len(pages.get("unreliable") or [])
        limits = {k: (len(v) if isinstance(v, list) else v)
                  for k, v in (met.get("limits") or {}).items()}
        out = {"pages": pages, "limits": limits,
               "reliable_pages": _pick(met["reliable_pages"], SHARE_OCR_PAGES),
               "all_scored_pages": _pick(met["all_scored_pages"], SHARE_OCR_PAGES),
               "critical": met.get("critical"), "checkboxes": met.get("checkboxes"),
               "completeness": met.get("completeness"), "duration": met.get("duration"),
               "reference_kind": met.get("reference_kind")}
    entry["metrics"] = out
    return entry


def shareable_comparison(art: dict) -> dict:
    paired = (art.get("metrics") or {}).get("paired") or {}
    return {
        "comparison_id": art.get("comparison_id"), "status": art.get("status"),
        "component": art.get("component"), "view": art.get("view"),
        "baseline_run": (art.get("baseline") or {}).get("run_id"),
        "candidate_run": (art.get("candidate") or {}).get("run_id"),
        "declared_variables": (art.get("settings") or {}).get("variables", []),
        "changes": (art.get("changes") or {}).get("summary"),
        "transition_matrix": (art.get("changes") or {}).get("transition_matrix"),
        "paired_metrics": {units: [_pick(m, ("metric", "baseline", "candidate", "difference",
                                             "difference_pp", "numerator", "denominator",
                                             "direction", "change", "units"))
                                   for m in (blk.get("metrics") or [])]
                           for units, blk in sorted(paired.items())},
        "statistics": {k: _pick(v, ("units", "documents", "paired_units", "baseline",
                                    "candidate", "difference", "low", "high", "level",
                                    "method", "resamples", "seed", "reason"))
                       for k, v in sorted(((art.get("statistics") or {})
                                           .get("estimates") or {}).items())},
        "unresolved_bounds": art.get("unresolved_bounds"),
    }


def shareable_leaks(files: dict[str, str], loaded: dict, settings: dict) -> list[str]:
    """Kinds of protected content found in the shareable files (values never returned)."""
    ds = loaded["dataset"]
    allowed = set(ds.labels) | set(ds.fields) | {s["name"] for s in loaded["sections"]} | {
        settings["title"]}
    needles: dict[str, set[str]] = {"document identifier": set(), "filename": set(),
                                    "path": set(), "extracted or reference value": set(),
                                    "annotation text": set(), "exclusion reason": set()}
    for doc_id, doc in ds.documents.items():
        needles["document identifier"].add(doc_id)
        if doc.filename:
            needles["filename"].add(doc.filename)
            stem = Path(doc.filename).stem
            if len(stem) >= 6:
                needles["filename"].add(stem)
    for p in (settings["base"].resolve(), Path(ds.root).resolve(), Path.home()):
        needles["path"].add(str(p))

    def values(v: object) -> list[str]:
        if isinstance(v, str):
            return [v]
        if isinstance(v, list):
            return [x for item in v for x in values(item)]
        return []

    for sec in loaded["sections"]:
        if "env" not in sec:
            continue
        for rec in sec["env"]["records"]:
            if rec["exclusion_reason"]:
                needles["exclusion reason"].add(rec["exclusion_reason"])
            if rec["component"] == "classification":
                continue  # labels are aggregate vocabulary
            for key in ("expected", "actual", "expected_normalized", "actual_normalized"):
                for v in values(rec.get(key)):
                    if len(v.strip()) >= 12:
                        needles["extracted or reference value"].add(v.strip())
    for a in loaded["annotations"]:
        for key in ANNOTATION_TEXT:
            if a.get(key) and len(a[key]) >= 8:
                needles["annotation text"].add(a[key])
    for kind in needles:
        needles[kind] -= allowed
    text = "\n".join(files.values())
    return sorted(kind for kind, vals in needles.items() if any(v in text for v in vals))


def configured_secrets() -> list[str]:
    """Configured credentials, compared in memory and never printed.

    Read from the configuration files directly (``eval_credentials``): setting
    up Django would import the production settings, which contact the CMS.
    """
    try:
        return eval_credentials.configured_credentials()
    except eval_credentials.CredentialConfigError as exc:
        raise ReportError(str(exc)) from None


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------

def protected_location(out: Path) -> tuple[bool, str]:
    """A private report may only be written outside Git or to a Git-ignored path."""
    probe = out.resolve()
    while not probe.exists():
        probe = probe.parent
    top = subprocess.run(["git", "-C", str(probe), "rev-parse", "--show-toplevel"],
                         capture_output=True, text=True, check=False)
    if top.returncode != 0:
        return True, "outside any Git working tree"
    root = Path(top.stdout.strip())
    rel = os.path.relpath(out.resolve(), root)
    ignored = subprocess.run(["git", "-C", str(root), "check-ignore", "-q", rel + "/x"],
                             capture_output=True, check=False)
    if ignored.returncode == 0:
        return True, "ignored by Git"
    return False, "inside the Git working tree and not ignored"


def _loose_permissions(out: Path, names: list[str]) -> list[str]:
    """Folder and files of a private report readable by group or others."""
    paths = [out] + [out / n for n in names if (out / n).exists()]
    return [f"{p.name or p} ({p.stat().st_mode & 0o777:o})" for p in paths
            if p.stat().st_mode & 0o077]


def write(files: dict[str, str], out: Path, private: bool = True) -> str:
    """Write the report; an existing folder must already hold identical files.

    A private report is refused outside protected storage (a Git-trackable
    location) and written with owner-only permissions. An existing private
    report whose folder or files are readable by group or others is refused
    (not changed): its exposure must be checked by its owner.
    """
    if private:
        ok, why = protected_location(out)
        if not ok:
            raise ReportError(f"private report refused: {out} is {why}; use protected "
                              "(Git-ignored) storage or the shareable mode")
    existing = [name for name in files if (out / name).exists()]
    if existing:
        differ = [n for n in existing
                  if (out / n).read_text(encoding="utf-8") != files[n]]
        missing = sorted(set(files) - set(existing))
        if differ or missing:
            raise FileExistsError(f"refusing to overwrite {out}: differs in "
                                  f"{sorted(differ) + missing}")
        if private and (loose := _loose_permissions(out, existing)):
            raise ReportError(f"existing private report {out} is readable by group or "
                              f"others: {loose}; check who could read it, restrict it "
                              "(chmod 700 folder, 600 files) and run again")
        return "unchanged"
    out.mkdir(parents=True, exist_ok=True, mode=0o700 if private else 0o777)
    if private:
        out.chmod(0o700)
    for name, text in files.items():
        if private:  # created owner-only: never readable by others, not even briefly
            fd = os.open(out / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(text)
        else:
            (out / name).write_text(text, encoding="utf-8")
    return "written"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Generate an evaluation report from saved "
                                            "artifacts (#518, S7).")
    p.add_argument("--settings", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args(argv)
    try:
        settings = load_settings(args.settings)
        files = render(settings)
        state = write(files, args.out, private=settings["mode"] == "private")
    except (ReportError, FileExistsError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"{settings['mode']} report {state}: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
