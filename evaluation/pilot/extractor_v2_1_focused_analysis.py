"""Focused verification of Extractor v2.1 against the baseline and v2 (#518).

No model calls. Reuses ``b1_analysis`` (field statuses, ``compare.py
--extraction-only`` per repetition, stability) and the helpers of
``extractor_v2_focused_analysis``. Writes only to ``<dataset>/reports/<label>/``.

Compared sets (same 11 documents, same fields, same approved references):
  baseline   primary B1 batches (prompt 6b4556084d1f)
  duplicate  same-configuration duplicate batches (context only, never pooled)
  v2         focused v2 batches (prompt fbc2be11d327)
  v2.1       focused v2.1 batches (this label's field_results.csv)

Layers:
  automatic  approved references and recorded reviews only
  proposed   unreviewed values replaced by *pending* value-bound proposals:
             baseline -> b1_final_proposals.json; v2 -> baseline proposal for an
             identical value, else v2_semantic_proposals.json; v2.1 -> baseline,
             then v2 proposal for an identical value, else
             <label>/v2_1_semantic_proposals.json. Not approved.

Usage:
  python extractor_v2_1_focused_analysis.py --batches <supported> <unsupported> \
      --label extractor_v2_1_focused
"""

import argparse
import json
import re
import sys
from collections import Counter

import b1_analysis as ba
import extractor_v2_focused_analysis as v2a
import historical_profile as hp

V2_LABEL = "extractor_v2_focused"
SCALAR_FIELDS = ("authority", "topic", "required_action", "deadline_date",
                 "deadline_text", "appointment", "legal_procedure")
LIST_FIELDS = ("requested_documents", "consequences")
PLACEHOLDER = re.compile(r"^\[[A-Z_ ]+\]")  # [REDACTED], [UNREADABLE] from the inputs


def malformed(value: str) -> str:
    """Reason why a text value looks like JSON structure instead of text ('' if fine)."""
    text = value.strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, (list, dict)):
        return "json_encoded_" + type(parsed).__name__
    if text[0] in ",:":
        return "leading_json_fragment"
    if text[0] in "[{\"" and not PLACEHOLDER.match(text):
        return "leading_json_fragment"
    return ""


def malformed_values(extracted: dict) -> list[dict]:
    out = []
    for field in SCALAR_FIELDS:
        value = extracted.get(field)
        if isinstance(value, str) and (reason := malformed(value)):
            out.append({"field": field, "reason": reason, "value": value})
    for field in LIST_FIELDS:
        for item in extracted.get(field) or []:
            if isinstance(item, str) and (reason := malformed(item)):
                out.append({"field": field, "reason": reason, "value": item})
    return out


def scan_rows(name: str, rows: list[dict]) -> list[dict]:
    """Malformed values per run, from the stored normalised responses."""
    out = []
    for run_dir in sorted({r["run_dir"] for r in rows}):
        response = ba.load(ba.DATASET / run_dir / "response.json")["extracted_data"]
        row = next(r for r in rows if r["run_dir"] == run_dir)
        for m in malformed_values(response):
            out.append({"config": name, "document_id": row["document_id"],
                        "repetition": row["repetition"], "run_dir": run_dir, **m})
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--batches", nargs="+", required=True)
    parser.add_argument("--label", default="extractor_v2_1_focused")
    args = parser.parse_args()
    for key_ in ("extractor_v2.baseline_batches", "extractor_v2.duplicate_batches"):
        hp.require(key_)
    if "/" in args.label or args.label in ("b1", V2_LABEL, ".", ".."):
        parser.error("Invalid label")
    out = ba.DATASET / "reports" / args.label
    v21 = ba.read_csv(out / "field_results.csv")
    if {r["batch_id"] for r in v21} != set(args.batches):
        parser.error("field_results.csv does not match --batches")
    docs = {r["document_id"] for r in v21}
    v2_out = ba.DATASET / "reports" / V2_LABEL
    sets = {
        "baseline": [r for r in ba.read_csv(ba.OUT / "b1_field_results.csv")
                     if r["document_id"] in docs and r["batch_id"] in v2a.BASELINE_BATCHES],
        "duplicate": [r for r in ba.read_csv(ba.OUT / "b1_field_results_duplicate_batches.csv")
                      if r["document_id"] in docs and r["batch_id"] in v2a.DUPLICATE_BATCHES],
        "v2": [r for r in ba.read_csv(v2_out / "field_results.csv") if r["document_id"] in docs],
        "v2.1": v21,
    }
    for name, rows in sets.items():
        runs = {(r["document_id"], r["repetition"]) for r in rows}
        if len(runs) != len(docs) * 3 or len(rows) != len(runs) * len(ba.FIELDS):
            raise RuntimeError(f"{name}: {len(runs)} runs / {len(rows)} field rows")

    base_prop = v2a.baseline_proposals()
    v2_prop = v2a.v2_proposals(v2_out / "v2_semantic_proposals.json")
    v21_prop = v2a.v2_proposals(out / "v2_1_semantic_proposals.json")
    lookup = {"baseline": base_prop, "duplicate": base_prop,
              "v2": {**base_prop, **v2_prop}, "v2.1": {**base_prop, **v2_prop, **v21_prop}}
    proposed = {n: v2a.with_proposals(sets[n], lookup[n]) for n in ("baseline", "v2", "v2.1")}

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

    bad = [m for name, rows in sets.items() for m in scan_rows(name, rows)]
    ba.write_csv(out / "malformed_values.csv", bad,
                 ["config", "document_id", "repetition", "run_dir", "field", "reason", "value"])
    for name, rows in sets.items():
        n_runs = len({r["run_dir"] for r in rows})
        hit = {m["run_dir"] for m in bad if m["config"] == name}
        print(f"malformed {name}: {len([m for m in bad if m['config'] == name])} values "
              f"in {len(hit)}/{n_runs} runs")

    # value-bound review queue for v2.1
    queue = {}
    for r in sets["v2.1"]:
        if r["status"] not in ("unreviewed", "uncertain"):
            continue
        k = v2a.value_key(r)
        p = v21_prop.get(k) or v2_prop.get(k) or base_prop.get(k)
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
    ba.write_csv(out / "v2_1_review_queue.csv",
                 sorted(rows, key=lambda e: (e["document_id"], e["field"])))
    missing = [e for e in rows if not e["proposed_assessment"]]
    print(f"v2.1 unreviewed values: {len(rows)} unique; without proposal: {len(missing)}")
    print(json.dumps(Counter(e["proposal_source"].split(" ")[2].split("-")[0]
                             if e["proposal_source"] != "NONE" else "NONE" for e in rows)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
