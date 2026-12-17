"""Focused verification of Extractor v2 against the B1 baseline (#518).

No model calls. Reuses ``b1_analysis`` (field statuses, ``compare.py
--extraction-only`` per repetition, stability) and writes only to
``<dataset>/reports/<label>/``; baseline reports are read, never written.

Compared sets (same documents, same fields, same approved references):
  baseline   primary B1 batches (frozen, prompt 6b4556084d1f)
  duplicate  same-configuration duplicate batches (run-to-run context only,
             never pooled into the baseline)
  v2         the focused Extractor v2 batches

Two metric layers are kept apart:
  automatic  approved references and recorded reviews only; unreviewed
             values are excluded from every rate
  proposed   unreviewed values replaced by *pending* value-bound proposals
             (baseline: b1_final_proposals.json; v2: identical value ->
             baseline proposal, otherwise <label>/v2_semantic_proposals.json).
             Not approved; information only.

Usage:
  python extractor_v2_focused_analysis.py --batches <supported> <unsupported> \
      --label extractor_v2_focused
"""

import argparse
import json
import sys
from collections import Counter

import b1_analysis as ba
import historical_profile as hp
from matching import key, normalize

# Batch roles of the historical experiment (local profile, not code).
BASELINE_BATCHES = set(hp.get("extractor_v2.baseline_batches", []))
DUPLICATE_BATCHES = set(hp.get("extractor_v2.duplicate_batches", []))
ASSESSMENTS = {"correct", "partial", "incorrect"}


def value_key(row: dict) -> tuple:
    return (row["document_id"], row["field"],
            key(normalize(row["field"], json.loads(row["actual"]))))


def baseline_proposals() -> dict:
    """(doc, field, normalised value) -> pending final proposal of the baseline review."""
    finals = ba.load(ba.OUT / "b1_final_proposals.json")["cases"]
    out = {}
    for r in ba.read_csv(ba.OUT / "b1_semantic_review.csv"):
        case = finals.get(r["review_id"])
        if not case:
            continue
        k = (r["document_id"], r["field"],
             key(normalize(r["field"], json.loads(r["actual_response"]))))
        out[k] = {"source": f"baseline proposal {r['review_id']} (pending)",
                  "assessment": case["final_assessment"], **case}
    return out


def v2_proposals(path) -> dict:
    if not path.is_file():
        return {}
    out = {}
    for p in ba.load(path)["proposals"]:
        k = (p["document_id"], p["field"],
             key(normalize(p["field"], p["actual_response"])))
        out[k] = {"source": f"v2 proposal {p['proposal_id']} (pending)", **p}
    return out


def with_proposals(rows: list[dict], proposals: dict) -> list[dict]:
    out = []
    for r in rows:
        status = r["status"]
        if status in ("unreviewed", "uncertain"):
            p = proposals.get(value_key(r))
            if p and p["assessment"] in ASSESSMENTS:
                status = p["assessment"]
        out.append({**r, "status": status})
    return out


