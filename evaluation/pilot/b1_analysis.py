"""Consolidated B1 analysis (#518): integrity, field statuses, metrics, stability.

No model calls. Field statuses come from the existing ``matching.compare_field``
with the scoring exclusions of ``compare.py --extraction-only``; every run is
cross-checked against the comparator's own per-run ``errors.csv``. Aggregate
metrics per repetition are produced by running ``compare.py --extraction-only``
on one response per document. Approved references are only read.

Analysis set (fixed before looking at scores; never selected by quality):
- main batches named by the user (supported and unsupported);
- the compatible historical B1 batch;
- per slot, the latest attempt (the retry, if any); every attempt counts for
  execution reliability.
Other B1 batches are inventoried as duplicates and analysed only separately.

Dataset, batches and expected fingerprints come from the local historical
profile (``historical_profile.py``), not from this file.

Usage: python b1_analysis.py   (writes <dataset>/reports/b1/)
"""

import csv
import hashlib
import json
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

PILOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PILOT))
import historical_profile as hp
from matching import ABSENT, compare_field, key, normalize

DATASET = hp.dataset()
OUT = DATASET / "reports" / "b1"
FIELDS = ["authority", "topic", "required_action", "requested_documents",
          "deadline_detected", "deadline_date", "deadline_text", "consequences",
          "appointment", "legal_procedure"]
MAIN: dict = hp.get("b1.main_batches", {})
HISTORICAL: str | None = hp.get("b1.historical_batch")
EXPECTED_FP: dict = hp.get("b1.expected_fingerprint", {})
CHECKED = {"correct", "partial", "missing", "incorrect", "extra"}
STATUSES = ["correct", "partial", "missing", "incorrect", "extra", "unreviewed",
            "uncertain", "excluded", "no_response"]


def sha(data: bytes | str) -> str:
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def write_csv(path: Path, rows: list[dict], fields: list[str] | None = None) -> None:
    fields = fields or list(rows[0]) if rows else (fields or ["empty"])
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def apply_exclusions(expected: dict) -> tuple[dict, dict]:
    """Same rules as compare.apply_exclusions with --extraction-only.

    Returns (scored fields, {field: "field" | [item indexes]}).
    """
    rules = expected.get("scoring_exclusions", {})
    fields, excluded = dict(expected["extracted_data"]), {}
    for field in rules.get("not_evaluated", {}):
        if field in fields:
            del fields[field]
            excluded[field] = "field"
    for field, rule in rules.get("extractor_only", {}).items():
        if field not in fields:
            continue
        if rule.get("items") is None:
            del fields[field]
            excluded[field] = "field"
        else:
            drop = set(rule["items"])
            fields[field] = [v for i, v in enumerate(fields[field]) if i not in drop]
            excluded[field] = sorted(drop)
    return fields, excluded


def production_prepare():
    """Production text preparation (Django setup, no model call)."""
    import run_extractor as rx
    return rx, rx.production_extractor(None)


# --------------------------------------------------------------------------- inventory

def inventory(rx, extractor) -> tuple[list[dict], list[dict]]:
    """All B1 batches and all attempts with integrity checks."""
    batches, attempts = [], []
    expected_diff = str(EXPECTED_FP.get("production_diff_sha256", ""))[:12]
    current_fp = {"model": extractor.model, "max_chars": extractor.max_chars,
                  **extractor.fingerprint}
    for bdir in sorted((DATASET / "runs" / "batches").iterdir()):
        plan = load(bdir / "plan.json")
        if plan["experiments"] != ["B1"]:
            continue
        rows = read_csv(bdir / "status.csv")
        docs = [d["document_id"] for d in plan["documents"]]
        role = ("main_" + next(k for k, v in MAIN.items() if v == bdir.name)
                if bdir.name in MAIN.values() else
                "historical_compatible" if bdir.name == HISTORICAL else "duplicate")
        fp = plan["fingerprint"]
        batches.append({
            "batch_id": bdir.name, "role": role, "created_at": plan["created_at"],
            "documents": " ".join(docs), "n_documents": len(docs),
            "repetitions": plan["repetitions"],
            "planned_slots": len(docs) * plan["repetitions"],
            "attempts": len(rows),
            "first_attempt_success": sum(1 for r in first_attempts(rows).values()
                                         if r["status"] == "success"),
            "final_success": sum(1 for r in last_attempts(rows).values()
                                 if r["status"] == "success"),
            "extraction_failures": sum(r["status"] == "extraction_failure" for r in rows),
            "runner_errors": sum(r["status"] == "error" for r in rows),
            **{f"fp_{k}": str(fp.get(k, "not recorded"))[:12] for k in EXPECTED_FP},
            "fp_matches_expected": all(str(fp.get(k, ""))[:12] == str(v)[:12]
                                       for k, v in EXPECTED_FP.items()
                                       if k != "production_diff_sha256")
            and str(fp.get("production_diff_sha256", expected_diff))[:12] == expected_diff,
            "fp_equals_current": all(str(fp.get(k)) == str(current_fp.get(k))
                                     for k in fp if k != "production_code_dirty"),
        })
        plan_docs = {d["document_id"]: d for d in plan["documents"]}
        last = last_attempts(rows)
        for i, row in enumerate(rows):
            slot = (row["document_id"], row["repetition"])
            attempts.append({"batch_id": bdir.name, "role": role,
                             "attempt_no": sum(1 for r in rows[:i + 1]
                                               if (r["document_id"], r["repetition"]) == slot),
                             "final_attempt": last[slot] is row,
                             **row, **integrity(rx, extractor, plan_docs[row["document_id"]],
                                                row, plan)})
    return batches, attempts


