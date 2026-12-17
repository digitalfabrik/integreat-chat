"""Extraction evaluation: records from saved runs and metrics (#518, stage S3).

No model requests: reads ``run.json``/``response.json`` run folders, the
dataset description (fields, matching kinds, references, exclusions, value
reviews) and optional semantic decisions (``eval_assessments``).

Record unit: one (document, repetition, field) slot. Field matching reuses
``matching.compare_field`` with kinds from ``dataset.json``. Matcher statuses
``unreviewed``/``uncertain`` (semantic decision needed) become an approved
outcome only through a compatible approved assessment; otherwise the outcome
stays ``None`` (pending proposal or unresolved).

Metric definitions and denominators: see ``metrics`` and
``evaluation/pilot/METRICS.md``.
"""

from __future__ import annotations

import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

import dataset_spec
import eval_assessments as ea
import eval_results as er
import eval_stats as st
import eval_store as es
import matching

DEFINITIVE = ("correct", "partial", "missing", "incorrect", "extra")
RUN_CONFIG_KEYS = ("experiment", "model", "prompt_template_sha256", "schema_sha256",
                   "production_diff_sha256", "commit", "max_chars", "document_type_source")
# Recorded by the generic runners (S6); included only when present, so the
# configuration of historical runs (and their run IDs) is unchanged.
RUN_CONFIG_OPTIONAL = ("input_variant", "execution_mode")
# Final, non-technical statuses of the generic runners (S6).
CONTENT_STATUSES = ("invalid_output", "not_processed")


# --------------------------------------------------------------------------
# Run selection
# --------------------------------------------------------------------------

def select_runs(dataset: dataset_spec.Dataset, batch_ids: list[str],
                experiment: str | None = None, batches_dir: Path | None = None) -> list[dict]:
    """Slots of the given extractor batches (``runs/batches/<id>/status.csv``).

    Per (document, repetition) the last successful attempt is used; an earlier
    batch in ``batch_ids`` takes precedence over a later one. A slot without a
    success keeps its last failed attempt (technical failure). Attempt counts
    are kept for the technical failure rate.
    """
    batches_dir = batches_dir or dataset.root / "runs" / "batches"
    slots: dict[tuple, dict] = {}
    for batch in batch_ids:
        with (batches_dir / batch / "status.csv").open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        experiments = {r["experiment"] for r in rows}
        if experiment is None and len(experiments) > 1:
            raise ValueError(f"{batch}: several experiments {sorted(experiments)}; choose one")
        mine: dict[tuple, dict] = {}
        for r in rows:
            if experiment is not None and r["experiment"] != experiment:
                continue
            k = (r["document_id"], int(r["repetition"]))
            slot = mine.setdefault(k, {"document_id": k[0], "repetition": k[1],
                                       "batch_id": batch, "run_dir": None, "attempts": 0,
                                       "failed_attempts": 0, "status": None, "error": None})
            slot["attempts"] += 1
            if r["status"] == "success":
                slot.update(run_dir=r["run_dir"], status="success", error=None)
            elif r["status"] in CONTENT_STATUSES:
                if slot["status"] != "success":
                    slot.update(run_dir=r["run_dir"] or None, status=r["status"],
                                error=r.get("error") or r["status"])
            else:
                slot["failed_attempts"] += 1
                if slot["status"] != "success":
                    slot.update(run_dir=r["run_dir"] or None, status=r["status"],
                                error=r.get("error") or r["status"])
        for k, slot in mine.items():
            if k not in slots or (slots[k]["status"] != "success" and slot["status"] == "success"):
                slots[k] = slot
    return [slots[k] for k in sorted(slots)]


# --------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------

