"""Extractor-only evaluation run (#518, experiments B1, B2 and B-OCR).

Calls the production ``extract_structured_data`` directly on a text file with
a given document type. OCR is not run, and no reference values are passed to
the model. Experiments:

- B1: verified text + verified document type (``runs/extractor_b1/``)
- B2: the same verified text + classifier-predicted type (``runs/extractor_b2/``)
- B-OCR: raw OCR text + verified document type (``runs/extractor_bocr/``)

Lines of the form ``=== PAGE n ===`` in a verified text mark page boundaries;
they are replaced by blank lines (the production page separator) before the
text reaches the extractor. Each run is saved in its own directory; existing
responses are never modified. Quality metrics are computed with ``compare.py --extraction-only``
only when the document's reference is approved.
"""

import argparse
import asyncio
import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

PILOT = Path(__file__).resolve().parent
PROJECT = PILOT.parents[1]
sys.path.insert(0, str(PILOT))
import historical_profile


def __getattr__(name: str) -> Path:
    """``DEFAULT_DATASET``: dataset of the historical command lines.

    Read lazily from the local historical profile, so importing this module
    (the supported runner does) never reads the profile.
    """
    if name == "DEFAULT_DATASET":
        return historical_profile.dataset()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


PAGE_MARKER = re.compile(r"^=== PAGE \d+ ===[ \t]*$", re.MULTILINE)


@dataclass(frozen=True)
class Experiment:
    label: str
    folder: str
    verified_type: bool  # False: the type is a classifier prediction


EXPERIMENTS = {
    "B1": Experiment("B1_extractor_only", "extractor_b1", True),
    "B2": Experiment("B2_predicted_type", "extractor_b2", False),
    "B-OCR": Experiment("B_OCR_raw_text", "extractor_bocr", True),
    # OCR text + classifier type predicted on the same OCR text; run only for
    # slots the OCR-path classifier got wrong (see run_extractor_batch --slot-types).
    "B-OCR-PRED": Experiment("B_OCR_predicted_type", "extractor_bocr_pred", False),
}


def strip_page_markers(text: str) -> tuple[str, int]:
    """Replace page marker lines by blank lines; return text and marker count."""
    return PAGE_MARKER.subn("", text)


@dataclass
class Extractor:
    """Production extraction entry points, injectable for offline tests."""

    extract: Callable[..., Awaitable[dict]]
    prepare_text: Callable[[str], str]
    max_chars: int
    model: str
    known_types: frozenset[str]
    fingerprint: dict
    # Returns and clears the raw LLM reply of the last extraction (None if
    # not captured). Observation only; the request is not changed.
    take_raw: Callable[[], dict | None] = field(default=lambda: None)


def sha256(data: str) -> str:
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def git_state() -> dict:
    def git(*command: str) -> str:
        result = subprocess.run(["git", "-C", str(PROJECT), *command],
                                capture_output=True, text=True, check=False)
        return result.stdout.strip()

    dirty = git("status", "--porcelain", "--", "integreat_chat")
    # Raw diff (not stripped): equals `git diff HEAD -- integreat_chat | sha256sum`.
    diff = subprocess.run(["git", "-C", str(PROJECT), "diff", "HEAD", "--", "integreat_chat"],
                          capture_output=True, text=True, check=False).stdout
    return {"commit": git("rev-parse", "HEAD") or None,
            "production_code_dirty": bool(dirty),
            "production_diff_sha256": sha256(diff)}


def production_extractor(model: str | None) -> Extractor:
    """Set up Django and return the production extraction service."""
    sys.path.insert(0, str(PROJECT))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "integreat_chat.core.settings")
    import django

    django.setup()
    import inspect

    from django.conf import settings

    from integreat_chat.bescheidcheck.services import extraction
    from integreat_chat.bescheidcheck.static.prompts import Prompts

    max_chars = inspect.signature(extraction._text_from_html).parameters["max_chars"].default
    return Extractor(
        take_raw=_capture_raw_replies(),
        extract=extraction.extract_structured_data,
        prepare_text=extraction._text_from_html,
        max_chars=max_chars,
        model=model or settings.BESCHEID_CLASSIFICATION_MODEL,
        known_types=frozenset(settings.BESCHEID_SUPPORTED_TYPES),
        fingerprint={
            "prompt_template_sha256": sha256(Prompts.BESCHEID_EXTRACTION),
            "schema_sha256": sha256(json.dumps(
                extraction._EXTRACTION_SCHEMA, sort_keys=True, ensure_ascii=False)),
            **git_state(),
        },
    )


