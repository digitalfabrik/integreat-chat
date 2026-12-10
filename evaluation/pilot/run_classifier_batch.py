"""Classifier-only baseline batch (#518).

Calls the unchanged production classifier (``classify_bescheid``) on the
prepared document texts (``b1_text/``) of the E2 dataset, with a configurable
number of repetitions per document. ``--input-folder`` (evaluation only)
selects another folder of ``<id>.txt`` texts relative to the dataset, e.g. the
document texts of an OCR batch; the classifier configuration is unchanged and
the folder plus a manifest hash of its inputs are recorded in ``plan.json``. OCR, extraction and the web view are not
run. The approved reference (``expected/<id>.json`` -> ``classification.type``)
is never passed to the model; ``manifest.csv`` labels are not used.

Each LLM call is observed (not changed) by wrapping
``LlmApiClient.chat_prompt``: the request body, the raw reply, exceptions and
the duration are stored next to the dict returned by production. Every attempt
is then put into exactly one outcome category:

- ``prediction``: the model returned an allowed type (``unsupported``
  included). This is a genuine prediction.
- ``invalid_output``: the request succeeded, but the reply carried no allowed
  type (unparseable JSON, missing type, or a type outside the allow-list).
  Production replaces it (normally with ``unsupported``). This is a
  classification error and is never retried.
- ``technical_failure``: the HTTP request itself failed (``LlmClientError``,
  connection error, timeout). Production returns ``unsupported``, from
  ``classify_bescheid`` or from the view's exception handler. This is not a
  prediction and may be retried once under identical conditions
  (``--resume <id> --retry-technical``).

Batch state lives in ``<dataset>/runs/classifier_batches/<batch_id>/``:

- ``plan.json``: documents, exclusions, input hashes, truncation, fingerprint.
- ``config/``: rendered prompt template, taxonomy context, allowed types, schema.
- ``inputs/<doc>.txt``: the document text exactly as it is placed in the prompt.
- ``attempts/<doc>_r<rep>_a<n>/``: ``request.json``, ``raw_response.json``,
  ``result.json`` for every attempt (never overwritten).
- ``status.csv``: one appended row per attempt.

Nothing is scored here; see ``classifier_baseline_analysis.py``.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import inspect
import json
import os
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import dataset_spec
import run_extractor as rx

BATCH_FOLDER = "classifier_batches"
INPUT_FOLDER = "b1_text"
MAX_ATTEMPTS = 2  # first attempt plus one retry of a technical failure
OUTCOMES = ("prediction", "invalid_output", "technical_failure")
STATUS_FIELDS = ["document_id", "repetition", "attempt", "outcome", "invalid_reason",
                 "raw_type", "final_type", "final_confidence", "production_path",
                 "attempt_dir", "started_at", "finished_at", "duration_s", "error"]


def now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class Classifier:
    """Production classification entry points, injectable for offline tests."""

    classify: Callable[[str], Awaitable[dict]]
    # Text as production places it in the prompt (HTML strip, whitespace, cut).
    prepare_text: Callable[[str], str]
    # Parses a reply content exactly as production does (``LlmResponse.as_dict``).
    parse_content: Callable[[str], dict]
    max_chars: int
    allowed_types: frozenset[str]
    fingerprint: dict
    config_files: dict[str, str] = field(default_factory=dict)
    # Returns and clears the LLM calls observed since the last call.
    take_trace: Callable[[], list[dict]] = field(default=list)


# --------------------------------------------------------------------------
# Production wiring (Django)
# --------------------------------------------------------------------------

def _file_sha(path: Path) -> str:
    return rx.sha256(path.read_text(encoding="utf-8"))


def _install_trace() -> Callable[[], list[dict]]:
    """Observe every ``LlmApiClient.chat_prompt`` call; the request is unchanged."""
    from integreat_chat.chatanswers.services import llmapi

    installed = getattr(llmapi.LlmApiClient.chat_prompt, "_classifier_trace_take", None)
    if installed is not None:
        return installed
    calls: list[dict] = []
    original = llmapi.LlmApiClient.chat_prompt

    async def observed(self, session, prompt):
        entry = {"request": prompt.as_dict(), "started_at": now()}
        start = time.monotonic()
        try:
            raw = await original(self, session, prompt)
        except BaseException as exc:  # recorded, then re-raised unchanged
            entry.update({"duration_s": round(time.monotonic() - start, 3),
                          "error": {"type": type(exc).__name__, "message": str(exc)[:500],
                                    "status": getattr(exc, "status", None)}})
            calls.append(entry)
            raise
        entry.update({"duration_s": round(time.monotonic() - start, 3), "response": raw})
        calls.append(entry)
        return raw

    def take() -> list[dict]:
        out = list(calls)
        calls.clear()
        return out

    observed._classifier_trace_take = take
    llmapi.LlmApiClient.chat_prompt = observed
    return take


def production_classifier() -> Classifier:
    """Set up Django and return the unchanged production classifier."""
    sys.path.insert(0, str(rx.PROJECT))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "integreat_chat.core.settings")
    import django

    django.setup()
    from django.conf import settings

    from integreat_chat.bescheidcheck.services import classification, taxonomy
    from integreat_chat.bescheidcheck.static.prompts import Prompts
    from integreat_chat.chatanswers.services import llmapi

    take = _install_trace()
    allowed = sorted(classification._TYPE_ALLOWLIST)
    allowed_rendered = " | ".join(f'"{t}"' for t in allowed)
    context = taxonomy.render_classification_taxonomy_context()
    template = Prompts.BESCHEID_CLASSIFICATION
    rendered = template.format("", allowed_types=allowed_rendered, taxonomy_context=context)
    schema = classification._build_json_schema()
    schema_text = json.dumps(schema, sort_keys=True, ensure_ascii=False)
    max_chars = inspect.signature(classification._text_from_html).parameters["max_chars"].default
    # Class source is read from the module file, so the trace wrapper is not seen.
    client_source = inspect.getsource(llmapi.LlmApiClient)
    temperature = 0 if '"temperature": 0' in client_source else None
    code = rx.PROJECT / "integreat_chat"
    files = {
        "classification.py": code / "bescheidcheck" / "services" / "classification.py",
        "taxonomy.py": code / "bescheidcheck" / "services" / "taxonomy.py",
        "prompts.py": code / "bescheidcheck" / "static" / "prompts.py",
        "views.py": code / "bescheidcheck" / "views.py",
        "llmapi.py": code / "chatanswers" / "services" / "llmapi.py",
        "settings.py": code / "core" / "settings.py",
    }
    fingerprint = {
        "model": settings.BESCHEID_CLASSIFICATION_MODEL,
        "temperature": temperature,
        "llm_timeout_s": getattr(settings, "LLM_TIMEOUT", 300),
        "max_chars": max_chars,
        "prompt_template_sha256": rx.sha256(template),
        "rendered_prompt_without_document_sha256": rx.sha256(rendered),
        "rendered_prompt_without_document_chars": len(rendered),
        "taxonomy_context_sha256": rx.sha256(context),
        "allowed_types_sha256": rx.sha256(json.dumps(allowed, ensure_ascii=False)),
        "allowed_types_count": len(allowed),
        "schema_sha256": rx.sha256(schema_text),
        "file_sha256": {name: _file_sha(path) for name, path in files.items()},
        "config_file_note": ("integreat-chat.ini is not hashed or copied because it "
                             "contains credentials"),
        **rx.git_state(),
    }
    return Classifier(
        classify=lambda text: classification.classify_bescheid(document_text=text),
        prepare_text=classification._text_from_html,
        parse_content=lambda content: llmapi.LlmResponse(
            {"choices": [{"message": {"content": content}}]}).as_dict(),
        max_chars=max_chars,
        allowed_types=frozenset(allowed),
        fingerprint=fingerprint,
        config_files={
            "prompt_template.txt": template,
            "rendered_prompt_without_document.txt": rendered,
            "taxonomy_context.json": context,
            "allowed_types.json": json.dumps(allowed, ensure_ascii=False, indent=2),
            "schema.json": json.dumps(schema, ensure_ascii=False, indent=2),
        },
        take_trace=take,
    )


# --------------------------------------------------------------------------
# Outcome categorisation (pure)
# --------------------------------------------------------------------------

def categorize(trace: list[dict], final: dict | None, raised: dict | None,
               allowed: frozenset[str], parse_content: Callable[[str], dict]) -> dict:
    """Put one attempt into exactly one outcome category.

    Args:
        trace: LLM calls observed during the attempt.
        final: dict returned by ``classify_bescheid`` (None if it raised).
        raised: exception raised by ``classify_bescheid`` (None otherwise).
        allowed: production allow-list (``unsupported`` included).
        parse_content: production reply parser.
    """
    result = {"outcome": None, "invalid_reason": None, "raw_content": None,
              "raw_parsed": None, "raw_type": None, "raw_confidence": None,
              "production_path": None, "anomalies": []}
    if len(trace) != 1:
        result["anomalies"].append(f"{len(trace)} LLM calls observed (expected 1)")
    call = trace[-1] if trace else None
    if call is None or "error" in call:
        result["outcome"] = "technical_failure"
        result["production_path"] = ("view_exception_handler" if raised
                                     else "classify_bescheid_llm_error_fallback")
        return result
    response = call.get("response")
    try:
        content = response["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        content = None
    result["raw_content"] = content
    if raised is not None:
        result.update(outcome="invalid_output", invalid_reason="reply_not_processable",
                      production_path="view_exception_handler")
        return result
    parsed = parse_content(content) if isinstance(content, str) else {}
    result["raw_parsed"] = parsed if parsed else None
    raw_type = parsed.get("type") if isinstance(parsed, dict) else None
    result["raw_type"] = raw_type
    result["raw_confidence"] = parsed.get("confidence") if isinstance(parsed, dict) else None
    final_type = (final or {}).get("type")
    if isinstance(raw_type, str) and raw_type.strip() in allowed:
        result["outcome"] = "prediction"
        result["production_path"] = "returned_unchanged"
        if final_type != raw_type.strip():
            result["anomalies"].append(
                f"final type {final_type!r} differs from raw type {raw_type!r}")
        return result
    if not parsed:
        reason = "unparseable_json"
    elif raw_type is None or (isinstance(raw_type, str) and not raw_type.strip()):
        reason = "missing_type"
    else:
        reason = "type_not_allowed"
    result.update(outcome="invalid_output", invalid_reason=reason,
                  production_path=("replaced_with_unsupported" if final_type == "unsupported"
                                   else "salvaged_by_regex"))
    return result


# --------------------------------------------------------------------------
# Planning
# --------------------------------------------------------------------------

def batch_root(dataset: Path) -> Path:
    return dataset / "runs" / BATCH_FOLDER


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


def plan_documents(dataset: Path, classifier: Classifier, excluded: dict[str, str],
                   only: list[str] | None = None,
                   input_folder: str = INPUT_FOLDER) -> tuple[list[dict], list[dict]]:
    """Return (eligible documents, skipped documents with reasons)."""
    with (dataset / "reports" / "review_queue.csv").open(encoding="utf-8-sig") as stream:
        queue = {r["document_id"].strip(): r for r in csv.DictReader(stream)}
    ids = sorted(queue)
    if only:
        unknown = sorted(set(only) - set(ids))
        if unknown:
            raise ValueError(f"Not in review_queue.csv: {', '.join(unknown)}")
        ids = [i for i in ids if i in only]
    eligible, skipped = [], []
    for doc_id in ids:
        if doc_id in excluded:
            skipped.append({"document_id": doc_id, "reason": excluded[doc_id]})
            continue
        approved, reason = rx.reference_approval(dataset, doc_id)
        if not approved:
            skipped.append({"document_id": doc_id, "reason": reason})
            continue
        expected = json.loads((dataset / "expected" / f"{doc_id}.json").read_text(encoding="utf-8"))
        ref_type = (expected.get("classification") or {}).get("type")
        if ref_type not in classifier.allowed_types:
            skipped.append({"document_id": doc_id,
                            "reason": f"reference type {ref_type!r} not an allowed output"})
            continue
        path = dataset / input_folder / f"{doc_id}.txt"
        if not path.is_file() or not path.read_text(encoding="utf-8").strip():
            skipped.append({"document_id": doc_id, "reason": f"missing input {path.name}"})
            continue
        source = path.read_text(encoding="utf-8")
        text, markers = rx.strip_page_markers(source)
        collapsed = " ".join(text.split())
        model_input = classifier.prepare_text(text)
        truncated = len(collapsed) > classifier.max_chars
        eligible.append({
            "document_id": doc_id,
            "filename": expected.get("filename") or queue[doc_id].get("filename"),
            "reference_type": ref_type,
            "group": "unsupported" if ref_type == "unsupported" else "supported",
            "input_path": str(path.relative_to(dataset)),
            "input_sha256": rx.sha256(source),
            "page_markers_removed": markers,
            "text_chars_before_limit": len(collapsed),
            "model_input_sha256": rx.sha256(model_input),
            "model_input_chars": len(model_input),
            "truncated": truncated,
            "chars_cut": max(0, len(collapsed) - classifier.max_chars),
        })
    return eligible, skipped


def create_batch(dataset: Path, classifier: Classifier, repetitions: int,
                 excluded: dict[str, str], only: list[str] | None = None,
                 batch_id: str | None = None, input_folder: str = INPUT_FOLDER,
                 purpose: str | None = None) -> Path:
    """Write plan.json, config files and model inputs; no model is called."""
    if repetitions < 1:
        raise ValueError("repetitions must be >= 1")
    documents, skipped = plan_documents(dataset, classifier, excluded, only, input_folder)
    if not documents:
        raise ValueError("no eligible documents")
    batch_id = batch_id or "batch_" + datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    batch = batch_root(dataset) / batch_id
    batch.mkdir(parents=True)
    (batch / "config").mkdir()
    for name, content in classifier.config_files.items():
        (batch / "config" / name).write_text(content, encoding="utf-8")
    (batch / "inputs").mkdir()
    for doc in documents:
        text, _ = rx.strip_page_markers(
            (dataset / doc["input_path"]).read_text(encoding="utf-8"))
        (batch / "inputs" / f"{doc['document_id']}.txt").write_text(
            classifier.prepare_text(text), encoding="utf-8")
    rx.write_json(batch / "plan.json", {
        "batch_id": batch_id,
        "created_at": now(),
        "purpose": purpose or ("Classifier baseline (#518): unchanged production "
                               "classifier on prepared texts"),
        "dataset": str(dataset.relative_to(rx.PROJECT)) if dataset.is_relative_to(rx.PROJECT)
        else str(dataset),
        "reference_source": "expected/<id>.json classification.type (approved); manifest.csv not used",
        "input_folder": input_folder,
        "input_manifest_sha256": rx.sha256("\n".join(
            f"{d['document_id']} {d['input_sha256']}" for d in documents)),
        "repetitions": repetitions,
        "max_attempts_per_slot": MAX_ATTEMPTS,
        "planned_requests": len(documents) * repetitions,
        "documents": documents,
        "skipped": skipped,
        "fingerprint": classifier.fingerprint,
    })
    return batch


def check_resumable(batch: Path, plan: dict, dataset: Path, classifier: Classifier) -> None:
    if plan["fingerprint"] != classifier.fingerprint:
        changed = sorted(k for k in set(plan["fingerprint"]) | set(classifier.fingerprint)
                         if plan["fingerprint"].get(k) != classifier.fingerprint.get(k))
        raise ValueError(f"configuration changed since planning: {', '.join(changed)}")
    for doc in plan["documents"]:
        current = rx.sha256((dataset / doc["input_path"]).read_text(encoding="utf-8"))
        if current != doc["input_sha256"]:
            raise ValueError(f"input changed since planning: {doc['document_id']}")


# --------------------------------------------------------------------------
# Execution
# --------------------------------------------------------------------------

def slot_state(rows: list[dict], doc_id: str, rep: int) -> tuple[bool, int, bool]:
    """Return (done, attempts so far, last attempt was a technical failure)."""
    mine = [r for r in rows if r["document_id"] == doc_id and int(r["repetition"]) == rep]
    done = any(r["outcome"] in ("prediction", "invalid_output") for r in mine)
    last_technical = bool(mine) and mine[-1]["outcome"] == "technical_failure"
    return done, len(mine), last_technical


async def run_attempt(batch: Path, dataset: Path, doc: dict, rep: int, attempt: int,
                      classifier: Classifier) -> dict:
    """Run one classification call and store everything about it."""
    doc_id = doc["document_id"]
    folder = batch / "attempts" / f"{doc_id}_r{rep}_a{attempt}"
    folder.mkdir(parents=True)
    text, _ = rx.strip_page_markers((dataset / doc["input_path"]).read_text(encoding="utf-8"))
    classifier.take_trace()  # discard anything left from earlier calls
    started = now()
    start = time.monotonic()
    final, raised = None, None
    try:
        final = await classifier.classify(text)
    except Exception as exc:  # noqa: BLE001 - production view handler turns this into unsupported
        raised = {"type": type(exc).__name__, "message": str(exc)[:500]}
    duration = round(time.monotonic() - start, 3)
    trace = classifier.take_trace()
    category = categorize(trace, final, raised, classifier.allowed_types,
                          classifier.parse_content)
    effective = final if final is not None else {
        "type": "unsupported", "confidence": 0.0,
        "reason": "production view fallback after an exception in classify_bescheid"}
    call = trace[-1] if trace else {}
    request = call.get("request")
    if request is not None:
        rx.write_json(folder / "request.json", {
            "body": request,
            "temperature_added_by_client": classifier.fingerprint.get("temperature"),
            "user_message_sha256": rx.sha256(request["messages"][-1]["content"])
            if request.get("messages") else None,
        })
        prompt_text = request["messages"][-1]["content"] if request.get("messages") else ""
        input_in_prompt = (batch / "inputs" / f"{doc_id}.txt").read_text(encoding="utf-8")
        if input_in_prompt not in prompt_text:
            category["anomalies"].append("planned model input not found in the sent prompt")
    rx.write_json(folder / "raw_response.json", {
        "response": call.get("response"), "error": call.get("error"),
        "llm_duration_s": call.get("duration_s"), "llm_started_at": call.get("started_at"),
        "calls_observed": len(trace)})
    result = {
        "document_id": doc_id, "repetition": rep, "attempt": attempt,
        "reference_type": doc["reference_type"], "group": doc["group"],
        "started_at": started, "finished_at": now(), "duration_s": duration,
        "classify_raised": raised, "production_return": final,
        "effective_production_result": effective, **category,
    }
    rx.write_json(folder / "result.json", result)
    error = (call.get("error") or {}).get("message") or (raised or {}).get("message") or ""
    append_status(batch, {
        "document_id": doc_id, "repetition": rep, "attempt": attempt,
        "outcome": category["outcome"], "invalid_reason": category["invalid_reason"] or "",
        "raw_type": category["raw_type"] if category["raw_type"] is not None else "",
        "final_type": effective.get("type"), "final_confidence": effective.get("confidence"),
        "production_path": category["production_path"],
        "attempt_dir": str(folder.relative_to(batch)), "started_at": started,
        "finished_at": result["finished_at"], "duration_s": duration, "error": error[:300],
    })
    return result


async def execute(batch: Path, dataset: Path, classifier: Classifier,
                  retry_technical: bool = False) -> dict:
    """Run every open slot once; with ``retry_technical`` retry technical failures once."""
    plan = json.loads((batch / "plan.json").read_text(encoding="utf-8"))
    counts = {"requests": 0, "skipped_done": 0, "skipped_failed_max": 0,
              "skipped_failed_no_retry": 0}
    for doc in plan["documents"]:
        for rep in range(1, plan["repetitions"] + 1):
            done, attempts, last_technical = slot_state(read_status(batch),
                                                        doc["document_id"], rep)
            if done:
                counts["skipped_done"] += 1
                continue
            if attempts and last_technical and not retry_technical:
                counts["skipped_failed_no_retry"] += 1
                continue
            if attempts >= plan["max_attempts_per_slot"]:
                counts["skipped_failed_max"] += 1
                continue
            result = await run_attempt(batch, dataset, doc, rep, attempts + 1, classifier)
            counts["requests"] += 1
            print(f"{doc['document_id']} r{rep} a{attempts + 1}: {result['outcome']} "
                  f"{result['effective_production_result'].get('type')} "
                  f"({result['duration_s']}s)", flush=True)
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--dataset", type=Path, default=rx.DEFAULT_DATASET)
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--documents", nargs="+", help="Limit to these document IDs")
    parser.add_argument("--cohort", help="Cohort of the dataset description (default: the "
                                          "classifier component's cohort)")
    parser.add_argument("--include-undecided", "--all-documents", action="store_true",
                        help="Ignore the cohort exclusions of the dataset description")
    parser.add_argument("--input-folder", default=INPUT_FOLDER,
                        help="Evaluation only: folder of <id>.txt inputs relative to "
                             "the dataset (default: b1_text)")
    parser.add_argument("--purpose", help="Free-text purpose recorded in plan.json")
    parser.add_argument("--resume", help="Batch ID to resume")
    parser.add_argument("--retry-technical", action="store_true",
                        help="Retry technical failures once (max 2 attempts per slot)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print the plan without writing anything or calling the model")
    args = parser.parse_args()
    dataset = args.dataset.resolve()
    classifier = production_classifier()
    excluded, cohort = ({}, None) if args.include_undecided else \
        dataset_spec.cohort_exclusions_for(dataset, "classifier", args.cohort)
    print(f"cohort={cohort} excluded={sorted(excluded)}")
    if args.dry_run:
        documents, skipped = plan_documents(dataset, classifier, excluded, args.documents,
                                            args.input_folder)
        print(f"input_folder={args.input_folder}")
        print(json.dumps({"fingerprint": classifier.fingerprint}, indent=2, ensure_ascii=False))
        for doc in documents:
            print(f"{doc['document_id']} {doc['group']:<11} {doc['reference_type']:<45} "
                  f"chars={doc['text_chars_before_limit']:>6} truncated={doc['truncated']}")
        for row in skipped:
            print(f"SKIP {row['document_id']}: {row['reason']}")
        supported = sum(d["group"] == "supported" for d in documents)
        print(f"documents={len(documents)} (supported {supported}, unsupported "
              f"{len(documents) - supported}); planned requests="
              f"{len(documents) * args.repetitions}")
        return 0
    if args.resume:
        batch = batch_root(dataset) / args.resume
        plan = json.loads((batch / "plan.json").read_text(encoding="utf-8"))
        check_resumable(batch, plan, dataset, classifier)
    else:
        batch = create_batch(dataset, classifier, args.repetitions, excluded, args.documents,
                             input_folder=args.input_folder, purpose=args.purpose)
        print(f"batch {batch.name}", flush=True)
    counts = asyncio.run(execute(batch, dataset, classifier, args.retry_technical))
    print(json.dumps({"batch": batch.name, **counts}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
