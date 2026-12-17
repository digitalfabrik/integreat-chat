import argparse
import csv
import json
from collections import Counter
from pathlib import Path

from matching import ABSENT, compare_field, empty, list_scores

parser = argparse.ArgumentParser()
parser.add_argument("--dataset", type=Path,
                    help="Score only approved references from this dataset.")
parser.add_argument("--id-column", help="Document ID column in review_queue.csv.")
parser.add_argument("--status-column", help="Approval column in review_queue.csv.")
parser.add_argument("--output", type=Path, help="New directory for the dataset report.")
parser.add_argument("--extraction-only", action="store_true",
                    help="Score extracted fields only; the document type was an input.")
args = parser.parse_args()
BASE = args.dataset.resolve() if args.dataset else Path(__file__).resolve().parent
if args.dataset and not args.output:
    parser.error("--dataset requires --output (a new report directory)")
if args.extraction_only and not args.dataset:
    parser.error("--extraction-only requires --dataset")
if not args.dataset and (args.output or args.id_column or args.status_column):
    parser.error("--output and queue column options require --dataset")
REPORTS = args.output if args.dataset else BASE / "reports"


def approved_queue():
    with (BASE / "reports/review_queue.csv").open(encoding="utf-8-sig", newline="") as fp:
        reader = csv.DictReader(fp)
        columns = reader.fieldnames or []
        id_col = args.id_column or "document_id"
        status_col = args.status_column or (
            "review_status" if "review_status" in columns else "status"
        )
        if not {id_col, status_col}.issubset(columns):
            parser.error(f"Queue columns: {columns}; specify --id-column and --status-column")
        result = {}
        for row in reader:
            doc = row[id_col].strip().casefold()
            if not doc or doc in result:
                parser.error(f"Empty or duplicate document ID in review queue: {doc!r}")
            result[doc] = row[status_col].strip().casefold() == "approved"
        return result


queue = approved_queue() if args.dataset else None
REPORTS.mkdir(parents=True, exist_ok=queue is None)
extraction_failures = []
eligible_fields = 0
evaluated_docs = 0
used_refs = set()

VALID = {"correct", "missing", "incorrect", "extra"}

classification_results = []
extraction_results = []
errors = []
provisional = []

def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


excluded = []


def apply_exclusions(expected):
    """Drop reference parts that must not be scored (EVALUATION_RULES.md).

    ``scoring_exclusions.not_evaluated``: {field: reason} -- undeterminable
    fields, never scored. ``scoring_exclusions.extractor_only``: {field:
    {"items": [indexes], "reason": ...}} -- outside the effective extractor
    input; dropped only with --extraction-only (no "items": whole field).
    """
    rules = expected.get("scoring_exclusions", {})
    fields = dict(expected["extracted_data"])
    for field, reason in rules.get("not_evaluated", {}).items():
        if field in fields:
            del fields[field]
            excluded.append((expected["document_id"], field, "field", reason))
    if args.extraction_only:
        for field, rule in rules.get("extractor_only", {}).items():
            if field not in fields:
                continue
            items = rule.get("items")
            if items is None:
                del fields[field]
                excluded.append((expected["document_id"], field, "field", rule.get("reason", "")))
            else:
                drop = set(items)
                fields[field] = [v for i, v in enumerate(fields[field]) if i not in drop]
                excluded.append((expected["document_id"], field, f"items {sorted(drop)}",
                                 rule.get("reason", "")))
    return {**expected, "extracted_data": fields}

def display(value):
    return json.dumps(value, ensure_ascii=False)

def md(value):
    return str(value).replace("|", "\\|").replace("\n", " ")

