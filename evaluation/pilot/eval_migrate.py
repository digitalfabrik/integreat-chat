"""Migration adapters for existing assessment formats (#518, stage S4).

Reads the formats found in the evaluation history and turns each entry into
an assessment version for ``eval_store``. Dataset-specific choices (which
column means what, decision kinds, input context of a decision, the rule-set
label, run references) are passed in as a ``policy`` by a dataset-specific
driver; nothing here knows a particular dataset. Source files are only read.

Formats:

``decision_record_csv``  value-bound final decisions (one row per document,
                         field and response value) with approval columns
``proposals_json``       ``{"proposals": [{"value_key": [doc, field, key],
                         "assessment", "justification", ...}]}`` - always
                         imported as *pending*
``value_review_json``    ``<doc>.json`` with ``review_status`` and
                         ``extraction: {field: {status, reviewed_expected_value,
                         reviewed_actual_value, matches?, approved_actual_variants?,
                         note}}`` (bound reviews applied by ``matching``)
"""

from __future__ import annotations

import csv
import hashlib
import json
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import dataset_spec
import eval_store as es
import matching


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _rel(dataset: dataset_spec.Dataset, path: Path) -> str:
    try:
        return str(path.resolve().relative_to(dataset.root))
    except ValueError:
        return str(path)


def build(dataset: dataset_spec.Dataset, document_id: str, field: str, reference: object,
          actual: object, *, scope: str, assessment_rules: str | None,
          reference_known: bool = True, **values: object) -> dict:
    """One assessment version with fingerprints computed from the dataset kinds.

    ``reference_known=False`` stores no reference fingerprint (the assessment
    is then never reused automatically: compatibility is *uncertain*).
    """
    kinds = matching.kinds_for(dataset.fields)
    if field not in dataset.fields:
        raise es.AssessmentError(f"field {field!r} not declared in the dataset")
    return es.new_assessment(
        dataset_id=dataset.dataset_id, document_id=document_id, field=field,
        reference={"value": reference,
                   "fingerprint": (es.value_fingerprint(field, reference, kinds)
                                   if reference_known else None)},
        actual={"value": actual, "normalized": matching.normalize(field, actual, kinds),
                "fingerprint": es.value_fingerprint(field, actual, kinds)},
        rules=es.rules_spec(dataset.fields[field], scope, assessment_rules), **values)


# --------------------------------------------------------------------------
# Adapters
# --------------------------------------------------------------------------

def decision_record_csv(dataset: dataset_spec.Dataset, path: Path, policy: dict) -> tuple:
    """Approved value decisions from a CSV record.

    ``policy`` keys: ``columns`` (role -> column), ``kind_for(row)``,
    ``reviewer_for(row)``, ``context_for(row)``, ``runs_for(row)``,
    ``evidence_for(row)`` (optional),
    ``assessment_rules``, ``scope``, ``key_column``. Returns (assessments,
    problems). A row without explicit approval is imported as *pending*.
    """
    col = {"document_id": "document_id", "field": "field", "actual": "actual_response",
           "reference": "scored_reference", "outcome": "final_assessment",
           "proposed": "proposed_assessment", "rationale": "rationale",
           "approval": "approval_status", "explicit": "explicit_human_approval",
           "created": "record_date", "approved_at": "approval_date",
           **policy.get("columns", {})}
    sha, rel = _sha(path), _rel(dataset, path)
    out, problems = [], []
    with path.open(encoding="utf-8", newline="") as stream:
        for n, row in enumerate(csv.DictReader(stream), 2):
            key = f"{rel}#{row.get(policy.get('key_column', ''), n)}"
            try:
                approved = (row.get(col["approval"]) == "approved"
                            and row.get(col["explicit"], "yes") == "yes")
                outcome = row[col["outcome"]]
                gaps = [g for g, ok in (("approval date", row.get(col["approved_at"])),
                                        ("creation date", row.get(col["created"])))
                        if not ok]
                if not approved:
                    gaps.append("no explicit approval in the source row")
                reviewer = policy["reviewer_for"](row) if approved else None
                if approved and not reviewer:
                    gaps.append("reviewer")
                provenance = {k: v for k, v in row.items()
                              if k not in (col["actual"], col["reference"], col["rationale"])}
                out.append(build(
                    dataset, row[col["document_id"]], row[col["field"]],
                    json.loads(row[col["reference"]]), json.loads(row[col["actual"]]),
                    scope=policy["scope"], assessment_rules=policy["assessment_rules"],
                    context=policy["context_for"](row), runs=policy["runs_for"](row),
                    evidence=policy.get("evidence_for", lambda r: [])(row),
                    status="approved" if approved else "pending",
                    decision_kind=policy["kind_for"](row) if approved else "unknown",
                    proposed_outcome=row.get(col["proposed"]) or None,
                    approved_outcome=outcome if approved else None,
                    rationale=row.get(col["rationale"], ""), reviewer=reviewer,
                    created_at=row.get(col["created"]) or None,
                    approved_at=(row.get(col["approved_at"]) or None) if approved else None,
                    source={"kind": "migration", "format": "decision_record_csv",
                            "file": rel, "file_sha256": sha, "key": key},
                    provenance=provenance, provenance_gaps=gaps, action="import"))
            except (KeyError, ValueError, es.AssessmentError) as exc:
                problems.append({"source": key, "problem": str(exc)})
    return out, problems


