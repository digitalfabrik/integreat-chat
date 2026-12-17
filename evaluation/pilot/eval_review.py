"""Review workflow for semantic assessments (#518, stage S4).

Generic (no dataset-specific logic, no web UI, no model requests):

1. ``build_queue(results, store)`` - every slot of saved extraction results
   whose matcher needs a semantic decision and has no reusable approved
   decision. Equivalent slots (same binding: document, field, normalised
   value, reference, rules, input) are grouped into one queue item that keeps
   all slot references. Each item lists compatible pending proposals, prior
   decisions that could *not* be reused (with the reason) and the evidence.
2. ``write_queue(queue, out)`` - ``queue.json`` (machine-readable),
   ``queue.md`` (human-readable) and ``decisions.csv`` (template to fill in).
3. ``apply_decisions(store, rows, ...)`` - imports reviewed decisions:
   ``approve`` (optionally with another outcome), ``reject``, ``correct``
   (approved -> corrected approved), ``decide`` (new human decision for a
   value without a proposal), ``flag`` (back to review). Each needs a
   reviewer and a date; every action appends a version (history kept).
   Re-applying the same file is idempotent.
4. Re-evaluation: ``eval_extraction.resolve(records, StoreResolver(store))``
   recomputes outcomes from saved results without model requests.
5. Owner confirmation of imported decisions (migration procedure):
   ``confirmation_sheet(store)`` lists every current *approved* version that
   entered by import (historical decision records, value reviews); pending
   proposals are never listed. The owner marks each row to confirm with
   ``confirm = yes`` and gives reviewer, role and date;
   ``apply_confirmations`` turns exactly those rows into ``correct`` actions
   of the store (history and provenance of the imported version kept through
   ``supersedes``). Nothing is confirmed without an explicit row.
"""

from __future__ import annotations

import csv
import json
import os
from collections import Counter
from pathlib import Path

import eval_extraction as ex
import eval_results as er
import eval_store as es

DECISION_COLUMNS = ("item_id", "action", "assessment_id", "outcome", "reviewer",
                    "reviewer_role", "date", "rationale")
ACTIONS = ("approve", "reject", "correct", "decide", "flag")


def _group_key(rec: dict) -> str:
    b = rec["details"]["binding"]
    ctx = b.get("context") or {}
    return er.fingerprint([rec["document_id"], rec["unit"]["field"], b["actual_fingerprint"],
                           b["reference_fingerprint"], b["rules_fingerprint"],
                           ctx.get("input_sha256"), ctx.get("truncated")])


def build_queue(results: list[dict], store: es.AssessmentStore) -> dict:
    """Queue items for every unresolved or pending semantic slot.

    ``results``: envelopes of saved extraction results (several runs allowed).
    Slots are re-resolved against the current store first, so decisions
    approved since the evaluation are taken into account.
    """
    resolver = es.StoreResolver(store)
    items: dict[str, dict] = {}
    totals = Counter()
    for env in results:
        for rec in ex.resolve(env["records"], resolver):
            if not ex.needs_assessment(rec):
                continue
            res = rec["details"]["assessment_resolution"]
            totals[res["verdict"]] += 1
            if res["verdict"] == "reused":
                continue
            key = _group_key(rec)
            b = rec["details"]["binding"]
            item = items.get(key)
            if item is None:
                cands = {c["assessment_id"]: c for c in res["candidates"]}
                proposals, prior = [], []
                for aid, c in cands.items():
                    a = store.by_id[aid]
                    view = {"assessment_id": aid, "status": a["status"],
                            "decision_kind": a["decision_kind"],
                            "proposed_outcome": a["proposed_outcome"],
                            "approved_outcome": a["approved_outcome"],
                            "rationale": a["rationale"], "verdict": c["verdict"],
                            "reasons": c["reasons"],
                            "provenance_gaps": a["provenance_gaps"],
                            "source": (a["source"] or {}).get("file")}
                    (proposals if c["verdict"] == "compatible" and a["status"] == "pending"
                     else prior).append(view)
                item = items[key] = {
                    "item_id": f"Q-{key[:12]}",
                    "state": res["verdict"],
                    "dataset_id": env["dataset"]["dataset_id"],
                    "document_id": rec["document_id"], "field": rec["unit"]["field"],
                    "unit": {"kind": "field"},
                    "expected": rec["expected"],
                    "expected_normalized": rec["expected_normalized"],
                    "actual": rec["actual"], "actual_normalized": rec["actual_normalized"],
                    "matcher_status": rec["details"].get("matcher_status"),
                    "reference": {"value": rec["expected_normalized"],
                                  "fingerprint": b["reference_fingerprint"]},
                    "actual_fingerprint": b["actual_fingerprint"],
                    "rules": b["rules"], "rules_fingerprint": b["rules_fingerprint"],
                    "context": b["context"],
                    "evidence": {"input": rec["input_ref"], "results": []},
                    "proposals": proposals, "prior_decisions": prior,
                    "slots": [],
                }
            item["slots"].append({"result_run_id": env["run_id"],
                                  "record_id": rec["record_id"],
                                  "repetition": rec["repetition"],
                                  "run_dir": rec["result_ref"]["run_dir"]})
            item["evidence"]["results"].append(rec["result_ref"]["run_dir"])
    ordered = sorted(items.values(), key=lambda i: (i["document_id"], i["field"],
                                                    i["item_id"]))
    for item in ordered:
        item["evidence"]["results"] = sorted(set(item["evidence"]["results"]))
    return {"format": "bescheidcheck-review-queue", "format_version": 1,
            "store": {"root": str(store.root), "log_fingerprint": store.log_fingerprint()},
            "result_run_ids": [env["run_id"] for env in results],
            "semantic_slots": dict(totals),
            "items": ordered,
            "summary": {
                "items": len(ordered),
                "slots": sum(len(i["slots"]) for i in ordered),
                "by_state": dict(Counter(i["state"] for i in ordered)),
                "with_pending_proposal": sum(bool(i["proposals"]) for i in ordered),
                "with_incompatible_or_uncertain_prior_decision": sum(
                    any(p["status"] == "approved" for p in i["prior_decisions"])
                    for i in ordered),
                "conflicts": sum("conflict" in i["state"] for i in ordered),
                "outdated_decisions": outdated(store, ordered),
            }}