for expected_path in sorted((BASE / "expected").glob("*.json")):
    file_stem = expected_path.stem

    actual_path = BASE / "responses" / f"{file_stem}.json"
    review_path = BASE / "reviews" / f"{file_stem}.json"

    if queue is not None and not queue.get(file_stem.casefold(), False):
        continue
    expected = apply_exclusions(load(expected_path))
    doc_id = expected["document_id"]
    if queue is not None and doc_id.casefold() != file_stem.casefold():
        raise ValueError(f"Reference ID mismatch: {file_stem} vs {doc_id}")
    used_refs.add(file_stem.casefold())
    eligible_fields += len(expected["extracted_data"])
    if not actual_path.exists() and queue is not None:
        extraction_failures.append(doc_id)
        errors.append({"document_id": doc_id, "section": "processing", "field": "response",
                           "status": "missing_response", "expected": "valid response", "actual": "absent"})
        continue
    if not actual_path.exists():
        raise FileNotFoundError(f"Missing response: {actual_path}")

    try:
        actual = load(actual_path)
    except (UnicodeDecodeError, json.JSONDecodeError):
        actual = None
    cls = actual.get("classification") if isinstance(actual, dict) else None
    cls_valid = isinstance(cls, dict) and isinstance(cls.get("type"), str)
    if not isinstance(actual, dict) or not (cls_valid or args.extraction_only):
        extraction_failures.append(doc_id)
        errors.append({"document_id": doc_id, "section": "processing", "field": "response",
                           "status": "invalid_response", "expected": "valid pipeline response", "actual": "invalid"})
        continue
    if queue is not None and str(actual.get("document_id", doc_id)).casefold() != doc_id.casefold():
        raise ValueError(f"Response ID mismatch: {actual_path}")
    review = load(review_path) if review_path.exists() else {}
    evaluated_docs += 1

    if review.get("review_status") == "provisional":
        provisional.append(doc_id)

    expected_type = expected["classification"]["type"]
    actual_type = None if args.extraction_only else actual["classification"]["type"]

    if not args.extraction_only:
        classification_results.append(
            (doc_id, expected_type, actual_type)
        )

    if not args.extraction_only and expected_type != actual_type:
        errors.append({
            "document_id": doc_id,
            "section": "classification",
            "field": "type",
            "status": "incorrect",
            "expected": display(expected_type),
            "actual": display(actual_type),
        })

    actual_fields = actual.get("extracted_data")
    if not isinstance(actual_fields, dict) or not actual_fields:
        extraction_failures.append(doc_id)
        errors.append({"document_id": doc_id, "section": "processing", "field": "extracted_data",
                           "status": "unusable_extraction", "expected": "non-empty object",
                           "actual": display(actual_fields)})
        continue
    for field, expected_value in expected["extracted_data"].items():
        actual_value = actual_fields.get(field)
        field_review = (
            review.get("extraction", {}).get(field, {})
            if review.get("review_status") == "verified" else {}
        )
        status = compare_field(
            field, expected_value,
            actual_fields.get(field, ABSENT), field_review,
        )

        extraction_results.append({
            "document_id": doc_id,
            "stem": file_stem,
            "field": field,
            "status": status,
            "expected": expected_value,
            "actual": actual_value,
        })

        if status != "correct":
            errors.append({
                "document_id": doc_id,
                "section": "extraction",
                "field": field,
                "status": status,
                "expected": display(expected_value),
                "actual": display(actual_value) if field in actual_fields else "<absent>",
            })

# Classification metrics
n = len(classification_results)
correct_classes = sum(
    expected == actual
    for _, expected, actual in classification_results
)

class_accuracy = correct_classes / n if n else float("nan")
class_error = 1 - class_accuracy if n else float("nan")

labels = sorted({
    label
    for _, expected, actual in classification_results
    for label in (expected, actual)
})

class_metrics = []

for label in labels:
    tp = sum(e == label and a == label for _, e, a in classification_results)
    fp = sum(e != label and a == label for _, e, a in classification_results)
    fn = sum(e == label and a != label for _, e, a in classification_results)
    tn = n - tp - fp - fn

    precision = tp / (tp + fp) if tp + fp else float("nan")
    recall = tp / (tp + fn) if tp + fn else float("nan")
    f1 = 2 * tp / (2 * tp + fp + fn) if 2 * tp + fp + fn else float("nan")

    class_metrics.append((label, tp, fp, fn, tn, precision, recall, f1))

macro_f1 = sum(row[7] for row in class_metrics) / len(class_metrics) if class_metrics else float("nan")

# Extraction metrics
counts = Counter(row["status"] for row in extraction_results)

checked = sum(counts[s] for s in VALID | {"partial"})
correct = counts["correct"]

deadline = Counter()
tp = fp = fn = 0
for row in extraction_results:
    status, exp, act = row["status"], row["expected"], row["actual"]
    if status not in VALID | {"partial"}:
        continue
    if row["field"] == "deadline_detected" and type(exp) is bool:
        if type(act) is not bool:
            deadline["invalid_or_missing"] += 1
            fn += int(exp)
            continue
        label = {(True, True): "TP", (False, True): "FP",
                 (True, False): "FN", (False, False): "TN"}[exp, act]
        deadline[label] += 1
        tp += int(label == "TP")
        fp += int(label == "FP")
        fn += int(label == "FN")
    else:
        tp += int(status == "correct" and not empty(exp))
        fp += int(status in {"incorrect", "extra", "partial"} and not empty(act))
        fn += int(status in {"incorrect", "missing", "partial"} and not empty(exp))

