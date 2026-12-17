"""Full evaluation of Extractor v2.2 against the original Extractor (#518).

No model calls. Reuses ``b1_analysis`` and the helpers of the focused analyses.
Writes only to ``<dataset>/reports/<label>/``.

Compared sets (same documents, same fields, same approved references):
  original  primary B1 batches + the compatible historical batch
  v2.2      this label's field_results.csv: the runs of the focused
            verification + the runs of the additional documents

Subsets: all documents, focused (the documents used during prompt
optimisation) and additional (the documents not used for optimisation).
The document sets and the expected set sizes come from the local historical
profile (``historical_profile.py``), not from this file.

Layers:
  automatic  approved references and recorded reviews only
  proposed   unreviewed values replaced by *pending* value-bound proposals for an
             identical normalised value. Lookup: original -> baseline proposals;
             v2.2 -> baseline -> v2 -> v2.1 -> v2.2 focused ->
             <label>/v2_2_full_semantic_proposals.json. Not approved. Automatic
             statuses are never overridden.

Usage:
  python extractor_v2_2_full_analysis.py --batches <b1> <b2> <b3> --label extractor_v2_2_full
"""

import argparse
import json
import sys
from collections import Counter

import b1_analysis as ba
import extractor_v2_1_focused_analysis as v21a
import extractor_v2_focused_analysis as v2a
import historical_profile as hp

PROFILE = "extractor_v2_2_full"
FOCUSED = set(hp.get(f"{PROFILE}.focused_documents", []))
EXCLUDED = set(hp.get(f"{PROFILE}.excluded_documents", []))
ORIGINAL_BATCHES = {*ba.MAIN.values(), ba.HISTORICAL}
LABELS = {"v2": "extractor_v2_focused", "v2.1": "extractor_v2_1_focused",
          "v2.2f": "extractor_v2_2_focused"}
SUBSETS = {"all": lambda d: True, "focused": lambda d: d in FOCUSED,
           "additional": lambda d: d not in FOCUSED}


