"""Adapters for existing semantic assessments (#518, stage S3).

Semantic decisions are *value-bound*: they apply to one (document, field,
normalised response value). This module reads existing decision files into a
common shape; it never writes, approves or changes a decision (the full
assessment store is stage S4).

Common shape (one entry per value key)::

    {"outcome": "correct" | "partial" | ..., "status": "approved" | "pending",
     "source": "<file name>", "provenance": {...}, "rationale": "..."}

Only entries with ``status == "approved"`` may become an outcome; pending
proposals are carried as ``assessment.proposed_outcome`` and are used only for
explicitly *provisional* figures.
"""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Callable
from pathlib import Path

import matching

VALUE_OUTCOMES = ("correct", "partial", "missing", "incorrect", "extra")


def value_key(document_id: str, field: str, actual: object,
              kinds: matching.Kinds = matching.DEFAULT_KINDS) -> tuple[str, str, str]:
    """(document, field, canonical normalised value) - the binding of a decision."""
    return (document_id, field, matching.key(matching.normalize(field, actual, kinds)))


def load_approved_csv(path: Path, kinds: matching.Kinds = matching.DEFAULT_KINDS,
                      columns: dict | None = None) -> dict[tuple, dict]:
    """Approved value assessments from a CSV decision record.

    ``columns`` maps roles to column names (defaults: the pilot final record).
    A row is accepted only when the approval column equals the approval value
    and the explicit-approval column (if configured) equals its value; other
    rows are ignored and counted in ``load_approved_csv.ignored``. Conflicting
    decisions for one value key raise ``ValueError``.
    """
    col = {"document_id": "document_id", "field": "field", "actual": "actual_response",
           "outcome": "final_assessment", "approval": "approval_status",
           "approval_value": "approved", "explicit": "explicit_human_approval",
           "explicit_value": "yes", "rationale": "rationale",
           "provenance": ["record_version", "queue_row", "decision_basis",
                          "approval_route", "approval_date", "approved_by", "error_type"],
           **(columns or {})}
    out: dict[tuple, dict] = {}
    ignored = 0
    with path.open(encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            if row.get(col["approval"], "").strip() != col["approval_value"] or (
                    col.get("explicit") and
                    row.get(col["explicit"], "").strip() != col["explicit_value"]):
                ignored += 1
                continue
            outcome = row[col["outcome"]].strip()
            if outcome not in VALUE_OUTCOMES:
                raise ValueError(f"{path.name}: invalid outcome {outcome!r}")
            k = value_key(row[col["document_id"]], row[col["field"]],
                          json.loads(row[col["actual"]]), kinds)
            entry = {"outcome": outcome, "status": "approved", "source": path.name,
                     "provenance": {c: row.get(c) for c in col["provenance"] if c in row},
                     "rationale": row.get(col["rationale"], "")}
            if k in out and out[k]["outcome"] != outcome:
                raise ValueError(f"{path.name}: conflicting decisions for {k[:2]}")
            out[k] = entry
    load_approved_csv.ignored = ignored
    return out


def load_proposals_json(path: Path) -> dict[tuple, dict]:
    """Pending proposals: ``{"proposals": [{"value_key": [doc, field, key],
    "assessment": ..., "approval_status": ...}]}``.

    Every entry is returned with ``status == "pending"`` unless its own
    ``approval_status`` is ``approved`` (this adapter never approves).
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    out: dict[tuple, dict] = {}
    for p in data["proposals"]:
        k = tuple(p["value_key"])
        if p["assessment"] not in VALUE_OUTCOMES:
            raise ValueError(f"{path.name}: invalid proposed outcome {p['assessment']!r}")
        status = "approved" if p.get("approval_status") == "approved" else "pending"
        out[k] = {"outcome": p["assessment"], "status": status, "source": path.name,
                  "provenance": {"approval_status": p.get("approval_status"),
                                 "file_status": data.get("approval_status")},
                  "rationale": p.get("justification", "")}
    return out


def always_compatible(record: dict, entry: dict) -> bool:
    return True


def context_rule(pattern: str, same_context: Callable[[dict], bool]) -> Callable:
    """Compatibility rule for reusing a decision made on another input.

    A decision whose rationale matches ``pattern`` depended on the input
    context (e.g. truncation); it is reused only if ``same_context(record)``.
    """
    regex = re.compile(pattern, re.IGNORECASE)

    def compatible(record: dict, entry: dict) -> bool:
        return not regex.search(entry.get("rationale") or "") or same_context(record)

    return compatible


def dict_resolver(approved: dict, proposals: dict,
                  compatible: Callable = always_compatible) -> Callable:
    """Resolver over value-keyed dictionaries (S3 behaviour, kept for the
    legacy adapters): approved entry if ``compatible``, else proposal."""

    def resolve(rec: dict) -> None:
        vk = tuple(rec["details"]["value_key"])
        entry = approved.get(vk)
        if entry and compatible(rec, entry):
            rec.update(outcome=entry["outcome"], outcome_basis="approved_assessment",
                       assessment={"status": "approved", "source": entry["source"],
                                   "proposed_outcome": None,
                                   "provenance": entry["provenance"]})
            rec["details"]["assessment_resolution"] = {"verdict": "reused"}
            return
        if entry:
            rec["details"]["approved_assessment_not_reused"] = entry["provenance"]
        prop = proposals.get(vk)
        if prop and prop["status"] == "approved":
            rec.update(outcome=prop["outcome"], outcome_basis="approved_assessment",
                       assessment={"status": "approved", "source": prop["source"],
                                   "proposed_outcome": None, "provenance": prop["provenance"]})
            rec["details"]["assessment_resolution"] = {"verdict": "reused"}
        elif prop:
            rec.update(outcome_basis="pending_assessment",
                       assessment={"status": "pending", "source": prop["source"],
                                   "proposed_outcome": prop["outcome"],
                                   "provenance": prop["provenance"]})
            rec["details"]["assessment_resolution"] = {"verdict": "pending"}
        else:
            rec["outcome_basis"] = "unresolved"
            rec["details"]["assessment_resolution"] = {
                "verdict": "returned_to_review" if entry else "no_assessment"}

    return resolve