def _load(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def scored_reference(reference: dict, scope: str) -> tuple[dict, dict]:
    """Split a reference into scored fields and exclusions.

    Returns ({field: scored value}, {field: {"eligibility", "reason", "items"}}).
    ``not_evaluated`` -> ``unannotated`` (never scored, never a correct
    absence). ``extractor_only`` applies when ``scope == "extraction_only"``
    (the effective extractor input): a whole field -> ``excluded``; listed
    item indexes are removed from the scored list.
    """
    if scope not in ("extraction_only", "full_document"):
        raise ValueError(f"unknown scope {scope!r}")
    rules = reference.get("scoring_exclusions", {})
    scored = dict(reference["extracted_data"])
    info: dict[str, dict] = {}
    for field, reason in rules.get("not_evaluated", {}).items():
        if field in scored:
            del scored[field]
            info[field] = {"eligibility": "unannotated", "reason": reason, "items": None}
    if scope == "extraction_only":
        for field, rule in rules.get("extractor_only", {}).items():
            if field not in scored:
                continue
            items = rule.get("items")
            if items is None:
                del scored[field]
                info[field] = {"eligibility": "excluded", "reason": rule.get("reason", ""),
                               "items": None}
            else:
                drop = set(items)
                scored[field] = [v for i, v in enumerate(scored[field]) if i not in drop]
                info[field] = {"eligibility": "eligible", "reason": rule.get("reason", ""),
                               "items": sorted(drop)}
    return scored, info


def value_reviews(dataset: dataset_spec.Dataset, doc_id: str) -> dict:
    folder = dataset.path("value_reviews")
    if not folder:
        return {}
    review = _load(folder / f"{doc_id}.json") or {}
    return review.get("extraction", {}) if review.get("review_status") == "verified" else {}


EMPTY_OUTPUT_ERROR = "extracted_data missing, empty or not an object"


def build_records(dataset: dataset_spec.Dataset, slots: list[dict], *,
                  scope: str = "extraction_only", cohort: str | None = None,
                  approved: dict | None = None, proposals: dict | None = None,
                  compatible=ea.always_compatible, resolver=None,
                  assessment_rules: str | None = None, reviews_for=None,
                  value_review_gate=None) -> list[dict]:
    """One record per (slot, declared field).

    Semantic slots are resolved by ``resolver(record)`` (e.g.
    ``eval_store.StoreResolver``); without one, the ``approved``/``proposals``
    dictionaries of ``eval_assessments`` are used. ``reviews_for(doc_id)``
    returns bound value reviews (default: the dataset's ``value_reviews``
    folder). ``value_review_gate(record)`` (e.g. ``eval_store.ValueReviewGate``)
    replaces ``reviews_for``: it returns the value review of one slot only
    after the structured compatibility check and records its decision.
    ``assessment_rules`` names the semantic rule set; it is part of the rules
    fingerprint that stored assessments must match.
    """
    kinds = matching.kinds_for(dataset.fields)
    resolver = resolver or ea.dict_resolver(approved or {}, proposals or {}, compatible)
    reviews_for = reviews_for or (lambda doc: value_reviews(dataset, doc))
    eligible, skipped = dataset.eligibility("extractor", cohort)
    skip_reason = {s["document_id"]: s["reason"] for s in skipped}
    cohort_excl = dataset.cohort_exclusions(cohort, "extractor")
    approved, proposals = approved or {}, proposals or {}
    records = []
    for slot in slots:
        doc_id = slot["document_id"]
        run_dir = dataset.root / slot["run_dir"] if slot["run_dir"] else None
        run = (_load(run_dir / "run.json") or {}) if run_dir else {}
        response = _load(run_dir / "response.json") if run_dir else None
        data = response.get("extracted_data") if isinstance(response, dict) else None
        if slot["status"] == "invalid_output":
            execution, error = "invalid_output", slot["error"]
        elif slot["status"] == "not_processed":
            execution, error = "not_run", f"not processed by production: {slot['error']}"
        elif slot["status"] != "success" or \
                run.get("extraction_status", "success") != "success":
            execution, error = "technical_failure", slot["error"] or run.get("extraction_error")
        elif not isinstance(data, dict) or not data:
            execution, error = "invalid_output", EMPTY_OUTPUT_ERROR
        else:
            execution, error = "success", None
        doc = dataset.documents.get(doc_id)
        reference = doc.reference if doc else None
        if doc_id in eligible:
            scored, info = scored_reference(reference, scope)
            doc_elig, doc_reason = "eligible", None
        else:
            scored, info = {}, {}
            doc_elig = ("unresolved_reference" if dataset.classification_reference(doc_id)
                        .get("status") == "unresolved" else
                        "not_in_cohort" if doc_id in cohort_excl else "no_reference")
            doc_reason = skip_reason.get(doc_id, "document not in the dataset")
        reviews = (reviews_for(doc_id) if doc_id in eligible and value_review_gate is None
                   else {})
        context = {"input_path": run.get("input_text_path"),
                   "input_sha256": run.get("input_text_sha256"),
                   "truncated": run.get("truncated")}
        common = {
            "batch_id": slot["batch_id"], "attempts": slot["attempts"],
            "failed_attempts": slot["failed_attempts"],
            "truncated": run.get("truncated"),
            "run_configuration": {**{k: run.get(k) for k in RUN_CONFIG_KEYS},
                                  **{k: run[k] for k in RUN_CONFIG_OPTIONAL if k in run}},
        }
        for field in dataset.fields:
            elig, reason = doc_elig, doc_reason
            fi = info.get(field)
            if fi and fi["eligibility"] != "eligible":
                elig, reason = fi["eligibility"], fi["reason"]
            expected_full = (reference or {}).get("extracted_data", {}).get(field)
            actual = data.get(field, matching.ABSENT) if execution == "success" else None
            absent = actual is matching.ABSENT
            rec_values = {
                "expected": expected_full,
                "actual": None if absent else actual,
                "expected_normalized": (matching.normalize(field, scored[field], kinds)
                                        if field in scored and elig == "eligible" else None),
                "actual_normalized": (None if absent or execution != "success"
                                      else matching.normalize(field, actual, kinds)),
                "execution_status": execution, "eligibility": elig,
                "exclusion_reason": reason, "error": error,
                "outcome_basis": "not_scored",
                "input_ref": {"path": run.get("input_text_path"),
                              "sha256": run.get("input_text_sha256"),
                              **({"input_variant": run["input_variant"]}
                                 if "input_variant" in run else {})},
                "result_ref": {"run_dir": slot["run_dir"], "response": "response.json",
                               "raw_response": "raw_response.json"},
                "details": {**common, "actual_absent": absent,
                            "excluded_items": fi["items"] if fi else None,
                            "field_type": dataset.fields[field]["type"],
                            "matching": dataset.fields[field]["matching"]},
            }
            rec = er.record("extraction", doc_id, slot["repetition"], {"field": field},
                            **rec_values)
            if elig == "eligible" and execution == "success":
                rules = es.rules_spec(dataset.fields[field], scope, assessment_rules)
                rec["details"]["binding"] = {
                    "reference_fingerprint": er.fingerprint(rec["expected_normalized"]),
                    "actual_fingerprint": (None if absent
                                           else er.fingerprint(rec["actual_normalized"])),
                    "rules": rules, "rules_fingerprint": er.fingerprint(rules),
                    "context": context}
                review = (value_review_gate(rec) if value_review_gate is not None
                          else reviews.get(field, {}))
                _score(rec, field, scored[field], actual, review, kinds, resolver)
            records.append(rec)
    return records


def _score(rec: dict, field: str, expected: object, actual: object, review: dict,
           kinds: matching.Kinds, resolver) -> None:
    status = matching.compare_field(field, expected, actual, review, kinds)
    rec["details"]["matcher_status"] = status
    if rec["details"]["field_type"] == "list" and (isinstance(actual, list)
                                                   or matching.empty(actual)):
        # One-to-one item matching with the same bound review as the matcher.
        rec["details"]["list_counts"] = matching.list_scores(
            field, expected, [] if matching.empty(actual) else actual, review, kinds)
    if status in DEFINITIVE:
        plain = matching.compare_field(field, expected, actual, None, kinds)
        reviewed = bool(review) and matching.bound_review(expected, review) and plain != status
        rec.update(automatic_outcome=status, outcome=status,
                   outcome_basis="value_review" if reviewed else "automatic")
        return
    vk = ea.value_key(rec["document_id"], field, actual, kinds)
    rec["details"]["value_key"] = list(vk)
    rec.update(outcome=None, outcome_basis="unresolved", assessment=er.no_assessment())
    resolver(rec)


def needs_assessment(rec: dict) -> bool:
    return (rec["eligibility"] == "eligible" and rec["execution_status"] == "success"
            and rec["details"].get("matcher_status") in ("unreviewed", "uncertain"))


def resolve(records: list[dict], resolver) -> list[dict]:
    """Re-resolve the semantic slots of saved records (no model requests).

    Deterministic outcomes are kept; every slot that needs a semantic decision
    is reset and resolved again, e.g. after new approvals in the store.
    """
    out = []
    for rec in records:
        rec = json.loads(json.dumps(rec))
        if needs_assessment(rec):
            rec["details"].pop("assessment_resolution", None)
            rec["details"].pop("approved_assessment_not_reused", None)
            rec.update(outcome=None, outcome_basis="unresolved", assessment=er.no_assessment())
            resolver(rec)
        out.append(rec)
    return out


def configuration(slots: list[dict], records: list[dict], scope: str, cohort: str | None,
                  assessment_sources: list[str]) -> dict:
    runs = sorted({er.canonical(r["details"]["run_configuration"]) for r in records})
    return {"evaluator": "eval_extraction", "format_version": er.FORMAT_VERSION,
            "scope": scope, "cohort": cohort, "assessment_sources": assessment_sources,
            "batches": sorted({s["batch_id"] for s in slots}),
            "run_configurations": [json.loads(r) for r in runs]}


# --------------------------------------------------------------------------
# Metrics
# --------------------------------------------------------------------------

def provisional(records: list[dict]) -> list[dict]:
    """Copies in which pending proposals stand in for the outcome.

    For clearly labelled *provisional* figures only; never written back.
    """
    out = []
    for rec in records:
        if rec["assessment"]["status"] == "pending" and rec["outcome"] is None:
            rec = {**rec, "outcome": rec["assessment"]["proposed_outcome"],
                   "outcome_basis": "pending_assessment"}
        out.append(rec)
    return out


def value_counts(rec: dict) -> dict | None:
    """Strict value-level TP/FP/FN of one resolved record, ``None`` if undeterminable.

    Scalar (incl. boolean ``false``): correct -> TP 1; a wrong or partial value
    -> FP 1 (if a value was returned) + FN 1 (if one was expected); missing ->
    FN 1; extra -> FP 1; correct absence -> nothing. Lists: one-to-one item
    matching (``matching.list_scores``) when the outcome is deterministic; a
    semantically assessed list has no item-level decision -> ``None``.
    """
    exp, act = rec["expected_normalized"], rec["actual_normalized"]
    out = rec["outcome"]
    if rec["details"]["field_type"] == "list" and (isinstance(exp, list) and exp
                                                   or isinstance(act, list) and act):
        if rec["outcome_basis"] not in ("automatic", "value_review"):
            return None
        if not isinstance(act, list) and not matching.empty(act):
            return {"tp": 0, "fp": 1, "fn": len(exp)}
        counts = rec["details"]["list_counts"]
        if out == "correct" and (counts["fp"] or counts["fn"]):
            return None  # correct through an approved alternative wording
        return counts
    has_exp, has_act = not matching.empty(exp), not matching.empty(act)
    if out == "correct":
        return {"tp": int(has_exp), "fp": 0, "fn": 0}
    return {"tp": 0, "fp": int(has_act), "fn": int(has_exp)}


def _counts(records: list[dict]) -> dict:
    scorable = [r for r in records if r["eligibility"] == "eligible"]
    executed = [r for r in scorable if r["execution_status"] == "success"]
    resolved = [r for r in executed if r["outcome"] is not None]
    unresolved = [r for r in executed if r["outcome"] is None]
    c = Counter(r["outcome"] for r in resolved)
    s, x, res, u = len(scorable), len(executed), len(resolved), len(unresolved)
    status = Counter(r["execution_status"] for r in scorable)
    tech = status["technical_failure"]
    return {
        "scorable_slots": s, "executed_slots": x,
        # S - X split by cause: only technical failures are technical.
        "not_executed_slots": s - x,
        "technical_failure_slots": tech,
        "invalid_output_slots": status["invalid_output"],
        "not_run_slots": status["not_run"],
        "resolved_slots": res, "unresolved_slots": u,
        "pending_slots": sum(r["assessment"]["status"] == "pending" for r in unresolved),
        "unresolved_without_proposal": sum(r["assessment"]["status"] != "pending"
                                           for r in unresolved),
        **{o: c[o] for o in DEFINITIVE},
        "strict_accuracy": st.ratio(c["correct"], res),
        "strict_error_rate": st.ratio(res - c["correct"], res),
        "lower_bound": st.ratio(c["correct"], s),
        "upper_bound": st.ratio(c["correct"] + u, s),
        "partial_inclusive_accuracy": st.ratio(c["correct"] + c["partial"], res),
        "coverage_executed": st.ratio(x, s),
        "coverage_resolved": st.ratio(res, s),
        "technical_failure_rate": st.ratio(tech, s),
        "invalid_output_rate": st.ratio(status["invalid_output"], s),
        "not_run_rate": st.ratio(status["not_run"], s),
    }


def is_end_to_end(record: dict) -> bool:
    return (record.get("details", {}).get("run_configuration") or {}).get(
        "execution_mode") == "end_to_end"


def end_to_end_counts(records: list[dict]) -> dict:
    """End-to-end extraction view (approved policy, METRICS.md section 8).

    A document attempt the production pipeline did not turn into usable
    extracted data (technical failure, not run by production, invalid or
    empty output) scores every eligible field as ``missing``. These slots are
    counted wrong in a separate end-to-end denominator ``E`` = all eligible
    slots of the planned attempts; the component figures (``overall``) are
    unchanged and never mix with this view. Pending semantic slots stay
    unresolved (they widen the bounds).
    """
    scorable = [r for r in records if r["eligibility"] == "eligible"]
    failed = [r for r in scorable if r["execution_status"] != "success"]
    executed = [r for r in scorable if r["execution_status"] == "success"]
    resolved = [r for r in executed if r["outcome"] is not None]
    unresolved = len(executed) - len(resolved)
    c = Counter(r["outcome"] for r in resolved)
    e, scored = len(scorable), len(resolved) + len(failed)
    missing = c["missing"] + len(failed)
    return {
        "policy": "failed document attempt: every eligible field scored missing",
        "end_to_end_slots": e, "scored_slots": scored, "unresolved_slots": unresolved,
        "failure_missing_slots": len(failed),
        "failure_missing_by_status": dict(sorted(
            Counter(r["execution_status"] for r in failed).items())),
        "failure_missing_reference_present": sum(
            not matching.empty(r["expected_normalized"]) for r in failed),
        "failure_missing_reference_absent": sum(
            matching.empty(r["expected_normalized"]) for r in failed),
        **{o: c[o] for o in DEFINITIVE}, "missing": missing,
        "accuracy": st.ratio(c["correct"], scored),
        "error_rate": st.ratio(scored - c["correct"], scored),
        "lower_bound": st.ratio(c["correct"], e),
        "upper_bound": st.ratio(c["correct"] + unresolved, e),
        "coverage_scored": st.ratio(scored, e),
    }


def _absence(records: list[dict]) -> dict:
    resolved = [r for r in records if r["eligibility"] == "eligible"
                and r["execution_status"] == "success" and r["outcome"] is not None]
    pending = [r for r in records if r["eligibility"] == "eligible"
               and r["execution_status"] == "success" and r["outcome"] is None]
    absent = [r for r in resolved if matching.empty(r["expected_normalized"])]
    present = [r for r in resolved if not matching.empty(r["expected_normalized"])]
    ca = sum(r["outcome"] == "correct" for r in absent)
    cp = sum(r["outcome"] == "correct" for r in present)
    return {
        "absent_reference_slots": len(absent), "correct_absences": ca,
        "absence_accuracy": st.ratio(ca, len(absent)),
        "extra_on_absent_reference": sum(r["outcome"] == "extra" for r in absent),
        "present_reference_slots": len(present), "present_correct": cp,
        "present_accuracy": st.ratio(cp, len(present)),
        "present_reference_unresolved": sum(not matching.empty(r["expected_normalized"])
                                            for r in pending),
        "absent_reference_unresolved": sum(matching.empty(r["expected_normalized"])
                                           for r in pending),
    }


def _field_prf(resolved: list[dict]) -> dict:
    """Field-level P/R/F1 (Document AI style), unit = field slot.

    TP: correct with a non-empty reference; FP: incorrect/extra/partial with a
    non-empty response; FN: incorrect/missing/partial with a non-empty
    reference. Boolean ``false`` is a value (counts as TP when correct).
    """
    tp = sum(r["outcome"] == "correct" and not matching.empty(r["expected_normalized"])
             for r in resolved)
    fp = sum(r["outcome"] in ("incorrect", "extra", "partial")
             and not matching.empty(r["actual_normalized"]) for r in resolved)
    fn = sum(r["outcome"] in ("incorrect", "missing", "partial")
             and not matching.empty(r["expected_normalized"]) for r in resolved)
    return st.prf(tp, fp, fn)


def _value_prf(resolved: list[dict]) -> dict:
    tp = fp = fn = covered = 0
    for r in resolved:
        v = value_counts(r)
        if v is None:
            continue
        covered += 1
        tp, fp, fn = tp + v["tp"], fp + v["fp"], fn + v["fn"]
    return {**st.prf(tp, fp, fn), "slots_counted": covered,
            "slots_not_determinable": len(resolved) - covered,
            "coverage": st.ratio(covered, len(resolved))}


def _boolean(resolved: list[dict]) -> dict:
    """Per boolean field: confusion with ``true`` as the positive class."""
    out = {}
    for field in sorted({r["unit"]["field"] for r in resolved
                         if r["details"]["field_type"] == "boolean"}):
        c = Counter()
        for r in resolved:
            if r["unit"]["field"] != field:
                continue
            e, a = r["expected_normalized"], r["actual_normalized"]
            if type(a) is not bool:
                c["invalid_or_missing"] += 1
                c["fn"] += int(e is True)
                continue
            c[{(True, True): "tp", (False, True): "fp",
               (True, False): "fn", (False, False): "tn"}[e, a]] += 1
        out[field] = {**{k: c[k] for k in ("tp", "fp", "fn", "tn", "invalid_or_missing")},
                      **{k: v for k, v in st.prf(c["tp"], c["fp"], c["fn"]).items()
                         if k in ("precision", "recall", "f1")},
                      "specificity": st.ratio(c["tn"], c["tn"] + c["fp"])}
    return out


def _stability(records: list[dict]) -> dict:
    pairs: dict[tuple, list[dict]] = defaultdict(list)
    for r in records:
        if r["eligibility"] == "eligible":
            pairs[(r["document_id"], r["unit"]["field"])].append(r)
    full = {k: v for k, v in pairs.items()
            if len(v) > 1 and all(r["execution_status"] == "success" for r in v)}
    value_stable = sum(len({er.canonical(r["actual_normalized"]) for r in v}) == 1
                       for v in full.values())
    decided = {k: v for k, v in full.items() if all(r["outcome"] is not None for r in v)}
    outcome_stable = sum(len({r["outcome"] for r in v}) == 1 for v in decided.values())
    all_correct = sum(all(r["outcome"] == "correct" for r in v) for v in decided.values())
    return {"document_field_pairs": len(pairs),
            "pairs_all_repetitions_executed": len(full),
            "value_stable_pairs": value_stable,
            "value_stability": st.ratio(value_stable, len(full)),
            "pairs_all_repetitions_resolved": len(decided),
            "outcome_stable_pairs": outcome_stable,
            "outcome_stability": st.ratio(outcome_stable, len(decided)),
            "pairs_correct_in_all_repetitions": all_correct}


def assessment_coverage(records: list[dict]) -> dict:
    """Semantic slots (matcher needs a decision) and how they were resolved."""
    sem = [r for r in records if needs_assessment(r)]
    verdicts = Counter((r["details"].get("assessment_resolution") or {}).get("verdict",
                                                                            "not_recorded")
                       for r in sem)
    approved = sum(r["outcome_basis"] == "approved_assessment" for r in sem)
    kinds = Counter((r["assessment"].get("provenance") or {}).get("decision_kind", "unknown")
                    for r in sem if r["outcome_basis"] == "approved_assessment")
    return {"semantic_slots": len(sem), "approved": approved,
            "coverage": st.ratio(approved, len(sem)),
            "pending": sum(r["outcome_basis"] == "pending_assessment" for r in sem),
            "unresolved": sum(r["outcome_basis"] == "unresolved" for r in sem),
            "resolution": dict(verdicts),
            "approved_by_decision_kind": dict(kinds),
            "conflicts": sum(v for k, v in verdicts.items() if "conflict" in k),
            "distinct_values": len({er.canonical(r["details"].get("value_key")) for r in sem})}


def document_results(records: list[dict]) -> list[dict]:
    """Per document (all repetitions): input for paired comparisons (S5)."""
    rows = []
    for doc_id, recs in st.by_document(records).items():
        rows.append({"document_id": doc_id,
                     "repetitions": len({r["repetition"] for r in recs}),
                     **_counts(recs)})
    return rows


def metrics(records: list[dict]) -> dict:
    """All extraction metrics for one result set (see METRICS.md).

    Sets (field slots): S = eligible; X = S with a usable response; R = X with
    an outcome; U = X without an outcome (pending or unresolved).
    """
    scorable = [r for r in records if r["eligibility"] == "eligible"]
    resolved = [r for r in scorable if r["execution_status"] == "success"
                and r["outcome"] is not None]
    reps = st.by_repetition(scorable)
    return {
        "units": {
            "planned_slots": len(records),
            "eligibility": dict(Counter(r["eligibility"] for r in records)),
            "documents": len({r["document_id"] for r in scorable}),
            "document_field_pairs": len({(r["document_id"], r["unit"]["field"])
                                         for r in scorable}),
            "repetitions": sorted(reps, key=lambda x: (x is None, x or 0)),
            "outcome_basis": dict(Counter(r["outcome_basis"] for r in scorable)),
        },
        "overall": _counts(records),
        "absence": _absence(records),
        "field_level": _field_prf(resolved),
        "value_level": _value_prf(resolved),
        "boolean_fields": _boolean(resolved),
        "fact_level": {"available": False,
                       "reason": "no approved fact-level annotations in this result set"},
        "per_field": {f: _counts([r for r in records if r["unit"]["field"] == f])
                      for f in sorted({r["unit"]["field"] for r in records})},
        "per_repetition": {str(k): _counts(v) for k, v in reps.items()},
        **({"end_to_end": end_to_end_counts(records)}
           if any(is_end_to_end(r) for r in records) else {}),
        "stability": _stability(records),
        "assessments": assessment_coverage(records),
        "uncertainty": {
            "strict_accuracy": st.cluster_bootstrap(
                resolved, lambda rs: sum(r["outcome"] == "correct" for r in rs), len),
            "lower_bound": st.cluster_bootstrap(
                scorable, lambda rs: sum(r["outcome"] == "correct" for r in rs), len),
        },
    }