def first_attempts(rows):
    out = {}
    for r in rows:
        out.setdefault((r["document_id"], r["repetition"]), r)
    return out


def last_attempts(rows):
    out = {}
    for r in rows:
        out[(r["document_id"], r["repetition"])] = r
    return out


def integrity(rx, extractor, plan_doc: dict, row: dict, plan: dict) -> dict:
    """Check one attempt against plan, current inputs and references."""
    run = DATASET / row["run_dir"]
    meta = load(run / "run.json")
    doc = row["document_id"]
    current_text = (DATASET / "b1_text" / f"{doc}.txt").read_text(encoding="utf-8")
    stripped, _ = rx.strip_page_markers(current_text)
    prepared_now = extractor.prepare_text(stripped)
    model_input = (run / "model_input.txt").read_text(encoding="utf-8")
    ref_now = (DATASET / "expected" / f"{doc}.json").read_bytes()
    scored_ref = (run / "evaluation" / "expected" / f"{doc}.json")
    rescore = sorted(run.glob("rescore_final_*"))
    ref_dir = rescore[-1] / "evaluation" if rescore else run / "evaluation"
    ref_used = ref_dir / "expected" / f"{doc}.json"
    review_now = DATASET / "reviews" / f"{doc}.json"
    review_used = ref_dir / "reviews" / f"{doc}.json"
    checks = {
        "doc_and_rep_match_plan": meta["document_id"] == doc
        and str(meta.get("repetition")) == str(row["repetition"])
        and meta.get("batch_id") == plan["batch_id"],
        "input_sha_matches_plan": meta["input_text_sha256"] == plan_doc["inputs"]["B1"]["sha256"],
        "input_sha_matches_current_b1_text": meta["input_text_sha256"] == sha(current_text),
        "model_input_equals_current_production_preparation": model_input == prepared_now,
        "type_is_reference_type": meta["document_type"] == meta["reference_type"]
        == load(DATASET / "expected" / f"{doc}.json")["classification"]["type"],
        "prompt_6b4556084d1f": meta["prompt_template_sha256"].startswith("6b4556084d1f"),
        "schema_e4ecca697cdc": meta["schema_sha256"].startswith("e4ecca697cdc"),
        "commit_004394aeeccd": meta["commit"].startswith("004394aeeccd"),
        "diff_3e4286a5b2bd": meta.get("production_diff_sha256", "not recorded")[:12],
        "model_verdigado_think": meta["model"] == "verdigado-think",
        "max_chars_20000": meta["max_chars"] == 20000,
        "scored_reference_equals_current_approved": ref_used.is_file()
        and ref_used.read_bytes() == ref_now,
        "scored_review_equals_current": (review_used.read_bytes() == review_now.read_bytes())
        if review_now.is_file() else not review_used.exists(),
    }
    return {"scoring_source": str(ref_dir.relative_to(DATASET)),
            "run_started": meta["started_at"], "run_finished": meta["finished_at"],
            "duration_s": round(_seconds(meta["finished_at"]) - _seconds(meta["started_at"]), 1),
            "model_input_chars": meta["model_input_chars"], "truncated": meta["truncated"],
            "extraction_error": meta.get("extraction_error") or "",
            "scored_run_reference_copy_exists": scored_ref.is_file(), **checks}


def _seconds(stamp: str) -> float:
    from datetime import datetime
    return datetime.fromisoformat(stamp).timestamp()


# --------------------------------------------------------------------------- field statuses

def reference(doc: str) -> dict:
    return load(DATASET / "expected" / f"{doc}.json")


def field_review(doc: str) -> dict:
    path = DATASET / "reviews" / f"{doc}.json"
    review = load(path) if path.is_file() else {}
    return review.get("extraction", {}) if review.get("review_status") == "verified" else {}


