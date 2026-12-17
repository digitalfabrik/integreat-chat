"""Focused verification of Extractor v2.2 against baseline, v2 and v2.1 (#518).

No model calls. Reuses ``b1_analysis`` and the helpers of the v2 / v2.1
analyses. Writes only to ``<dataset>/reports/<label>/``.

Compared sets (same 11 documents, same fields, same approved references):
  baseline   primary B1 batches (prompt 6b4556084d1f)
  duplicate  same-configuration duplicate batches (context only, never pooled)
  v2         focused v2 batches (prompt fbc2be11d327)
  v2.1       focused v2.1 batches (prompt d8de83041cdd)
  v2.2       focused v2.2 batches (this label's field_results.csv)

Layers:
  automatic  approved references and recorded reviews only
  proposed   unreviewed values replaced by *pending* value-bound proposals.
             Lookup for an identical normalised value: baseline -> v2 -> v2.1 ->
             <label>/v2_2_semantic_proposals.json. Not approved. Automatic
             statuses are never overridden.

Usage:
  python extractor_v2_2_focused_analysis.py --batches <supported> <unsupported> \
      --label extractor_v2_2_focused
"""

import argparse
import json
import sys
from collections import Counter

import b1_analysis as ba
import extractor_v2_1_focused_analysis as v21a
import extractor_v2_focused_analysis as v2a
import historical_profile as hp

