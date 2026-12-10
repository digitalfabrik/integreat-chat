"""Stage independent annotations as review drafts for review.py (#518).

review.py approves ``expected_drafts/<id>.json`` interactively (open the
original, type ``APPROVE <id>``) and copies the whole JSON to ``expected/``.
This script only prepares those drafts; it never approves anything and never
touches ``expected/`` or the review queue.

For each selected pending document it:
- archives the existing (model-derived) draft once to
  ``expected_drafts_history/<id>.model_draft.json``;
- writes the draft from ``independent_annotations/<id>.json`` with
  ``scoring_exclusions`` taken from ``scoring_exclusions_proposed``;
- validates what review.py validates (10 fields, type = queue expected_type,
  document ID, filename).

Default is a dry run; pass ``--write`` to stage. ``--verify`` checks approved
references: their scoring exclusions must equal the annotation's proposal.
"""

import argparse
import csv
import json
import shutil
import sys
from pathlib import Path

# Dataset root (unchanged location; the script moved to evaluation/pilot/ in S1).
ROOT = Path(__file__).resolve().parents[1] / "datasets" / "e2_28"
FIELDS = ["authority", "topic", "required_action", "requested_documents",
          "deadline_detected", "deadline_date", "deadline_text", "consequences",
          "appointment", "legal_procedure"]


def queue(root: Path) -> dict:
    with (root / "reports/review_queue.csv").open(encoding="utf-8", newline="") as f:
        return {r["document_id"]: r for r in csv.DictReader(f)}


def build_draft(annotation: dict, row: dict) -> dict:
    notes = annotation["annotation_notes"]
    draft = {
        "document_id": annotation["document_id"],
        "filename": row["filename"],
        "classification": {"type": annotation["classification"]["type"]},
        "extracted_data": {f: annotation["extracted_data"][f] for f in FIELDS},
        "scoring_exclusions": notes.get("scoring_exclusions_proposed",
                                        {"not_evaluated": {}, "extractor_only": {}}),
        "annotation_notes": notes,
    }
    problems = []
    if list(annotation["extracted_data"]) != FIELDS:
        problems.append("extracted_data must have exactly the 10 fields")
    if draft["classification"]["type"] != row["expected_type"]:
        problems.append(f"type {draft['classification']['type']!r} != queue "
                        f"{row['expected_type']!r} (approve a type correction in the queue first)")
    for field in draft["scoring_exclusions"].get("not_evaluated", {}):
        if notes.get("field_status", {}).get(field) != "undeterminable":
            problems.append(f"not_evaluated field {field} is not undeterminable")
    for field, rule in draft["scoring_exclusions"].get("extractor_only", {}).items():
        values = draft["extracted_data"][field]
        if any(i >= len(values) for i in rule.get("items", [])):
            problems.append(f"extractor_only index out of range for {field}")
    return draft, problems


def stage(root: Path, documents: list[str], write: bool) -> int:
    rows, failures = queue(root), 0
    history = root / "expected_drafts_history"
    for doc in documents:
        row = rows.get(doc)
        if row is None or row["review_status"] != "pending":
            print(f"{doc}: skipped (not pending)")
            continue
        annotation_path = root / "independent_annotations" / f"{doc}.json"
        if not annotation_path.is_file():
            print(f"{doc}: skipped (no independent annotation)")
            continue
        draft, problems = build_draft(json.loads(annotation_path.read_text(encoding="utf-8")), row)
        if problems:
            failures += 1
            print(f"{doc}: NOT STAGED: " + "; ".join(problems))
            continue
        excl = draft["scoring_exclusions"]
        print(f"{doc}: ready; not_evaluated={sorted(excl.get('not_evaluated', {}))} "
              f"extractor_only={ {k: v.get('items', 'field') for k, v in excl.get('extractor_only', {}).items()} }")
        if write:
            target = root / "expected_drafts" / f"{doc}.json"
            history.mkdir(exist_ok=True)
            archived = history / f"{doc}.model_draft.json"
            if target.is_file() and not archived.exists():
                shutil.copy2(target, archived)
            target.write_text(json.dumps(draft, ensure_ascii=False, indent=2) + "\n",
                              encoding="utf-8")
    return failures


def verify(root: Path) -> int:
    failures = 0
    for doc, row in queue(root).items():
        expected = root / "expected" / f"{doc}.json"
        if row["review_status"] != "approved":
            if expected.exists():
                failures += 1
                print(f"{doc}: expected file exists but queue is {row['review_status']!r}")
            continue
        annotation = root / "independent_annotations" / f"{doc}.json"
        if not annotation.is_file():
            print(f"{doc}: approved; no independent annotation to compare")
            continue
        proposed = json.loads(annotation.read_text(encoding="utf-8"))["annotation_notes"] \
            .get("scoring_exclusions_proposed")
        actual = json.loads(expected.read_text(encoding="utf-8")).get("scoring_exclusions")
        ok = proposed is None or proposed == actual
        failures += not ok
        print(f"{doc}: approved; scoring exclusions {'match' if ok else 'DIFFER'}")
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("documents", nargs="*", help="Document IDs (default: all pending)")
    parser.add_argument("--write", action="store_true", help="Stage drafts (default: dry run)")
    parser.add_argument("--verify", action="store_true", help="Check approved references")
    args = parser.parse_args()
    if args.verify:
        return 1 if verify(ROOT) else 0
    documents = args.documents or [d for d, r in queue(ROOT).items()
                                   if r["review_status"] == "pending"]
    return 1 if stage(ROOT, documents, args.write) else 0


if __name__ == "__main__":
    sys.exit(main())
