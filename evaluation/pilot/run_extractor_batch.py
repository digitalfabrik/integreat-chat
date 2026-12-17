"""Batch execution of extractor-only experiments (#518).

Runs B1, B2 and/or B-OCR (see ``run_extractor.EXPERIMENTS``) for every eligible
document, with a configurable number of repetitions. Each single run is the
same ``run_extractor.run_extractor`` call as a manual run and lands in the
usual ``runs/extractor_*`` folder; the batch only plans, records and resumes.

Eligible document: approved reference (review queue + ``expected/<id>.json``),
an input text for the experiment (``b1_text/`` for B1 and B2, ``ocr_text/``
for B-OCR) and a reference type known to production.

Batch state lives in ``<dataset>/runs/batches/<batch_id>/``:

- ``plan.json``: experiments, repetitions, documents, input hashes and the
  production fingerprint (prompt, schema, model, commit). Resuming refuses to
  continue if the fingerprint or an input hash changed.
- ``status.csv``: one appended row per attempt (never rewritten).
- ``predictions.json``: B2 classifier predictions, one per document, made once
  per batch and reused by every repetition and on resume.

``--input-folder`` (evaluation only) replaces the default B-OCR input folder
``ocr_text/`` by another folder of ``<id>.txt`` texts relative to the dataset
(e.g. the document texts of an OCR batch). The folder is recorded in
``plan.json`` and every input hash is checked on resume.

Resume skips every (document, experiment, repetition) that has a ``success`` or
``extraction_failure`` row; ``error`` rows (the runner itself failed) are
retried. ``--retry-failures`` also retries ``extraction_failure`` rows.
"""

import argparse
import asyncio
import csv
import json
import os
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import dataset_spec
import run_extractor as rx

STATUS_FIELDS = ["document_id", "experiment", "repetition", "status", "run_dir",
                 "document_type", "scoring", "error", "finished_at"]
DONE = {"success", "extraction_failure"}
INPUT_FOLDER = {"B1": "b1_text", "B2": "b1_text", "B-OCR": "ocr_text", "B-OCR-PRED": "ocr_text"}


@dataclass
class Classifier:
    """Production classifier entry point, injectable for offline tests."""

    classify: Callable[[str], Awaitable[dict]]
    fingerprint: dict


def production_classifier() -> Classifier:
    """Return the production classifier (Django must already be set up)."""
    from django.conf import settings

    from integreat_chat.bescheidcheck.services import classification
    from integreat_chat.bescheidcheck.static.prompts import Prompts

    return Classifier(
        classify=lambda text: classification.classify_bescheid(document_text=text),
        fingerprint={"classifier_model": settings.BESCHEID_CLASSIFICATION_MODEL,
                     "classifier_prompt_sha256": rx.sha256(Prompts.BESCHEID_CLASSIFICATION)},
    )


def reference_type(dataset: Path, doc_id: str) -> str | None:
    data = json.loads((dataset / "expected" / f"{doc_id}.json").read_text(encoding="utf-8"))
    return data.get("classification", {}).get("type")


def eligible_documents(dataset: Path, experiments: list[str], known_types: frozenset,
                       only: list[str] | None = None,
                       folders: dict[str, str] | None = None,
                       excluded: dict[str, str] | None = None) -> tuple[list[dict], list[dict]]:
    """Return (eligible, skipped) document entries with reasons for skips.

    ``excluded``: {document_id: reason} outside the evaluation cohort (from the
    dataset description); skipped with that reason before any other check.
    """
    folders = {**INPUT_FOLDER, **(folders or {})}
    with (dataset / "reports" / "review_queue.csv").open(encoding="utf-8-sig") as stream:
        ids = [r["document_id"].strip() for r in csv.DictReader(stream)]
    if only:
        unknown = sorted(set(only) - set(ids))
        if unknown:
            raise ValueError(f"Not in review_queue.csv: {', '.join(unknown)}")
        ids = [i for i in ids if i in only]
    eligible, skipped = [], []
    for doc_id in ids:
        if doc_id in (excluded or {}):
            skipped.append({"document_id": doc_id, "reason": excluded[doc_id]})
            continue
        approved, reason = rx.reference_approval(dataset, doc_id)
        if not approved:
            skipped.append({"document_id": doc_id, "reason": reason})
            continue
        doc_type = reference_type(dataset, doc_id)
        if doc_type not in known_types:
            skipped.append({"document_id": doc_id, "reason": f"unknown type {doc_type!r}"})
            continue
        inputs, missing = {}, []
        for experiment in experiments:
            path = dataset / folders[experiment] / f"{doc_id}.txt"
            if path.is_file() and path.read_text(encoding="utf-8").strip():
                inputs[experiment] = {"path": str(path.relative_to(dataset)),
                                      "sha256": rx.sha256(path.read_text(encoding="utf-8"))}
            else:
                missing.append(f"{experiment}: {path.relative_to(dataset)}")
        if missing:
            skipped.append({"document_id": doc_id, "reason": "missing input " + "; ".join(missing)})
            continue
        eligible.append({"document_id": doc_id, "reference_type": doc_type, "inputs": inputs})
    return eligible, skipped