V2_LABEL = "extractor_v2_focused"
V21_LABEL = "extractor_v2_1_focused"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--batches", nargs="+", required=True)
    parser.add_argument("--label", default="extractor_v2_2_focused")
    args = parser.parse_args()
    for key_ in ("extractor_v2.baseline_batches", "extractor_v2.duplicate_batches"):
        hp.require(key_)
    if "/" in args.label or args.label in ("b1", V2_LABEL, V21_LABEL, ".", ".."):
        parser.error("Invalid label")
    out = ba.DATASET / "reports" / args.label
    v22 = ba.read_csv(out / "field_results.csv")
    if {r["batch_id"] for r in v22} != set(args.batches):
        parser.error("field_results.csv does not match --batches")
    docs = {r["document_id"] for r in v22}
    v2_out = ba.DATASET / "reports" / V2_LABEL
    v21_out = ba.DATASET / "reports" / V21_LABEL
    sets = {
        "baseline": [r for r in ba.read_csv(ba.OUT / "b1_field_results.csv")
                     if r["document_id"] in docs and r["batch_id"] in v2a.BASELINE_BATCHES],
        "duplicate": [r for r in ba.read_csv(ba.OUT / "b1_field_results_duplicate_batches.csv")
                      if r["document_id"] in docs and r["batch_id"] in v2a.DUPLICATE_BATCHES],
        "v2": [r for r in ba.read_csv(v2_out / "field_results.csv") if r["document_id"] in docs],
        "v2.1": [r for r in ba.read_csv(v21_out / "field_results.csv")
                 if r["document_id"] in docs],
        "v2.2": v22,
    }
    for name, rows in sets.items():
        runs = {(r["document_id"], r["repetition"]) for r in rows}
        if len(runs) != len(docs) * 3 or len(rows) != len(runs) * len(ba.FIELDS):
            raise RuntimeError(f"{name}: {len(runs)} runs / {len(rows)} field rows")

    base_prop = v2a.baseline_proposals()
    v2_prop = v2a.v2_proposals(v2_out / "v2_semantic_proposals.json")
    v21_prop = v2a.v2_proposals(v21_out / "v2_1_semantic_proposals.json")
    v22_prop = v2a.v2_proposals(out / "v2_2_semantic_proposals.json")
    lookup = {"baseline": base_prop, "duplicate": base_prop,
              "v2": {**base_prop, **v2_prop},
              "v2.1": {**base_prop, **v2_prop, **v21_prop},
              "v2.2": {**base_prop, **v2_prop, **v21_prop, **v22_prop}}
    configs = ("baseline", "v2", "v2.1", "v2.2")
    proposed = {n: v2a.with_proposals(sets[n], lookup[n]) for n in configs}

    by_group, by_field = [], []
    for layer, data in (("automatic", sets), ("proposed (pending)", proposed)):
        for name, rows in data.items():
            for group in ("supported", "unsupported", "all"):
                sel = [r for r in rows if group == "all" or r["group"] == group]
                by_group.append({"layer": layer, "config": name, "group": group,
                                 "documents": len({r["document_id"] for r in sel}),
                                 "field_slots": len(sel), **v2a.metrics(sel)})
                for field in ba.FIELDS:
                    fsel = [r for r in sel if r["field"] == field]
                    by_field.append({"layer": layer, "config": name, "group": group,
                                     "field": field, **v2a.metrics(fsel)})
    ba.write_csv(out / "metrics_by_group.csv", by_group)
    ba.write_csv(out / "metrics_by_field.csv", by_field)

    # per (document, field, repetition): status in each configuration
    idx = {n: {(r["document_id"], r["field"], r["repetition"]): r["status"]
               for r in rows} for n, rows in proposed.items()}
    trans = [{"document_id": k[0], "field": k[1], "repetition": k[2],
              **{n: idx[n][k] for n in configs}} for k in sorted(idx["v2.2"])]
    ba.write_csv(out / "status_by_slot.csv", trans)

    ba.OUT, base_out = out, ba.OUT
    try:
        comp, stab = [], []
        for name, rows in sets.items():
            for group in ("supported", "unsupported"):
                runs = {(r["document_id"], r["repetition"]): r["run_dir"]
                        for r in rows if r["group"] == group}
                tag = name.replace(".", "_")
                for rep, res in ba.run_comparator(runs, group, tag).items():
                    comp.append({"config": name, "group": group, "repetition": rep, **res})
            stab += [{"config": name, **s} for s in ba.stability(rows, [])]
        ba.write_csv(out / "comparator_by_repetition.csv", comp)
        ba.write_csv(out / "stability.csv", stab)
    finally:
        ba.OUT = base_out

    bad = [m for name, rows in sets.items() for m in v21a.scan_rows(name, rows)]
    ba.write_csv(out / "malformed_values.csv", bad,
                 ["config", "document_id", "repetition", "run_dir", "field", "reason", "value"])
    for name, rows in sets.items():
        n_runs = len({r["run_dir"] for r in rows})
        hit = {m["run_dir"] for m in bad if m["config"] == name}
        print(f"malformed {name}: {len([m for m in bad if m['config'] == name])} values "
              f"in {len(hit)}/{n_runs} runs")

    queue = {}
    for r in sets["v2.2"]:
        if r["status"] not in ("unreviewed", "uncertain"):
            continue
        k = v2a.value_key(r)
        p = v22_prop.get(k) or v21_prop.get(k) or v2_prop.get(k) or base_prop.get(k)
        e = queue.setdefault(k, {
            "document_id": r["document_id"], "field": r["field"], "group": r["group"],
            "automatic_status": r["status"], "actual_response": r["actual"],
            "scored_reference": r["expected_scored"], "repetitions": [],
            "proposal_source": p["source"] if p else "NONE",
            "proposed_assessment": p["assessment"] if p else "",
            "justification": p.get("justification", "") if p else "",
            "human_review_status": "pending"})
        e["repetitions"].append(r["repetition"])
    rows = [{**e, "repetitions": " ".join(e["repetitions"])} for e in queue.values()]
    ba.write_csv(out / "v2_2_review_queue.csv",
                 sorted(rows, key=lambda e: (e["document_id"], e["field"])))
    missing = [e for e in rows if not e["proposed_assessment"]]
    print(f"v2.2 unreviewed values: {len(rows)} unique; without proposal: {len(missing)}")
    print(json.dumps(Counter(e["proposal_source"].split(" (")[0].split(" ")[-1].split("-")[0]
                             if e["proposal_source"] != "NONE" else "NONE" for e in rows)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
