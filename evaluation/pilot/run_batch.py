"""Submit selected pilot documents and evaluate only this batch's responses."""

import argparse
import csv
import json
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent


def now():
    return datetime.now(UTC).isoformat()


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def save(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(path)


def invoke(command, log, timeout):
    with log.open("w", encoding="utf-8") as output:
        result = subprocess.run(
            command, stdout=output, stderr=subprocess.STDOUT, timeout=timeout, check=False
        )
    if result.returncode:
        raise RuntimeError(f"Process exited with code {result.returncode}; see {log.name}")


def prepare_document(stem, job):
    for folder in ("expected", "documents", "reviews"):
        (job / folder).mkdir(parents=True, exist_ok=True)
    expected_path = BASE / "expected" / f"{stem}.json"
    shutil.copy2(expected_path, job / "expected" / expected_path.name)
    expected = load(job / "expected" / expected_path.name)
    if not isinstance(expected, dict):
        raise ValueError("Expected answers must be a JSON object")  # noqa: TRY004 - callers handle this error class
    if not isinstance(expected.get("document_id"), str):
        raise ValueError("Missing document_id in expected answers")  # noqa: TRY004 - callers handle this error class
    if not isinstance(expected.get("classification"), dict) or not isinstance(expected["classification"].get("type"), str):
        raise ValueError("Missing expected classification type")  # noqa: TRY004 - callers handle this error class
    if not isinstance(expected.get("extracted_data"), dict):
        raise ValueError("Missing expected extracted_data")  # noqa: TRY004 - callers handle this error class
    filename = expected.get("filename")
    if not isinstance(filename, str) or Path(filename).name != filename or filename in ("", ".", ".."):
        raise ValueError("Expected filename must be a plain filename")
    shutil.copy2(BASE / "documents" / filename, job / "documents" / filename)
    review = BASE / "reviews" / f"{stem}.json"
    if review.exists():
        shutil.copy2(review, job / "reviews" / review.name)
    return expected


def validate_response(path, expected):
    response = load(path)
    if not isinstance(response, dict):
        raise ValueError("Response must be a JSON object")  # noqa: TRY004 - callers handle this error class
    if response.get("document_id") != expected["document_id"]:
        raise ValueError("Response document_id does not match expected document_id")
    if not isinstance(response.get("classification"), dict) or not isinstance(response["classification"].get("type"), str):
        raise ValueError("Response has no classification type")  # noqa: TRY004 - callers handle this error class
    if not isinstance(response.get("extracted_data"), dict):
        raise ValueError("Response has no extracted_data object")  # noqa: TRY004 - callers handle this error class


def write_summary(run, manifest):
    records = manifest["documents"]
    successful = sum(item["status"] == "success" for item in records)
    with (run / "failures.csv").open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=["document", "status", "error", "log"])
        writer.writeheader()
        for item in records:
            if item["status"] != "success":
                writer.writerow({key: item.get(key, "") for key in writer.fieldnames})
    lines = [
        "# Batch evaluation — #518", "",
        f"- Requested documents: {len(records)}",
        f"- Valid responses: {successful}",
        f"- Failed, interrupted or not run: {len(records) - successful}",
        f"- Processing coverage: {successful}/{len(records)}",
        f"- Region: {manifest['region']}",
        f"- Evaluation status: {manifest['evaluation_status']}", "",
        "Processing coverage is not classification or extraction accuracy.",
        "Quality metrics include successful responses only; failures are listed separately.",
        "Historical responses from other runs are never substituted.", "",
    ]
    if manifest["evaluation_status"] == "success":
        lines.append("[Classification and extraction report](evaluation/reports/pilot_report.md)")
        lines.append("[Individual evaluation errors](evaluation/reports/errors.csv)")
    elif manifest["evaluation_status"] == "no_responses":
        lines.append("No valid responses. Quality metrics were not calculated.")
    else:
        lines.append("The evaluation is incomplete. Check the manifest and evaluation.log.")
    lines.extend(["", "[Processing failures](failures.csv)", "[Run manifest](manifest.json)", ""])
    (run / "summary.md").write_text("\n".join(lines), encoding="utf-8")


