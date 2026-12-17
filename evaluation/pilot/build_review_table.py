"""Build one review table from all independent annotations (#518).

Reads ``<dataset>/independent_annotations/*.json`` and writes
``<dataset>/reports/annotation_review.csv`` with one row per document and
field (proposed value, field status, page evidence, uncertainty and the
question for the human reviewer), plus one ``(document)`` row per document for
classification and document-level notes. Model drafts and responses are not
read, so the table does not anchor the reviewer on model output. The review
queue's approval columns are copied for reference; nothing is approved here.
"""

import argparse
import csv
import json
from pathlib import Path

import historical_profile

DEFAULT_DATASET = historical_profile.dataset()  # local profile (historical tool)
FIELDS = ["authority", "topic", "required_action", "requested_documents",
          "deadline_detected", "deadline_date", "deadline_text", "consequences",
          "appointment", "legal_procedure"]
COLUMNS = ["review_order", "document_id", "unresolved_in_document", "review_status",
           "expected_type", "field", "proposed_value", "field_status", "source_evidence",
           "uncertain", "issue_group", "uncertainty_and_question"]
DOC_NOTE_SKIP_EXTRA = {"revision_changes", "leaflet_items_decision", "revision_review"}
DOC_NOTE_SKIP = DOC_NOTE_SKIP_EXTRA | {"status", "method", "sources", "field_status", "uncertain_fields",
                 "classification_source", "conventions_applied"}


def as_text(value: object) -> str:
    if isinstance(value, list):
        return " | ".join(str(v) for v in value) if value else "[]"
    if value is None:
        return "null"
    return json.dumps(value, ensure_ascii=False) if isinstance(value, bool) else str(value)


def issue_group(field: str, status: str, text: str) -> str:
    """Group recurring methodological issues so similar decisions are reviewed together."""
    lowered = text.casefold()
    if status == "undeterminable":
        return "undeterminable (excluded from scoring, convention 8)"
    if field == "(document)":
        return "classification proposal" if "proposed_classification_correction" in text \
            else "document notes"
    if "20,000" in lowered or "beyond the" in lowered:
        return "beyond extractor input (convention 7)"
    if any(k in lowered for k in ("leaflet", "merkblatt", "mitteilung", "belehrung")):
        return "leaflet scope (convention 1)"
    if field == "legal_procedure":
        return "legal_procedure composition"
    if field == "consequences":
        return "consequence scope or granularity"
    if field in ("required_action", "requested_documents"):
        return "required action / document request scope"
    if field.startswith("deadline"):
        return "deadline wording"
    return "other"


def build(dataset: Path) -> list[dict]:
    with (dataset / "reports" / "review_queue.csv").open(encoding="utf-8-sig") as stream:
        queue = {r["document_id"]: r for r in csv.DictReader(stream)}
    rows = []
    for path in sorted((dataset / "independent_annotations").glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        doc = data["document_id"]
        notes = data.get("annotation_notes", {})
        uncertain = notes.get("uncertain_fields", {})
        status = queue.get(doc, {}).get("review_status", "not in queue")
        doc_type = data.get("classification", {}).get("type")
        doc_notes = {k: v for k, v in notes.items() if k not in DOC_NOTE_SKIP}
        field_status = notes.get("field_status", {})
        unresolved = sorted(f for f in uncertain
                            if field_status.get(f) != "undeterminable" and f in FIELDS)
        cls_open = "proposed_classification_correction" in doc_notes or (
            "classification_check" in doc_notes
            and doc_notes["classification_check"].get("agrees_with_document") is not True)
        note_text = json.dumps(doc_notes, ensure_ascii=False)
        doc_rows = [{"document_id": doc, "review_status": status, "expected_type": doc_type,
                     "field": "(document)", "proposed_value": "",
                     "field_status": "", "source_evidence": "",
                     "uncertain": "yes" if cls_open else "",
                     "issue_group": issue_group("(document)", "", note_text),
                     "uncertainty_and_question": note_text}]
        for field in FIELDS:
            doc_rows.append({
                "document_id": doc, "review_status": status, "expected_type": doc_type,
                "field": field,
                "proposed_value": as_text(data["extracted_data"].get(field)),
                "field_status": notes.get("field_status", {}).get(field, ""),
                "source_evidence": notes.get("sources", {}).get(field, ""),
                "uncertain": "yes" if field in uncertain else "no",
                "issue_group": issue_group(field, field_status.get(field, ""),
                                           uncertain.get(field, ""))
                if field in uncertain or field_status.get(field) == "undeterminable" else "",
                "uncertainty_and_question": uncertain.get(field, ""),
            })
        for row in doc_rows:
            row["unresolved_in_document"] = len(unresolved) + int(cls_open)
        rows.extend(doc_rows)
    # Documents without unresolved fields first; within a tie, by document ID.
    order = sorted({r["document_id"]: r["unresolved_in_document"] for r in rows}.items(),
                   key=lambda item: (item[1], item[0]))
    rank = {doc: i for i, (doc, _) in enumerate(order, 1)}
    for row in rows:
        row["review_order"] = rank[row["document_id"]]
    rows.sort(key=lambda r: (r["review_order"], r["field"] != "(document)"))
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    args = parser.parse_args()
    rows = build(args.dataset)
    out = args.dataset / "reports" / "annotation_review.csv"
    with out.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    docs = len({r["document_id"] for r in rows})
    flagged = sum(r["uncertain"] == "yes" and r["field"] != "(document)" for r in rows)
    print(f"{out}: {docs} documents, {flagged} uncertain fields")


if __name__ == "__main__":
    main()