def _capture_raw_replies() -> Callable[[], dict | None]:
    """Record the raw reply of each LLM call made in this process.

    Wraps ``LlmApiClient.chat_prompt`` so that the message content returned
    by the LLM server (before JSON parsing and normalisation) can be stored
    next to the normalised response. The request itself is unchanged.
    """
    from integreat_chat.chatanswers.services import llmapi

    installed = getattr(llmapi.LlmApiClient.chat_prompt, "_raw_capture_take", None)
    if installed is not None:  # already wrapped in this process: reuse it
        return installed
    captured: dict = {}
    original = llmapi.LlmApiClient.chat_prompt

    async def recording(self, session, prompt):
        raw = await original(self, session, prompt)
        choice = (raw.get("choices") or [{}])[0] if isinstance(raw, dict) else {}
        message = choice.get("message") or {}
        captured.clear()
        captured.update({
            "content": message.get("content"),
            "reasoning_content": message.get("reasoning_content"),
            "finish_reason": choice.get("finish_reason"),
            "model": raw.get("model") if isinstance(raw, dict) else None,
            "usage": raw.get("usage") if isinstance(raw, dict) else None,
        })
        return raw

    def take() -> dict | None:
        value = dict(captured) if captured else None
        captured.clear()
        return value

    recording._raw_capture_take = take
    llmapi.LlmApiClient.chat_prompt = recording
    return take


def queue_row(dataset: Path, doc_id: str) -> dict | None:
    path = dataset / "reports" / "review_queue.csv"
    if not path.is_file():
        return None
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = [r for r in csv.DictReader(stream)
                if r.get("document_id", "").strip().casefold() == doc_id.casefold()]
    if len(rows) > 1:
        raise ValueError(f"Duplicate review queue rows for {doc_id}")
    return rows[0] if rows else None


def reference_approval(dataset: Path, doc_id: str) -> tuple[bool, str]:
    """Return (approved, reason) using the review queue and expected/ file."""
    row = queue_row(dataset, doc_id)
    if row is None:
        return False, "document not in review_queue.csv"
    if row.get("review_status", "").strip().casefold() != "approved":
        return False, f"review_status is {row.get('review_status')!r}"
    if "approved_for_evaluation" in row and \
            row["approved_for_evaluation"].strip().casefold() != "true":
        return False, "approved_for_evaluation is not true"
    if not (dataset / "expected" / f"{doc_id}.json").is_file():
        return False, "approved, but expected reference file is missing"
    return True, "approved"


def write_json(path: Path, value: object) -> None:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