def check_set(name: str, rows: list[dict]) -> None:
    runs = {(r["document_id"], r["repetition"]) for r in rows}
    docs = {r["document_id"] for r in rows}
    groups = Counter({r["document_id"]: r["group"] for r in rows}.values())
    exp = hp.require(f"{PROFILE}.expected")
    if (len(docs), len(runs), len(rows)) != (exp["documents"], exp["runs"], exp["rows"]) \
            or docs & EXCLUDED or groups != Counter(exp["groups"]):
        raise RuntimeError(f"{name}: {len(docs)} docs / {len(runs)} runs / {len(rows)} rows "
                           f"/ {dict(groups)}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--batches", nargs="+", required=True)
    parser.add_argument("--label", default="extractor_v2_2_full")
    args = parser.parse_args()
    for key_ in ("focused_documents", "excluded_documents", "expected"):
        hp.require(f"{PROFILE}.{key_}")
    if "/" in args.label or args.label in ("b1", ".", "..", *LABELS.values()):
        parser.error("Invalid label")
    out = ba.DATASET / "reports" / args.label
    v22 = ba.read_csv(out / "field_results.csv")
    if {r["batch_id"] for r in v22} != set(args.batches):
        parser.error("field_results.csv does not match --batches")
    orig = [r for r in ba.read_csv(ba.OUT / "b1_field_results.csv")
            if r["batch_id"] in ORIGINAL_BATCHES]
    sets = {"original": orig, "v2.2": v22}
    for name, rows in sets.items():
        check_set(name, rows)
    ref = {(r["document_id"], r["field"]): (r["group"], r["expected_scored"]) for r in orig}
    for r in v22:
        if ref[(r["document_id"], r["field"])] != (r["group"], r["expected_scored"]):
            raise RuntimeError(f"reference/group mismatch {r['document_id']} {r['field']}")

    base = v2a.baseline_proposals()
    props = {k: v2a.v2_proposals(ba.DATASET / "reports" / lab / f)
             for k, lab, f in (("v2", LABELS["v2"], "v2_semantic_proposals.json"),
                               ("v2.1", LABELS["v2.1"], "v2_1_semantic_proposals.json"),
                               ("v2.2f", LABELS["v2.2f"], "v2_2_semantic_proposals.json"))}
    full = v2a.v2_proposals(out / "v2_2_full_semantic_proposals.json")
    lookup = {"original": base,
              "v2.2": {**base, **props["v2"], **props["v2.1"], **props["v2.2f"], **full}}
    proposed = {n: v2a.with_proposals(sets[n], lookup[n]) for n in sets}

    by_group, by_field = [], []
    for layer, data in (("automatic", sets), ("proposed (pending)", proposed)):
        for name, rows in data.items():
            for subset, keep in SUBSETS.items():
                for group in ("supported", "unsupported", "all"):
                    sel = [r for r in rows if keep(r["document_id"])
                           and (group == "all" or r["group"] == group)]
                    if not sel:
                        continue
                    by_group.append({"layer": layer, "config": name, "subset": subset,
                                     "group": group,
                                     "documents": len({r["document_id"] for r in sel}),
                                     "field_slots": len(sel), **v2a.metrics(sel)})
                    for field in ba.FIELDS:
                        fsel = [r for r in sel if r["field"] == field]
                        by_field.append({"layer": layer, "config": name, "subset": subset,
                                         "group": group, "field": field, **v2a.metrics(fsel)})
    ba.write_csv(out / "metrics_by_group.csv", by_group)
    ba.write_csv(out / "metrics_by_field.csv", by_field)

    idx = {(n, layer): {(r["document_id"], r["field"], r["repetition"]): r["status"]
                        for r in rows}
           for layer, data in (("auto", sets), ("prop", proposed)) for n, rows in data.items()}
    slots = [{"document_id": d, "field": f, "repetition": rep,
              "subset": "focused" if d in FOCUSED else "additional",
              "group": ref[(d, f)][0],
              **{f"{n}_{layer}": idx[(n, layer)][(d, f, rep)]
                 for n in sets for layer in ("auto", "prop")}}
             for (d, f, rep) in sorted(idx[("v2.2", "auto")])]
    ba.write_csv(out / "status_by_slot.csv", slots)

    by_doc = []
    for layer, data in (("automatic", sets), ("proposed (pending)", proposed)):
        for name, rows in data.items():
            for doc in sorted({r["document_id"] for r in rows}):
                sel = [r for r in rows if r["document_id"] == doc]
                by_doc.append({"layer": layer, "config": name, "document_id": doc,
                               "subset": "focused" if doc in FOCUSED else "additional",
                               "group": sel[0]["group"], "document_type": sel[0]["document_type"],
                               **v2a.metrics(sel)})
    ba.write_csv(out / "metrics_by_document.csv", by_doc)

    ba.OUT, base_out = out, ba.OUT
    try:
        comp, stab = [], []
        for name, rows in sets.items():
            for subset in ("all", "additional"):
                for group in ("supported", "unsupported"):
                    runs = {(r["document_id"], r["repetition"]): r["run_dir"] for r in rows
                            if r["group"] == group and SUBSETS[subset](r["document_id"])}
                    if not runs:
                        continue
                    tag = f"{name.replace('.', '_')}_{subset}"
                    for rep, res in ba.run_comparator(runs, group, tag).items():
                        comp.append({"config": name, "subset": subset, "group": group,
                                     "repetition": rep, **res})
            stab += [{"config": name,
                      "subset": "focused" if s["document_id"] in FOCUSED else "additional", **s}
                     for s in ba.stability(rows, [])]
        ba.write_csv(out / "comparator_by_repetition.csv", comp)
        ba.write_csv(out / "stability.csv", stab)
    finally:
        ba.OUT = base_out

    bad = [m for name, rows in sets.items() for m in v21a.scan_rows(name, rows)]
    ba.write_csv(out / "malformed_values.csv", bad,
                 ["config", "document_id", "repetition", "run_dir", "field", "reason", "value"])
    for name, rows in sets.items():
        hit = {m["run_dir"] for m in bad if m["config"] == name}
        print(f"malformed {name}: {sum(m['config'] == name for m in bad)} values in "
              f"{len(hit)}/{len({r['run_dir'] for r in rows})} runs")

    # consolidated review queue: one row per (document, field, normalised value)
    queue = {}
    for name, rows in sets.items():
        for r in rows:
            if r["status"] not in ("unreviewed", "uncertain"):
                continue
            k = v2a.value_key(r)
            p = lookup[name].get(k) or lookup["v2.2"].get(k)
            e = queue.setdefault(k, {
                "document_id": r["document_id"], "field": r["field"], "group": r["group"],
                "subset": "focused" if r["document_id"] in FOCUSED else "additional",
                "automatic_status": r["status"], "actual_response": r["actual"],
                "scored_reference": r["expected_scored"], "used_by": [],
                "proposal_id": (p.get("proposal_id") or p.get("review_id")
                                or p["source"]) if p else "",
                "proposal_source": p["source"] if p else "NONE",
                "proposed_assessment": p["assessment"] if p else "",
                "confidence": p.get("confidence", "") if p else "",
                "justification": p.get("justification", "") if p else "",
                "human_decision": "", "human_review_status": "pending"})
            e["used_by"].append(f"{name}:r{r['repetition']}")
    rows = [{**e, "used_by": " ".join(e["used_by"])} for e in queue.values()]
    ba.write_csv(out / "consolidated_review_queue.csv",
                 sorted(rows, key=lambda e: (e["document_id"], e["field"], e["used_by"])))
    missing = [e for e in rows if not e["proposed_assessment"]]
    print(f"review queue: {len(rows)} unique values; without proposal: {len(missing)}")
    print(json.dumps(Counter(e["proposal_source"].split(" (")[0].split(" ")[-1].split("-")[0]
                             if e["proposal_source"] != "NONE" else "NONE" for e in rows)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