def field_rows(attempt: dict, group: str, ref_override: dict | None = None) -> list[dict]:
    """Status of all ten fields of one run, cross-checked with the comparator.

    ``ref_override`` (diagnostics only) replaces the approved reference in
    memory; it is never written to ``expected/`` and skips the cross-check.
    """
    doc = attempt["document_id"]
    run = DATASET / attempt["run_dir"]
    response = load(run / "response.json")["extracted_data"]
    ref = ref_override or reference(doc)
    scored, excluded = apply_exclusions(ref)
    reviews = field_review(doc)
    rows = []
    for field in FIELDS:
        exp_full = ref["extracted_data"][field]
        actual = response.get(field, ABSENT) if response else ABSENT
        if not response:
            status = "no_response"
        elif field not in scored:
            status = "excluded"
        else:
            status = compare_field(field, scored[field], actual, reviews.get(field, {}))
        rows.append({
            "group": group, "document_id": doc,
            "document_type": ref["classification"]["type"],
            "batch_id": attempt["batch_id"], "repetition": attempt["repetition"],
            "run_dir": attempt["run_dir"], "field": field, "status": status,
            "excluded_items": json.dumps(excluded.get(field)) if field in excluded else "",
            "expected_scored": json.dumps(scored.get(field), ensure_ascii=False)
            if field in scored else "",
            "expected_full": json.dumps(exp_full, ensure_ascii=False),
            "actual": json.dumps(None if actual is ABSENT else actual, ensure_ascii=False),
            "actual_absent": actual is ABSENT,
        })
    if ref_override is None:
        _cross_check(attempt, rows)
    return rows


def _cross_check(attempt: dict, rows: list[dict]) -> None:
    """The comparator's own errors.csv must list exactly the non-correct fields."""
    src = DATASET / attempt["scoring_source"]
    report = (src.parent / "report" / "errors.csv")
    if not report.is_file():
        raise RuntimeError(f"No comparator report for {attempt['run_dir']}")
    errs = read_csv(report)
    if any(e["section"] == "processing" for e in errs) or not errs and \
            all(r["status"] == "no_response" for r in rows):
        if not all(r["status"] == "no_response" for r in rows):
            raise RuntimeError(f"Comparator saw no usable response: {attempt['run_dir']}")
        return
    theirs = {e["field"]: e["status"] for e in errs if e["section"] == "extraction"}
    mine = {r["field"]: r["status"] for r in rows
            if r["status"] not in ("correct", "excluded")}
    if theirs != mine:
        raise RuntimeError(f"Status mismatch with comparator for {attempt['run_dir']}: "
                           f"{theirs} vs {mine}")


# --------------------------------------------------------------------------- aggregation

def summarize(rows: list[dict]) -> dict:
    c = Counter(r["status"] for r in rows)
    checked = sum(c[s] for s in CHECKED)
    scored_slots = sum(c[s] for s in CHECKED | {"unreviewed", "uncertain"})
    out = {s: c[s] for s in STATUSES}
    out.update({
        "field_slots": len(rows),
        "checked": checked,
        "coverage_of_scored": f"{checked}/{scored_slots}" if scored_slots else "0/0",
        "coverage_pct": round(100 * checked / scored_slots, 1) if scored_slots else "",
        "accuracy_on_checked": round(c["correct"] / checked, 4) if checked else "",
        "partial_items_excluded_fields": sum(1 for r in rows if r["excluded_items"]
                                             and r["status"] != "excluded"),
    })
    return out


def aggregate(rows: list[dict], keys: list[str]) -> list[dict]:
    groups = defaultdict(list)
    for r in rows:
        groups[tuple(r[k] for k in keys)].append(r)
    return [{**dict(zip(keys, k)), **summarize(v)} for k, v in sorted(groups.items())]


def run_comparator(rows_by_run: dict, group: str, label: str, expected_override=None) -> dict:
    """compare.py --extraction-only per repetition on a one-response-per-document set."""
    results = {}
    reps = sorted({rep for (_, rep) in rows_by_run})
    for rep in reps:
        base = OUT / "comparator" / f"{label}_{group}_rep{rep}"
        if base.exists():
            shutil.rmtree(base)
        for folder in ("expected", "responses", "reviews", "reports"):
            (base / folder).mkdir(parents=True)
        queue = {r["document_id"]: r for r in read_csv(DATASET / "reports" / "review_queue.csv")}
        docs = sorted(d for (d, r) in rows_by_run if r == rep)
        for doc in docs:
            if expected_override and doc in expected_override:
                (base / "expected" / f"{doc}.json").write_text(
                    json.dumps(expected_override[doc], ensure_ascii=False, indent=2),
                    encoding="utf-8")
            else:
                shutil.copy2(DATASET / "expected" / f"{doc}.json", base / "expected")
            if (DATASET / "reviews" / f"{doc}.json").is_file():
                shutil.copy2(DATASET / "reviews" / f"{doc}.json", base / "reviews")
            shutil.copy2(DATASET / rows_by_run[(doc, rep)] / "response.json",
                         base / "responses" / f"{doc}.json")
        with (base / "reports" / "review_queue.csv").open("w", encoding="utf-8",
                                                           newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(next(iter(queue.values()))))
            writer.writeheader()
            writer.writerows(queue[d] for d in docs)
        out = base / "report"
        result = subprocess.run([sys.executable, str(PILOT / "compare.py"), "--dataset",
                                 str(base), "--output", str(out), "--extraction-only"],
                                capture_output=True, text=True, check=False)
        if result.returncode:
            raise RuntimeError(result.stderr)
        results[rep] = parse_report(out / "pilot_report.md")
        results[rep]["report"] = str((out / "pilot_report.md").relative_to(DATASET))
    return results


