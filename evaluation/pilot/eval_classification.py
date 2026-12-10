"""Classification evaluation: records from saved batches and metrics (#518, S3).

No model requests. Reads ``runs/classifier_batches/<batch>/`` (plan and
attempt results written by ``run_classifier_batch.py``); slot construction,
per-label counts, macro averages, confusion matrix and document stability
reuse ``classifier_baseline_analysis``.

Record unit: one (document, repetition) slot. ``actual`` is the model's own
label (*raw* view); the production label after its fallback is kept in
``details.effective_label`` (*effective* view). An invalid output is the
pseudo-label ``<invalid_output>``: it is scored (always incorrect) but is
not a label of its own.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import classifier_baseline_analysis as cba
import dataset_spec
import eval_results as er
import eval_stats as st

INVALID = cba.INVALID
LABEL_RULES = {
    "observed": "labels that occur as a reference or as a valid prediction in the "
                "scored slots (classifier_baseline_analysis.per_label); undefined "
                "precision/recall/F1 counts as 0 in the macro average",
    "declared": "all labels declared in dataset.json; labels without references "
                "and predictions are listed with null metrics and left out of the "
                "macro average",
}


def build_records(dataset: dataset_spec.Dataset, batch: Path,
                  cohort: str | None = None) -> tuple[list[dict], dict]:
    """Records for every planned slot plus one per dataset document not planned."""
    plan = json.loads((batch / "plan.json").read_text(encoding="utf-8"))
    attempts = cba.load_attempts(batch)
    slots = cba.build_slots(plan, attempts)
    eligible, skipped = dataset.eligibility("classifier", cohort)
    reasons = {s["document_id"]: s["reason"] for s in skipped}
    cohort_excl = dataset.cohort_exclusions(cohort, "classifier")

    def elig(doc_id: str) -> tuple[str, str | None]:
        if doc_id in eligible:
            return "eligible", None
        if dataset.classification_reference(doc_id).get("status") == "unresolved":
            return "unresolved_reference", reasons.get(doc_id)
        if doc_id in cohort_excl:
            return "not_in_cohort", cohort_excl[doc_id]
        return "no_reference", reasons.get(doc_id, "document not in the dataset")

    variant = plan.get("input_variant") or plan.get("input_folder")
    plan_docs = {d["document_id"]: d for d in plan["documents"]}
    records = []
    for s in slots:
        doc_id = s["document_id"]
        pdoc = plan_docs.get(doc_id, {})
        e, reason = elig(doc_id)
        expected = dataset.reference_type(doc_id) if doc_id in dataset.documents else None
        if e == "eligible" and expected != s["reference_type"]:
            raise ValueError(f"{doc_id}: batch reference {s['reference_type']!r} differs "
                             f"from the dataset reference {expected!r}")
        execution = {"prediction": "success", "invalid_output": "invalid_output",
                     "technical_failure": "technical_failure"}.get(s["outcome"], "not_run")
        # End to end: production rejected the document (upload/OCR gate); not a
        # prediction and not a technical failure.
        not_processed = s["outcome"] == "not_processed"
        scored = e == "eligible" and execution in ("success", "invalid_output")
        outcome = ("correct" if s["raw_label"] == expected else "incorrect") if scored else None
        records.append(er.record(
            "classification", doc_id, s["repetition"], {},
            expected=expected, actual=s["raw_label"], expected_normalized=expected,
            actual_normalized=s["raw_label"], execution_status=execution, eligibility=e,
            exclusion_reason=reason, automatic_outcome=outcome, outcome=outcome,
            outcome_basis="automatic" if scored else "not_scored",
            error=(s["invalid_reason"] if execution == "invalid_output" else
                   f"not processed by production ({s['production_path']})"
                   if not_processed else None),
            input_ref=_input_ref(batch, variant, pdoc),
            result_ref={"attempts": f"attempts/{doc_id}_r{s['repetition']}_a*/result.json"},
            details={"effective_label": s["effective_label"],
                     "effective_outcome": (("correct" if s["effective_label"] == expected
                                            else "incorrect") if scored else None),
                     "confidence": s["confidence"], "attempts": s["attempts"],
                     "technical_failures": s["technical_failures"],
                     "truncated": s["truncated"], "production_path": s["production_path"],
                     "group": ("unsupported" if expected == dataset.unsupported_label
                               else "supported")}))
    planned = {s["document_id"] for s in slots}
    for doc_id in sorted(set(dataset.documents) - planned):
        e, reason = elig(doc_id)
        records.append(er.record(
            "classification", doc_id, None, {}, expected=dataset.reference_type(doc_id),
            execution_status="not_run", eligibility=e, exclusion_reason=reason,
            outcome_basis="not_scored", details={"group": None}))
    sources = {"batch": batch.name, "plan_fingerprint": plan.get("fingerprint")}
    return records, sources


def _input_ref(batch: Path, variant: str | None, doc: dict) -> dict:
    """Batch plus the input variant and fingerprints recorded in ``plan.json``.

    Historical batches recorded ``input_folder`` and per-document input hashes
    at planning time; they are carried over as recorded, nothing is inferred.
    """
    ref = {"batch": batch.name}
    if variant is not None:
        ref["input_variant"] = variant
    for key, target in (("input_path", "path"), ("input_sha256", "sha256"),
                        ("model_input_sha256", "model_input_sha256")):
        if doc.get(key) is not None:
            ref[target] = doc[key]
    return ref


def configuration(sources: dict, cohort: str | None) -> dict:
    return {"evaluator": "eval_classification", "format_version": er.FORMAT_VERSION,
            "cohort": cohort, "model_configuration": sources.get("plan_fingerprint")}


def _label(rec: dict, view: str) -> str:
    return rec["actual"] if view == "raw" else rec["details"].get("effective_label")


def _outcome(rec: dict, view: str) -> str | None:
    return rec["outcome"] if view == "raw" else rec["details"].get("effective_outcome")


def metrics(records: list[dict], dataset_labels: list[str], unsupported: str | None,
            view: str = "raw") -> dict:
    """Classification metrics for one view (``raw`` or ``effective``).

    Unit: scored slot = eligible (document, repetition) with a model output
    (prediction or invalid output). Technical failures are not scored; they
    reduce coverage. Denominators are given next to every figure.
    """
    eligible = [r for r in records if r["eligibility"] == "eligible"]
    scored = [r for r in eligible if r["execution_status"] in ("success", "invalid_output")]
    pairs = [(r["expected"], _label(r, view)) for r in scored]
    correct = sum(_outcome(r, view) == "correct" for r in scored)
    rows = cba.per_label(pairs)
    micro_tp = sum(r["tp"] for r in rows)
    micro = st.prf(micro_tp, sum(r["fp"] for r in rows), sum(r["fn"] for r in rows))
    observed = {r["label"] for r in rows}
    declared = [*rows, *({"label": label, "support": 0, "predicted": 0, "tp": 0, "fp": 0,
                          "fn": 0, "precision": None, "recall": None, "f1": None,
                          "predicted_only": False}
                         for label in sorted(set(dataset_labels) - observed))]
    refs, preds, matrix = cba.confusion(pairs)
    docs_by_label: dict[str, set] = {}
    for r in scored:
        docs_by_label.setdefault(r["expected"], set()).add(r["document_id"])
    scored_ids = {id(r) for r in scored}
    slot_like = [{"document_id": r["document_id"], "filename": None,
                  "group": r["details"]["group"], "reference_type": r["expected"],
                  "truncated": r["details"].get("truncated"), "repetition": r["repetition"],
                  "evaluated": id(r) in scored_ids, f"{view}_label": _label(r, view),
                  f"{view}_correct": _outcome(r, view) == "correct"} for r in eligible]
    docs = cba.documents_table(slot_like, view) if slot_like else []
    attempts = sum(r["details"].get("attempts") or 0 for r in eligible)
    tech_attempts = sum(r["details"].get("technical_failures") or 0 for r in eligible)
    reps = st.by_repetition(scored)
    return {
        "view": view,
        "units": {
            "planned_slots": len([r for r in records if r["repetition"] is not None]),
            "eligibility_documents": dict(Counter(
                e for _, e in {(r["document_id"], r["eligibility"]) for r in records})),
            "eligible_documents": len({r["document_id"] for r in eligible}),
            "eligible_slots": len(eligible), "scored_slots": len(scored),
            "scored_documents": len({r["document_id"] for r in scored}),
            "repetitions": sorted(reps),
            "unresolved_reference_documents": sorted(
                {r["document_id"] for r in records
                 if r["eligibility"] == "unresolved_reference"}),
            "not_in_cohort_documents": sorted(
                {r["document_id"] for r in records if r["eligibility"] == "not_in_cohort"}),
        },
        "accuracy": st.ratio(correct, len(scored)), "correct": correct,
        "error_rate": st.ratio(len(scored) - correct, len(scored)),
        "invalid_outputs": sum(r["execution_status"] == "invalid_output" for r in scored),
        "invalid_output_rate": st.ratio(
            sum(r["execution_status"] == "invalid_output" for r in scored), len(scored)),
        "technical_failure_slots": sum(r["execution_status"] == "technical_failure"
                                       for r in eligible),
        "not_run_slots": sum(r["execution_status"] == "not_run" for r in eligible),
        "coverage": st.ratio(len(scored), len(eligible)),
        "technical_failure_rate_attempts": st.ratio(tech_attempts, attempts),
        "attempts": attempts,
        "label_rule": {"macro": "observed", "rules": LABEL_RULES},
        "per_label": rows,
        "per_label_declared": sorted(declared, key=lambda r: r["label"]),
        "macro": cba.macro(rows),
        "micro": micro,
        "examples_per_class": {label: {"slots": sum(e == label for e, _ in pairs),
                                       "documents": len(docs_by_label.get(label, ()))}
                               for label in sorted(refs)},
        "confusion": {"references": refs, "predictions": preds, "matrix": matrix},
        "unsupported_detection": (cba.detection(pairs, unsupported) if unsupported
                                  else None),
        "unsupported_reference_slots": sum(e == unsupported for e, _ in pairs),
        "per_repetition": {str(k): {"scored": len(v),
                                    "correct": sum(_outcome(r, view) == "correct" for r in v),
                                    "accuracy": st.ratio(sum(_outcome(r, view) == "correct"
                                                             for r in v), len(v))}
                           for k, v in reps.items()},
        "documents": {
            "count": len(docs),
            "all_correct": sum(d["all_correct"] for d in docs),
            "majority_correct": sum(d["majority_correct"] for d in docs),
            "without_majority": sum(d["majority_label"] is None for d in docs),
            "stable": sum(d["stable"] for d in docs),
            "stability": st.ratio(sum(d["stable"] for d in docs), len(docs)),
            "table": docs,
        },
        "uncertainty": {"accuracy": st.cluster_bootstrap(
            scored, lambda rs: sum(_outcome(r, view) == "correct" for r in rs), len)},
    }