def proposals_json(dataset: dataset_spec.Dataset, path: Path, policy: dict) -> tuple:
    """Pending proposals; never approved by the import.

    ``policy`` keys: ``reference_for(proposal)`` (scored reference or raises
    KeyError), ``context_for(proposal)``, ``runs_for(proposal)``,
    ``evidence_for(proposal)`` (optional),
    ``kind`` (e.g. ``ai_proposal``), ``author_gap`` (text or None),
    ``assessment_rules``, ``scope``.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    sha, rel = _sha(path), _rel(dataset, path)
    kinds = matching.kinds_for(dataset.fields)
    out, problems = [], []
    for p in data["proposals"]:
        key = f"{rel}#{json.dumps(p['value_key'], ensure_ascii=False)}"
        try:
            doc, field, value_json = p["value_key"]
            actual = json.loads(value_json)
            if matching.key(matching.normalize(field, actual, kinds)) != value_json:
                raise es.AssessmentError("value key is not a normalised value")
            if p.get("approval_status") not in (None, "pending"):
                problems.append({"source": key, "problem": (
                    f"approval_status {p.get('approval_status')!r} without approval "
                    "provenance; imported as pending")})
            gaps = [policy["author_gap"]] if policy.get("author_gap") else []
            out.append(build(
                dataset, doc, field, policy["reference_for"](p), actual,
                scope=policy["scope"], assessment_rules=policy["assessment_rules"],
                context=policy["context_for"](p), runs=policy["runs_for"](p),
                evidence=policy.get("evidence_for", lambda r: [])(p),
                status="pending", decision_kind=policy["kind"],
                proposed_outcome=p["assessment"], approved_outcome=None,
                rationale=p.get("justification", ""), reviewer=None,
                created_at=data.get("created"), approved_at=None,
                source={"kind": "migration", "format": "proposals_json", "file": rel,
                        "file_sha256": sha, "key": key},
                provenance={k: v for k, v in p.items()
                            if k not in ("value_key", "justification")}
                | {"file_status": data.get("status"),
                   "file_approval_status": data.get("approval_status")},
                provenance_gaps=gaps, action="import"))
        except (KeyError, ValueError, es.AssessmentError) as exc:
            problems.append({"source": key, "problem": str(exc)})
    return out, problems


def value_review_json(dataset: dataset_spec.Dataset, folder: Path, policy: dict) -> tuple:
    """Bound value reviews (``review_status == "verified"``) as approved records.

    Reviewer and dates are not part of the format; they are listed as
    provenance gaps unless ``policy`` supplies them. ``policy`` keys:
    ``kind``, ``gaps`` (list), ``assessment_rules``, ``scope``,
    ``provenance`` (extra dict).
    """
    out, problems = [], []
    for path in sorted(folder.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        sha, rel = _sha(path), _rel(dataset, path)
        if data.get("review_status") != "verified":
            problems.append({"source": rel, "problem": "review_status is not verified; "
                                                       "not applied historically, skipped"})
            continue
        for field, r in data.get("extraction", {}).items():
            key = f"{rel}#{field}"
            try:
                items = {"kind": "value_review"}
                for k in ("matches", "approved_actual_variants"):
                    if k in r:
                        items[k] = r[k]
                out.append(build(
                    dataset, data["document_id"], field, r["reviewed_expected_value"],
                    r["reviewed_actual_value"], scope=policy["scope"],
                    assessment_rules=policy["assessment_rules"],
                    context=es.context_spec("none", None, policy.get(
                        "context_basis", "bound to the exact reviewed value")),
                    status="approved", decision_kind=policy["kind"],
                    proposed_outcome=None, approved_outcome=r["status"],
                    item_decisions=items, rationale=r.get("note", ""),
                    reviewer=None, created_at=None, approved_at=None,
                    source={"kind": "migration", "format": "value_review_json", "file": rel,
                            "file_sha256": sha, "key": key},
                    provenance={"review_status": data["review_status"],
                                **policy.get("provenance", {})},
                    provenance_gaps=list(policy.get("gaps", [])), action="import"))
            except (KeyError, ValueError, es.AssessmentError) as exc:
                problems.append({"source": key, "problem": str(exc)})
    return out, problems


# --------------------------------------------------------------------------
# Import with summary
# --------------------------------------------------------------------------

def migrate(store: es.AssessmentStore, sources: list[dict]) -> dict:
    """Import adapter output into ``store``; returns a migration summary.

    ``sources``: [{"name", "format", "files", "assessments", "problems"}].
    """
    summary = {"sources": [], "store_before": store.summary()}
    for src in sources:
        results = Counter()
        conflicts, changed = [], []
        for rec in src["assessments"]:
            res = store.import_assessment(rec)
            results[res["result"]] += 1
            if res["result"] == "conflict":
                conflicts.append({"source": rec["source"]["key"], "existing": res["existing"]})
            elif res["result"] == "source_changed":
                changed.append({"source": rec["source"]["key"], "existing": res["existing"]})
        recs = src["assessments"]
        summary["sources"].append({
            "name": src["name"], "format": src["format"], "files": src["files"],
            "read": len(recs) + len(src["problems"]),
            "converted": len(recs), "imported": results["added"],
            "duplicates": results["duplicate"], "conflicts": conflicts,
            "source_changed": changed,
            "not_migrated_reliably": src["problems"],
            "by_status": dict(Counter(r["status"] for r in recs)),
            "by_decision_kind": dict(Counter(f"{r['status']}/{r['decision_kind']}"
                                             for r in recs)),
            "by_outcome": dict(Counter(r["approved_outcome"] or r["proposed_outcome"]
                                       for r in recs)),
            "incomplete_provenance": sum(bool(r["provenance_gaps"]) for r in recs),
            "provenance_gaps": dict(Counter(g for r in recs for g in r["provenance_gaps"])),
            "without_source_evidence": sum(not r["evidence"] for r in recs),
            "context_dependency": dict(Counter(r["context"]["dependency"] for r in recs)),
            "layers": dict(Counter(r["layer"] for r in recs if r["layer"])),
        })
    summary["store_after"] = store.summary()
    summary["store_conflicts"] = store.conflicts()
    return summary


def context_from_runs(dataset: dataset_spec.Dataset, run_dirs: list[str]) -> dict | None:
    """The common input context of runs, or ``None`` if they disagree or are unknown."""
    seen = set()
    for run_dir in run_dirs:
        path = dataset.root / run_dir / "run.json"
        if not path.is_file():
            return None
        run = json.loads(path.read_text(encoding="utf-8"))
        seen.add((run.get("input_text_path"), run.get("input_text_sha256"), run.get("truncated")))
    if len(seen) != 1:
        return None
    path, sha, truncated = seen.pop()
    return {"input_path": path, "input_sha256": sha, "truncated": truncated}


def runs_by_label(dataset: dataset_spec.Dataset, batches: dict[str, list[str]],
                  select: Callable) -> dict[tuple, str]:
    """{(label, document, repetition): run_dir} via ``select(dataset, batch_ids)``."""
    out = {}
    for label, ids in batches.items():
        for slot in select(dataset, ids):
            out[(label, slot["document_id"], slot["repetition"])] = slot["run_dir"]
    return out
