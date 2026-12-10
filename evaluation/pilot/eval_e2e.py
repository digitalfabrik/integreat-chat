"""Genuine end-to-end evaluation through the production Bescheid-Check view (#518, S6).

Each attempt submits one original source document to the production
``bescheidcheck.views.analyze`` view through Django's ``AsyncClient`` (the
real URL routing, upload validation, OCR, translation, classification,
extraction, explanation and counseling stages, SSE response). No text is
injected and no document type is assigned: the classification and the
extracted data are read from the final ``result`` event, exactly as a user
receives them. Production restrictions (file types, size, page limit, text
truncation) apply unchanged; a rejected original stays rejected.

Observation only, as in the component runners: LLM calls are recorded by
``eval_llm_trace`` (request, reply or error, purpose, transport class), and
the text the view assembles for classification and extraction is recorded by
wrapping ``views._extract_all_text`` (the function is called unchanged; its
result is fingerprinted and stored). Neither changes production behaviour.

Input variants: ``original`` (the source file as stored in the dataset,
uploaded under the neutral name ``<document_id><ext>``; only the extension is
taken from the original name) or ``prepared_copy`` (the dataset's prepared
copy; recorded as a *modified input*, a controlled experiment, never a
production processing of the original).

Per attempt (``attempts/<doc>_r<rep>_a<n>/``): ``upload.json``, ``http.json``,
``events.json`` (all SSE events), ``llm_calls.json``, ``document_text.txt``
(the observed classification/extraction input), ``result.json``
(``eval_classification`` format plus an ``end_to_end`` block) and
``run.json``/``response.json`` (``eval_extraction`` format). Intermediate
information the view does not expose (e.g. OCR confidence) is recorded as
not observable, never reconstructed.

Attempt categories (``categorise``): ``completed``; production rejections
that are final outcomes, not failures (``upload_rejected``,
``region_rejected``, ``ocr_rejected``); technical failures
(``ocr_failed``, ``stream_incomplete``, ``http_error``, classification or
extraction request failure). A completed attempt whose classification or
extraction request failed technically is a technical failure of the end to
end run even though production returned a fallback.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import sys
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

import eval_llm_trace as trace
import eval_runner as runner
import eval_stats as st
import run_classifier_batch as rcb
import run_extractor as rx
import run_ocr_batch as rob

OCR_REJECTION_PREFIX = "The document could not be processed"
CLASSIFICATION_FAILURE_PREFIX = "Classification failed"
NO_TEXT_REASON = "No text was found in the document."
CODE_FILES = ("integreat_chat/bescheidcheck/views.py",
              "integreat_chat/bescheidcheck/urls.py",
              "integreat_chat/bescheidcheck/services/ocr.py",
              "integreat_chat/bescheidcheck/services/classification.py",
              "integreat_chat/bescheidcheck/services/extraction.py",
              "integreat_chat/bescheidcheck/services/taxonomy.py",
              "integreat_chat/bescheidcheck/services/translation.py",
              "integreat_chat/bescheidcheck/services/page_order.py",
              "integreat_chat/bescheidcheck/services/explanation.py",
              "integreat_chat/bescheidcheck/services/counselor.py",
              "integreat_chat/bescheidcheck/services/sanitizer.py",
              "integreat_chat/bescheidcheck/static/prompts.py",
              "integreat_chat/chatanswers/services/llmapi.py",
              "integreat_chat/core/settings.py")
NOT_OBSERVABLE = ("OCR confidence and layout analysis internals",
                  "translation model output before sanitising",
                  "explanation page source (only presence)",
                  ("non-model network calls (CMS explanation lookup, region names): "
                   "not instrumented, only their effect on the final response"))


@dataclass
class E2EBackend:
    """The production view and its observers; injectable for offline tests."""

    submit: Callable[[str, bytes, str], Awaitable[dict]]
    take_trace: Callable[[], list[dict]]
    take_text: Callable[[], list[str]]
    allowed_types: frozenset[str]
    parse_content: Callable[[str], dict]
    prepare_text: Callable[[str], str]
    max_chars: int
    limits: dict
    count_pdf_pages: Callable[[str], int]
    fingerprint: dict
    model: str | None = None
    extra: dict = field(default_factory=dict)


def sha256(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------
# SSE
# --------------------------------------------------------------------------

def parse_sse(body: str) -> list[dict]:
    """Split an SSE body into ``{"event", "data"}`` dicts (data parsed as JSON)."""
    events = []
    for frame in body.replace("\r\n", "\n").split("\n\n"):
        event, data = "message", []
        for raw in frame.split("\n"):
            line = raw.strip("\r")
            if not line or line.startswith(":"):
                continue
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].lstrip(" "))
        if not data:
            continue
        text = "\n".join(data)
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = {"unparsed": text}
        events.append({"event": event, "data": payload})
    return events


# --------------------------------------------------------------------------
# Production wiring
# --------------------------------------------------------------------------

def install_text_observer() -> Callable[[], list[str]]:
    """Record the text ``views._extract_all_text`` returns (function unchanged)."""
    from integreat_chat.bescheidcheck import views

    current = views._extract_all_text
    take = getattr(current, "_eval_text_take", None)
    if take is not None:
        return take
    seen: list[str] = []

    def observed(pages):
        text = current(pages)
        seen.append(text)
        return text

    def take_text() -> list[str]:
        out = list(seen)
        seen.clear()
        return out

    observed._eval_text_take = take_text
    views._extract_all_text = observed
    return take_text


def host_header(allowed_hosts: list[str]) -> str:
    """A Host header the configured ``ALLOWED_HOSTS`` accepts.

    The Django test client sends ``testserver`` by default, which a production
    configuration rejects (``DisallowedHost``); outside a test environment the
    request must carry a host the configuration allows.
    """
    for host in allowed_hosts:
        host = host.strip()
        if host == "*" or host == "testserver":
            return "testserver"
        if host:
            return host.lstrip(".")
    return "localhost"  # Django's default for an empty ALLOWED_HOSTS under DEBUG


def production_backend(cfg: dict) -> E2EBackend:
    """Set up Django; return the production view behind the Django test client."""
    sys.path.insert(0, str(rx.PROJECT))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "integreat_chat.core.settings")
    import django

    django.setup()
    return django_backend(cfg)


def django_backend(cfg: dict) -> E2EBackend:
    """The production view via ``AsyncClient`` (Django must be configured)."""
    import inspect

    from django.conf import settings
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.test import AsyncClient, override_settings
    from pypdf import PdfReader

    from integreat_chat.bescheidcheck import views
    from integreat_chat.bescheidcheck.services import classification, extraction
    from integreat_chat.bescheidcheck.static.prompts import Prompts
    from integreat_chat.chatanswers.services import llmapi

    # Production starts from integreat_chat/manage.py, which puts that folder on
    # sys.path (some production modules import ``core...``); mirror it.
    app_dir = str(rx.PROJECT / "integreat_chat")
    if app_dir not in sys.path:
        sys.path.append(app_dir)
    cc = cfg["component_configuration"]
    region, language = cc["region"], cc.get("language", "de")
    model = cfg["model"]["name"]
    # Optional production stage (settings.BESCHEID_EXTRACTION_ENABLED). The run may
    # override it explicitly; the effective value is recorded in the fingerprint.
    extraction_flag = cc.get("extraction_enabled")
    overrides = {**({"BESCHEID_CLASSIFICATION_MODEL": model} if model else {}),
                 **({"BESCHEID_EXTRACTION_ENABLED": extraction_flag}
                    if extraction_flag is not None else {})}
    take_trace = trace.install()
    take_text = install_text_observer()
    server = host_header(list(getattr(settings, "ALLOWED_HOSTS", []) or []))
    url = f"/bescheidcheck/analyze/{language}/"

    class HostClient(AsyncClient):
        """``AsyncClient`` with the configured Host header.

        Django's test request factory always adds ``Host: testserver``; an
        extra header would be joined to it (``testserver,<host>``). The
        header is replaced in the ASGI scope instead.
        """

        def _base_scope(self, **request):
            scope = super()._base_scope(**request)
            scope["headers"] = [(k, v) for k, v in scope["headers"] if k != b"host"]
            scope["headers"].append((b"host", server.encode("ascii")))
            return scope

    async def submit(name: str, data: bytes, content_type: str) -> dict:
        client = HostClient()
        upload = SimpleUploadedFile(name, data, content_type=content_type)
        out: dict = {"url": url, "region": region, "language": language}
        t0 = time.monotonic()
        with override_settings(**overrides):
            response = await client.post(url, {"region": region, "files": upload})
            out["http_status"] = response.status_code
            out["content_type"] = response.get("Content-Type")
            if getattr(response, "streaming", False):
                chunks = []
                stream = response.streaming_content
                try:
                    if hasattr(stream, "__aiter__"):
                        async for chunk in stream:
                            chunks.append(chunk)
                    else:
                        chunks.extend(stream)
                except Exception as exc:  # noqa: BLE001 - the stream broke off
                    # A browser sees a truncated stream; the test client re-raises
                    # the view's exception. Keep the events received so far.
                    out["stream_error"] = f"{type(exc).__name__}: {exc}"[:500]
                body = b"".join(c if isinstance(c, bytes) else c.encode("utf-8")
                                for c in chunks).decode("utf-8")
                out["events"] = parse_sse(body)
            else:
                try:
                    out["json"] = json.loads(response.content)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    out["json"] = None
        out["duration_s"] = round(time.monotonic() - t0, 3)
        return out

    max_chars = inspect.signature(classification._text_from_html).parameters["max_chars"].default
    regions = getattr(settings, "INTEGREAT_REGIONS", {}) or {}
    fingerprint = {
        "execution_mode": "end_to_end",
        "model": model or settings.BESCHEID_CLASSIFICATION_MODEL,
        "temperature": 0, "llm_timeout_s": getattr(settings, "LLM_TIMEOUT", 300),
        "max_chars": max_chars,
        "prompt_template_sha256": rx.sha256(Prompts.BESCHEID_CLASSIFICATION),
        "extraction_prompt_template_sha256": rx.sha256(Prompts.BESCHEID_EXTRACTION),
        "schema_sha256": rx.sha256(json.dumps(extraction._EXTRACTION_SCHEMA, sort_keys=True,
                                              ensure_ascii=False)),
        "allowed_types_sha256": rx.sha256(json.dumps(sorted(classification._TYPE_ALLOWLIST),
                                                     ensure_ascii=False)),
        "limits": {"BESCHEID_MAX_PDF_PAGES": settings.BESCHEID_MAX_PDF_PAGES,
                   "BESCHEID_MAX_IMAGES": settings.BESCHEID_MAX_IMAGES,
                   "BESCHEID_MAX_UPLOAD_BYTES": settings.BESCHEID_MAX_UPLOAD_BYTES,
                   # read as production reads it (services/page_order.py)
                   "BESCHEID_PAGE_ORDERING": getattr(settings, "BESCHEID_PAGE_ORDERING",
                                                     "off")},
        "upload_gate": {"allowed_image_exts": list(views.ALLOWED_IMAGE_EXTS),
                        "allowed_pdf_ext": views.ALLOWED_PDF_EXT},
        "bescheid_ocr_settings": dict(getattr(settings, "BESCHEID_OCR", {}) or {}),
        # A production version without the flag always extracts.
        "extraction_enabled": (extraction_flag if extraction_flag is not None else
                               bool(getattr(settings, "BESCHEID_EXTRACTION_ENABLED", True))),
        "extraction_enabled_source": ("run configuration" if extraction_flag is not None
                                      else "production settings"),
        "code_sha256": {f: rob.file_sha256(rx.PROJECT / f) for f in CODE_FILES
                        if (rx.PROJECT / f).is_file()},
        "region": region, "region_configured": region in regions, "language": language,
        "language_supported": language in getattr(
            settings, "TRANSLATION_MODEL_SUPPORTED_LANGUAGES", ()),
        "config_file_note": ("integreat-chat.ini is not hashed or copied because it "
                             "contains credentials"),
        **rx.git_state(),
    }
    return E2EBackend(
        submit=submit, take_trace=take_trace, take_text=take_text,
        allowed_types=frozenset(classification._TYPE_ALLOWLIST),
        parse_content=lambda content: llmapi.LlmResponse(
            {"choices": [{"message": {"content": content}}]}).as_dict(),
        prepare_text=classification._text_from_html, max_chars=max_chars,
        limits={"max_pdf_pages": settings.BESCHEID_MAX_PDF_PAGES,
                "max_upload_bytes": settings.BESCHEID_MAX_UPLOAD_BYTES,
                "allowed_exts": (*views.ALLOWED_IMAGE_EXTS, views.ALLOWED_PDF_EXT),
                "pdf_ext": views.ALLOWED_PDF_EXT},
        count_pdf_pages=lambda path: len(PdfReader(path).pages),
        fingerprint=fingerprint, model=fingerprint["model"],
        extra={"region_configured": region in regions})


# --------------------------------------------------------------------------
# Categorisation (pure)
# --------------------------------------------------------------------------

def categorise(sub: dict, calls: list[dict], texts: list[str], backend: E2EBackend) -> dict:
    """One attempt -> processing status, stage outcomes, failure class."""
    out = {"processing": None, "technical": False, "failure_class": None,
           "classification": {"outcome": "not_processed"},
           "extraction": {"outcome": "not_processed"}, "anomalies": [],
           "degraded": [], "result": None}
    status = sub.get("http_status")
    events = sub.get("events") or []
    if status == 404:
        out["processing"] = "region_rejected"
        return out
    if status == 422:
        out["processing"] = "upload_rejected"
        return out
    if status != 200:
        out.update(processing="http_error", technical=True, failure_class="unknown")
        return out
    errors = [e["data"] for e in events if e["event"] == "error"]
    results = [e["data"] for e in events if e["event"] == "result"]
    stage_failed = {c["purpose"] for c in calls if "error" in c}
    for purpose in sorted(stage_failed - {"classification", "extraction"}):
        out["degraded"].append(f"{purpose} request failed (production continued)")
    if errors and not results:
        reason = str(errors[-1].get("reason", ""))
        if errors[-1].get("stage") == "ocr" and reason.startswith(OCR_REJECTION_PREFIX):
            out["processing"] = "ocr_rejected"
        else:
            out.update(processing="ocr_failed" if errors[-1].get("stage") == "ocr"
                       else "stream_error", technical=True,
                       failure_class=trace.failure_class(calls) or "no_llm")
        return out
    if not results:
        stage_calls = [c for c in calls if c["purpose"] in ("classification", "extraction")]
        out.update(processing="stream_incomplete", technical=True,
                   failure_class=trace.failure_class(stage_calls) or "unknown")
        done = [e["data"] for e in events if e["event"] == "stage"
                and e["data"].get("status") == "done"]
        out["anomalies"].append("no result event; last completed stage: "
                                + (done[-1].get("stage") if done else "none"))
        if sub.get("stream_error"):
            out["anomalies"].append("stream broke off: " + sub["stream_error"].split(":")[0])
        return out
    result = results[-1]
    out["processing"] = "completed"
    out["result"] = result
    final = result.get("classification") or {}
    cls_calls = [c for c in calls if c["purpose"] == "classification"]
    if not cls_calls:
        if final.get("reason") == NO_TEXT_REASON:
            cls = {"outcome": "prediction", "production_path": "no_text_fallback",
                   "raw_type": final.get("type"), "invalid_reason": None, "anomalies": []}
        else:
            cls = {"outcome": "technical_failure", "production_path": "view_exception_handler",
                   "raw_type": None, "invalid_reason": None,
                   "anomalies": ["no classification request observed"]}
    else:
        raised = ({"type": "view_exception_handler"} if str(final.get("reason", ""))
                  .startswith(CLASSIFICATION_FAILURE_PREFIX) else None)
        cls = rcb.categorize(cls_calls, None if raised else final, raised,
                             backend.allowed_types, backend.parse_content)
    cls["final"] = final
    out["classification"] = cls
    ex_calls = [c for c in calls if c["purpose"] == "extraction"]
    data = result.get("extracted_data")
    if any("error" in c for c in ex_calls):
        ex = {"outcome": "technical_failure", "error": ex_calls[-1]["error"]["message"]}
    elif not ex_calls:
        ex = {"outcome": "invalid_output",
              "error": "no extraction request (no document text)" if not texts or not
              (texts[-1] or "").strip() else "no extraction request observed"}
    elif not isinstance(data, dict) or not data:
        ex = {"outcome": "invalid_output", "error": "extracted_data missing or empty"}
    else:
        ex = {"outcome": "success", "error": None}
    out["extraction"] = ex
    if len(cls_calls) > 1 or len(ex_calls) > 1:
        out["anomalies"].append(f"{len(cls_calls)} classification and {len(ex_calls)} "
                                "extraction requests observed")
    failed = [c for c in cls_calls + ex_calls if "error" in c]
    if cls["outcome"] == "technical_failure" or ex["outcome"] == "technical_failure":
        out["technical"] = True
        out["failure_class"] = trace.failure_class(cls_calls + ex_calls) if failed \
            else "no_llm"
    if result.get("explanation") is None:
        out["degraded"].append("no explanation in the final response")
    if result.get("counseling") is None:
        out["degraded"].append("no counseling question in the final response")
    return out


# --------------------------------------------------------------------------
# Adapter
# --------------------------------------------------------------------------

class E2EAdapter:
    """``eval_runner`` adapter: one attempt = one submission of one document."""

    status_file_fields = (*runner.EXTRACTOR_STATUS, "processing", "classification_outcome")
    status_in_log = True

    def __init__(self, backend: E2EBackend):
        self.backend = backend

    def model_name(self) -> str | None:
        return self.backend.model

    def fingerprint(self, cfg: dict, spec: dict) -> dict:
        return {**self.backend.fingerprint, "input": {"variant": spec["variant"],
                                                      "modified_input": spec["modified_input"]}}

    def plan_documents(self, dataset, eligible, spec, cfg):
        docs, skipped = [], []
        limits = self.backend.limits
        for doc_id in eligible:
            d = dataset.documents[doc_id]
            source = dataset.root / d.source_path
            if spec["variant"] == "prepared_copy":
                if not d.prepared_path:
                    skipped.append({"document_id": doc_id,
                                    "reason": "no prepared copy (variant prepared_copy)"})
                    continue
                path = dataset.root / d.prepared_path
            else:
                path = source
            ext = path.suffix.lower()
            size = path.stat().st_size
            reasons = []
            if ext not in limits["allowed_exts"]:
                reasons.append(f"unsupported file type '{ext or '?'}'")
            if size > limits["max_upload_bytes"]:
                reasons.append(f"{size} bytes > {limits['max_upload_bytes']} bytes")
            pages = None
            if ext == limits["pdf_ext"]:
                try:
                    pages = self.backend.count_pdf_pages(str(path))
                except Exception as exc:  # noqa: BLE001 - recorded; the view decides
                    reasons.append(f"PDF not readable ({type(exc).__name__})")
            elif ext in limits["allowed_exts"]:
                pages = 1
            ref_type = dataset.reference_type(doc_id)
            docs.append({
                "document_id": doc_id, "filename": d.filename,
                "reference_type": ref_type,
                "group": "unsupported" if ref_type == dataset.unsupported_label
                else "supported",
                "upload_name": f"{doc_id}{ext}",
                "input_path": str(path.relative_to(dataset.root)),
                "input_sha256": rob.file_sha256(path), "input_bytes": size,
                "source_sha256": rob.file_sha256(source),
                "modified_input": spec["variant"] == "prepared_copy",
                "expected_gate": {"accepted": not reasons, "reasons": reasons,
                                  "basis": "static check of the production limits; "
                                           "the view decides"},
                "input_total_pages": pages,
                "expected_pages_processed": (min(pages, limits["max_pdf_pages"])
                                             if pages is not None else None),
                "pages_beyond_limit": (max(0, pages - limits["max_pdf_pages"])
                                       if pages is not None else None),
                "truncated": None,
            })
        return docs, skipped

    def prepare(self, root, dataset, plan) -> None:
        self.dataset_root = dataset.root
        (root / "attempts").mkdir(exist_ok=True)

    async def attempt(self, root, dataset, plan, doc, rep, n) -> runner.AttemptResult:
        doc_id = doc["document_id"]
        folder = root / "attempts" / f"{doc_id}_r{rep}_a{n}"
        folder.mkdir(parents=True)
        path = dataset.root / doc["input_path"]
        data = path.read_bytes()
        if sha256(data) != doc["input_sha256"]:
            raise runner.ResumeError(f"{doc_id}: input changed since planning")
        content_type = mimetypes.guess_type(doc["upload_name"])[0] or \
            "application/octet-stream"
        upload = {"upload_name": doc["upload_name"], "bytes": len(data),
                  "sha256": doc["input_sha256"], "content_type": content_type,
                  "variant": plan["input_variant"], "modified_input": doc["modified_input"]}
        rx.write_json(folder / "upload.json", upload)
        self.backend.take_trace()
        self.backend.take_text()
        started, t0 = runner.now(), time.monotonic()
        try:
            sub = await self.backend.submit(doc["upload_name"], data, content_type)
        except Exception as exc:  # noqa: BLE001 - failure of the test client itself
            sub = {"http_status": None, "client_error": f"{type(exc).__name__}: {exc}"[:500]}
        duration = round(time.monotonic() - t0, 3)
        calls = self.backend.take_trace()
        texts = self.backend.take_text()
        cat = categorise(sub, calls, texts, self.backend)
        if sub.get("client_error"):
            cat.update(processing="client_error", technical=True,
                       failure_class=trace.failure_class(calls) or "unknown")
        rx.write_json(folder / "http.json", {k: v for k, v in sub.items() if k != "events"})
        rx.write_json(folder / "events.json", sub.get("events") or [])
        rx.write_json(folder / "llm_calls.json", calls)
        text = texts[-1] if texts else None
        text_info = None
        if text is not None:
            (folder / "document_text.txt").write_text(text, encoding="utf-8")
            collapsed = " ".join(text.split())
            model_input = self.backend.prepare_text(text)
            text_info = {"chars": len(text), "sha256": sha256(text),
                         "model_input_chars": len(model_input),
                         "model_input_sha256": sha256(model_input),
                         "truncated": len(collapsed) > self.backend.max_chars,
                         "chars_cut": max(0, len(collapsed) - self.backend.max_chars)}
        result = cat["result"] or {}
        pages = result.get("pages") or []
        e2e = {
            "processing": cat["processing"], "technical": cat["technical"],
            "failure_class": cat["failure_class"], "http_status": sub.get("http_status"),
            "end_to_end_duration_s": duration,
            "view_total_seconds": result.get("total_seconds"),
            "stages_seconds": result.get("stages"),
            "stage_events": [e["data"] for e in sub.get("events") or []
                             if e["event"] == "stage"],
            "error_events": [e["data"] for e in sub.get("events") or []
                             if e["event"] == "error"],
            "pages_processed": len(pages) if cat["result"] else None,
            "pages_planned_by_limit": doc.get("expected_pages_processed"),
            "pages_beyond_limit": doc.get("pages_beyond_limit"),
            "paragraphs": sum(len(p.get("paragraphs") or []) for p in pages),
            "document_text": text_info,
            "classification": {k: v for k, v in cat["classification"].items()
                               if k not in ("raw_content", "raw_parsed")},
            "extraction": cat["extraction"],
            "explanation_present": (result.get("explanation") is not None
                                    if cat["result"] else None),
            "counseling_present": (result.get("counseling") is not None
                                   if cat["result"] else None),
            "target_language": result.get("target_language"),
            "llm_requests": dict(Counter(c["purpose"] for c in calls)),
            "llm_failures": [{"purpose": c["purpose"], "transport": c["transport"],
                              "error": c["error"]} for c in calls if "error" in c],
            "degraded": cat["degraded"], "anomalies": cat["anomalies"],
            "expected_gate": doc["expected_gate"],
            "not_observable": list(NOT_OBSERVABLE),
            "modified_input": doc["modified_input"],
        }
        if cat["processing"] == "upload_rejected" and doc["expected_gate"]["accepted"]:
            e2e["anomalies"].append("rejected by the view although the static check passed")
        if cat["processing"] == "completed" and not doc["expected_gate"]["accepted"]:
            e2e["anomalies"].append("accepted by the view although the static check failed")
        cls = cat["classification"]
        processed = cat["processing"] == "completed"
        if cat["technical"]:
            outcome = "technical_failure"
        elif not processed:
            outcome = "not_processed"
        else:
            outcome = cls["outcome"]
        final = cls.get("final") if processed else None
        rx.write_json(folder / "result.json", {
            "document_id": doc_id, "repetition": rep, "attempt": n,
            "reference_type": doc["reference_type"], "group": doc["group"],
            "started_at": started, "finished_at": runner.now(), "duration_s": duration,
            "classify_raised": None, "production_return": final,
            "effective_production_result": final or {"type": None, "confidence": None},
            "outcome": outcome, "invalid_reason": cls.get("invalid_reason"),
            "raw_content": cls.get("raw_content"), "raw_parsed": cls.get("raw_parsed"),
            "raw_type": cls.get("raw_type"), "raw_confidence": cls.get("raw_confidence"),
            "production_path": cls.get("production_path") or cat["processing"],
            "anomalies": cls.get("anomalies", []) + cat["anomalies"],
            "end_to_end": e2e})
        extracted = result.get("extracted_data") if processed else None
        rx.write_json(folder / "response.json", {
            "document_id": doc_id, "document_type": (final or {}).get("type"),
            "extracted_data": extracted if isinstance(extracted, dict) else {}})
        fp = self.backend.fingerprint
        # A disabled extraction stage is a production configuration, not an output.
        disabled = processed and not fp.get("extraction_enabled", True)
        ex_status = ("technical_failure" if cat["technical"] else
                     "not_processed" if not processed or disabled else
                     "success" if cat["extraction"]["outcome"] == "success"
                     else "invalid_output")
        meta = {
            "experiment": plan.get("label") or "end_to_end", "document_id": doc_id,
            "execution_id": plan["execution_id"], "repetition": rep, "attempt": n,
            "started_at": started, "finished_at": runner.now(), "duration_s": duration,
            "input_text_path": None,
            "input_text_sha256": (text_info or {}).get("sha256"),
            "input_variant": plan["input_variant"], "input_file_sha256": doc["input_sha256"],
            "model_input_sha256": (text_info or {}).get("model_input_sha256"),
            "max_chars": fp.get("max_chars"),
            "truncated": (text_info or {}).get("truncated"),
            "document_type": (final or {}).get("type"),
            "document_type_source": "production_e2e",
            "reference_type": doc["reference_type"], "model": fp.get("model"),
            "prompt_template_sha256": fp.get("extraction_prompt_template_sha256"),
            "schema_sha256": fp.get("schema_sha256"),
            "production_diff_sha256": fp.get("production_diff_sha256"),
            "commit": fp.get("commit"), "execution_mode": "end_to_end",
            "extraction_status": ex_status,
            "extraction_error": (
                "extraction disabled in the production configuration "
                "(BESCHEID_EXTRACTION_ENABLED)" if disabled and not cat["technical"] else
                cat["extraction"].get("error")
                or (cat["processing"] if ex_status != "success" else None)),
            "transport": cat["failure_class"], "processing": cat["processing"],
            "calls_observed": len(calls),
        }
        rx.write_json(folder / "run.json", meta)
        row = {"document_id": doc_id, "experiment": meta["experiment"], "repetition": rep,
               "status": ex_status, "run_dir": runner._run_dir(folder, dataset.root),
               "error": (meta["extraction_error"] or "")[:300], "attempt": n,
               "transport": cat["failure_class"] or "", "started_at": started,
               "finished_at": meta["finished_at"], "duration_s": duration,
               "processing": cat["processing"], "classification_outcome": cls["outcome"]}
        return runner.AttemptResult(outcome, cat["technical"], cat["failure_class"],
                                    llm_requests=len(calls), status_row=row,
                                    details={"dir": str(folder.relative_to(root)),
                                             "processing": cat["processing"]})

    def recover(self, root: Path, start: dict) -> runner.AttemptResult | None:
        folder = root / start["dir"]
        if not (folder / "run.json").is_file():
            return None
        result = json.loads((folder / "result.json").read_text(encoding="utf-8"))
        meta = json.loads((folder / "run.json").read_text(encoding="utf-8"))
        e2e = result["end_to_end"]
        row = {"document_id": meta["document_id"], "experiment": meta["experiment"],
               "repetition": meta["repetition"], "status": meta["extraction_status"],
               "run_dir": runner._run_dir(folder, self.dataset_root),
               "error": (meta.get("extraction_error") or "")[:300],
               "attempt": meta["attempt"], "transport": meta.get("transport") or "",
               "started_at": meta["started_at"], "finished_at": meta["finished_at"],
               "duration_s": meta["duration_s"], "processing": e2e["processing"],
               "classification_outcome": e2e["classification"].get("outcome")}
        return runner.AttemptResult(result["outcome"], e2e["technical"], e2e["failure_class"],
                                    llm_requests=meta.get("calls_observed"), status_row=row,
                                    details={"dir": start["dir"], "recovered": True})

    def write_status(self, root: Path, row: dict) -> None:
        runner._append_csv(root / "status.csv", self.status_file_fields, row)

    def status_rows(self, root: Path) -> list[dict]:
        return runner._read_csv(root / "status.csv")


# --------------------------------------------------------------------------
# Processing summary (no model requests)
# --------------------------------------------------------------------------

def final_attempts(root: Path) -> list[dict]:
    """The final attempt (``result.json``) of every planned slot (None if not run)."""
    plan = json.loads((root / "plan.json").read_text(encoding="utf-8"))
    by_slot: dict[tuple, list[dict]] = {}
    for path in sorted((root / "attempts").glob("*/result.json")):
        r = json.loads(path.read_text(encoding="utf-8"))
        by_slot.setdefault((r["document_id"], r["repetition"]), []).append(r)
    out = []
    for doc in plan["documents"]:
        for rep in range(1, plan["repetitions"] + 1):
            tries = sorted(by_slot.get((doc["document_id"], rep), []),
                           key=lambda r: r["attempt"])
            final = next((r for r in reversed(tries) if r["outcome"] != "technical_failure"),
                         tries[-1] if tries else None)
            out.append({"document_id": doc["document_id"], "repetition": rep,
                        "attempts": len(tries), "final": final, "plan": doc})
    return out


def summarise(root: Path) -> dict:
    """Processing metrics of an end-to-end run, kept apart from quality metrics.

    Coverage (slots with a usable final response), processing outcomes
    (completed, production rejections, technical failures by kind) and
    durations. Quality comes from ``evaluate.py classification`` (effective
    view = the final response) and ``evaluate.py extraction`` on the same run.
    """
    plan = json.loads((root / "plan.json").read_text(encoding="utf-8"))
    slots = final_attempts(root)
    finals = [s["final"] for s in slots if s["final"]]
    e2e = [f["end_to_end"] for f in finals]
    completed = [e for e, f in zip(e2e, finals, strict=True)
                 if e["processing"] == "completed" and f["outcome"] != "technical_failure"]
    durations = [e["end_to_end_duration_s"] for e in completed]
    stage_names = sorted({k for e in completed for k in (e["stages_seconds"] or {})})
    calls = Counter()
    for path in (root / "attempts").glob("*/llm_calls.json"):
        calls.update(c["purpose"] for c in json.loads(path.read_text(encoding="utf-8")))
    state = runner.inspect_run(root)
    return {
        "execution_id": plan["execution_id"], "execution_mode": plan["execution_mode"],
        "input_variant": plan["input_variant"],
        "modified_input": plan["input"].get("modified_input"),
        "planned_slots": len(slots), "slots_run": len(finals),
        "run_complete": state["complete"], "run_states": state["states"],
        "processing": dict(Counter(e["processing"] for e in e2e)),
        "final_outcomes": dict(Counter(f["outcome"] for f in finals)),
        "coverage": {"completed": len(completed), "planned": len(slots),
                     "rate": st.ratio(len(completed), len(slots))},
        "production_rejections": sorted(
            f"{f['document_id']} r{f['repetition']}: {f['end_to_end']['processing']}"
            for f in finals if f["outcome"] == "not_processed"),
        "technical_failures": sorted(
            f"{f['document_id']} r{f['repetition']}: {f['end_to_end']['processing']}"
            f" ({f['end_to_end']['failure_class']})"
            for f in finals if f["outcome"] == "technical_failure"),
        "classification_outcomes": dict(Counter(e["classification"].get("outcome")
                                                for e in completed)),
        "extraction_outcomes": dict(Counter(e["extraction"].get("outcome")
                                            for e in completed)),
        "durations_s": {
            "end_to_end_median": st_median(durations), "end_to_end_max":
            max(durations) if durations else None,
            "stages_median": {k: st_median([e["stages_seconds"][k] for e in completed
                                            if k in (e["stages_seconds"] or {})])
                              for k in stage_names}},
        "limits": {
            "documents_beyond_page_limit": sum(bool(s["plan"].get("pages_beyond_limit"))
                                               for s in slots if s["repetition"] == 1),
            "text_truncated_slots": sum(bool((e["document_text"] or {}).get("truncated"))
                                        for e in completed),
            "upload_rejected_slots": sum(e["processing"] == "upload_rejected" for e in e2e)},
        "degraded": dict(Counter(d for e in e2e for d in e["degraded"])),
        "anomalies": sorted({a for e in e2e for a in e["anomalies"]}),
        "attempts": sum(s["attempts"] for s in slots),
        "llm_requests_by_purpose": dict(calls), "llm_requests": sum(calls.values()),
        "quality": "see the classification (effective view = final response) and "
                   "extraction envelopes of this run",
        "not_observable": list(NOT_OBSERVABLE),
    }


def st_median(values: list[float]) -> float | None:
    import statistics
    return round(statistics.median(values), 3) if values else None