def parse_report(path: Path) -> dict:
    import re
    text = path.read_text(encoding="utf-8")
    section = text.split("## 2. Extraction")[1].split("## 3.")[0]
    main, lists = section.split("### List-item evaluation")
    get = lambda block, name: (m.group(1) if (m := re.search(
        rf"^- {re.escape(name)}: (\S+)", block, re.MULTILINE)) else "")
    out = {k: get(main, k) for k in ("Documents evaluated", "Reference fields",
                                     "Checked fields", "Evaluation coverage", "Correct",
                                     "Partial", "Missing", "Incorrect", "Extra", "Unreviewed",
                                     "Uncertain", "Precision", "Recall", "F1", "Error rate")}
    out["Documents evaluated"] = re.search(r"Documents evaluated: (\d+)", text).group(1)
    out.update({f"List {k}": get(lists, k) for k in ("TP", "FP", "FN", "Precision",
                                                       "Recall", "F1")})
    return out


# --------------------------------------------------------------------------- stability

def stability(rows: list[dict], attempts: list[dict]) -> list[dict]:
    """Compare repetitions per document and field.

    ``b1_stability_classification.json`` (prepared by review, optional) labels
    differing responses as wording_only or substantive.
    """
    path = OUT / "b1_stability_classification.json"
    labels = load(path) if path.is_file() else {}
    failed = defaultdict(list)
    for a in attempts:
        if a["status"] != "success" and a["role"].startswith(("main", "historical")):
            failed[a["document_id"]].append(f"rep {a['repetition']} attempt {a['attempt_no']}: "
                                            f"{a['status']} {a['extraction_error']} "
                                            f"({'retried' if not a['final_attempt'] else 'final'})")
    by = defaultdict(list)
    for r in rows:
        by[(r["group"], r["document_id"], r["field"])].append(r)
    out = []
    for (group, doc, field), rs in sorted(by.items()):
        rs.sort(key=lambda r: r["repetition"])
        raw = [r["actual"] for r in rs]
        norm = [key(normalize(field, json.loads(a))) for a in raw]
        statuses = [r["status"] for r in rs]
        if any(s == "no_response" for s in statuses):
            kind = "technical_failure"
        elif len(set(raw)) == 1:
            kind = "identical"
        elif len(set(norm)) == 1:
            kind = "whitespace_or_final_period_only"
        else:
            kind = "different_values"
        bad = {"missing", "incorrect", "extra", "partial"}
        n_bad = sum(s in bad for s in statuses)
        pattern = ("recurring_error" if n_bad == len(rs) else
                   "inconsistent_error" if n_bad else "")
        label = labels.get(f"{group}|{doc}|{field}", {})
        if kind == "different_values" and label:
            kind = label.get("classification", kind)
        if kind == "different_values":
            kind = "different_values_unclassified"
        out.append({"group": group, "document_id": doc, "field": field,
                    "repetitions": len(rs), "response_variation": kind,
                    "variation_note": label.get("note", ""),
                    "technical_failures": "; ".join(failed.get(doc, [])),
                    "distinct_responses": len(set(raw)),
                    "statuses": " | ".join(statuses),
                    "status_stable": len(set(statuses)) == 1,
                    "automatic_error_pattern": pattern,
                    "runs": " ".join(r["run_dir"] for r in rs)})
    return out


# --------------------------------------------------------------------------- semantic review

REVIEW_FIELDS = [
    # consolidated human decision table (same file as the review records)
    "group_id", "review_id", "document_id", "field", "scored_reference",
    "input_supported_reference", "actual_response", "relevant_source_evidence",
    "proposed_assessment", "proposal_reason", "repetitions",
    "human_decision", "human_review_status", "human_notes",
    "correct_facts", "missing_facts", "erroneous_facts", "neutral_additions",
    "reference_issue", "source_excerpt",
    "individual_review_required", "individual_review_reason", "group_rule",
    "initial_proposal", "initial_proposal_reason", "omitted_reference_items",
    "unmatched_response_items", "proposal_confidence", "proposed_error_category",
    "proposed_item_matches", "document_type", "experiment", "n_runs",
    "automatic_status", "approved_reference", "review_focus", "runs",
    "same_value_in_duplicate_batch_runs", "input_sha256"]
