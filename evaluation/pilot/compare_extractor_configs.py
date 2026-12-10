"""Compare a new Extractor configuration with the frozen B1 baseline (#518).

Reads the batches of a new B1 experiment (e.g. Extractor v2), derives the
field statuses with the existing ``b1_analysis.field_rows`` (matching.py plus
the compare.py --extraction-only exclusions, cross-checked against each
run's comparator report) and compares them per document and field with the
baseline ``reports/b1/b1_field_results.csv``. Nothing in the baseline is
read for writing; scoring rules and references are unchanged.

Statuses are automatic: "unreviewed" values still need semantic review.
For a new response that is identical (after normalisation) to a baseline
response, the pending baseline proposal is shown for information only.

Usage:
  python compare_extractor_configs.py --batches <batch_id> [<batch_id> ...] \
      --label extractor_v2_focused
Writes <dataset>/reports/<label>/ (comparison.csv, field_results.csv, summary.md).
"""

import argparse
import json
import sys
from collections import Counter, defaultdict

import b1_analysis as ba
from matching import key, normalize

GOOD = {"correct"}
BAD = {"partial", "missing", "incorrect", "extra"}


def new_rows(batch_ids: list[str]) -> tuple[list[dict], list[dict]]:
    rows, attempts = [], []
    for batch_id in batch_ids:
        batch = ba.DATASET / "runs" / "batches" / batch_id
        plan = ba.load(batch / "plan.json")
        status = ba.read_csv(batch / "status.csv")
        last = ba.last_attempts(status)
        for row in status:
            attempts.append({"batch_id": batch_id, **row,
                             "final_attempt": last[(row["document_id"], row["repetition"])] is row,
                             **{f"fp_{k}": str(v)[:12] for k, v in plan["fingerprint"].items()}})
        for row in last.values():
            if row["status"] != "success":
                continue
            attempt = {**row, "batch_id": batch_id,
                       "scoring_source": f"{row['run_dir']}/evaluation"}
            group = "unsupported" if row["document_type"] == "unsupported" else "supported"
            rows += ba.field_rows(attempt, group)
    return rows, attempts


def compare(new: list[dict], baseline: list[dict], proposals: dict) -> list[dict]:
    docs = {r["document_id"] for r in new}
    base = defaultdict(list)
    for r in baseline:
        if r["document_id"] in docs:
            base[(r["document_id"], r["field"])].append(r)
    cur = defaultdict(list)
    for r in new:
        cur[(r["document_id"], r["field"])].append(r)
    out = []
    for (doc, field), rs in sorted(cur.items()):
        bs = sorted(base.get((doc, field), []), key=lambda r: r["repetition"])
        rs = sorted(rs, key=lambda r: r["repetition"])
        b_status = [r["status"] for r in bs]
        n_status = [r["status"] for r in rs]
        b_values = {key(normalize(field, json.loads(r["actual"]))): r for r in bs}
        known = [proposals.get((doc, field, key(normalize(field, json.loads(r["actual"])))), "")
                 for r in rs]
        if all(s in GOOD | {"excluded"} for s in b_status) and any(s in BAD for s in n_status):
            change = "REGRESSION (baseline correct in all repetitions)"
        elif any(s in BAD for s in b_status) and all(s in GOOD | {"excluded"} for s in n_status):
            change = "improved (automatic)"
        elif b_status == n_status:
            change = "same status"
        else:
            change = "changed"
        out.append({
            "document_id": doc, "field": field, "group": rs[0]["group"],
            "baseline_statuses": " | ".join(b_status), "new_statuses": " | ".join(n_status),
            "change": change,
            "new_values_identical_to_baseline": sum(
                key(normalize(field, json.loads(r["actual"]))) in b_values for r in rs),
            "pending_baseline_proposal_for_identical_value": " | ".join(known),
            "new_values": " || ".join(r["actual"] for r in rs),
            "new_runs": " ".join(r["run_dir"] for r in rs),
        })
    return out


def pending_proposals() -> dict:
    """(doc, field, normalised actual) -> pending proposed assessment (information only)."""
    path = ba.OUT / "b1_semantic_review.csv"
    if not path.is_file():
        return {}
    out = {}
    for r in ba.read_csv(path):
        value = json.loads(r["actual_response"])
        out[(r["document_id"], r["field"], key(normalize(r["field"], value)))] = \
            f"{r['proposed_assessment']} (pending, {r['review_id']})"
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--batches", nargs="+", required=True)
    parser.add_argument("--label", required=True, help="Output folder name under reports/")
    args = parser.parse_args()
    if "/" in args.label or args.label in ("b1", ".", ".."):
        parser.error("Invalid label")
    out = ba.DATASET / "reports" / args.label
    out.mkdir(parents=True, exist_ok=True)

    rows, attempts = new_rows(args.batches)
    baseline = ba.read_csv(ba.OUT / "b1_field_results.csv")
    comparison = compare(rows, baseline, pending_proposals())
    ba.write_csv(out / "field_results.csv", rows)
    ba.write_csv(out / "attempts.csv", attempts)
    ba.write_csv(out / "comparison.csv", comparison)

    docs = sorted({r["document_id"] for r in rows})
    base_subset = [r for r in baseline if r["document_id"] in docs]
    lines = [f"# {args.label}: automatic comparison with the B1 baseline", "",
             ("Automatic statuses only; unreviewed values need semantic review. "
             "Not a final quality metric."), "",
             f"Batches: {', '.join(args.batches)}", f"Documents: {', '.join(docs)}", "",
             "| Group | Config | " + " | ".join(ba.STATUSES) + " | Coverage | Accuracy |",
             "|---|---|" + "---|" * (len(ba.STATUSES) + 2)]
    for group in ("supported", "unsupported"):
        for name, data in (("baseline", base_subset), ("new", rows)):
            sel = [r for r in data if r["group"] == group]
            if not sel:
                continue
            s = ba.summarize(sel)
            lines.append(f"| {group} | {name} | " + " | ".join(str(s[k]) for k in ba.STATUSES)
                         + f" | {s['coverage_of_scored']} | {s['accuracy_on_checked']} |")
    changes = Counter(c["change"] for c in comparison)
    lines += ["", "Changes per document-field: " + ", ".join(f"{k}: {v}" for k, v in
                                                            sorted(changes.items())), ""]
    regressions = [c for c in comparison if c["change"].startswith("REGRESSION")]
    lines += ["## Regressions", ""] + ([f"- {c['document_id']} {c['field']}: "
                                         f"{c['baseline_statuses']} -> {c['new_statuses']}"
                                         for c in regressions] or ["- none (automatic)"])
    failures = [a for a in attempts if a["status"] != "success"]
    lines += ["", "## Execution", "",
              f"- attempts: {len(attempts)}; non-success: {len(failures)}"]
    (out / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
