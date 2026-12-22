"""Offline tests for the generic runners and the end-to-end mode (#518, S6).

Synthetic data only (invented text in generated PDFs). The production
classifier, extractor and Bescheid-Check view run unchanged; the language
model is a local fake HTTP server on 127.0.0.1 (real aiohttp requests through
``LlmApiClient.chat_prompt``), OCR is a fake ``convert_page`` that reads the
synthetic PDF text, and the CMS explanation lookup points to a closed local
port. Failures (DNS, refused connection, timeout, disconnect, HTTP 500,
invalid replies, crashes) are simulated; nothing leaves the machine.
"""

from __future__ import annotations

import asyncio
import csv
import json
import os
import shutil
import socket
import sys
import threading
from pathlib import Path

import pytest
from aiohttp import web
from django.test import override_settings

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dataset_spec
import eval_compare as ecmp
import eval_e2e
import eval_llm_trace as trace
import eval_ocr as eo
import eval_results as er
import eval_runner as runner
import evaluate
import run_ocr_batch as rob

CANARY = "canary-credential-0123456789abcdef"
TYPES = {"DOC-D1": "ladung-anhörung", "DOC-D2": "unsupported", "DOC-D3": "ladung-anhörung",
         "DOC-D4": "anerkennung-asyl"}
FIELDS = {"authority": {"type": "string", "matching": "exact"},
          "deadline_date": {"type": "date", "matching": "date"}}
LABELS = ["anerkennung-asyl", "ladung-anhörung"]


def production_extracts_unsupported() -> bool:
    """Production policy for a document classified ``unsupported``.

    Before commit 004394a (separate Extractor work) production skips the
    extraction request for unsupported types and returns ``{}``; since then it
    extracts every type. The runner records whichever policy is installed, so
    tests of that outcome assert the installed policy exactly.
    """
    from integreat_chat.bescheidcheck.services import extraction

    return extraction.get_extraction_schema("unsupported") is not None


# --------------------------------------------------------------------------
# Synthetic dataset
# --------------------------------------------------------------------------

def make_pdf(path: Path, pages: list[str]) -> None:
    """A minimal valid PDF with one line of ASCII text per page."""
    n = len(pages)
    objs = ["<< /Type /Catalog /Pages 2 0 R >>",
            "<< /Type /Pages /Kids [" + " ".join(f"{4 + 2 * i} 0 R" for i in range(n))
            + f"] /Count {n} >>",
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    for i, text in enumerate(pages):
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET"
        objs.append("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources "
                    f"<< /Font << /F1 3 0 R >> >> /Contents {5 + 2 * i} 0 R >>")
        objs.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
    out = b"%PDF-1.4\n"
    offsets = []
    for i, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{obj}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
            .encode())
    path.write_bytes(out)


DOCS = {
    # id: (file, pages, reference type)
    "D1": ("D1.pdf", ["DOC-D1 Einladung zur Anhoerung am 15.01.2030",
                      "DOC-D1 Seite zwei Synthetic Office"], "ladung-anhörung"),
    "D2": ("D2.pdf", ["DOC-D2 Werbung ohne Bezug"], "unsupported"),
    "D3": ("D3.docx", None, "ladung-anhörung"),
    "D4": ("D4.pdf", ["DOC-D4 Anerkennung Seite eins", "DOC-D4 Seite zwei",
                      "DOC-D4 Seite drei"], "anerkennung-asyl"),
}