HUMAN_COLUMNS = ("human_decision", "human_review_status", "human_notes")
GROUP_FIELDS = ["group_id", "title", "principle", "existing_rule", "decision_rule", "rule_status",
                "default_proposal", "unique_cases", "affected_field_results",
                "cases_following_rule", "individual_cases", "representative_examples",
                "exceptions_individual_review", "human_group_decision", "human_notes"]


def review_table(fields: list[dict], dup_fields: list[dict]) -> list[dict]:
    """One row per unique (document, field, scored reference, normalized response).

    Proposals come from ``b1_review_proposals.json`` (prepared separately);
    nothing here approves anything: human_review_status is always ``pending``.
    """
    proposals_path = OUT / "b1_review_proposals.json"
    proposals = load(proposals_path) if proposals_path.is_file() else {}
    groups_path = OUT / "b1_review_groups.json"
    grouping = load(groups_path) if groups_path.is_file() else {"groups": {}, "cases": {}}
    finals_path = OUT / "b1_final_proposals.json"  # proposals under the adopted rules
    finals = load(finals_path)["cases"] if finals_path.is_file() else {}
    previous = {}
    if (OUT / "b1_semantic_review.csv").is_file():  # never overwrite human input
        previous = {r["review_id"]: r for r in read_csv(OUT / "b1_semantic_review.csv")}
    groups = defaultdict(list)
    def group_key(r):
        return (r["document_id"], r["field"], r["expected_scored"],
                key(normalize(r["field"], json.loads(r["actual"]))))
    for r in fields:
        if r["status"] in ("unreviewed", "uncertain"):
            groups[group_key(r)].append(r)
    dup_index = defaultdict(list)
    for r in dup_fields:
        dup_index[group_key(r)].append(r["run_dir"])
    rows = []
    registry_path = OUT / "b1_review_ids.json"  # stable IDs: human decisions stay attached
    registry = load(registry_path) if registry_path.is_file() else {}
    next_no = max((int(v.rsplit("-", 1)[1]) for v in registry.values()), default=0) + 1
    for gk, rs in sorted(groups.items()):
        doc, field = gk[0], gk[1]
        case_key = sha(json.dumps(list(gk), ensure_ascii=False))
        if case_key not in registry:
            registry[case_key] = f"B1R-{doc}-{field}-{next_no:03d}"
            next_no += 1
        ref = reference(doc)
        notes = ref.get("annotation_notes", {})
        scope = notes.get("extractor_input_scope", {})
        scope_txt = json.dumps({k: v for k, v in scope.items()
                                if field in json.dumps(v, ensure_ascii=False)
                                or k == "boundary"}, ensure_ascii=False) if scope else ""
        focus = []
        if scope and field in json.dumps(scope, ensure_ascii=False):
            focus.append("mixed scalar / input boundary")
        if field in notes.get("legal_procedure_variants_proposed", {}) or \
                (field == "legal_procedure" and "legal_procedure_variants_proposed" in notes):
            focus.append("approved legal_procedure variants")
        if "[REDACTED]" in gk[2] or "[REDACTED]" in rs[0]["actual"]:
            focus.append("redaction")
        if field == "consequences":
            focus.append("joined/split consequences")
        rid = registry[case_key]
        prop = proposals.get(rid, {})
        input_sha = load(DATASET / rs[0]["run_dir"] / "run.json")["input_text_sha256"]
        case = grouping["cases"].get(rid, {})
        final = finals.get(rid, {})
        gdef = grouping["groups"].get(case.get("group"), {})
        human = {c: previous.get(rid, {}).get(c, "") for c in HUMAN_COLUMNS}
        human["human_review_status"] = human["human_review_status"] or "pending"
        initial = prop.get("proposed_assessment", "")
        rows.append({
            "group_id": case.get("group", ""),
            "group_rule": gdef.get("decision_rule", ""),
            "individual_review_required": "yes" if case.get("individual_review") else "no",
            "individual_review_reason": case.get("individual_review", ""),
            "initial_proposal": initial,
            "initial_proposal_reason": prop.get("proposal_reason", ""),
            "omitted_reference_items": json.dumps(prop.get("unmatched_reference_items", ""))
            if "unmatched_reference_items" in prop else "",
            "unmatched_response_items": json.dumps(prop.get("unmatched_actual_items", ""))
            if "unmatched_actual_items" in prop else "",
            **human,
            "review_id": rid, "document_id": doc,
            "document_type": rs[0]["document_type"], "experiment": "B1",
            "repetitions": " ".join(sorted({r["repetition"] for r in rs})),
            "n_runs": len(rs), "field": field,
            "automatic_status": rs[0]["status"],
            "approved_reference": rs[0]["expected_full"],
            "scored_reference": rs[0]["expected_scored"],
            "input_supported_reference": final.get("input_supported_reference") or prop.get("input_supported_reference")
            or (scope_txt or rs[0]["expected_scored"]),
            "actual_response": rs[0]["actual"],
            "relevant_source_evidence": prop.get("relevant_source_evidence", ""),
            "review_focus": "; ".join(focus + prop.get("review_focus", [])),
            "proposed_assessment": final.get("final_assessment")
            or case.get("revised_assessment", initial),
            "proposal_reason": final.get("justification")
            or case.get("revised_reason", prop.get("proposal_reason", "")),
            **{k: "; ".join(final.get(k, [])) for k in
               ("correct_facts", "missing_facts", "erroneous_facts", "neutral_additions")},
            "reference_issue": final.get("reference_issue", ""),
            "source_excerpt": final.get("source_excerpt", ""),
            "proposal_confidence": prop.get("proposal_confidence", ""),
            "proposed_error_category": prop.get("error_category", ""),
            "proposed_item_matches": json.dumps({k: prop[k] for k in (
                "list_item_matches", "unmatched_reference_items", "unmatched_actual_items")
                if k in prop}) if field in ("consequences", "requested_documents") else "",
            "runs": " ".join(r["run_dir"] for r in rs),
            "same_value_in_duplicate_batch_runs": " ".join(dup_index.get(gk, [])),
            "input_sha256": input_sha[:12],
        })
    registry_path.write_text(json.dumps(registry, indent=1), encoding="utf-8")
    rows.sort(key=lambda r: (r["group_id"], r["review_id"]))
    return rows


