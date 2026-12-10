"""Metrics for a classifier baseline batch (#518).

Reads ``<dataset>/runs/classifier_batches/<batch_id>/`` (written by
``run_classifier_batch.py``) and writes CSV/JSON tables to
``<dataset>/reports/classifier_baseline/<batch_id>/``. No model is called.

Two views are scored on the same evaluated slots:

- ``raw``: the model's own output. An invalid output is the pseudo-label
  ``<invalid_output>`` (always wrong; it is not an allowed type and is left out
  of the macro label set, but it lowers the recall of the reference label).
- ``effective``: the type production actually returns, after its fallback
  (an invalid output normally becomes ``unsupported``).

A slot is (document, repetition). Its result is the last non-technical attempt.
A slot whose attempts were all technical failures is not evaluated (coverage).
Strict single-label matching against ``expected/<id>.json``; no alternatives.
Per-label precision that is undefined (no predictions) counts as 0 in the
macro average and is reported as null.
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path

import run_classifier_batch as rcb
import run_extractor as rx

INVALID = "<invalid_output>"
POSITIVE = "unsupported"  # positive class for supported-vs-unsupported detection


def load_attempts(batch: Path) -> list[dict]:
    results = []
    for path in sorted((batch / "attempts").glob("*/result.json")):
        results.append(json.loads(path.read_text(encoding="utf-8")))
    return results


def build_slots(plan: dict, attempts: list[dict]) -> list[dict]:
    """One row per planned (document, repetition) slot."""
    by_slot = defaultdict(list)
    for a in attempts:
        by_slot[(a["document_id"], a["repetition"])].append(a)
    slots = []
    for doc in plan["documents"]:
        for rep in range(1, plan["repetitions"] + 1):
            tries = sorted(by_slot.get((doc["document_id"], rep), []),
                           key=lambda a: a["attempt"])
            final = next((a for a in reversed(tries) if a["outcome"] != "technical_failure"),
                         None)
            row = {
                "document_id": doc["document_id"], "filename": doc.get("filename"),
                "group": doc["group"], "reference_type": doc["reference_type"],
                "repetition": rep, "attempts": len(tries),
                "technical_failures": sum(a["outcome"] == "technical_failure" for a in tries),
                "truncated": doc["truncated"],
                "evaluated": final is not None,
                "outcome": final["outcome"] if final else
                ("technical_failure" if tries else "not_run"),
                "invalid_reason": final.get("invalid_reason") if final else None,
                "raw_type": final.get("raw_type") if final else None,
                "raw_label": None, "effective_label": None, "confidence": None,
                "raw_correct": None, "effective_correct": None,
                "production_path": final.get("production_path") if final else None,
                "anomalies": "; ".join(final.get("anomalies", [])) if final else "",
            }
            if final:
                row["raw_label"] = (final["raw_type"].strip()
                                    if final["outcome"] == "prediction" else INVALID)
                eff = final["effective_production_result"]
                row["effective_label"] = eff.get("type")
                row["confidence"] = eff.get("confidence")
                row["raw_correct"] = row["raw_label"] == doc["reference_type"]
                row["effective_correct"] = row["effective_label"] == doc["reference_type"]
            slots.append(row)
    return slots


def _ratio(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def per_label(pairs: list[tuple[str, str]]) -> list[dict]:
    """Per-label TP/FP/FN, precision, recall, F1 (labels: references + predictions)."""
    labels = sorted({e for e, _ in pairs} | {a for _, a in pairs if a != INVALID})
    rows = []
    for label in labels:
        tp = sum(e == label and a == label for e, a in pairs)
        fp = sum(e != label and a == label for e, a in pairs)
        fn = sum(e == label and a != label for e, a in pairs)
        precision = tp / (tp + fp) if tp + fp else None
        recall = tp / (tp + fn) if tp + fn else None
        f1 = 2 * tp / (2 * tp + fp + fn) if 2 * tp + fp + fn else None
        rows.append({"label": label, "support": tp + fn, "predicted": tp + fp,
                     "tp": tp, "fp": fp, "fn": fn,
                     "precision": None if precision is None else round(precision, 4),
                     "recall": None if recall is None else round(recall, 4),
                     "f1": None if f1 is None else round(f1, 4),
                     "predicted_only": tp + fn == 0})
    return rows


def macro(rows: list[dict]) -> dict:
    n = len(rows)
    if not n:
        return {"labels": 0, "precision": None, "recall": None, "f1": None}
    return {"labels": n,
            "predicted_only_labels": sum(r["predicted_only"] for r in rows),
            "precision": round(sum(r["precision"] or 0 for r in rows) / n, 4),
            "recall": round(sum(r["recall"] or 0 for r in rows) / n, 4),
            "f1": round(sum(r["f1"] or 0 for r in rows) / n, 4)}


def detection(pairs: list[tuple[str, str]], positive: str = POSITIVE) -> dict:
    """Supported vs unsupported; positive = reference/prediction ``positive``.

    An invalid raw output is not a positive prediction.
    """
    tp = sum(e == positive and a == positive for e, a in pairs)
    fp = sum(e != positive and a == positive for e, a in pairs)
    fn = sum(e == positive and a != positive for e, a in pairs)
    tn = sum(e != positive and a != positive for e, a in pairs)
    wrong_supported = sum(e != positive and a not in (positive, e) for e, a in pairs)
    return {"tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "precision": _ratio(tp, tp + fp), "recall": _ratio(tp, tp + fn),
            "f1": _ratio(2 * tp, 2 * tp + fp + fn), "specificity": _ratio(tn, tn + fp),
            "supported_given_other_supported_type": wrong_supported,
            "denominator_slots": len(pairs)}


def confidence_stats(values: list[float]) -> dict:
    if not values:
        return {"n": 0}
    return {"n": len(values), "mean": round(statistics.mean(values), 4),
            "median": round(statistics.median(values), 4),
            "min": min(values), "max": max(values),
            "histogram": dict(sorted(Counter(
                f"{min(int(v * 10), 9) / 10:.1f}-{min(int(v * 10), 9) / 10 + 0.1:.1f}"
                for v in values).items()))}


def documents_table(slots: list[dict], view: str) -> list[dict]:
    """Per document: correct count, all-correct, majority vote, stability."""
    out = []
    for doc_id in sorted({s["document_id"] for s in slots}):
        mine = [s for s in slots if s["document_id"] == doc_id]
        ev = [s for s in mine if s["evaluated"]]
        labels = [s[f"{view}_label"] for s in ev]
        counts = Counter(labels)
        top, top_n = counts.most_common(1)[0] if counts else (None, 0)
        majority = top if top_n * 2 > len(mine) else None
        out.append({
            "document_id": doc_id, "filename": mine[0]["filename"],
            "group": mine[0]["group"], "reference_type": mine[0]["reference_type"],
            "truncated": mine[0]["truncated"],
            "planned": len(mine), "evaluated": len(ev),
            "correct": sum(s[f"{view}_correct"] for s in ev),
            "accuracy": _ratio(sum(s[f"{view}_correct"] for s in ev), len(ev)),
            "all_correct": bool(ev) and len(ev) == len(mine) and all(
                s[f"{view}_correct"] for s in ev),
            "predictions": " | ".join(f"r{s['repetition']}={s[f'{view}_label']}"
                                      for s in ev),
            "majority_label": majority,
            "majority_correct": majority == mine[0]["reference_type"],
            "stable": len(ev) == len(mine) and len(counts) == 1,
            "distinct_labels": len(counts),
        })
    return out


def confusion(pairs: list[tuple[str, str]]) -> tuple[list[str], list[str], dict]:
    refs = sorted({e for e, _ in pairs})
    preds = sorted({a for _, a in pairs})
    matrix = {e: {a: 0 for a in preds} for e in refs}
    for e, a in pairs:
        matrix[e][a] += 1
    return refs, preds, matrix


def view_metrics(slots: list[dict], view: str) -> dict:
    ev = [s for s in slots if s["evaluated"]]
    pairs = [(s["reference_type"], s[f"{view}_label"]) for s in ev]
    labels = per_label(pairs)
    docs = documents_table(slots, view)
    result = {
        "slots_evaluated": len(ev),
        "correct": sum(s[f"{view}_correct"] for s in ev),
        "strict_accuracy": _ratio(sum(s[f"{view}_correct"] for s in ev), len(ev)),
        "macro": macro(labels),
        "per_label": labels,
        "detection_unsupported": detection(pairs),
        "documents": len(docs),
        "documents_all_correct": sum(d["all_correct"] for d in docs),
        "majority_vote_correct": sum(d["majority_correct"] for d in docs),
        "majority_vote_accuracy": _ratio(sum(d["majority_correct"] for d in docs), len(docs)),
        "documents_without_majority": sum(d["majority_label"] is None for d in docs),
        "stable_documents": sum(d["stable"] for d in docs),
        "stability": _ratio(sum(d["stable"] for d in docs), len(docs)),
        "majority_detection_unsupported": detection(
            [(d["reference_type"], d["majority_label"] or "<no_majority>") for d in docs]),
        "confidence_correct": confidence_stats(
            [s["confidence"] for s in ev if s[f"{view}_correct"]
             and isinstance(s["confidence"], (int, float))]),
        "confidence_incorrect": confidence_stats(
            [s["confidence"] for s in ev if not s[f"{view}_correct"]
             and isinstance(s["confidence"], (int, float))]),
    }
    for group in ("supported", "unsupported"):
        g_ev = [s for s in ev if s["group"] == group]
        g_docs = [d for d in docs if d["group"] == group]
        result[group] = {
            "slots_evaluated": len(g_ev),
            "correct": sum(s[f"{view}_correct"] for s in g_ev),
            "strict_accuracy": _ratio(sum(s[f"{view}_correct"] for s in g_ev), len(g_ev)),
            "documents": len(g_docs),
            "documents_all_correct": sum(d["all_correct"] for d in g_docs),
            "majority_vote_correct": sum(d["majority_correct"] for d in g_docs),
            "stable_documents": sum(d["stable"] for d in g_docs),
        }
    return result


def execution_summary(plan: dict, attempts: list[dict], slots: list[dict]) -> dict:
    outcomes = Counter(a["outcome"] for a in attempts)
    first = [a for a in attempts if a["attempt"] == 1]
    return {
        "planned_requests": plan["planned_requests"],
        "actual_model_requests": len(attempts),
        "attempts_by_outcome": dict(outcomes),
        "retries": sum(a["attempt"] > 1 for a in attempts),
        "technical_failure_rate_all_attempts": _ratio(outcomes["technical_failure"],
                                                      len(attempts)),
        "technical_failure_rate_first_attempts": _ratio(
            sum(a["outcome"] == "technical_failure" for a in first), len(first)),
        "slots_planned": len(slots),
        "slots_evaluated": sum(s["evaluated"] for s in slots),
        "coverage": _ratio(sum(s["evaluated"] for s in slots), len(slots)),
        "slots_unresolved_technical": sum(s["outcome"] == "technical_failure" for s in slots),
        "invalid_output_slots": sum(s["outcome"] == "invalid_output" for s in slots),
        "invalid_output_rate": _ratio(sum(s["outcome"] == "invalid_output" for s in slots),
                                      sum(s["evaluated"] for s in slots)),
        "invalid_reasons": dict(Counter(s["invalid_reason"] for s in slots
                                        if s["outcome"] == "invalid_output")),
        "raw_vs_effective_differs": sum(s["evaluated"] and s["raw_label"] != s["effective_label"]
                                        for s in slots),
        "anomalies": [f"{s['document_id']} r{s['repetition']}: {s['anomalies']}"
                      for s in slots if s["anomalies"]],
        "duration_s_total": round(sum(a["duration_s"] for a in attempts), 1),
        "duration_s_median": statistics.median([a["duration_s"] for a in attempts])
        if attempts else None,
    }


def write_csv(path: Path, rows: list[dict]) -> None:
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def write_confusion(path: Path, pairs: list[tuple[str, str]]) -> None:
    refs, preds, matrix = confusion(pairs)
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["reference \\ predicted", *preds, "total"])
        for e in refs:
            writer.writerow([e, *[matrix[e][a] for a in preds], sum(matrix[e].values())])


def analyse(dataset: Path, batch_id: str, out: Path | None = None) -> dict:
    batch = rcb.batch_root(dataset) / batch_id
    plan = json.loads((batch / "plan.json").read_text(encoding="utf-8"))
    attempts = load_attempts(batch)
    slots = build_slots(plan, attempts)
    out = out or dataset / "reports" / "classifier_baseline" / batch_id
    out.mkdir(parents=True, exist_ok=False)
    metrics = {
        "batch_id": batch_id,
        "fingerprint": plan["fingerprint"],
        "excluded_documents": plan["skipped"],
        "documents": {"total": len(plan["documents"]),
                      "supported": sum(d["group"] == "supported" for d in plan["documents"]),
                      "unsupported": sum(d["group"] == "unsupported"
                                         for d in plan["documents"]),
                      "truncated": [d["document_id"] for d in plan["documents"]
                                    if d["truncated"]]},
        "execution": execution_summary(plan, attempts, slots),
        "raw": view_metrics(slots, "raw"),
        "effective": view_metrics(slots, "effective"),
    }
    rx.write_json(out / "metrics.json", metrics)
    write_csv(out / "slots.csv", slots)
    write_csv(out / "attempts.csv", [
        {k: a.get(k) for k in ("document_id", "repetition", "attempt", "outcome",
                               "invalid_reason", "raw_type", "production_path",
                               "duration_s", "started_at")}
        | {"final_type": a["effective_production_result"].get("type"),
           "error": json.dumps(a.get("classify_raised")) if a.get("classify_raised") else ""}
        for a in attempts])
    for view in ("raw", "effective"):
        write_csv(out / f"per_label_{view}.csv", metrics[view]["per_label"])
        write_csv(out / f"documents_{view}.csv", documents_table(slots, view))
        write_confusion(out / f"confusion_{view}.csv",
                        [(s["reference_type"], s[f"{view}_label"]) for s in slots
                         if s["evaluated"]])
    return metrics


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--dataset", type=Path, default=rx.DEFAULT_DATASET)
    parser.add_argument("--batch", required=True)
    args = parser.parse_args()
    metrics = analyse(args.dataset.resolve(), args.batch)
    summary = {k: metrics[k] for k in ("documents", "execution")}
    for view in ("raw", "effective"):
        m = metrics[view]
        summary[view] = {k: m[k] for k in ("slots_evaluated", "correct", "strict_accuracy",
                                           "macro", "majority_vote_accuracy", "stability")}
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