def read_status(batch: Path) -> list[dict]:
    path = batch / "status.csv"
    if not path.is_file():
        return []
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def append_status(batch: Path, row: dict) -> None:
    path = batch / "status.csv"
    new = not path.is_file()
    with path.open("a", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=STATUS_FIELDS)
        if new:
            writer.writeheader()
        writer.writerow(row)


def fingerprint(extractor: rx.Extractor, classifier: Classifier | None) -> dict:
    return {"model": extractor.model, "max_chars": extractor.max_chars,
            **extractor.fingerprint, **(classifier.fingerprint if classifier else {})}


def create_batch(dataset: Path, experiments: list[str], repetitions: int,
                 extractor: rx.Extractor, classifier: Classifier | None,
                 only: list[str] | None = None,
                 folders: dict[str, str] | None = None,
                 slot_types: dict | None = None,
                 excluded: dict[str, str] | None = None,
                 cohort: str | None = None) -> Path:
    """Plan a new batch and write plan.json; no model is called."""
    if repetitions < 1:
        raise ValueError("repetitions must be >= 1")
    if "B2" in experiments and classifier is None:
        raise ValueError("B2 needs a classifier")
    dataset = dataset.resolve()
    eligible, skipped = eligible_documents(dataset, experiments, extractor.known_types, only,
                                           folders, excluded)
    batch_id = datetime.now(UTC).strftime("batch_%Y%m%dT%H%M%S%fZ")
    batch = dataset / "runs" / "batches" / batch_id
    batch.mkdir(parents=True)
    rx.write_json(batch / "plan.json", {
        "batch_id": batch_id, "created_at": datetime.now(UTC).isoformat(),
        "experiments": experiments, "repetitions": repetitions,
        "input_folders": {e: {**INPUT_FOLDER, **(folders or {})}[e] for e in experiments},
        "documents": eligible, "skipped": skipped, "cohort": cohort,
        "slot_types": slot_types or {},
        "fingerprint": fingerprint(extractor, classifier),
    })
    return batch


def check_resumable(batch: Path, plan: dict, dataset: Path, extractor: rx.Extractor,
                    classifier: Classifier | None) -> None:
    current = fingerprint(extractor, classifier)
    changed = sorted(k for k in set(plan["fingerprint"]) | set(current)
                     if k != "production_code_dirty"
                     and plan["fingerprint"].get(k) != current.get(k))
    if changed:
        raise RuntimeError(f"Fingerprint changed since the batch was planned: {changed}")
    for doc in plan["documents"]:
        for entry in doc["inputs"].values():
            text = (dataset / entry["path"]).read_text(encoding="utf-8")
            if rx.sha256(text) != entry["sha256"]:
                raise RuntimeError(f"Input changed since planning: {entry['path']}")