def group_table(review_rows: list[dict]) -> list[dict]:
    """One row per decision group; human_group_decision is filled by a human."""
    groups_path = OUT / "b1_review_groups.json"
    if not groups_path.is_file():
        return []
    grouping = load(groups_path)
    previous = {}
    if (OUT / "b1_review_groups.csv").is_file():
        previous = {r["group_id"]: r for r in read_csv(OUT / "b1_review_groups.csv")}
    out = []
    for gid, g in sorted(grouping["groups"].items()):
        rs = [r for r in review_rows if r["group_id"] == gid]
        indiv = [r for r in rs if r["individual_review_required"] == "yes"]
        follow = [r for r in rs if r["individual_review_required"] == "no"]
        out.append({
            "group_id": gid, "title": g["title"], "principle": g["principle"],
            "existing_rule": g["existing_rule"], "decision_rule": g["decision_rule"],
            "rule_status": g.get("rule_status", "proposed"),
            "default_proposal": g["default"], "unique_cases": len(rs),
            "affected_field_results": sum(int(r["n_runs"]) for r in rs),
            "cases_following_rule": len(follow), "individual_cases": len(indiv),
            "representative_examples": " | ".join(
                f"{r['review_id']}: {r['actual_response'][:120]}" for r in follow[:2]),
            "exceptions_individual_review": " | ".join(
                f"{r['review_id']}: {r['individual_review_reason']}" for r in indiv),
            "human_group_decision": previous.get(gid, {}).get("human_group_decision", ""),
            "human_notes": previous.get(gid, {}).get("human_notes", ""),
        })
    return out


# --------------------------------------------------------------------------- leaflet diagnostic

def without_leaflet(doc: str, items: list[dict]) -> tuple[dict, list[str], dict]:
    """In-memory copy of the approved reference with leaflet content made optional.

    Leaflet-derived content is neither required nor penalised:
    - list items are removed from the reference copy (scoring_exclusions
      indexes remapped); response items exactly equal to a removed item are
      dropped from the response copy (returned as {field: [removed values]});
    - a scalar field that is wholly or partly leaflet-derived is not scored
      (not_evaluated); a leaflet-only deadline_text also removes
      deadline_detected and deadline_date from scoring.
    Nothing is written to ``expected/`` or to any run.
    """
    import copy
    ref = copy.deepcopy(reference(doc))
    data, excl = ref["extracted_data"], ref.setdefault("scoring_exclusions", {})
    excl.setdefault("not_evaluated", {})
    changes, removed = [], {}
    drops = defaultdict(set)  # all indexes refer to the unmodified reference
    for item in items:
        if isinstance(data.get(item.get("field")), list):
            drops[item["field"]] |= set(item.get("items") or [])
    for field, drop in drops.items():
        if drop:
            old = excl.get("extractor_only", {}).get(field)
            keep = [i for i in range(len(data[field])) if i not in drop]
            removed.setdefault(field, []).extend(data[field][i] for i in sorted(drop))
            data[field] = [data[field][i] for i in keep]
            if old and old.get("items") is not None:
                old["items"] = [keep.index(i) for i in old["items"] if i in keep]
            changes.append(f"{field}: leaflet items {sorted(drop)} removed")
    for item in items:
        field = item.get("field")
        if field in data and not isinstance(data[field], list):
            excl["not_evaluated"][field] = "diagnostic: leaflet-derived"
            changes.append(f"{field}: leaflet-derived ({'part' if item.get('scalar_part') else 'whole'}), not scored")
            if field == "deadline_text" and not item.get("scalar_part"):
                for dep in ("deadline_detected", "deadline_date"):
                    excl["not_evaluated"][dep] = "diagnostic: only deadline is leaflet-derived"
                changes.append("deadline_detected, deadline_date: not scored")
    return ref, changes, removed