def score(run: Path, dataset: Path, doc_id: str, response: dict) -> dict:
    """Score this run alone with the existing comparator."""
    evaluation = run / "evaluation"
    for folder in ("expected", "responses", "reviews", "reports"):
        (evaluation / folder).mkdir(parents=True)
    shutil.copy2(dataset / "expected" / f"{doc_id}.json", evaluation / "expected")
    review = dataset / "reviews" / f"{doc_id}.json"
    if review.is_file():
        shutil.copy2(review, evaluation / "reviews")
    write_json(evaluation / "responses" / f"{doc_id}.json", response)
    row = queue_row(dataset, doc_id)
    with (evaluation / "reports" / "review_queue.csv").open(
            "w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(row))
        writer.writeheader()
        writer.writerow(row)

    shutil.copy2(PILOT / "compare.py", evaluation / "compare.py")
    shutil.copy2(PILOT / "matching.py", evaluation / "matching.py")
    result = subprocess.run(
        [sys.executable, str(evaluation / "compare.py"), "--dataset", str(evaluation),
         "--output", str(run / "report"), "--extraction-only"],
        capture_output=True, text=True, check=False,
    )
    (run / "scoring.log").write_text(result.stdout + result.stderr, encoding="utf-8")
    if result.returncode:
        raise RuntimeError(f"Scoring failed; see {run / 'scoring.log'}")
    return {"status": "scored", "report": "report/pilot_report.md",
            "errors": "report/errors.csv"}


def run_extractor(doc_id: str, text_path: Path, doc_type: str, extractor: Extractor,
                  dataset: Path | None = None, experiment: str = "B1",
                  extra_meta: dict | None = None) -> Path:
    """Run the extractor once and save all inputs, outputs and the score.

    Args:
        experiment: Key of ``EXPERIMENTS``. For B2, ``doc_type`` is the
            classifier prediction and a mismatch with the reference is scored.
        extra_meta: Additional metadata recorded in ``run.json`` (e.g. batch ID,
            repetition, classifier output).
    """
    dataset = dataset if dataset is not None else historical_profile.dataset()
    spec = EXPERIMENTS[experiment]
    dataset = dataset.resolve()
    text = text_path.read_text(encoding="utf-8")
    if not text.strip():
        raise ValueError(f"Input text is empty: {text_path}")
    if doc_type not in extractor.known_types:
        raise ValueError(f"Unknown document type: {doc_type!r}")

    extractor_text, page_markers = strip_page_markers(text)
    prepared = extractor.prepare_text(extractor_text)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    run = dataset / "runs" / spec.folder / f"{doc_id}_{stamp}"
    run.mkdir(parents=True)
    (run / "input.txt").write_text(text, encoding="utf-8")
    (run / "model_input.txt").write_text(prepared, encoding="utf-8")

    reference_type = None
    reference = dataset / "expected" / f"{doc_id}.json"
    if reference.is_file():
        reference_type = json.loads(reference.read_text(encoding="utf-8")) \
            .get("classification", {}).get("type")

    meta = {
        "experiment": spec.label,
        "document_id": doc_id,
        "started_at": datetime.now(UTC).isoformat(),
        "input_text_path": str(text_path.resolve()),
        "input_text_sha256": sha256(text),
        "input_chars": len(text),
        "page_markers_removed": page_markers,
        "model_input_chars": len(prepared),
        "max_chars": extractor.max_chars,
        "truncated": len(prepared) > extractor.max_chars,
        "document_type": doc_type,
        "document_type_source": ("supplied_verified_input" if spec.verified_type
                                 else "classifier_prediction"),
        "reference_type": reference_type,
        "model": extractor.model,
        **extractor.fingerprint,
        **(extra_meta or {}),
    }

    extractor.take_raw()  # discard anything left over from an earlier call
    try:
        extracted = asyncio.run(extractor.extract(
            document_text=extractor_text, bescheid_type=doc_type, model=extractor.model))
        meta["extraction_error"] = None
    except Exception as exc:  # noqa: BLE001 - recorded as a failed run, never silently dropped
        extracted = {}
        meta["extraction_error"] = f"{type(exc).__name__}: {exc}"
    usable = isinstance(extracted, dict) and bool(extracted)
    meta["extraction_status"] = "success" if usable else "extraction_failure"
    meta["finished_at"] = datetime.now(UTC).isoformat()

    response = {"document_id": doc_id, "document_type": doc_type,
                "extracted_data": extracted if isinstance(extracted, dict) else {}}
    write_json(run / "response.json", response)
    raw_reply = extractor.take_raw()
    if raw_reply is not None:
        write_json(run / "raw_response.json", raw_reply)
    meta["raw_response_captured"] = raw_reply is not None

    approved, reason = reference_approval(dataset, doc_id)
    if approved and spec.verified_type and doc_type != reference_type:
        # B1/B-OCR measure extraction with the verified type only; keep the
        # response for inspection but exclude it from the score.
        approved, reason = False, "document_type_mismatch"
    if approved:
        meta["scoring"] = score(run, dataset, doc_id, response)
    else:
        meta["scoring"] = {"status": "not_scored", "reason": reason}
    write_json(run / "run.json", meta)
    return run


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--document", required=True, help="Document ID from the dataset manifest")
    parser.add_argument("--text", required=True, type=Path, help="Verified input text file")
    parser.add_argument("--type", required=True, dest="doc_type",
                        help="Verified document type (an input, not a prediction)")
    parser.add_argument("--dataset", type=Path, default=historical_profile.dataset())
    parser.add_argument("--model", help="Override the production extraction model")
    parser.add_argument("--experiment", choices=sorted(EXPERIMENTS), default="B1")
    args = parser.parse_args()
    if Path(args.document).name != args.document or args.document in ("", ".", ".."):
        parser.error("Invalid document ID")
    os.umask(0o077)

    run = run_extractor(args.document, args.text, args.doc_type,
                        production_extractor(args.model), args.dataset,
                        experiment=args.experiment)
    meta = json.loads((run / "run.json").read_text(encoding="utf-8"))
    print("Run:", run)
    print("Extraction:", meta["extraction_status"],
          f"({meta['extraction_error']})" if meta["extraction_error"] else "")
    print(f"Input: {meta['input_chars']} chars; model input: "
          f"{meta['model_input_chars']} chars; truncated: {meta['truncated']}")
    print("Scoring:", meta["scoring"]["status"], meta["scoring"].get("reason", ""))
    if meta["scoring"]["status"] == "scored":
        print("Report:", run / meta["scoring"]["report"])
    return 0 if meta["extraction_status"] == "success" else 2


if __name__ == "__main__":
    sys.exit(main())