def outdated(store: es.AssessmentStore, items: list[dict]) -> list[dict]:
    """Approved decisions that a current slot could not reuse, with reasons."""
    out = {}
    for item in items:
        for p in item["prior_decisions"]:
            if p["status"] == "approved" and p["verdict"] != "compatible":
                out.setdefault(p["assessment_id"], {"assessment_id": p["assessment_id"],
                                                    "document_id": item["document_id"],
                                                    "field": item["field"],
                                                    "verdict": p["verdict"],
                                                    "reasons": p["reasons"]})
    return sorted(out.values(), key=lambda x: (x["document_id"], x["field"],
                                               x["assessment_id"]))


def write_queue(queue: dict, out: Path) -> None:
    """``queue.json``, ``queue.md`` and ``decisions.csv`` below ``out`` (new files only)."""
    out.mkdir(parents=True, exist_ok=True)
    for name in ("queue.json", "queue.md", "decisions.csv"):
        if (out / name).exists():
            raise FileExistsError(f"refusing to overwrite {out / name}")
    (out / "queue.json").write_text(json.dumps(queue, ensure_ascii=False, indent=1,
                                               sort_keys=True) + "\n", encoding="utf-8")
    (out / "queue.md").write_text(queue_markdown(queue), encoding="utf-8")
    with (out / "decisions.csv").open("w", encoding="utf-8", newline="") as stream:
        w = csv.DictWriter(stream, DECISION_COLUMNS)
        w.writeheader()
        for item in queue["items"]:
            prop = item["proposals"][0] if len(item["proposals"]) == 1 else None
            w.writerow({"item_id": item["item_id"],
                        "assessment_id": prop["assessment_id"] if prop else "",
                        "action": "", "outcome": "", "reviewer": "", "reviewer_role": "",
                        "date": "", "rationale": ""})


def _short(value: object, limit: int = 300) -> str:
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + " …"


def queue_markdown(queue: dict) -> str:
    s = queue["summary"]
    lines = ["# Semantic review queue", "",
             "Confidential if generated from real documents; keep in protected storage.", "",
             (f"Store log `{queue['store']['log_fingerprint'][:12]}`; results "
              + ", ".join(f"`{r}`" for r in queue["result_run_ids"]) + "."), "",
             (f"{s['items']} items covering {s['slots']} slots; states {s['by_state']}; "
              f"{s['with_pending_proposal']} with a pending proposal; "
              f"{len(s['outdated_decisions'])} approved decisions not reusable."), "",
             ("Fill in `decisions.csv` (action: approve | reject | correct | decide | flag; "
              "outcome: correct | partial | missing | incorrect | extra; reviewer, "
              "reviewer_role, date, rationale) and import it with "
              "`evaluate.py review-apply`. Nothing is approved automatically."), ""]
    for item in queue["items"]:
        ctx = (item["context"] or {}).get("input_sha256") or "?"
        lines += [(f"## {item['item_id']} — {item['document_id']} / {item['field']} "
                   f"({item['state']}, {len(item['slots'])} slots)"), "",
                  f"- expected: {_short(item['expected_normalized'])}",
                  f"- actual: {_short(item['actual_normalized'])}",
                  (f"- matcher: {item['matcher_status']}; rules "
                   f"`{item['rules_fingerprint'][:12]}`; input `{ctx[:12]}`"),
                  "- slots: " + ", ".join(f"{x['result_run_id']}:r{x['repetition']}"
                                          for x in item["slots"])]
        for p in item["proposals"]:
            lines.append(f"- proposal `{p['assessment_id']}` ({p['decision_kind']}): "
                         f"**{p['proposed_outcome']}** — {_short(p['rationale'], 400)}")
        for p in item["prior_decisions"]:
            lines.append(f"- prior `{p['assessment_id']}` {p['status']} "
                         f"{p['approved_outcome'] or p['proposed_outcome']}: not reusable "
                         f"({p['verdict']}: {'; '.join(p['reasons'])})")
        lines.append("")
    return "\n".join(lines)