def strip_leaflet_items(response: dict, removed: dict, matched: dict | None = None) -> dict:
    """Response copy without the response items that express removed leaflet facts.

    An item is dropped when it equals a removed reference item (exact after
    normalisation) or when a semantic review record pairs it with one
    (``matched``: {field: {response indexes}}).
    """
    from matching import same
    out = json.loads(json.dumps(response))
    data = out.get("extracted_data") or {}
    for field, values in removed.items():
        if isinstance(data.get(field), list):
            pairs = (matched or {}).get(field, set())
            data[field] = [a for j, a in enumerate(data[field])
                           if j not in pairs and not any(same(field, v, a) for v in values)]
    return out


def review_item_pairs(doc: str, field: str, actual: list) -> tuple[list, str]:
    """(scored reference index, response index) pairs from review records.

    A bound human review (``reviews/<doc>.json`` ``matches`` for exactly this
    response) takes precedence; otherwise the pending proposal of the review
    case is used and the result is labelled provisional.
    """
    review = field_review(doc).get(field, {})
    ref = reference(doc)
    scored, _ = apply_exclusions(ref)
    if review and key(review.get("reviewed_actual_value")) == key(actual) and \
            key(review.get("reviewed_expected_value")) == key(scored.get(field)):
        return [tuple(p) for p in review.get("matches", [])], "human_review"
    ids = OUT / "b1_review_ids.json"
    proposals = OUT / "b1_review_proposals.json"
    if not (ids.is_file() and proposals.is_file()):
        return [], "none"
    case_key = sha(json.dumps([doc, field, json.dumps(scored.get(field), ensure_ascii=False),
                               key(normalize(field, actual))], ensure_ascii=False))
    rid = load(ids).get(case_key)
    finals = OUT / "b1_final_proposals.json"
    final = load(finals)["cases"].get(rid, {}) if rid and finals.is_file() else {}
    prop = final if "list_item_matches" in final else (load(proposals).get(rid, {}) if rid else {})
    return [tuple(p) for p in prop.get("list_item_matches", [])], \
        "provisional_proposal" if rid else "none"


def leaflet_diagnostic(analysis: list[dict], group_of, scope: str) -> None:
    """Diagnostic only: approved references stay the primary target.

    scope ``consequences``: only leaflet consequences (the field the production
    prompt's leaflet instruction covers); ``all``: every leaflet-derived value.
    """
    path = OUT / "b1_leaflet_items.json"
    if not path.is_file():
        return
    leaflet = {doc: [i for i in items if i.get("kind") == "leaflet" and i.get("field") != "*"
                     and (scope == "all" or i.get("field") == "consequences")]
               for doc, items in load(path).items()}
    tag = f"b1_leaflet_{scope}"
    overrides, removed, changes = {}, {}, []
    for doc, items in sorted(leaflet.items()):
        if items:
            overrides[doc], ch, removed[doc] = without_leaflet(doc, items)
            changes += [{"document_id": doc, "change": c} for c in ch]
    write_csv(OUT / f"{tag}_changes.csv", changes, ["document_id", "change"])
    diag = OUT / f"{tag}_responses"
    if diag.exists():
        shutil.rmtree(diag)
    rows, runs_by_group, match_log = [], defaultdict(dict), []
    for a in analysis:
        run = a["run_dir"]
        if removed.get(a["document_id"]):
            target = diag / Path(run).name
            target.mkdir(parents=True)
            response = load(DATASET / run / "response.json")
            matched = {}
            for field, values in removed[a["document_id"]].items():
                actual = (response.get("extracted_data") or {}).get(field)
                if not isinstance(actual, list):
                    continue
                full = reference(a["document_id"])["extracted_data"][field]
                drop_full = {full.index(v) for v in values}
                excl = (reference(a["document_id"]).get("scoring_exclusions", {})
                        .get("extractor_only", {}).get(field, {}).get("items") or [])
                scored_to_full = [i for i in range(len(full)) if i not in set(excl)]
                pairs, source = review_item_pairs(a["document_id"], field, actual)
                matched[field] = {j for i, j in pairs
                                  if i < len(scored_to_full) and scored_to_full[i] in drop_full}
                match_log.append({"run_dir": a["run_dir"], "document_id": a["document_id"],
                                  "field": field, "match_source": source,
                                  "response_items_dropped": sorted(matched[field])})
            stripped = strip_leaflet_items(response, removed[a["document_id"]], matched)
            (target / "response.json").write_text(
                json.dumps(stripped, ensure_ascii=False, indent=2), encoding="utf-8")
            run = str(target.relative_to(DATASET))
        rows += field_rows({**a, "run_dir": run}, group_of(a), overrides.get(a["document_id"]))
        runs_by_group[group_of(a)][(a["document_id"], a["repetition"])] = run
    write_csv(OUT / f"{tag}_field_results.csv", rows)
    write_csv(OUT / f"{tag}_item_matching.csv", match_log,
              ["run_dir", "document_id", "field", "match_source", "response_items_dropped"])
    for name, keys in (("by_group", ["group"]), ("by_field", ["group", "field"]),
                       ("by_document", ["group", "document_id"])):
        write_csv(OUT / f"{tag}_metrics_{name}.csv", aggregate(rows, keys))
    comparator = {g: run_comparator(r, g, tag, overrides)
                  for g, r in sorted(runs_by_group.items())}
    write_csv(OUT / f"{tag}_comparator_by_repetition.csv",
              [{"group": g, "repetition": rep, **res}
               for g, reps in comparator.items() for rep, res in reps.items()])