def make_dataset(root: Path, docs: dict | None = None) -> Path:
    docs = docs or DOCS
    for sub in ("sources", "references", "transcripts", "prepared"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    manifest, approvals, prepared = [], [], []
    for doc_id, (name, pages, ref_type) in docs.items():
        if pages is None:
            (root / "sources" / name).write_bytes(b"PK\x03\x04 synthetic docx")
            make_pdf(root / "prepared" / f"{doc_id}.pdf", ["DOC-D3 prepared copy text"])
            prepared.append({"document_id": doc_id, "prepared": f"prepared/{doc_id}.pdf",
                             "method": "synthetic"})
            pages = ["DOC-D3 prepared copy text"]
        else:
            make_pdf(root / "sources" / name, pages)
        manifest.append({"id": doc_id, "file": name})
        approvals.append({"id": doc_id, "state": "approved", "type": ref_type})
        (root / "transcripts" / f"{doc_id}.txt").write_text(
            "".join(f"=== PAGE {i} ===\n{t}\n" for i, t in enumerate(pages, 1)),
            encoding="utf-8")
        (root / "references" / f"{doc_id}.json").write_text(json.dumps({
            "document_id": doc_id, "filename": name, "classification": {"type": ref_type},
            "extracted_data": {"authority": "Synthetic Office",
                               "deadline_date": "2030-01-15"}}), encoding="utf-8")
    for fname, rows in (("manifest.csv", manifest), ("approvals.csv", approvals)):
        with (root / fname).open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    (root / "prepared" / "preparation.json").write_text(json.dumps(prepared),
                                                       encoding="utf-8")
    (root / "dataset.json").write_text(json.dumps({
        "format": "bescheidcheck-evaluation-dataset", "format_version": 1,
        "dataset_id": "synthetic_s6", "version": "1.0.0", "reference_version": "2026-12-04",
        "description": "Synthetic S6 test dataset (invented content only).",
        "files": {"manifest": "manifest.csv", "source_documents": "sources",
                  "references": "references", "approval_queue": "approvals.csv",
                  "prepared_documents": "prepared/preparation.json"},
        "manifest_columns": {"document_id": "id", "filename": "file"},
        "approval": {"id_column": "id", "status_column": "state", "approved_status": "approved",
                     "type_column": "type"},
        "labels": {"unsupported": "unsupported", "supported": LABELS},
        "fields": FIELDS,
        "text_inputs": {"transcript": {"folder": "transcripts", "kind": "manual_transcription",
                                       "independent_ground_truth": True,
                                       "page_marker": "=== PAGE n ==="}},
        "cohorts": {"all": {"description": "all", "exclude": {}},
                    "without_d4": {"description": "test", "exclude": {"D4": "test exclusion"}}},
        "default_cohort": "all",
        "components": {"classifier": {"text_input": "transcript"},
                       "extractor": {"text_input": "transcript"},
                       "ocr": {"text_reference": "transcript"}, "end_to_end": {}},
    }, ensure_ascii=False), encoding="utf-8")
    return root


@pytest.fixture
def ds_root(tmp_path):
    return make_dataset(tmp_path / "ds")


# --------------------------------------------------------------------------
# Fake model server, fake OCR
# --------------------------------------------------------------------------

class FakeLlm:
    """Scripted chat-completions server. Actions per (marker, purpose), FIFO."""

    def __init__(self):
        self.script: dict[tuple, list] = {}
        self.requests: list[dict] = []
        self.port = None

    def plan(self, marker, purpose, *actions):
        self.script.setdefault((marker, purpose), []).extend(actions)

    def count(self, purpose=None):
        return sum(1 for r in self.requests if purpose in (None, r["purpose"]))

    async def handle(self, request):
        body = await request.json()
        fmt = json.dumps(body.get("response_format") or {})
        purpose = ("extraction" if "authority" in fmt else
                   "classification" if body.get("response_format") else "other")
        content = body["messages"][-1]["content"]
        marker = next((m for m in TYPES if m in content), None)
        self.requests.append({"purpose": purpose, "marker": marker,
                              "authorization": request.headers.get("Authorization")})
        actions = self.script.get((marker, purpose)) or []
        action = actions.pop(0) if actions else "ok"
        if action == "http500":
            return web.Response(status=500, text="synthetic server error")
        if action == "timeout":
            await asyncio.sleep(1.5)
        if action == "disconnect":
            request.transport.close()
            return web.Response(status=200)
        if action == "garbage":
            reply = "this is not json"
        elif purpose == "classification":
            reply = json.dumps({"type": TYPES.get(marker, "unsupported"), "confidence": 0.9,
                                "reason": "synthetic"}, ensure_ascii=False)
        elif purpose == "extraction":
            reply = json.dumps({"authority": "Synthetic Office", "deadline_date": "2030-01-15",
                                "required_action": "Bitte erscheinen Sie zum Termin.",
                                "confidence": 0.8})
        else:
            reply = "{}"
        return web.json_response({"choices": [{"message": {"content": reply},
                                               "finish_reason": "stop"}], "model": "fake"})


@pytest.fixture
def llm():
    fake = FakeLlm()
    loop = asyncio.new_event_loop()
    ready = threading.Event()
    holder = {}

    def serve():
        asyncio.set_event_loop(loop)
        app = web.Application()
        app.router.add_post("/chat/completions", fake.handle)
        app_runner = web.AppRunner(app)
        loop.run_until_complete(app_runner.setup())
        site = web.TCPSite(app_runner, "127.0.0.1", 0)
        loop.run_until_complete(site.start())
        fake.port = site._server.sockets[0].getsockname()[1]
        holder["runner"] = app_runner
        ready.set()
        loop.run_forever()
        loop.run_until_complete(app_runner.cleanup())

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    assert ready.wait(10)
    yield fake
    loop.call_soon_threadsafe(loop.stop)
    thread.join(10)


def closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def prod_settings(server: str, **extra):
    return override_settings(
        LLM_SERVER=server, LLM_TIMEOUT=0.5, LLM_API_KEY=CANARY,
        INTEGREAT_REGIONS={"test-region": {"name": "Test", "human_counseling": False}},
        INTEGREAT_CMS_DOMAIN=f"127.0.0.1:{closed_port()}", BESCHEID_PAGE_ORDERING="off",
        **extra)


def fake_convert_page(path, page_no=1, max_num_pages=1):
    from pypdf import PdfReader

    from integreat_chat.bescheidcheck.services.ocr import OcrPage
    text = PdfReader(path).pages[0].extract_text().strip()
    if "BREAK-OCR" in text:
        raise OSError("synthetic OCR engine failure")
    return OcrPage(page_no=page_no, html=f'<p data-para-id="p-{page_no}-0">{text}</p>',
                   paragraphs=[{"id": f"p-{page_no}-0", "text": text, "x": 0.1, "y": 0.1,
                                "width": 0.8, "height": 0.1}])


@pytest.fixture
def fake_ocr(monkeypatch):
    from integreat_chat.bescheidcheck.services import ocr
    monkeypatch.setattr(ocr, "convert_page", fake_convert_page)


def cfg(ds_root, component, **kw):
    retry = {"unsent_backoff_s": 0, "max_slot_seconds": 60, **kw.pop("retry", {})}
    return runner.normalise_config({"dataset": str(ds_root), "component": component,
                                    "retry": retry, "preflight": False, **kw})


def run(root, dataset, adapter, **kw):
    async def no_sleep(_):
        return None
    return asyncio.run(runner.execute(root, dataset, adapter, sleep=no_sleep,
                                      log=lambda _m: None, **kw))


def assert_no_canary(root: Path):
    for path in root.rglob("*"):
        if path.is_file():
            assert CANARY.encode() not in path.read_bytes(), path


def log_events(root, event):
    return [e for e in runner.read_log(root) if e.get("event") == event]


# --------------------------------------------------------------------------
# Configuration, dataset, dry run
# --------------------------------------------------------------------------

class TestConfiguration:
    def test_defaults_and_bounds(self, ds_root):
        c = cfg(ds_root, "classifier")
        assert c["repetitions"] == 1 and c["input"] == {"variant": None}
        assert c["model"] == {"name": None, "parameters": {}}
        assert c["retry"]["max_unsent_retries"] == 3

    @pytest.mark.parametrize("raw, message", [
        ({"component": "x"}, "component must be"),
        ({"component": "classifier", "foo": 1}, "unknown configuration keys"),
        ({"component": "classifier", "repetitions": 0}, "repetitions"),
        ({"component": "classifier", "retry": {"max_unsent_retries": 1000}},
         "max_unsent_retries"),
        ({"component": "classifier", "retry": {"max_response_retries": -1}},
         "max_response_retries"),
        ({"component": "classifier", "model": {"parameters": {"temperature": 0.7}}},
         "cannot be set through the production path"),
        ({"component": "ocr", "repetitions": 2}, "OCR component runs once"),
        ({"component": "ocr", "input": {"variant": "prepared"}}, "ocr input variant"),
        ({"component": "end_to_end"}, "region"),
        ({"component": "end_to_end", "component_configuration": {"region": "r"},
          "input": {"variant": "converted"}}, "end_to_end input variant"),
        ({"component": "end_to_end", "component_configuration": {
            "region": "r", "extraction_enabled": "yes"}}, "extraction_enabled must be"),
        ({"component": "classifier", "document_type_source": "reference"},
         "applies to the extractor only"),
        ({"component": "extractor", "document_type_source": "guess"},
         "document_type_source must be"),
        ({"component": "classifier", "input": {"variant": "ocr_batch"}}, "needs 'batch'"),
    ])
    def test_invalid(self, ds_root, raw, message):
        with pytest.raises(runner.ConfigError, match=message):
            runner.normalise_config({"dataset": str(ds_root), **raw})

    def test_dataset_validation_before_execution(self, ds_root):
        dataset = dataset_spec.load(ds_root)
        c = cfg(ds_root, "classifier", input={"variant": "missing"}, documents=["D9"])
        errors = runner.validate(c, dataset)
        assert any("missing" in e for e in errors)
        assert any("D9" in e for e in errors)
        with pytest.raises(runner.ConfigError):
            runner.create(c, dataset, FakeAdapter())


class FakeAdapter:
    """Minimal adapter for planning tests (never executes a request)."""

    status_file_fields = runner.EXTRACTOR_STATUS
    status_in_log = False

    def __init__(self, model="fake-model", fp=None):
        self.model, self.fp, self.calls = model, fp or {"prompt": "p1"}, 0

    def model_name(self):
        return self.model

    def fingerprint(self, cfg, spec):
        return {**self.fp, "input": {"variant": spec["variant"]},
                "execution_mode": "component"}

    def plan_documents(self, dataset, eligible, spec, cfg):
        docs = []
        for d in eligible:
            path = runner.input_path(spec, dataset, d) if "folder" in spec else None
            docs.append({"document_id": d, "reference_type": dataset.reference_type(d),
                         "input_sha256": runner.sha256_text(path.read_text(encoding="utf-8"))
                         if path else None})
        return docs, []

    def prepare(self, root, dataset, plan):
        pass

    async def attempt(self, root, dataset, plan, doc, rep, n):
        self.calls += 1
        return runner.AttemptResult("prediction", False)


class TestPlanning:
    def test_cohorts_documents_and_variants(self, ds_root):
        dataset = dataset_spec.load(ds_root)
        plan = runner.build_plan(cfg(ds_root, "classifier", cohort="without_d4"), dataset,
                                 FakeAdapter())
        assert [d["document_id"] for d in plan["documents"]] == ["D1", "D2", "D3"]
        assert plan["skipped"] == [{"document_id": "D4", "reason": "test exclusion"}]
        assert plan["input"]["variant"] == "transcript"
        assert plan["input"]["kind"] == "manual_transcription"
        plan = runner.build_plan(cfg(ds_root, "classifier", documents=["D2"]), dataset,
                                 FakeAdapter())
        assert [d["document_id"] for d in plan["documents"]] == ["D2"]

    def test_ocr_batch_input_variant(self, ds_root):
        batch = ds_root / "runs" / "ocr_batches" / "ocr_x"
        (batch / "document_text").mkdir(parents=True)
        (batch / "plan.json").write_text(json.dumps({"created_at": "t"}), encoding="utf-8")
        (batch / "document_text" / "D1.txt").write_text("DOC-D1 ocr text", encoding="utf-8")
        dataset = dataset_spec.load(ds_root)
        c = cfg(ds_root, "classifier", input={"variant": "ocr_batch", "batch": "ocr_x"})
        plan = runner.build_plan(c, dataset, FakeAdapter())
        assert [d["document_id"] for d in plan["documents"]] == ["D1"]
        assert plan["input"]["kind"] == "ocr_output" and plan["input"]["batch"] == "ocr_x"
        assert {s["document_id"] for s in plan["skipped"]} == {"D2", "D3", "D4"}

    def test_dry_run_writes_nothing_and_requests_nothing(self, ds_root):
        dataset = dataset_spec.load(ds_root)
        before = sorted(p for p in ds_root.rglob("*"))
        adapter = FakeAdapter()
        out = runner.dry_run(cfg(ds_root, "classifier", repetitions=3), dataset, adapter)
        assert out["valid"] and out["planned_slots"] == 12
        assert out["max_model_requests_without_retries"] == 12
        assert adapter.calls == 0
        assert sorted(p for p in ds_root.rglob("*")) == before
        bad = runner.dry_run(cfg(ds_root, "classifier", input={"variant": "nope"}), dataset,
                             adapter)
        assert not bad["valid"]

    def test_plan_metadata(self, ds_root):
        dataset = dataset_spec.load(ds_root)
        root = runner.create(cfg(ds_root, "classifier", label="exp-a",
                                 output={"execution_id": "x1"}), dataset, FakeAdapter())
        plan = json.loads((root / "plan.json").read_text(encoding="utf-8"))
        fps = dataset.fingerprints()
        assert plan["format"] == runner.FORMAT and plan["execution_id"] == "x1"
        assert plan["dataset"]["dataset_fingerprint"] == fps["dataset_fingerprint"]
        assert plan["dataset"]["reference_fingerprint"] == fps["reference_fingerprint"]
        assert plan["model"]["name"] == "fake-model"
        assert plan["model"]["parameters"] == {"temperature": 0}
        assert plan["code_version"]["evaluation_code_sha256"]["eval_runner.py"]
        assert "production_diff_sha256" in plan["code_version"]
        assert plan["runtime"]["python"]
        assert plan["execution_mode"] == "component"
        assert all(d["input_sha256"] for d in plan["documents"])
        assert plan["execution_fingerprint"] == er.fingerprint(runner._resume_view(plan))
        assert log_events(root, "created")


# --------------------------------------------------------------------------
# Transport classification (simulated exceptions only)
# --------------------------------------------------------------------------

class TestTransport:
    def test_classify_exception(self):
        import aiohttp
        from aiohttp.client_reqrep import ConnectionKey

        from integreat_chat.chatanswers.services.llmapi import LlmClientError
        key = ConnectionKey("h", 80, False, True, None, None, None)
        assert trace.classify_exception(aiohttp.ClientConnectorDNSError(
            key, OSError("dns"))) == "unsent"
        assert trace.classify_exception(aiohttp.ClientConnectorError(
            key, ConnectionRefusedError("refused"))) == "unsent"
        assert trace.classify_exception(aiohttp.ConnectionTimeoutError()) == "unsent"
        assert trace.classify_exception(TimeoutError()) == "timeout"
        assert trace.classify_exception(aiohttp.SocketTimeoutError()) == "timeout"
        assert trace.classify_exception(aiohttp.ServerDisconnectedError()) == "interrupted"
        assert trace.classify_exception(LlmClientError("x", status=502)) == "received"
        assert trace.classify_exception(ValueError("x")) == "unknown"

    def test_failure_class(self):
        unsent = {"error": {}, "transport": "unsent"}
        ok = {"transport": "received", "response": {}}
        assert trace.failure_class([ok]) is None
        assert trace.failure_class([unsent, unsent]) == "unsent"
        assert trace.failure_class([ok, unsent]) == "partially_sent"
        assert trace.failure_class([unsent, {"error": {}, "transport": "timeout"}]) == "timeout"


# --------------------------------------------------------------------------
# Component runs through the unchanged production code
# --------------------------------------------------------------------------

def server(llm):
    return f"http://127.0.0.1:{llm.port}"


class TestClassifierRuns:
    def test_success_metadata_and_saved_response_evaluation(self, ds_root, llm):
        with prod_settings(server(llm)):
            c = cfg(ds_root, "classifier", repetitions=2, output={"execution_id": "c1"})
            dataset = dataset_spec.load(ds_root)
            adapter = runner.production_adapter(c)
            root = runner.create(c, dataset, adapter)
            counts = run(root, dataset, adapter)
        assert counts["attempts"] == 8 and counts["done"] == 8
        assert counts["llm_requests"] == 8 == llm.count("classification")
        assert counts["credential_check"] == "passed"
        assert all(r["authorization"] == f"Bearer {CANARY}" for r in llm.requests)
        assert_no_canary(root)
        state = runner.inspect_run(root)
        assert state["complete"] and state["states"] == {"done": 8}
        # Saved responses are evaluated without any request (and twice identically).
        before = llm.count()
        env1, m1 = evaluate.evaluate_classification(dataset, root)
        env2, _ = evaluate.evaluate_classification(dataset, root)
        assert llm.count() == before
        assert er.canonical(env1) == er.canonical(env2)
        assert m1["raw"]["correct"] == 8 and m1["raw"]["units"]["scored_slots"] == 8
        rec = next(r for r in env1["records"] if r["document_id"] == "D1")
        assert rec["input_ref"]["input_variant"] == "transcript"
        plan = json.loads((root / "plan.json").read_text(encoding="utf-8"))
        d1 = next(d for d in plan["documents"] if d["document_id"] == "D1")
        assert rec["input_ref"]["sha256"] == d1["input_sha256"]
        assert rec["input_ref"]["model_input_sha256"] == d1["model_input_sha256"]
        assert env1["configuration"]["model_configuration"]["execution_mode"] == "component"

    def test_invalid_output_is_final_and_not_retried(self, ds_root, llm):
        llm.plan("DOC-D1", "classification", "garbage")
        with prod_settings(server(llm)):
            c = cfg(ds_root, "classifier", documents=["D1"])
            dataset = dataset_spec.load(ds_root)
            adapter = runner.production_adapter(c)
            root = runner.create(c, dataset, adapter)
            counts = run(root, dataset, adapter)
        assert counts["attempts"] == 1 and counts["technical_failures"] == 0
        result = json.loads((root / "attempts/D1_r1_a1/result.json").read_text())
        assert result["outcome"] == "invalid_output"
        assert result["effective_production_result"]["type"] == "unsupported"

    def test_dns_failure_unsent_retries_do_not_consume_response_allowance(
            self, ds_root, llm, monkeypatch):
        real = socket.getaddrinfo

        def gai(host, *a, **k):
            if host == "llm-dns-fail.test":
                raise socket.gaierror(socket.EAI_NONAME, "synthetic DNS failure")
            return real(host, *a, **k)

        monkeypatch.setattr(socket, "getaddrinfo", gai)
        with prod_settings("http://llm-dns-fail.test"):
            c = cfg(ds_root, "classifier", documents=["D1"],
                    retry={"max_unsent_retries": 2, "max_response_retries": 0})
            dataset = dataset_spec.load(ds_root)
            adapter = runner.production_adapter(c)
            root = runner.create(c, dataset, adapter)
            counts = run(root, dataset, adapter)
        ends = log_events(root, "end")
        assert [e["failure_class"] for e in ends] == ["unsent"] * 3  # 1 + 2 retries
        assert counts["technical_unsent"] == 3 and counts["technical_response"] == 0
        assert counts["exhausted"] == 1
        assert runner.inspect_run(root)["states"] == {"technical_failure_final": 1}
        # Production fell back to "unsupported"; recorded as a technical failure.
        result = json.loads((root / "attempts/D1_r1_a3/result.json").read_text())
        assert result["outcome"] == "technical_failure"
        assert result["effective_production_result"]["type"] == "unsupported"
        _, metrics = evaluate.evaluate_classification(dataset, root)
        assert metrics["raw"]["units"]["scored_slots"] == 0
        assert metrics["raw"]["technical_failure_slots"] == 1

    def test_connection_refused_is_unsent_then_resume_succeeds(self, ds_root, llm):
        dataset = dataset_spec.load(ds_root)
        c = cfg(ds_root, "classifier", documents=["D2"],
                retry={"max_unsent_retries": 0, "max_response_retries": 0})
        with prod_settings(f"http://127.0.0.1:{closed_port()}"):
            adapter = runner.production_adapter(c)
            root = runner.create(c, dataset, adapter)
            run(root, dataset, adapter)
        assert log_events(root, "end")[-1]["failure_class"] == "unsent"
        assert llm.count() == 0
        # A new session with a larger unsent allowance finishes the slot.
        plan = json.loads((root / "plan.json").read_text())
        plan["retry_policy"]["max_unsent_retries"] = 1
        (root / "plan.json").write_text(json.dumps(plan))
        with prod_settings(server(llm)):
            run(root, dataset, adapter)
        assert [e["outcome"] for e in log_events(root, "end")] == ["technical_failure",
                                                                   "prediction"]
        assert llm.count() == 1

    def test_timeout_is_ambiguous_and_bounded(self, ds_root, llm):
        llm.plan("DOC-D1", "classification", "timeout", "timeout", "timeout")
        with prod_settings(server(llm)):
            c = cfg(ds_root, "classifier", documents=["D1"],
                    retry={"max_response_retries": 1, "max_unsent_retries": 3})
            dataset = dataset_spec.load(ds_root)
            adapter = runner.production_adapter(c)
            root = runner.create(c, dataset, adapter)
            counts = run(root, dataset, adapter)
        ends = log_events(root, "end")
        assert [e["failure_class"] for e in ends] == ["timeout", "timeout"]
        assert counts["exhausted"] == 1 and counts["technical_response"] == 2
        raw = json.loads((root / "attempts/D1_r1_a1/raw_response.json").read_text())
        assert raw["error"]["type"] == "TimeoutError"

    def test_http_error_received_consumes_response_allowance(self, ds_root, llm):
        llm.plan("DOC-D1", "classification", "http500")
        with prod_settings(server(llm)):
            c = cfg(ds_root, "classifier", documents=["D1"])
            dataset = dataset_spec.load(ds_root)
            adapter = runner.production_adapter(c)
            root = runner.create(c, dataset, adapter)
            run(root, dataset, adapter)
        ends = log_events(root, "end")
        assert [(e["outcome"], e["failure_class"]) for e in ends] == [
            ("technical_failure", "received"), ("prediction", None)]

    def test_preflight_stops_the_run(self, ds_root, llm, monkeypatch):
        real = socket.getaddrinfo

        def gai(host, *a, **k):
            if host == "llm-dns-fail.test":
                raise socket.gaierror(socket.EAI_NONAME, "synthetic DNS failure")
            return real(host, *a, **k)

        monkeypatch.setattr(socket, "getaddrinfo", gai)
        dataset = dataset_spec.load(ds_root)
        with prod_settings(server(llm)):
            c = cfg(ds_root, "classifier")
            adapter = runner.production_adapter(c)
            root = runner.create(c, dataset, adapter)
            counts = run(root, dataset, adapter, preflight_host="llm-dns-fail.test")
        assert counts["attempts"] == 0 and "preflight" in counts["stopped"]
        assert log_events(root, "stopped")
        assert llm.count() == 0
        assert runner.inspect_run(root)["states"] == {"pending": 4}


class Crash(BaseException):
    pass


class CrashingAdapter:
    """Wraps an adapter; simulates a process stop before or after an attempt."""

    def __init__(self, inner, crash_on: str, after: bool):
        self.inner, self.crash_on, self.after = inner, crash_on, after
        self.status_file_fields = inner.status_file_fields
        self.status_in_log = inner.status_in_log

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def attempt(self, root, dataset, plan, doc, rep, n):
        if doc["document_id"] == self.crash_on and not self.after:
            raise Crash()
        res = await self.inner.attempt(root, dataset, plan, doc, rep, n)
        if doc["document_id"] == self.crash_on:
            raise Crash()
        return res


class TestResume:
    def _setup(self, ds_root, llm, **kw):
        c = cfg(ds_root, "classifier", documents=["D1", "D2"], **kw)
        dataset = dataset_spec.load(ds_root)
        adapter = runner.production_adapter(c)
        return c, dataset, adapter, runner.create(c, dataset, adapter)

    def test_interrupted_attempt_is_closed_and_done_slots_not_repeated(self, ds_root, llm):
        with prod_settings(server(llm)):
            _, dataset, adapter, root = self._setup(ds_root, llm)
            with pytest.raises(Crash):
                run(root, dataset, CrashingAdapter(adapter, "D2", after=False))
            assert not (root / ".lock").exists()
            state = runner.inspect_run(root)
            assert state["states"] == {"done": 1, "interrupted": 1} and not state["complete"]
            assert llm.count() == 1
            counts = run(root, dataset, adapter)
        assert counts["interrupted_closed"] == 1 and counts["skipped_done"] == 1
        assert llm.count() == 2  # D1 not requested again
        ends = log_events(root, "end")
        assert [(e["document_id"], e["attempt"], e["outcome"]) for e in ends] == [
            ("D1", 1, "prediction"), ("D2", 1, "interrupted"), ("D2", 2, "prediction")]
        assert runner.inspect_run(root)["complete"]
        # A third session does nothing.
        with prod_settings(server(llm)):
            counts = run(root, dataset, adapter)
        assert counts["attempts"] == 0 and counts["skipped_done"] == 2 and llm.count() == 2

    def test_finished_but_unlogged_attempt_is_recovered(self, ds_root, llm):
        with prod_settings(server(llm)):
            _, dataset, adapter, root = self._setup(ds_root, llm)
            with pytest.raises(Crash):
                run(root, dataset, CrashingAdapter(adapter, "D1", after=True))
            counts = run(root, dataset, adapter)
        assert counts["recovered"] == 1 and counts["interrupted_closed"] == 0
        assert llm.count() == 2  # D1 once, D2 once
        ends = log_events(root, "end")
        assert ends[0]["recovered"] and ends[0]["outcome"] == "prediction"

    def test_lock_prevents_duplicate_execution(self, ds_root, llm):
        with prod_settings(server(llm)):
            _, dataset, adapter, root = self._setup(ds_root, llm)
            (root / ".lock").write_text(json.dumps({"pid": os.getpid(),
                                                    "host": socket.gethostname()}))
            with pytest.raises(runner.ResumeError, match="lock held"):
                run(root, dataset, adapter)
            assert llm.count() == 0
            (root / ".lock").write_text(json.dumps({"pid": 2 ** 22 + 12345,
                                                    "host": socket.gethostname()}))
            run(root, dataset, adapter)  # stale lock: reported and replaced
        assert log_events(root, "stale_lock_removed")

    def test_resume_with_relative_root_records_resolvable_run_dirs(
            self, ds_root, llm, monkeypatch):
        # Regression: an extractor run resumed through a path relative to the
        # current directory recorded run_dir relative to that directory;
        # eval_extraction resolves run_dir against the dataset root, so the
        # resumed slots became invalid outputs.
        with prod_settings(server(llm)):
            c = cfg(ds_root, "extractor", documents=["D1", "D4"],
                    output={"execution_id": "xrel"})
            dataset = dataset_spec.load(ds_root)
            adapter = runner.production_adapter(c)
            root = runner.create(c, dataset, adapter)
            with pytest.raises(Crash):
                run(root, dataset, CrashingAdapter(adapter, "D4", after=False))
            # As in `cd <project>; bceval resume <relative path>`: the current
            # directory is not the dataset root.
            cwd = ds_root.parent
            monkeypatch.chdir(cwd)
            relative = Path(os.path.relpath(root, cwd))
            assert not relative.is_absolute() and not (ds_root / relative).exists()
            counts = run(relative, dataset, adapter)
        assert counts["done"] == 1 and counts["skipped_done"] == 1
        assert llm.count("extraction") == 2  # D1 not requested again
        rows = runner._read_csv(root / "status.csv")
        assert [r["document_id"] for r in rows] == ["D1", "D4"]
        for row in rows:
            assert (dataset.root / row["run_dir"] / "response.json").is_file(), row["run_dir"]
        env, _ = evaluate.evaluate_extraction(dataset, ["xrel"])
        assert {r["execution_status"] for r in env["records"]} == {"success"}
        assert all(rc.get("model") for rc in env["configuration"]["run_configurations"])

    def test_run_dir_is_independent_of_the_current_directory(self, tmp_path, monkeypatch):
        ds = tmp_path / "ds"
        folder = ds / "runs" / "batches" / "b" / "attempts" / "D1_r1_a1"
        folder.mkdir(parents=True)
        monkeypatch.chdir(tmp_path)
        expected = "runs/batches/b/attempts/D1_r1_a1"
        assert runner._run_dir(folder, ds) == expected
        assert runner._run_dir(Path("ds/runs/batches/b/attempts/D1_r1_a1"), ds) == expected
        assert runner._run_dir(Path("ds/runs/../runs/batches/b/attempts/D1_r1_a1"),
                               Path("ds")) == expected
        outside = tmp_path / "other" / "D1_r1_a1"
        assert runner._run_dir(Path("other/D1_r1_a1"), ds) == str(outside)

    def test_changed_input_or_configuration_refuses_resume(self, ds_root, llm):
        with prod_settings(server(llm)):
            _, dataset, adapter, root = self._setup(ds_root, llm)
            runner.check_resume(root, dataset, adapter)  # unchanged: accepted
            (ds_root / "transcripts" / "D2.txt").write_text("=== PAGE 1 ===\nDOC-D2 edited\n")
            with pytest.raises(runner.ResumeError, match="D2"):
                runner.check_resume(root, dataset_spec.load(ds_root), adapter)
        with prod_settings(server(llm)):
            _, dataset, adapter, root2 = self._setup(
                make_dataset(ds_root.parent / "ds2"), llm)
            other = runner.production_adapter(cfg(dataset.root, "classifier",
                                                  model={"name": "other-model"}))
            with pytest.raises(runner.ResumeError, match="fingerprint|model"):
                runner.check_resume(root2, dataset, other)


class TestExtractorRuns:
    def test_reference_type_and_evaluation(self, ds_root, llm):
        with prod_settings(server(llm)):
            c = cfg(ds_root, "extractor", documents=["D1", "D4"],
                    output={"execution_id": "x1"})
            dataset = dataset_spec.load(ds_root)
            adapter = runner.production_adapter(c)
            root = runner.create(c, dataset, adapter)
            counts = run(root, dataset, adapter)
        assert counts["done"] == 2 and llm.count("extraction") == 2
        assert_no_canary(root)
        meta = json.loads((root / "attempts/D1_r1_a1/run.json").read_text())
        assert meta["document_type_source"] == "supplied_verified_input"
        assert meta["input_variant"] == "transcript" and meta["execution_mode"] == "component"
        env, _ = evaluate.evaluate_extraction(dataset, ["x1"])
        assert {r["execution_status"] for r in env["records"]} == {"success"}
        assert all(r["outcome"] == "correct" for r in env["records"])
        assert env["records"][0]["input_ref"]["input_variant"] == "transcript"

    def test_invalid_and_interrupted_outputs(self, ds_root, llm):
        llm.plan("DOC-D1", "extraction", "garbage")
        llm.plan("DOC-D4", "extraction", "disconnect", "disconnect")
        with prod_settings(server(llm)):
            c = cfg(ds_root, "extractor", documents=["D1", "D4"],
                    output={"execution_id": "x2"})
            dataset = dataset_spec.load(ds_root)
            adapter = runner.production_adapter(c)
            root = runner.create(c, dataset, adapter)
            run(root, dataset, adapter)
        ends = {(e["document_id"], e["attempt"]): e for e in log_events(root, "end")}
        assert ends[("D1", 1)]["outcome"] == "invalid_output"
        assert ends[("D4", 1)]["failure_class"] == "interrupted"
        assert ends[("D4", 2)]["failure_class"] == "interrupted"
        env, _ = evaluate.evaluate_extraction(dataset, ["x2"])
        status = {r["document_id"]: r["execution_status"] for r in env["records"]}
        assert status == {"D1": "invalid_output", "D4": "technical_failure"}

    def test_predicted_type_from_classifier_run(self, ds_root, llm):
        TYPES["DOC-D4"] = "ladung-anhörung"  # a misclassification
        try:
            with prod_settings(server(llm)):
                dataset = dataset_spec.load(ds_root)
                cc = cfg(ds_root, "classifier", documents=["D1", "D4"],
                         output={"execution_id": "c-pred"})
                ca = runner.production_adapter(cc)
                run(runner.create(cc, dataset, ca), dataset, ca)
                c = cfg(ds_root, "extractor", documents=["D1", "D4"],
                        document_type_source={
                            "predicted_from": "runs/classifier_batches/c-pred",
                            "slots": "misclassified"}, output={"execution_id": "x-pred"})
                adapter = runner.production_adapter(c)
                root = runner.create(c, dataset, adapter)
                run(root, dataset, adapter)
        finally:
            TYPES["DOC-D4"] = "anerkennung-asyl"
        plan = json.loads((root / "plan.json").read_text())
        assert [d["document_id"] for d in plan["documents"]] == ["D4"]
        meta = json.loads((root / "attempts/D4_r1_a1/run.json").read_text())
        assert meta["document_type"] == "ladung-anhörung"
        assert meta["document_type_source"] == "classifier_prediction"


# --------------------------------------------------------------------------
# OCR runs (fake engine), per-page reference fingerprints, configurable rules
# --------------------------------------------------------------------------

def fake_ocr_backend(max_pages=10, convert=fake_convert_page):
    from pypdf import PdfReader

    from integreat_chat.bescheidcheck import views
    from integreat_chat.bescheidcheck.services import ocr
    return rob.OcrBackend(
        split_pdf_pages=lambda pdf, limit, out: ocr.split_pdf_pages(pdf, max_num_pages=limit,
                                                                    out_dir=out),
        convert_page=convert, extract_all_text=views._extract_all_text,
        count_pdf_pages=lambda p: len(PdfReader(p).pages),
        allowed_exts=(".png", ".jpg", ".jpeg", ".heic", ".pdf"), pdf_ext=".pdf",
        max_files=10, max_pdf_pages=max_pages, max_upload_bytes=10 ** 7,
        fingerprint={"engine": "fake", "limits": {"BESCHEID_MAX_PDF_PAGES": max_pages}})


class TestOcrRuns:
    def _run(self, ds_root, execution_id, variant="original", max_pages=2, convert=None):
        dataset = dataset_spec.load(ds_root)
        c = cfg(ds_root, "ocr", input={"variant": variant},
                output={"execution_id": execution_id})
        adapter = runner.OcrAdapter(fake_ocr_backend(max_pages,
                                                     convert or fake_convert_page))
        root = runner.create(c, dataset, adapter)
        return dataset, root, run(root, dataset, adapter)

    def test_limits_variants_and_page_fingerprints(self, ds_root):
        dataset, root, _ = self._run(ds_root, "o1")
        plan = json.loads((root / "plan.json").read_text())
        docs = {d["document_id"]: d for d in plan["documents"]}
        assert docs["D3"]["variant"] == "rejected_no_processing"  # .docx not converted
        assert docs["D4"]["pages"] == [1, 2] and docs["D4"]["pages_beyond_limit"] == 1
        env, metrics = evaluate.evaluate_ocr(dataset, "o1")
        pages = [r for r in env["records"] if "page" in r["unit"]]
        ref = eo.reference_pages(ds_root / "transcripts" / "D1.txt")
        p1 = next(r for r in pages if r["document_id"] == "D1" and r["unit"]["page"] == 1)
        assert p1["input_ref"]["reference_sha256"] == eo._sha(ref[1])
        assert p1["details"]["reference_quality"] == {
            "kind": "independent_transcription", "independent_ground_truth": True,
            "reliable": False}  # < 100 reference characters (default rule)
        assert "critical_patterns" not in env["configuration"]
        assert metrics["limits"]["upload_rejected"] == ["D3"]
        # Prepared copies only on request, flagged as modified inputs.
        _, root2, _ = self._run(ds_root, "o2", variant="original_or_prepared")
        d3 = next(d for d in json.loads((root2 / "plan.json").read_text())["documents"]
                  if d["document_id"] == "D3")
        assert d3["variant"] == "prepared_copy" and d3["modified_input"]
        # Rejected original, not processed: not run with the reason (not a technical
        # failure); processed through its prepared copy: success, no error.
        limits = {r["document_id"]: r for r in env["records"]
                  if r["unit"] == {"document": "limits"}}
        assert limits["D3"]["execution_status"] == "not_run"
        assert "upload rejected" in limits["D3"]["error"]
        env2, _ = evaluate.evaluate_ocr(dataset, "o2")
        d3_limits = next(r for r in env2["records"] if r["document_id"] == "D3"
                         and r["unit"] == {"document": "limits"})
        assert d3_limits["execution_status"] == "success" and d3_limits["error"] is None
        assert d3_limits["details"]["upload_accepted"] is False

    def test_failed_pages_retried_successful_pages_never_repeated(self, ds_root):
        calls = []

        def flaky(path, page_no=1, max_num_pages=1):
            calls.append(page_no)
            if page_no == 2 and calls.count(2) == 1:
                raise OSError("synthetic engine crash")
            return fake_convert_page(path, page_no, max_num_pages)

        dataset = dataset_spec.load(ds_root)
        c = cfg(ds_root, "ocr", documents=["D1"], output={"execution_id": "o3"})
        adapter = runner.OcrAdapter(fake_ocr_backend(2, flaky))
        root = runner.create(c, dataset, adapter)
        run(root, dataset, adapter)
        assert calls == [1, 2, 2]
        rows = rob.read_status(root)
        assert [(r["page_no"], r["attempt"], r["status"]) for r in rows] == [
            ("1", "1", "success"), ("2", "1", "error"), ("2", "2", "success")]
        assert (root / "document_text" / "D1.txt").is_file()

    def test_configurable_rules(self, ds_root):
        dataset, _, _ = self._run(ds_root, "o4")
        rules = {"reliability_rule": {"min_ref_chars": 10, "max_gaps_per_100_words": 5.0},
                 "critical_patterns": {"date": {"pattern": r"\d{2}\.\d{2}\.\d{4}"}}}
        env, _ = evaluate.evaluate_ocr(dataset, "o4", rules=rules)
        default_env, _ = evaluate.evaluate_ocr(dataset, "o4")
        p1 = next(r for r in env["records"] if r["unit"] == {"page": 1}
                  and r["document_id"] == "D1")
        assert p1["details"]["reliable"] is True
        assert env["configuration"]["reliability_rule"]["min_ref_chars"] == 10
        assert env["configuration"]["critical_patterns"]["date"]["ignore_case"] is False
        crit = [r for r in env["records"] if "critical" in r["unit"]]
        assert {r["details"]["kind"] for r in crit} == {"date"}
        assert env["run_id"] != default_env["run_id"]
        art = ecmp.compare(default_env, env)
        assert art["status"] == "refused"
        with pytest.raises(ValueError):
            eo.normalise_rules({"critical_patterns": {"x": {"pattern": "("}}})
        with pytest.raises(ValueError):
            eo.normalise_rules({"model_char_limit": 0})
        assert eo.normalise_rules(eo.default_rules()) == eo.default_rules()

    def test_matched_subset_pairs_pages_with_equal_reference(self, ds_root, tmp_path):
        dataset, root, _ = self._run(ds_root, "o5")
        env_a, _ = evaluate.evaluate_ocr(dataset, "o5")
        other = make_dataset(tmp_path / "ds_b")
        text = (other / "transcripts" / "D1.txt").read_text().replace("Seite zwei",
                                                                      "Seite 2 (rev)")
        (other / "transcripts" / "D1.txt").write_text(text)
        ds_b = dataset_spec.load(other)
        shutil.copytree(root, other / "runs" / "ocr_batches" / "o5")
        env_b, _ = evaluate.evaluate_ocr(ds_b, "o5")
        art = ecmp.compare(env_a, env_b, {"mode": "matched_subset"})
        assert art["status"] == "matched_subset"
        assert art["pairing"]["matched_subset_exclusions"] == {"reference page differs": 1}


# --------------------------------------------------------------------------
# End to end through the real Django view
# --------------------------------------------------------------------------

def e2e_run(ds_root, llm, execution_id, server_url=None, settings=None,
            extraction_enabled=True, **kw):
    """End-to-end run. These tests exercise the pipeline including the optional
    extraction stage, so they enable it explicitly (recorded in the run);
    ``extraction_enabled=None`` keeps the production setting."""
    dataset = dataset_spec.load(ds_root)
    c = cfg(ds_root, "end_to_end",
            component_configuration={"region": "test-region",
                                     "extraction_enabled": extraction_enabled},
            output={"execution_id": execution_id}, **kw)
    with prod_settings(server_url or server(llm), **(settings or {})):
        adapter = eval_e2e.E2EAdapter(eval_e2e.django_backend(c))
        root = runner.create(c, dataset, adapter)
        counts = run(root, dataset, adapter)
    return dataset, root, counts


def result_of(root, doc, rep=1, attempt=1):
    return json.loads((root / f"attempts/{doc}_r{rep}_a{attempt}/result.json").read_text())


def test_host_header_is_allowed_by_the_configuration():
    assert eval_e2e.host_header(["127.0.0.1", "example.org"]) == "127.0.0.1"
    assert eval_e2e.host_header([".example.org"]) == "example.org"
    assert eval_e2e.host_header(["*"]) == "testserver"
    assert eval_e2e.host_header([]) == "localhost"


@pytest.mark.django_db
class TestEndToEnd:
    def test_full_pipeline_and_evaluation(self, ds_root, llm, fake_ocr):
        dataset, root, counts = e2e_run(ds_root, llm, "e1",
                                        settings={"BESCHEID_MAX_PDF_PAGES": 2})
        assert counts["credential_check"] == "passed"
        assert_no_canary(root)
        r1 = result_of(root, "D1")
        e = r1["end_to_end"]
        assert e["processing"] == "completed" and r1["outcome"] == "prediction"
        assert r1["effective_production_result"]["type"] == "ladung-anhörung"
        assert e["http_status"] == 200 and e["pages_processed"] == 2
        assert e["llm_requests"] == {"classification": 1, "extraction": 1}
        assert e["document_text"]["sha256"] == eval_e2e.sha256(
            (root / "attempts/D1_r1_a1/document_text.txt").read_text())
        assert e["explanation_present"] is False  # CMS unreachable (closed local port)
        assert set(e["stages_seconds"]) >= {"ocr", "classify", "extraction"}
        upload = json.loads((root / "attempts/D1_r1_a1/upload.json").read_text())
        assert upload["upload_name"] == "D1.pdf" and not upload["modified_input"]
        # Page limit: D4 has 3 pages, 2 processed.
        e4 = result_of(root, "D4")["end_to_end"]
        assert e4["pages_processed"] == 2 and e4["pages_beyond_limit"] == 1
        # Unsupported format: rejected by the view, never converted.
        r3 = result_of(root, "D3")
        assert r3["outcome"] == "not_processed"
        assert r3["end_to_end"]["processing"] == "upload_rejected"
        assert r3["end_to_end"]["http_status"] == 422
        summary = eval_e2e.summarise(root)
        assert summary["coverage"] == {"completed": 3, "planned": 4, "rate": 0.75}
        assert summary["production_rejections"] == ["D3 r1: upload_rejected"]
        extracts_d2 = production_extracts_unsupported()
        assert summary["llm_requests_by_purpose"] == {"classification": 3,
                                                      "extraction": 2 + extracts_d2}
        assert summary["limits"]["documents_beyond_page_limit"] == 1
        # Quality from the final responses, through the S3 evaluators.
        env_c, m_c = evaluate.evaluate_classification(dataset, root)
        assert m_c["effective"]["correct"] == 3
        assert m_c["effective"]["units"]["scored_slots"] == 3
        d3 = next(r for r in env_c["records"] if r["document_id"] == "D3")
        assert d3["execution_status"] == "not_run" and "upload_rejected" in d3["error"]
        env_x, _ = evaluate.evaluate_extraction(dataset, ["e1"],
                                                batches_dir=ds_root / "runs" / "e2e_batches")
        by_doc = {}
        for r in env_x["records"]:
            by_doc.setdefault(r["document_id"], set()).add(r["execution_status"])
        assert by_doc == {"D1": {"success"},
                          "D2": {"success" if extracts_d2 else "invalid_output"},
                          "D3": {"not_run"}, "D4": {"success"}}
        assert all(r["details"]["run_configuration"]["execution_mode"] == "end_to_end"
                   for r in env_x["records"] if r["execution_status"] == "success")
        # An end-to-end result is never compared with a component result.
        with prod_settings(server(llm)):
            cc = cfg(ds_root, "classifier", output={"execution_id": "c-e2e"})
            ca = runner.production_adapter(cc)
            croot = runner.create(cc, dataset, ca)
            run(croot, dataset, ca)
        env_comp, _ = evaluate.evaluate_classification(dataset, croot)
        art = evaluate.compare_results(env_comp, env_c, {"variables": ["input"]}, dataset)
        assert art["status"] == "refused"
        assert any("execution_mode" in m for m in art["compatibility"]["incompatibilities"])

    def test_extraction_disabled_in_production_is_not_run(self, ds_root, llm, fake_ocr):
        # Production setting (no run override): extraction stage switched off.
        dataset, root, _ = e2e_run(ds_root, llm, "e0", documents=["D1"],
                                   extraction_enabled=None,
                                   settings={"BESCHEID_EXTRACTION_ENABLED": False})
        plan = json.loads((root / "plan.json").read_text())
        text = json.dumps(plan)
        assert '"extraction_enabled": false' in text
        assert '"extraction_enabled_source": "production settings"' in text
        r1 = result_of(root, "D1")
        assert r1["end_to_end"]["processing"] == "completed"
        assert r1["end_to_end"]["llm_requests"] == {"classification": 1}
        assert llm.count("extraction") == 0
        rows = runner._read_csv(root / "status.csv")
        assert [r["status"] for r in rows] == ["not_processed"]
        assert "extraction disabled" in rows[0]["error"]
        env_x, m_x = evaluate.evaluate_extraction(
            dataset, ["e0"], batches_dir=ds_root / "runs" / "e2e_batches")
        assert {r["execution_status"] for r in env_x["records"]} == {"not_run"}
        o = m_x["approved"]["overall"]
        assert o["not_run_slots"] == o["scorable_slots"] and o["invalid_output_slots"] == 0
        assert o["technical_failure_slots"] == 0

    def test_extraction_enabled_by_the_run_is_recorded(self, ds_root, llm, fake_ocr):
        _, root, _ = e2e_run(ds_root, llm, "e0b", documents=["D1"],
                             settings={"BESCHEID_EXTRACTION_ENABLED": False})
        text = (root / "plan.json").read_text()
        assert '"extraction_enabled_source": "run configuration"' in text
        assert result_of(root, "D1")["end_to_end"]["llm_requests"] == {
            "classification": 1, "extraction": 1}

    def test_classification_fallback_is_a_technical_failure(self, ds_root, llm, fake_ocr):
        llm.plan("DOC-D1", "classification", "http500")
        _, root, counts = e2e_run(ds_root, llm, "e2", documents=["D1"],
                                  retry={"max_response_retries": 0})
        r = result_of(root, "D1")
        assert r["end_to_end"]["processing"] == "completed"
        assert r["effective_production_result"]["type"] == "unsupported"  # production
        assert r["outcome"] == "technical_failure"
        assert r["end_to_end"]["failure_class"] == "received"
        assert counts["exhausted"] == 1

    def test_stream_incomplete_and_retry(self, ds_root, llm, fake_ocr):
        llm.plan("DOC-D1", "extraction", "disconnect")
        _, root, _ = e2e_run(ds_root, llm, "e3", documents=["D1"])
        first, second = result_of(root, "D1"), result_of(root, "D1", attempt=2)
        assert first["end_to_end"]["processing"] == "stream_incomplete"
        assert first["end_to_end"]["failure_class"] == "interrupted"
        assert second["outcome"] == "prediction"
        rows = runner._read_csv(root / "status.csv")
        assert [r["status"] for r in rows] == ["technical_failure", "success"]

    def test_unsent_dns_failure_end_to_end(self, ds_root, llm, fake_ocr, monkeypatch):
        real = socket.getaddrinfo

        def gai(host, *a, **k):
            if host == "llm-dns-fail.test":
                raise socket.gaierror(socket.EAI_NONAME, "synthetic DNS failure")
            return real(host, *a, **k)

        monkeypatch.setattr(socket, "getaddrinfo", gai)
        _, root, counts = e2e_run(ds_root, llm, "e4", server_url="http://llm-dns-fail.test",
                                  documents=["D1"],
                                  retry={"max_unsent_retries": 1, "max_response_retries": 0})
        classes = [e["failure_class"] for e in log_events(root, "end")]
        # Classification unsent (production fallback), then extraction unsent: the
        # stream ends without a result; every request of the attempt was unsent.
        assert classes == ["unsent", "unsent"]
        assert counts["technical_unsent"] == 2 and counts["technical_response"] == 0

    def test_ocr_rejection_and_ocr_failure(self, ds_root, llm, fake_ocr):
        make_pdf(ds_root / "sources" / "D2.pdf", [])  # no pages: production rejects
        make_pdf(ds_root / "sources" / "D4.pdf", ["DOC-D4 BREAK-OCR"])
        _, root, _ = e2e_run(ds_root, llm, "e5", documents=["D2", "D4"])
        assert result_of(root, "D2")["end_to_end"]["processing"] == "ocr_rejected"
        assert result_of(root, "D2")["outcome"] == "not_processed"
        r4 = result_of(root, "D4")
        assert r4["end_to_end"]["processing"] == "ocr_failed"
        assert r4["end_to_end"]["failure_class"] == "no_llm"
        assert llm.count() == 0

    def test_upload_size_limit_and_prepared_copy(self, ds_root, llm, fake_ocr):
        _, root, _ = e2e_run(ds_root, llm, "e6", documents=["D1"],
                             settings={"BESCHEID_MAX_UPLOAD_BYTES": 100})
        r = result_of(root, "D1")
        assert r["end_to_end"]["processing"] == "upload_rejected"
        assert r["end_to_end"]["expected_gate"]["accepted"] is False
        _, root2, _ = e2e_run(ds_root, llm, "e7", input={"variant": "prepared_copy"})
        plan = json.loads((root2 / "plan.json").read_text())
        assert [d["document_id"] for d in plan["documents"]] == ["D3"]
        assert plan["input"]["modified_input"] is True
        assert result_of(root2, "D3")["end_to_end"]["modified_input"] is True
        assert result_of(root2, "D3")["end_to_end"]["processing"] == "completed"


# --------------------------------------------------------------------------
# Comparison safeguards
# --------------------------------------------------------------------------

def _env(component, config, records, dataset=None):
    ds = dataset or {"dataset_id": "d", "version": "1", "reference_version": "r",
                     "dataset_fingerprint": "f", "reference_fingerprint": "g"}
    return er.envelope(component, {**ds, "files": {}}, config, {}, records)


def test_value_review_rules_cannot_differ_silently():
    rec = er.record("extraction", "D1", 1, {"field": "authority"}, expected="a", actual="a",
                    execution_status="success", eligibility="eligible",
                    automatic_outcome="correct", outcome="correct", outcome_basis="automatic",
                    details={"field_type": "string", "matching": "exact"})
    base = {"evaluator": "eval_extraction", "format_version": 1, "scope": "extraction_only",
            "cohort": None, "run_configurations": []}
    a = _env("extraction", {**base, "assessment_store": {
        "log_fingerprint": "L", "value_reviews": "checked", "value_review_rules": ["r1"]}},
        [rec])
    b = _env("extraction", {**base, "assessment_store": {
        "log_fingerprint": "L", "value_reviews": "checked", "value_review_rules": ["r2"]}},
        [rec])
    assert ecmp.compare(a, b)["status"] == "refused"
    assert ecmp.compare(a, b, {"variables": ["assessments"]})["status"] != "refused"


# --------------------------------------------------------------------------
# Full chain: validation -> execution -> saved responses -> evaluation ->
# assessment resolution -> metrics -> comparison
# --------------------------------------------------------------------------

@pytest.mark.django_db
def test_full_chain_with_assessment_resolution(ds_root, llm, fake_ocr):
    import eval_review as ev
    import eval_store as es
    spec = json.loads((ds_root / "dataset.json").read_text(encoding="utf-8"))
    spec["fields"]["required_action"] = {"type": "string", "matching": "free_text"}
    (ds_root / "dataset.json").write_text(json.dumps(spec, ensure_ascii=False))
    for doc in ("D1", "D2", "D3", "D4"):
        path = ds_root / "references" / f"{doc}.json"
        ref = json.loads(path.read_text(encoding="utf-8"))
        ref["extracted_data"]["required_action"] = "Zum Anhoerungstermin erscheinen"
        path.write_text(json.dumps(ref, ensure_ascii=False))
    dataset = dataset_spec.load(ds_root)
    assert not [d for d in dataset_spec.validate(dataset, "end_to_end") if d.level == "error"]
    # Two repetitions of the same end-to-end configuration.
    e2e_run(ds_root, llm, "chain", documents=["D1"], repetitions=2)
    requests_after_run = llm.count()
    store = es.AssessmentStore.create(ds_root / "store", "synthetic_s6")
    config = {"store": "store", "assessment_rules": "s6-test-rules",
              "value_reviews": "checked"}
    batches = ds_root / "runs" / "e2e_batches"
    env, met = evaluate.evaluate_extraction(dataset, ["chain"], config=config,
                                            batches_dir=batches)
    pending = [r for r in env["records"] if r["unit"]["field"] == "required_action"]
    assert [r["outcome"] for r in pending] == [None, None]
    assert met["approved"]["overall"]["unresolved_slots"] == 2
    # A human decision in the assessment store resolves both slots (no rerun).
    queue = ev.build_queue([env], store)
    item = next(i for i in queue["items"] if i["field"] == "required_action")
    report = ev.apply_decisions(store, [{
        "item_id": item["item_id"], "action": "decide", "assessment_id": "",
        "outcome": "correct", "reviewer": "tester", "reviewer_role": "dataset owner",
        "date": "2026-12-04", "rationale": "same requirement"}], queue)
    assert report["by_result"] == {"added": 1}
    new_env, new_met = evaluate.rescore_extraction(env, store, config, dataset)
    assert [r["outcome"] for r in new_env["records"]
            if r["unit"]["field"] == "required_action"] == ["correct", "correct"]
    assert new_met["approved"]["overall"]["unresolved_slots"] == 0
    # Comparison of repetition 1 vs repetition 2 is not the question here; compare
    # the run before and after the decision (declared variable: assessments).
    art = evaluate.compare_results(env, new_env, {"variables": ["assessments"]}, dataset)
    assert art["status"] in ("compatible", "matched_subset")
    assert art["changes"]["summary"].get("newly_resolved") == 2
    assert evaluate.compare_results(env, new_env, {}, dataset)["status"] == "refused"
    assert llm.count() == requests_after_run  # evaluation made no request


def test_categorise_edge_cases():
    backend = eval_e2e.E2EBackend(
        submit=None, take_trace=list, take_text=list, allowed_types=frozenset(LABELS),
        parse_content=lambda c: json.loads(c), prepare_text=lambda t: t, max_chars=10,
        limits={}, count_pdf_pages=None, fingerprint={})
    assert eval_e2e.categorise({"http_status": 404}, [], [], backend)["processing"] == \
        "region_rejected"
    cat = eval_e2e.categorise({"http_status": 500}, [], [], backend)
    assert cat["processing"] == "http_error" and cat["technical"]
    no_text = {"http_status": 200, "events": [{"event": "result", "data": {
        "classification": {"type": "unsupported", "confidence": 0.0,
                           "reason": eval_e2e.NO_TEXT_REASON},
        "extracted_data": {}, "explanation": None, "counseling": None}}]}
    cat = eval_e2e.categorise(no_text, [], [""], backend)
    assert cat["classification"]["outcome"] == "prediction"
    assert cat["classification"]["production_path"] == "no_text_fallback"
    assert cat["extraction"]["outcome"] == "invalid_output" and not cat["technical"]
    events = eval_e2e.parse_sse('event: stage\ndata: {"stage": "ocr"}\n\n: comment\n\n'
                                'event: result\ndata: {"a":\ndata: 1}\n\n')
    assert events == [{"event": "stage", "data": {"stage": "ocr"}},
                      {"event": "result", "data": {"a": 1}}]
