"""Downstream impact of production OCR on classification and extraction (#518).

No model calls. Pairs the OCR-text runs with the completed prepared-text
baselines on the same 26-document cohort:

classifier  OCR-text classifier batch vs the prepared-text baseline batch of
            the local historical profile. Metrics via
            ``classifier_baseline_analysis.analyse``; slot-by-slot pairing.
extractor   B-OCR batch (Extractor v2.2, reference type, OCR text) vs the final
            reviewed v2.2 results on the prepared text. Field statuses come from the
            identical automatic layer (``b1_analysis.field_rows`` = matching.py
            + compare.py exclusions + recorded reviews). Values left
            ``unreviewed``/``uncertain`` reuse the approved final assessment
            (``final_assessment_record_v2_approved.csv``) only when document,
            field and normalised value are identical AND the decision is not
            context-dependent (rationale relies on what the model input
            contained, page-break fragments etc.) or the OCR model input keeps
            the same truncation status as the prepared text. Everything else
            becomes a *pending* item in ``pending_semantic_queue.csv`` (never
            approved here). Proposals are added from
            ``ocr_semantic_proposals.json`` when present (pending).
attribution Each slot that is worse on OCR text than on prepared text is linked
            to layer-A evidence: whether the scored reference items are present
            (exact/fuzzy) in the OCR model input vs the prepared model input.
misclass    Predicted-type extraction runs (only for OCR-misclassified slots),
            compared with the reference-type B-OCR result of the same slot.

corrected   Optional separate layer: approved manual score corrections
            (``score_corrections``: approved assessment with reviewer, date and
            source) applied to both sides. Without approved corrections the
            layer is not produced. No correction is part of this code.

Dataset, baseline batch and expected set sizes come from the local historical
profile (``historical_profile.py``).

Writes ``reports/ocr_evaluation/<ocr_batch>/downstream/``.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

import b1_analysis as ba
import classifier_baseline_analysis as cba
import compare_extractor_configs as cec
import extractor_v2_focused_analysis as v2a
import historical_profile as hp
import ocr_quality_analysis as oqa
import score_corrections as sc

FINAL = ba.DATASET / "reports" / "extractor_v2_2_full" / "final"
RECORD = FINAL / "final_assessment_record_v2_approved.csv"
BASELINE_CLASSIFIER: str | None = hp.get("ocr_downstream.baseline_classifier_batch")
CONTEXT = re.compile(r"input|page[- ]break|fragment|cut[- ]off|truncat|outside the model",
                     re.IGNORECASE)
CHECKED = {"correct", "partial", "missing", "incorrect", "extra"}
LIMIT = oqa.MODEL_CHAR_LIMIT


def write_csv(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields: list[str] = []
    for r in rows:
        fields += [k for k in r if k not in fields]
    with path.open("w", encoding="utf-8", newline="") as stream:
        w = csv.DictWriter(stream, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


# --------------------------------------------------------------------------
# Classifier
# --------------------------------------------------------------------------

def classifier_part(ocr_batch_id: str, out: Path) -> dict:
    root = ba.DATASET / "runs" / "classifier_batches"
    existing = out / "classifier" / "metrics.json"
    metrics = (json.loads(existing.read_text(encoding="utf-8")) if existing.is_file()
               else cba.analyse(ba.DATASET, ocr_batch_id, out / "classifier"))
    pairs = {}
    baseline = hp.require("ocr_downstream.baseline_classifier_batch")
    for name, bid in (("prepared", baseline), ("ocr", ocr_batch_id)):
        plan = json.loads((root / bid / "plan.json").read_text(encoding="utf-8"))
        slots = cba.build_slots(plan, cba.load_attempts(root / bid))
        pairs[name] = ({(s["document_id"], s["repetition"]): s for s in slots}, plan)
    rows = []
    for key, ocr in sorted(pairs["ocr"][0].items()):
        base = pairs["prepared"][0].get(key)
        doc_plan = next(d for d in pairs["ocr"][1]["documents"] if d["document_id"] == key[0])
        rows.append({
            "document_id": key[0], "repetition": key[1], "reference_type": ocr["reference_type"],
            "prepared_label": base["raw_label"] if base else None,
            "prepared_correct": base["raw_correct"] if base else None,
            "ocr_outcome": ocr["outcome"], "ocr_label": ocr["raw_label"],
            "ocr_effective_label": ocr["effective_label"], "ocr_confidence": ocr["confidence"],
            "ocr_correct": ocr["raw_correct"], "technical_failures": ocr["technical_failures"],
            "ocr_truncated": doc_plan["truncated"],
            "ocr_model_input_chars": doc_plan["model_input_chars"],
            "flip": (base is not None and ocr["evaluated"]
                     and base["raw_correct"] != ocr["raw_correct"]),
        })
    write_csv(out / "classifier_paired_slots.csv", rows)
    plans = {n: {d["document_id"]: d for d in pairs[n][1]["documents"]} for n in pairs}
    if plans["prepared"].keys() != plans["ocr"].keys():
        raise RuntimeError("classifier cohorts differ")
    return {"metrics_raw": {k: metrics["raw"][k] for k in ("slots_evaluated", "correct",
                                                          "macro")},
            "paired_flips": sum(r["flip"] for r in rows),
            "misclassified_slots": [(r["document_id"], r["repetition"], r["ocr_label"])
                                    for r in rows if r["ocr_correct"] is False]}


# --------------------------------------------------------------------------
# Extractor
# --------------------------------------------------------------------------

def load_record() -> dict:
    out = {}
    with RECORD.open(encoding="utf-8") as stream:
        for r in csv.DictReader(stream):
            k = (r["document_id"], r["field"], v2a.key(v2a.normalize(
                r["field"], json.loads(r["actual_response"]))))
            out[k] = r
    return out


def prepared_slots() -> dict:
    rows = ba.read_csv(FINAL / "final_status_by_slot.csv")
    return {(r["document_id"], r["field"], r["repetition"]): r for r in rows}


def model_text(path: Path) -> str:
    raw = path.read_text(encoding="utf-8")
    raw = re.sub(r"^=== PAGE \d+ ===[ \t]*$", "", raw, flags=re.MULTILINE)
    return oqa.collapse(raw)


def truncation(doc: str, ocr_folder: Path) -> dict:
    prep = model_text(ba.DATASET / "b1_text" / f"{doc}.txt")
    ocr = model_text(ocr_folder / f"{doc}.txt")
    return {"prepared_chars": len(prep), "ocr_chars": len(ocr),
            "prepared_truncated": len(prep) > LIMIT, "ocr_truncated": len(ocr) > LIMIT,
            "prepared": prep[:LIMIT], "ocr": ocr[:LIMIT]}


def finalize(rows: list[dict], record: dict, trunc: dict, proposals: dict,
             corrections: list[dict] | None = None) -> tuple[list[dict], list[dict]]:
    """Final slot statuses and the pending queue.

    ``corrections``: approved manual score corrections (validated here); an
    applicable one replaces the final status and is recorded as the basis.
    """
    corrections = sc.validate_all(corrections or [], "corrections")
    out, pending = [], {}
    for r in rows:
        st, basis, prop = r["status"], "automatic", None
        if st in ("unreviewed", "uncertain"):
            vk = v2a.value_key(r)
            rec = record.get(vk)
            t = trunc[r["document_id"]]
            same_context = (t["prepared_truncated"] == t["ocr_truncated"] == False)
            if rec and (not CONTEXT.search(rec["rationale"]) or same_context):
                st, basis = rec["final_assessment"], "reused_approved_assessment"
            else:
                reason = ("context_dependent_assessment" if rec else "new_value")
                prop = proposals.get(json.dumps(list(vk), ensure_ascii=False))
                pending.setdefault(vk, {
                    "document_id": r["document_id"], "field": r["field"],
                    "value_key": json.dumps(list(vk), ensure_ascii=False),
                    "reason": reason, "automatic_status": r["status"],
                    "prior_queue_row": rec["queue_row"] if rec else "",
                    "prior_assessment": rec["final_assessment"] if rec else "",
                    "actual_response": r["actual"], "scored_reference": r["expected_scored"],
                    "repetitions": [], "proposed_assessment": prop["assessment"] if prop else "",
                    "proposal_justification": prop["justification"] if prop else "",
                    "approval_status": "pending"})["repetitions"].append(r["repetition"])
                st = prop["assessment"] if prop else "pending"
                basis = "pending_proposal" if prop else "pending_no_proposal"
        st, applied = sc.corrected(st, r, corrections)
        if applied:
            basis = "approved_score_correction"
        out.append({**r, "status": st, "decision_basis": basis})
    for p in pending.values():
        p["repetitions"] = " ".join(sorted(p["repetitions"]))
    return out, list(pending.values())


def count(rows: list[dict]) -> dict:
    c = Counter(r["status"] for r in rows)
    scored = sum(v for k, v in c.items() if k not in ("excluded",))
    return {"slots": len(rows), "scored_slots": scored, "correct": c["correct"],
            "accuracy_of_scored": round(c["correct"] / scored, 4) if scored else None,
            **{k: c[k] for k in ("partial", "missing", "incorrect", "extra", "pending",
                                 "no_response", "excluded")}}


def reference_items(row: dict) -> list[str]:
    try:
        value = json.loads(row["expected_scored"]) if row["expected_scored"] else None
    except json.JSONDecodeError:
        return []
    return [s for s in oqa._field_strings(value) if isinstance(s, str) and len(s) >= 6]


def presence(items: list[str], text: str) -> list[float]:
    out = []
    for s in items:
        needle = oqa.collapse(s)[:80]
        out.append(oqa.find(needle, text)[0] if needle else 0.0)
    return out


def checkbox_options(layer_a: Path) -> dict[str, list[str]]:
    """Checkbox option texts per document from the layer-A analysis."""
    path = layer_a / "checkboxes.csv"
    out: dict[str, list[str]] = defaultdict(list)
    if path.is_file():
        for r in ba.read_csv(path):
            if len(r["option_text"]) >= 10:
                out[r["document_id"]].append(oqa.collapse(r["option_text"]))
    return out


def attribution(slot_rows: list[dict], ocr_rows: dict, trunc: dict,
                boxes: dict[str, list[str]] | None = None) -> list[dict]:
    boxes = boxes or {}
    out = []
    for s in slot_rows:
        if s["comparison"] != "worse_on_ocr":
            continue
        r = ocr_rows[(s["document_id"], s["field"], s["repetition"])]
        t = trunc[s["document_id"]]
        items = reference_items(r)
        p_prep, p_ocr = presence(items, t["prepared"]), presence(items, t["ocr"])
        lost = [i for i, (a, b) in enumerate(zip(p_prep, p_ocr))
                if a >= oqa.SIM_CORRUPTED and b < oqa.SIM_CORRUPTED]
        degraded = [i for i, (a, b) in enumerate(zip(p_prep, p_ocr))
                    if a >= 0.95 and oqa.SIM_CORRUPTED <= b < 0.95]
        box_items = [i for i, s_ in enumerate(items)
                     if any(oqa.find(o[:40], oqa.collapse(s_))[0] >= 0.9
                            for o in boxes.get(s["document_id"], []))]
        if box_items:
            cause = ("ocr_checkbox_state_loss (reference item is a ticked form option; "
                     "the tick state is not in the OCR text)")
        elif not items:
            cause = "not_attributable_automatically (scalar/boolean or short reference)"
        elif lost:
            cause = "ocr_information_loss (reference item absent from OCR model input)"
        elif degraded:
            cause = "ocr_corruption (reference item recognisably corrupted in OCR input)"
        else:
            cause = "extractor_variability_or_intrinsic (reference items present in OCR input)"
        out.append({**s, "reference_items": len(items),
                    "presence_prepared": " ".join(f"{x:.2f}" for x in p_prep),
                    "presence_ocr": " ".join(f"{x:.2f}" for x in p_ocr),
                    "items_lost_in_ocr": " ".join(map(str, lost)),
                    "items_corrupted_in_ocr": " ".join(map(str, degraded)),
                    "items_from_checkbox_options": " ".join(map(str, box_items)),
                    "ocr_truncated": t["ocr_truncated"],
                    "prepared_truncated": t["prepared_truncated"],
                    "automatic_cause": cause})
    return out


RANK = {"correct": 0, "partial": 1, "missing": 2, "incorrect": 2, "extra": 2}


def compare_slot(prep: str, ocr: str) -> str:
    if prep == ocr:
        return "same"
    if prep not in RANK or ocr not in RANK:
        return f"not_comparable ({prep} / {ocr})"
    if RANK[ocr] > RANK[prep]:
        return "worse_on_ocr"
    if RANK[ocr] < RANK[prep]:
        return "better_on_ocr"
    return "different_error"


def profile_corrections() -> list[dict]:
    """Approved corrections of the file named in the local profile, if any."""
    name = hp.get("ocr_downstream.corrections")
    return sc.load(ba.DATASET / str(name)) if name else []


def extractor_part(bocr_batches: list[str], ocr_folder: Path, out: Path,
                   pred_batches: list[str] | None = None,
                   corrections: list[dict] | None = None) -> dict:
    """B-OCR vs prepared-text extraction.

    ``corrections``: approved manual score corrections for the separate
    ``corrected`` layer; ``None`` reads the file named in the local profile.
    """
    corrections = sc.validate_all(profile_corrections() if corrections is None
                                  else corrections, "corrections")
    exp = hp.require("ocr_downstream.expected")
    rows, attempts = cec.new_rows(bocr_batches)
    docs = sorted({r["document_id"] for r in rows})
    if len(docs) != exp["documents"] or len(rows) != exp["rows"]:
        raise RuntimeError(f"B-OCR set: {len(docs)} docs / {len(rows)} rows")
    trunc = {d: truncation(d, ocr_folder) for d in docs}
    record = load_record()
    prop_path = out / "ocr_semantic_proposals.json"
    proposals = ({json.dumps(p["value_key"], ensure_ascii=False): p
                  for p in json.loads(prop_path.read_text(encoding="utf-8"))["proposals"]}
                 if prop_path.is_file() else {})
    reviewed, pending = finalize(rows, record, trunc, proposals)
    reviewed_corr = (finalize(rows, record, trunc, proposals, corrections)[0]
                     if corrections else None)
    write_csv(out / "bocr_field_results.csv", reviewed)
    write_csv(out / "pending_semantic_queue.csv", pending)
    write_csv(out / "bocr_attempts.csv", attempts)
    prep = prepared_slots()
    idx = {(r["document_id"], r["field"], r["repetition"]): r for r in reviewed}
    idx_corr = ({(r["document_id"], r["field"], r["repetition"]): r for r in reviewed_corr}
                if reviewed_corr else {})
    auto = {(r["document_id"], r["field"], r["repetition"]): r["status"] for r in rows}
    slots = []
    for k in sorted(idx):
        p = prep[k]
        corr = ({"prepared_final_corrected": sc.corrected(
                    p["v2.2_final"], {"document_id": k[0], "field": k[1], "repetition": k[2]},
                    corrections)[0], "ocr_final_corrected": idx_corr[k]["status"]}
                if corrections else {})
        slots.append({"document_id": k[0], "field": k[1], "repetition": k[2],
                      "group": idx[k]["group"], "prepared_automatic": p["v2.2_automatic"],
                      "prepared_final": p["v2.2_final"], "ocr_automatic": auto[k],
                      "ocr_final": idx[k]["status"], "ocr_basis": idx[k]["decision_basis"],
                      **corr,
                      "comparison": compare_slot(p["v2.2_final"], idx[k]["status"])})
    write_csv(out / "bocr_paired_slots.csv", slots)
    ocr_rows = {(r["document_id"], r["field"], r["repetition"]): r for r in rows}
    attr = attribution(slots, ocr_rows, trunc, checkbox_options(out.parent))
    write_csv(out / "bocr_attribution.csv", attr)

    def tally(key):
        return Counter(s[key] for s in slots)

    by_field = []
    for f in ba.FIELDS:
        sel = [s for s in slots if s["field"] == f]
        pc, oc = Counter(s["prepared_final"] for s in sel), Counter(s["ocr_final"] for s in sel)
        by_field.append({"field": f, "slots": len(sel), "prepared_correct": pc["correct"],
                         "ocr_correct": oc["correct"], "ocr_pending": oc["pending"],
                         "worse_on_ocr": sum(s["comparison"] == "worse_on_ocr" for s in sel),
                         "better_on_ocr": sum(s["comparison"] == "better_on_ocr" for s in sel)})
    write_csv(out / "bocr_by_field.csv", by_field)
    by_doc = []
    for d in docs:
        sel = [s for s in slots if s["document_id"] == d]
        by_doc.append({"document_id": d, "prepared_correct":
                       sum(s["prepared_final"] == "correct" for s in sel),
                       "ocr_correct": sum(s["ocr_final"] == "correct" for s in sel),
                       "ocr_pending": sum(s["ocr_final"] == "pending" for s in sel),
                       "worse_on_ocr": sum(s["comparison"] == "worse_on_ocr" for s in sel),
                       "better_on_ocr": sum(s["comparison"] == "better_on_ocr" for s in sel),
                       "prepared_truncated": trunc[d]["prepared_truncated"],
                       "ocr_truncated": trunc[d]["ocr_truncated"],
                       "prepared_chars": trunc[d]["prepared_chars"],
                       "ocr_chars": trunc[d]["ocr_chars"]})
    write_csv(out / "bocr_by_document.csv", by_doc)
    summary = {
        "bocr_batches": bocr_batches, "ocr_input_folder": str(ocr_folder),
        "prepared_reviewed": count([{"status": s["prepared_final"]} for s in slots]),
        "ocr_automatic": count([{"status": s} for s in auto.values()]),
        "ocr_reviewed": count([{"status": s["ocr_final"]} for s in slots]),
        "decision_basis": dict(tally("ocr_basis")),
        "comparison": dict(tally("comparison")),
        "pending_unique_values": len(pending),
        "pending_reasons": dict(Counter(p["reason"] for p in pending)),
        "attribution": dict(Counter(a["automatic_cause"] for a in attr)),
    }
    if corrections:
        summary["corrected"] = {
            "label": "separate layer; approved manual score corrections only",
            "corrections": [{"match": c["match"], "from": c.get("from"), "to": c["to"],
                             "approval": sc.provenance(c)} for c in corrections],
            "prepared_reviewed": count([{"status": s["prepared_final_corrected"]}
                                        for s in slots]),
            "ocr_reviewed": count([{"status": s["ocr_final_corrected"]} for s in slots])}
    if pred_batches:
        summary["misclassification"] = misclass_part(pred_batches, idx, record, trunc,
                                                     proposals, out)
    return summary


def misclass_part(pred_batches: list[str], ref_idx: dict, record: dict, trunc: dict,
                  proposals: dict, out: Path) -> dict:
    rows, attempts = cec.new_rows(pred_batches)
    reviewed, pending = finalize(rows, record, trunc, proposals)
    write_csv(out / "misclass_field_results.csv", reviewed)
    write_csv(out / "misclass_pending_semantic_queue.csv", pending)
    write_csv(out / "misclass_attempts.csv", attempts)
    pairs = []
    for r in reviewed:
        k = (r["document_id"], r["field"], r["repetition"])
        ref = ref_idx[k]
        pairs.append({"document_id": k[0], "field": k[1], "repetition": k[2],
                      "predicted_type": r.get("document_type_used", ""), "reference_type_status": ref["status"],
                      "predicted_type_status": r["status"],
                      "comparison": compare_slot(ref["status"], r["status"])
                      .replace("ocr", "predicted_type")})
    write_csv(out / "misclass_paired.csv", pairs)
    return {"runs": len({(r["document_id"], r["repetition"]) for r in rows}),
            "comparison": dict(Counter(p["comparison"] for p in pairs)),
            "pending_unique_values": len(pending)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--ocr-batch", required=True)
    parser.add_argument("--classifier-batch")
    parser.add_argument("--bocr-batches", nargs="+")
    parser.add_argument("--pred-batches", nargs="+")
    parser.add_argument("--corrections", type=Path,
                        help="approved score corrections (score_corrections format); "
                             "default: the file named in the local historical profile")
    args = parser.parse_args()
    out = ba.DATASET / "reports" / "ocr_evaluation" / args.ocr_batch / "downstream"
    out.mkdir(parents=True, exist_ok=True)
    ocr_folder = ba.DATASET / "runs" / "ocr_batches" / args.ocr_batch / "document_text"
    summary = {}
    if args.classifier_batch:
        summary["classifier"] = classifier_part(args.classifier_batch, out)
    if args.bocr_batches:
        summary["extractor"] = extractor_part(
            args.bocr_batches, ocr_folder, out, args.pred_batches,
            sc.load(args.corrections) if args.corrections else None)
    (out / "downstream_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