# --------------------------------------------------------------------------- main

def main() -> int:
    for key_ in ("b1.main_batches", "b1.historical_batch", "b1.expected_fingerprint"):
        hp.require(key_)
    OUT.mkdir(parents=True, exist_ok=True)
    rx, extractor = production_prepare()
    batches, attempts = inventory(rx, extractor)
    write_csv(OUT / "b1_batches.csv", batches)
    write_csv(OUT / "b1_attempts.csv", attempts)

    analysis = [a for a in attempts if a["final_attempt"]
                and a["batch_id"] in (*MAIN.values(), HISTORICAL)]
    group_of = lambda a: ("unsupported" if a["batch_id"] == MAIN["unsupported"]
                          else "supported")
    fields, dup_fields = [], []
    for a in analysis:
        fields += field_rows(a, group_of(a))
    for a in attempts:
        if a["final_attempt"] and a["role"] == "duplicate":
            dup_fields += field_rows(a, "unsupported" if a["document_type"] == "unsupported"
                                     else "supported")
    write_csv(OUT / "b1_field_results.csv", fields)
    write_csv(OUT / "b1_field_results_duplicate_batches.csv", dup_fields)

    tables = {
        "by_group": aggregate(fields, ["group"]),
        "by_repetition": aggregate(fields, ["group", "repetition"]),
        "by_document": aggregate(fields, ["group", "document_id", "document_type"]),
        "by_type": aggregate(fields, ["group", "document_type"]),
        "by_field": aggregate(fields, ["group", "field"]),
        "duplicate_batches_by_group": aggregate(dup_fields, ["group"]),
    }
    for name, rows in tables.items():
        write_csv(OUT / f"b1_metrics_{name}.csv", rows)

    comparator = {}
    for group in ("supported", "unsupported"):
        runs = {(a["document_id"], a["repetition"]): a["run_dir"]
                for a in analysis if group_of(a) == group}
        comparator[group] = run_comparator(runs, group, "primary")
    write_csv(OUT / "b1_comparator_by_repetition.csv",
              [{"group": g, "repetition": rep, **res}
               for g, reps in comparator.items() for rep, res in reps.items()])

    stab = stability(fields, attempts)
    write_csv(OUT / "b1_stability.csv", stab)
    review_rows = review_table(fields, dup_fields)
    write_csv(OUT / "b1_semantic_review.csv", review_rows, REVIEW_FIELDS)
    write_csv(OUT / "b1_review_groups.csv", group_table(review_rows), GROUP_FIELDS)
    for scope in ("consequences", "all"):
        leaflet_diagnostic(analysis, group_of, scope)
    (OUT / "b1_summary.json").write_text(json.dumps({
        "analysis_runs": len(analysis),
        "attempts_total": len([a for a in attempts if a["batch_id"]
                               in (*MAIN.values(), HISTORICAL)]),
        "tables": {k: v for k, v in tables.items() if k in ("by_group",)},
        "stability": Counter((s["group"], s["response_variation"]) for s in stab).most_common()
        .__repr__(),
    }, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"analysis runs: {len(analysis)}; field rows: {len(fields)}; "
          f"duplicate-batch field rows: {len(dup_fields)}")
    for row in tables["by_group"]:
        print(row)
    return 0


if __name__ == "__main__":
    sys.exit(main())