def predicted_type(batch: Path, doc: dict, dataset: Path, classifier: Classifier) -> dict:
    """Classify the verified text once per batch; reuse the stored prediction."""
    path = batch / "predictions.json"
    predictions = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    if doc["document_id"] not in predictions:
        text = (dataset / doc["inputs"]["B2"]["path"]).read_text(encoding="utf-8")
        text, _ = rx.strip_page_markers(text)
        result = asyncio.run(classifier.classify(text))
        predictions[doc["document_id"]] = {
            "type": result.get("type"), "confidence": result.get("confidence"),
            "reason": result.get("reason"),
            "classified_at": datetime.now(UTC).isoformat()}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(predictions, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        tmp.replace(path)
    return predictions[doc["document_id"]]


def execute(batch: Path, dataset: Path, extractor: rx.Extractor,
            classifier: Classifier | None, retry_failures: bool = False,
            log: Callable[[str], None] = print) -> dict:
    """Run every pending (document, experiment, repetition) of a batch."""
    dataset = dataset.resolve()
    plan = json.loads((batch / "plan.json").read_text(encoding="utf-8"))
    check_resumable(batch, plan, dataset, extractor, classifier)
    finished = {(r["document_id"], r["experiment"], r["repetition"])
                for r in read_status(batch)
                if r["status"] == "success" or (r["status"] in DONE and not retry_failures)}
    counts = {"skipped_done": 0, "success": 0, "extraction_failure": 0, "error": 0}
    for doc in plan["documents"]:
        for experiment in plan["experiments"]:
            for repetition in range(1, plan["repetitions"] + 1):
                key = (doc["document_id"], experiment, str(repetition))
                slot = f"{doc['document_id']}:{repetition}"
                if experiment == "B-OCR-PRED" and slot not in plan.get("slot_types", {}):
                    continue
                if key in finished:
                    counts["skipped_done"] += 1
                    continue
                row = {"document_id": doc["document_id"], "experiment": experiment,
                       "repetition": repetition, "run_dir": "", "document_type": "",
                       "scoring": "", "error": ""}
                try:
                    extra = {"batch_id": plan["batch_id"], "repetition": repetition}
                    doc_type = doc["reference_type"]
                    if experiment == "B-OCR-PRED":
                        entry = plan["slot_types"][slot]
                        doc_type = entry["type"]
                        extra["classifier_prediction"] = entry
                    if experiment == "B2":
                        prediction = predicted_type(batch, doc, dataset, classifier)
                        doc_type = prediction["type"]
                        extra["classifier_prediction"] = prediction
                    row["document_type"] = doc_type
                    run = rx.run_extractor(doc["document_id"],
                                           dataset / doc["inputs"][experiment]["path"],
                                           doc_type, extractor, dataset,
                                           experiment=experiment, extra_meta=extra)
                    meta = json.loads((run / "run.json").read_text(encoding="utf-8"))
                    row.update(status=meta["extraction_status"],
                               run_dir=str(run.relative_to(dataset)),
                               scoring=meta["scoring"]["status"]
                               + (f" ({meta['scoring']['reason']})"
                                  if meta["scoring"].get("reason") else ""),
                               error=meta.get("extraction_error") or "")
                except Exception as exc:  # noqa: BLE001 - recorded and retried on resume
                    row.update(status="error", error=f"{type(exc).__name__}: {exc}")
                row["finished_at"] = datetime.now(UTC).isoformat()
                append_status(batch, row)
                counts[row["status"]] += 1
                log(f"{key[0]} {experiment} rep {repetition}: {row['status']} {row['error']}")
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dataset", type=Path, default=rx.DEFAULT_DATASET)
    parser.add_argument("--experiments", nargs="+", choices=sorted(INPUT_FOLDER),
                        default=["B1"])
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--documents", nargs="+", help="Limit to these document IDs")
    parser.add_argument("--model", help="Override the production extraction model")
    parser.add_argument("--input-folder",
                        help="Evaluation only: B-OCR input folder relative to the dataset "
                             "(default: ocr_text)")
    parser.add_argument("--slot-types", type=Path,
                        help="B-OCR-PRED only: JSON {\"<doc>:<rep>\": {\"type\": ..., ...}}; "
                             "only these slots are run, each with its own predicted type")
    parser.add_argument("--cohort", help="Cohort of the dataset description (default: the "
                                          "extractor component's cohort)")
    parser.add_argument("--all-documents", action="store_true",
                        help="Ignore the cohort exclusions of the dataset description")
    parser.add_argument("--resume", help="Batch ID to resume")
    parser.add_argument("--retry-failures", action="store_true",
                        help="On resume, also retry extraction_failure runs")
    parser.add_argument("--dry-run", action="store_true",
                        help="Only list eligible documents and planned runs")
    args = parser.parse_args()
    os.umask(0o077)
    dataset = args.dataset.resolve()
    folders = ({"B-OCR": args.input_folder, "B-OCR-PRED": args.input_folder}
               if args.input_folder else None)
    slot_types = (json.loads(args.slot_types.read_text(encoding="utf-8"))
                  if args.slot_types else None)
    if "B-OCR-PRED" in args.experiments and not slot_types and not args.resume:
        parser.error("B-OCR-PRED needs --slot-types")
    excluded, cohort = ({}, None) if args.all_documents else \
        dataset_spec.cohort_exclusions_for(dataset, "extractor", args.cohort)
    print(f"cohort={cohort} excluded={sorted(excluded)}")

    if args.dry_run:
        known = frozenset(rx.production_extractor(args.model).known_types)
        eligible, skipped = eligible_documents(dataset, args.experiments, known, args.documents,
                                               folders, excluded)
        for doc in eligible:
            print("eligible", doc["document_id"], doc["reference_type"])
        for doc in skipped:
            print("skipped ", doc["document_id"], doc["reason"])
        print(f"Planned runs: {len(eligible) * len(args.experiments) * args.repetitions}")
        return 0

    extractor = rx.production_extractor(args.model)
    experiments = (json.loads((dataset / "runs" / "batches" / args.resume / "plan.json")
                              .read_text(encoding="utf-8"))["experiments"]
                   if args.resume else args.experiments)
    classifier = production_classifier() if "B2" in experiments else None
    if args.resume:
        batch = dataset / "runs" / "batches" / args.resume
    else:
        batch = create_batch(dataset, args.experiments, args.repetitions, extractor,
                             classifier, args.documents, folders, slot_types, excluded,
                             cohort)
    print("Batch:", batch)
    counts = execute(batch, dataset, extractor, classifier, args.retry_failures)
    print("Counts:", counts)
    return 0 if counts["error"] == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