def read_decisions(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as stream:
        return [r for r in csv.DictReader(stream) if (r.get("action") or "").strip()]


def apply_decisions(store: es.AssessmentStore, rows: list[dict], queue: dict) -> dict:
    """Apply filled-in decision rows; returns a report per row.

    ``approve``/``reject``/``flag``/``correct`` act on ``assessment_id`` (the
    current version). ``decide`` creates a new human decision for the queue
    item ``item_id``. A row already applied (same action, reviewer, date and
    outcome on the assessment's history) is reported as ``duplicate``.
    """
    items = {i["item_id"]: i for i in queue["items"]}
    report = []
    for n, row in enumerate(rows, 2):
        action = row["action"].strip()
        entry = {"row": n, "item_id": row.get("item_id"), "action": action}
        try:
            if action not in ACTIONS:
                raise es.AssessmentError(f"unknown action {action!r}")
            if not row.get("reviewer") or not row.get("date"):
                raise es.AssessmentError("reviewer and date are required")
            reviewer = {"id": row["reviewer"].strip(),
                        "role": (row.get("reviewer_role") or "reviewer").strip()}
            at = row["date"].strip()
            outcome = (row.get("outcome") or "").strip() or None
            rationale = (row.get("rationale") or "").strip()
            if action == "decide":
                item = items[row["item_id"]]
                template = {"dataset_id": item["dataset_id"],
                            "document_id": item["document_id"], "field": item["field"],
                            "unit": item["unit"], "reference": item["reference"],
                            "actual": {"value": item["actual"],
                                       "normalized": item["actual_normalized"],
                                       "fingerprint": item["actual_fingerprint"]},
                            "rules": item["rules"],
                            "context": es.context_spec(
                                "input_text" if item["context"] else "unknown",
                                _portable(item["context"]),
                                "review decision on this input; reusable on other inputs "
                                "only after a new decision"),
                            "evidence": item["evidence"]["results"],
                            "runs": [f"{s['result_run_id']}:r{s['repetition']}"
                                     for s in item["slots"]]}
                res = store.decide(template, outcome, reviewer, at, rationale)
            else:
                aid = _current(store, row["assessment_id"].strip())
                done = _already(store, aid, action, reviewer, at, outcome)
                if done:
                    res = {"result": "duplicate", "assessment_id": done}
                elif action == "approve":
                    res = store.approve(aid, reviewer, at, outcome, rationale or None)
                elif action == "reject":
                    res = store.reject(aid, reviewer, at, rationale)
                elif action == "correct":
                    res = store.correct(aid, outcome, reviewer, at, rationale)
                else:
                    res = store.flag(aid, reviewer, at, rationale)
            entry.update(res)
        except (KeyError, es.AssessmentError) as exc:
            entry.update(result="error", error=str(exc))
        report.append(entry)
    return {"rows": report, "by_result": dict(Counter(e["result"] for e in report))}


def _portable(context: dict | None) -> dict | None:
    if not context:
        return None
    return {k: context.get(k) for k in ("input_sha256", "truncated")}


def _current(store: es.AssessmentStore, aid: str) -> str:
    if aid not in store.by_id:
        raise es.AssessmentError(f"unknown assessment {aid}")
    return store.history(aid)[-1]["assessment_id"]


def _already(store: es.AssessmentStore, aid: str, action: str, reviewer: dict, at: str,
             outcome: str | None) -> str | None:
    for version in store.history(aid):
        if (version["action"] == action and version["reviewer"] == reviewer
                and version["created_at"] == at
                and (outcome is None or outcome == version["approved_outcome"])):
            return version["assessment_id"]
    return None


# --------------------------------------------------------------------------
# Owner confirmation of imported decisions (migration procedure)
# --------------------------------------------------------------------------

CONFIRMATION_COLUMNS = (
    "assessment_id", "document_id", "field", "kind", "layer", "recorded_outcome",
    "recorded_decision_kind", "recorded_reviewer", "recorded_approved_at", "source_file",
    "source_key", "provenance_gaps", "rationale",
    # filled in by the owner
    "confirm", "outcome", "reviewer", "reviewer_role", "date", "note")
CONFIRM_YES = "yes"


def confirmation_sheet(store: es.AssessmentStore) -> list[dict]:
    """Rows for the owner: imported approved versions that do not count yet.

    Only current versions with status ``approved`` whose origin is not a store
    action are listed (``eligibility`` reason ``imported_unconfirmed`` or
    ``origin_unrecorded``). The recorded provenance is shown as recorded and
    never completed; ``confirm`` is empty (nothing is pre-authorised) and
    ``outcome`` defaults to the recorded outcome.
    """
    rows = []
    for a in sorted(store.current(), key=lambda x: (x["document_id"], x["field"],
                                                     x["assessment_id"])):
        if a["status"] != "approved" or store.origin_of(a["assessment_id"]) == "store_action":
            continue
        reviewer = a["reviewer"] or {}
        source = a["source"] or {}
        rows.append({
            "assessment_id": a["assessment_id"], "document_id": a["document_id"],
            "field": a["field"],
            "kind": "value_review" if es._is_value_review(a) else "decision",
            "layer": a["layer"] or "", "recorded_outcome": a["approved_outcome"],
            "recorded_decision_kind": a["decision_kind"],
            "recorded_reviewer": (f"{reviewer.get('id')} ({reviewer.get('role')})"
                                  if reviewer else ""),
            "recorded_approved_at": a["approved_at"] or "",
            "source_file": source.get("file") or "", "source_key": source.get("key") or "",
            "provenance_gaps": " ".join(a["provenance_gaps"] or []),
            "rationale": _short(a["rationale"] or ""),
            "confirm": "", "outcome": a["approved_outcome"], "reviewer": "",
            "reviewer_role": "", "date": "", "note": ""})
    return rows


def write_confirmation_sheet(rows: list[dict], out: Path) -> Path:
    """``confirmations.csv`` (owner-only, new file only) below ``out``."""
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = out / "confirmations.csv"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
        w = csv.DictWriter(stream, CONFIRMATION_COLUMNS)
        w.writeheader()
        w.writerows(rows)
    return path


def read_confirmations(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def apply_confirmations(store: es.AssessmentStore, rows: list[dict]) -> dict:
    """Apply the rows the owner explicitly confirmed; returns a report per row.

    A row with an empty ``confirm`` is skipped; any value other than ``yes``
    is an error. A confirmed row needs reviewer, role and date and must name
    the current, approved, imported version listed in the sheet. It becomes a
    ``correct`` action (the store refuses non-human roles); its reason records
    the confirmation and the source of the imported decision.
    """
    report = []
    for n, row in enumerate(rows, 2):
        aid = (row.get("assessment_id") or "").strip()
        entry = {"row": n, "assessment_id": aid}
        flag = (row.get("confirm") or "").strip().casefold()
        if not flag:
            report.append({**entry, "result": "skipped"})
            continue
        try:
            if flag != CONFIRM_YES:
                raise es.AssessmentError(f"confirm must be empty or {CONFIRM_YES!r}")
            reviewer_id = (row.get("reviewer") or "").strip()
            role = (row.get("reviewer_role") or "").strip()
            at = (row.get("date") or "").strip()
            if not (reviewer_id and role and at):
                raise es.AssessmentError("reviewer, reviewer_role and date are required")
            a = store.by_id.get(aid)
            if a is None or aid in store.superseded_by:
                raise es.AssessmentError("not the current version of an assessment")
            if a["status"] != "approved" or store.origin_of(aid) == "store_action":
                raise es.AssessmentError("only approved imported versions are confirmed here")
            outcome = (row.get("outcome") or "").strip() or a["approved_outcome"]
            source = a["source"] or {}
            reason = (f"owner confirmation of an imported decision "
                      f"(source {source.get('file') or source.get('kind')}"
                      f"#{source.get('key') or ''}; recorded outcome {a['approved_outcome']})"
                      + (f"; {row['note'].strip()}" if (row.get("note") or "").strip() else ""))
            res = store.correct(aid, outcome, {"id": reviewer_id, "role": role}, at, reason)
            entry.update(res)
        except (KeyError, es.AssessmentError) as exc:
            entry.update(result="error", error=str(exc))
        report.append(entry)
    return {"rows": report, "by_result": dict(Counter(e["result"] for e in report))}