precision = tp / (tp + fp) if tp + fp else float("nan")
recall = tp / (tp + fn) if tp + fn else float("nan")
f1 = 2 * tp / (2 * tp + fp + fn) if 2 * tp + fp + fn else float("nan")
error_rate = (checked - correct) / checked if checked else float("nan")


# List-item evaluation: recompute one-to-one matching for this response.
list_item_results = []
unreviewed_lists = 0
for row in extraction_results:
    if not isinstance(row["expected"], list):
        continue
    stem = row["stem"]
    review_path = BASE / "reviews" / f"{stem}.json"
    review = load(review_path) if review_path.exists() else {}
    field_review = (
        review.get("extraction", {}).get(row["field"], {})
        if review.get("review_status") == "verified" else {}
    )
    counts_for_list = list_scores(
        row["field"], row["expected"],
        [] if empty(row["actual"]) else row["actual"], field_review,
    )
    if counts_for_list is None or row["status"] in {"unreviewed", "uncertain"}:
        unreviewed_lists += 1
        continue
    # A whole-list approved alternative without individual approved
    # matches cannot establish item-level precision or recall.
    if row["status"] == "correct" and (counts_for_list["fp"] or counts_for_list["fn"]):
        unreviewed_lists += 1
        continue
    list_item_results.append({
        "document_id": row["document_id"], "field": row["field"],
        **counts_for_list,
    })

list_tp = sum(row["tp"] for row in list_item_results)
list_fp = sum(row["fp"] for row in list_item_results)
list_fn = sum(row["fn"] for row in list_item_results)

list_precision = list_tp / (list_tp + list_fp) if list_tp + list_fp else float("nan")
list_recall = list_tp / (list_tp + list_fn) if list_tp + list_fn else float("nan")
list_f1 = (
    2 * list_tp / (2 * list_tp + list_fp + list_fn)
    if 2 * list_tp + list_fp + list_fn else float("nan")
)

# Markdown report
lines = [
    "# Pilot Evaluation Report — #518",
    "",
    f"Documents evaluated: {evaluated_docs}",
    f"Provisional reviews: {', '.join(provisional) if provisional else 'none'}",
    "",
    "## 1. Classification",
    "",
]

if args.extraction_only:
    lines.append("Not evaluated: the document type was supplied as an extractor input.")