def run_batch(documents, region, timeout):
    for filename in ("submit.py", "compare.py", "matching.py"):
        if not (BASE / filename).is_file():
            raise FileNotFoundError(BASE / filename)
    stamp = datetime.now(UTC).strftime("batch_%Y%m%dT%H%M%S%fZ")
    run = BASE / "runs" / stamp
    code = run / "code"
    evaluation = run / "evaluation"
    code.mkdir(parents=True)
    for folder in ("expected", "responses", "reviews"):
        (evaluation / folder).mkdir(parents=True)
    for filename in ("submit.py", "compare.py", "matching.py", "run_batch.py"):
        shutil.copy2(BASE / filename, code / filename)
    for filename in ("compare.py", "matching.py"):
        shutil.copy2(code / filename, evaluation / filename)
    rules = BASE / "EVALUATION_RULES.md"
    if rules.exists():
        shutil.copy2(rules, run / rules.name)

    manifest = {
        "started_at": now(), "region": region, "timeout_seconds": timeout,
        "python_version": sys.version,
        "server_configuration": "Not captured; local server must already be running.",
        "evaluation_status": "pending",
        "documents": [{"document": stem, "status": "pending"} for stem in documents],
    }
    save(run / "manifest.json", manifest)
    print("Run directory:", run, flush=True)
    interrupted = False
    try:
        for index, item in enumerate(manifest["documents"], 1):
            stem = item["document"]
            job = run / "jobs" / stem
            job.mkdir(parents=True)
            item.update(status="running", started_at=now(), log=str((job / "submit.log").relative_to(run)))
            save(run / "manifest.json", manifest)
            print(f"[{index}/{len(documents)}] Submitting {stem}...", flush=True)
            try:
                expected = prepare_document(stem, job)
                command = [
                    sys.executable, "-u", "-c",
                    ("import sys; from pathlib import Path; "
                    "sys.path.insert(0, sys.argv[1]); import submit; "
                    "submit.BASE = Path(sys.argv[2]); submit.submit(sys.argv[3], sys.argv[4])"),
                    str(code), str(job), stem, region,
                ]
                invoke(command, job / "submit.log", timeout)
                responses = list((job / "responses" / "automated").glob(f"{stem}_*.json"))
                if len(responses) != 1:
                    raise ValueError(f"Expected exactly one new response, found {len(responses)}")
                validate_response(responses[0], expected)
                shutil.copy2(responses[0], evaluation / "responses" / f"{stem}.json")
                review = job / "reviews" / f"{stem}.json"
                if review.exists():
                    shutil.copy2(review, evaluation / "reviews" / review.name)
                shutil.copy2(job / "expected" / f"{stem}.json", evaluation / "expected" / f"{stem}.json")
                item.update(status="success", response=str(responses[0].relative_to(run)))
                print(f"[{index}/{len(documents)}] Saved {stem}", flush=True)
            except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.TimeoutExpired) as exc:
                for folder in ("expected", "responses", "reviews"):
                    (evaluation / folder / f"{stem}.json").unlink(missing_ok=True)
                item.update(status="failed", error=f"{type(exc).__name__}: {exc}")
                (job / "failure.txt").write_text(item["error"] + "\n", encoding="utf-8")
                print(f"[{index}/{len(documents)}] FAILED {stem}: {item['error']}", flush=True)
            item["finished_at"] = now()
            save(run / "manifest.json", manifest)
    except KeyboardInterrupt:
        interrupted = True
        for item in manifest["documents"]:
            if item["status"] in ("pending", "running"):
                item.update(status="interrupted" if item["status"] == "running" else "not_run", error="Batch interrupted")

    successful = sum(item["status"] == "success" for item in manifest["documents"])
    if interrupted:
        manifest["evaluation_status"] = "interrupted"
    elif not successful:
        manifest["evaluation_status"] = "no_responses"
    else:
        try:
            invoke([sys.executable, str(evaluation / "compare.py")], run / "evaluation.log", 120)
            for name in ("pilot_report.md", "errors.csv"):
                if not (evaluation / "reports" / name).is_file():
                    raise RuntimeError(f"Missing evaluation output: {name}")
            manifest["evaluation_status"] = "success"
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            manifest.update(evaluation_status="failed", evaluation_error=str(exc))
    manifest["finished_at"] = now()
    save(run / "manifest.json", manifest)
    write_summary(run, manifest)
    print(f"\nValid responses: {successful}/{len(documents)}", flush=True)
    print("Evaluation:", manifest["evaluation_status"], flush=True)
    print("Summary:", run / "summary.md", flush=True)
    print("Failures:", run / "failures.csv", flush=True)
    if manifest["evaluation_status"] == "success":
        print("Report:", evaluation / "reports" / "pilot_report.md", flush=True)
    return 130 if interrupted else int(successful != len(documents) or manifest["evaluation_status"] != "success")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--document", action="append", help="Document ID; repeat to select several")
    selection.add_argument("--all", action="store_true", help="Use all expected/*.json files")
    parser.add_argument("--region", required=True, help="Configured server region slug")
    parser.add_argument("--timeout", type=float, default=600, help="Maximum seconds per document (default: 600)")
    args = parser.parse_args()
    documents = [p.stem for p in sorted((BASE / "expected").glob("*.json"))] if args.all else args.document
    documents = list(dict.fromkeys(documents))
    if not documents:
        parser.error("No documents selected")
    if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", value) for value in documents):
        parser.error("Document IDs may contain only letters, digits, underscores and hyphens")
    if not re.fullmatch(r"[A-Za-z0-9-]+", args.region):
        parser.error("Invalid region slug")
    if not 0 < args.timeout <= 86400:
        parser.error("Timeout must be between 0 and 86400 seconds")
    try:
        return run_batch(documents, args.region, args.timeout)
    except (OSError, ValueError) as exc:
        print(f"Batch setup failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