def metrics(rows: list[dict]) -> dict:
    s = ba.summarize(rows)
    return {k: s[k] for k in (*ba.STATUSES, "checked", "coverage_of_scored",
                              "coverage_pct", "accuracy_on_checked")}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--batches", nargs="+", required=True)
    parser.add_argument("--label", default="extractor_v2_focused")
    args = parser.parse_args()
    for key_ in ("extractor_v2.baseline_batches", "extractor_v2.duplicate_batches"):
        hp.require(key_)
    if "/" in args.label or args.label in ("b1", ".", ".."):
        parser.error("Invalid label")
    out = ba.DATASET / "reports" / args.label
    v2_path = out / "field_results.csv"
    if not v2_path.is_file():
        parser.error("Run compare_extractor_configs.py with the same label first")

    v2 = ba.read_csv(v2_path)
    if {r["batch_id"] for r in v2} != set(args.batches):
        parser.error("field_results.csv does not match --batches")
    docs = {r["document_id"] for r in v2}
    sets = {
        "baseline": [r for r in ba.read_csv(ba.OUT / "b1_field_results.csv")
                     if r["document_id"] in docs and r["batch_id"] in BASELINE_BATCHES],
        "duplicate": [r for r in ba.read_csv(ba.OUT / "b1_field_results_duplicate_batches.csv")
                      if r["document_id"] in docs and r["batch_id"] in DUPLICATE_BATCHES],
        "v2": v2,
    }
    for name, rows in sets.items():
        found = {(r["document_id"], r["repetition"]) for r in rows}
        if len(found) != len(docs) * 3 or len(rows) != len(found) * len(ba.FIELDS):
            raise RuntimeError(f"{name}: expected {len(docs)} documents x 3 runs, got "
                               f"{len(found)} runs / {len(rows)} field rows")

    base_prop = baseline_proposals()
    new_prop = v2_proposals(out / "v2_semantic_proposals.json")
    proposed = {"baseline": with_proposals(sets["baseline"], base_prop),
                "v2": with_proposals(sets["v2"], {**base_prop, **new_prop})}

    by_group, by_field = [], []
    for layer, data in (("automatic", sets), ("proposed (pending)", proposed)):
        for name, rows in data.items():
            for group in ("supported", "unsupported", "all"):
                sel = [r for r in rows if group == "all" or r["group"] == group]
                by_group.append({"layer": layer, "config": name, "group": group,
                                 "documents": len({r["document_id"] for r in sel}),
                                 "field_slots": len(sel), **metrics(sel)})
            for field in ba.FIELDS:
                sel = [r for r in rows if r["field"] == field]
                by_field.append({"layer": layer, "config": name, "field": field,
                                 **metrics(sel)})
    ba.write_csv(out / "metrics_by_group.csv", by_group)
    ba.write_csv(out / "metrics_by_field.csv", by_field)

    # compare.py --extraction-only per repetition (precision / recall / F1)
    ba.OUT, base_out = out, ba.OUT
    try:
        comp = []
        for name, rows in sets.items():
            for group in ("supported", "unsupported"):
                runs = {(r["document_id"], r["repetition"]): r["run_dir"]
                        for r in rows if r["group"] == group}
                for rep, res in ba.run_comparator(runs, group, name).items():
                    comp.append({"config": name, "group": group, "repetition": rep, **res})
        ba.write_csv(out / "comparator_by_repetition.csv", comp)
        stab = []
        for name, rows in sets.items():
            stab += [{"config": name, **s} for s in ba.stability(rows, [])]
        ba.write_csv(out / "stability.csv", stab)
    finally:
        ba.OUT = base_out

    # value-bound review queue for v2: every unreviewed v2 value, unique
    queue = {}
    for r in sets["v2"]:
        if r["status"] not in ("unreviewed", "uncertain"):
            continue
        k = value_key(r)
        p = new_prop.get(k) or base_prop.get(k)
        entry = queue.setdefault(k, {
            "document_id": r["document_id"], "field": r["field"], "group": r["group"],
            "automatic_status": r["status"], "actual_response": r["actual"],
            "scored_reference": r["expected_scored"], "repetitions": [],
            "proposal_source": p["source"] if p else "NONE",
            "proposed_assessment": p["assessment"] if p else "",
            "justification": (p.get("justification", "") if p else ""),
            "human_review_status": "pending"})
        entry["repetitions"].append(r["repetition"])
    rows = [{**e, "repetitions": " ".join(e["repetitions"])} for e in queue.values()]
    ba.write_csv(out / "v2_review_queue.csv", sorted(
        rows, key=lambda e: (e["document_id"], e["field"])))
    missing = [e for e in rows if not e["proposed_assessment"]]
    print(f"v2 unreviewed values: {len(rows)} unique; without proposal: {len(missing)}")
    for e in missing:
        print("  NO PROPOSAL:", e["document_id"], e["field"], e["repetitions"])
    print(json.dumps(Counter(e["proposal_source"].split(" ")[0] for e in rows)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