else:
    lines += [
        f"- Accuracy: {class_accuracy:.4f}",
        f"- Error rate: {class_error:.4f}",
        f"- Macro-F1: {macro_f1:.4f}",
        "",
        "| Class | TP | FP | FN | TN | Precision | Recall | F1 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]

    for label, ctp, cfp, cfn, ctn, cp, cr, cf in class_metrics:
        lines.append(
            f"| {md(label)} | {ctp} | {cfp} | {cfn} | {ctn} | "
            f"{cp:.4f} | {cr:.4f} | {cf:.4f} |"
        )

    lines += [
        "",
        "### Confusion matrix",
        "",
        "| Expected / Actual | " + " | ".join(md(x) for x in labels) + " |",
        "|---|" + "---:|" * len(labels),
    ]

    for expected_label in labels:
        cells = [
            str(sum(e == expected_label and a == actual_label
                    for _, e, a in classification_results))
            for actual_label in labels
        ]
        lines.append(f"| {md(expected_label)} | " + " | ".join(cells) + " |")

lines += [
    "",
    "## 2. Extraction",
    "",
    f"- Reference fields: {eligible_fields}",
    f"- Excluded from scoring: {len(excluded)}"
    + "".join(f"\n  - {d} {f} ({kind}): {reason}" for d, f, kind, reason in excluded),
    f"- Unusable or missing extraction responses: {len(extraction_failures)}",
    f"- Partial: {counts['partial']}",
    f"- Uncertain: {counts['uncertain']}",
    (f"- deadline_detected: TP={deadline['TP']}, FP={deadline['FP']}, "
    f"FN={deadline['FN']}, TN={deadline['TN']}; invalid/missing={deadline['invalid_or_missing']}"),
    f"- Checked fields: {checked}",
    f"- Evaluation coverage: {checked}/{eligible_fields}",
    f"- Correct: {counts['correct']}",
    f"- Missing: {counts['missing']}",
    f"- Incorrect: {counts['incorrect']}",
    f"- Extra: {counts['extra']}",
    f"- Unreviewed: {counts['unreviewed']}",
    f"- Precision: {precision:.4f}",
    f"- Recall: {recall:.4f}",
    f"- F1: {f1:.4f}",
    f"- Error rate: {error_rate:.4f}",
    "",
     "Metrics are field-level. Text uses whitespace normalization; prose fields also ignore one final period after an alphabetic word (not numeric endings or ellipses). Review references remain exactly bound; deadline_date accepts ISO, DD.MM.YYYY and DD/MM/YYYY.",
    "New free-text or list paraphrases require review. Only value-bound verified reviews may establish semantic matches.",
     "Unreviewed fields are excluded from metrics; consult evaluation coverage. nan means undefined.",
    "Unannotated fields are not evaluated. These results are not full-document quality estimates.",
    "Correctly absent values count towards field accuracy, not positive TP.",
    "",
    "## 3. Individual errors and fields requiring review",
    "",
    "| Document | Section | Field | Status | Expected | Actual |",
    "|---|---|---|---|---|---|",
]

for row in errors:
    lines.append(
        f"| {md(row['document_id'])} | {row['section']} | "
        f"{row['field']} | {row['status']} | "
        f"{md(row['expected'])} | {md(row['actual'])} |"
    )

if not errors and not evaluated_docs:
    lines.append("| — | — | — | No evaluated responses | — | — |")
elif not errors:
    lines.append("| — | — | — | No errors | — | — |")


# Insert list-item metrics before the individual errors section
section_index = lines.index(
    "## 3. Individual errors and fields requiring review"
)

list_section = [
    "",
    "### List-item evaluation",
    "",
    f"- Evaluated list fields: {len(list_item_results)}",
    f"- List fields excluded from item metrics: {unreviewed_lists}",
    f"- TP: {list_tp}",
    f"- FP: {list_fp}",
    f"- FN: {list_fn}",
    f"- Precision: {list_precision:.4f}",
    f"- Recall: {list_recall:.4f}",
    f"- F1: {list_f1:.4f}",
    "",
    "| Document | Field | TP | FP | FN |",
    "|---|---|---:|---:|---:|",
]

for row in list_item_results:
    list_section.append(
        f"| {md(row['document_id'])} | {md(row['field'])} | "
        f"{row['tp']} | {row['fp']} | {row['fn']} |"
    )

lines[section_index:section_index] = list_section

if queue is not None:
    approved = {doc for doc, ok in queue.items() if ok}
    missing_refs = sorted(approved - used_refs)
    lines[2:2] = [
        (f"E2 review queue: {len(queue)}; approved: {len(approved)}; "
        f"not approved: {len(queue) - len(approved)}."),
        f"Approved but missing reference file: {', '.join(missing_refs) or 'none'}.",
        "",
    ]
    if not checked:
        lines.insert(2, "No scored extraction fields; extraction quality is not established.")
report_path = REPORTS / "pilot_report.md"
report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

csv_path = REPORTS / "errors.csv"
with csv_path.open("w", encoding="utf-8", newline="") as f:
    writer = csv.DictWriter(
        f,
        fieldnames=["document_id", "section", "field", "status", "expected", "actual"],
    )
    writer.writeheader()
    writer.writerows(errors)

print("Documents:", n)
print("Classification accuracy:", round(class_accuracy, 4))
print("Classification macro-F1:", round(macro_f1, 4))
print("Extraction checked fields:", checked)
print("Extraction status counts:", dict(counts))
print("Extraction precision:", round(precision, 4))
print("Extraction recall:", round(recall, 4))
print("Extraction F1:", round(f1, 4))
print("Extraction error rate:", round(error_rate, 4))
print("Unreviewed fields:", counts["unreviewed"])

print("List-item TP:", list_tp)
print("List-item FP:", list_fp)
print("List-item FN:", list_fn)
print("List-item precision:", round(list_precision, 4))
print("List-item recall:", round(list_recall, 4))
print("List-item F1:", round(list_f1, 4))
print("Report:", report_path)
print("Errors:", csv_path)
