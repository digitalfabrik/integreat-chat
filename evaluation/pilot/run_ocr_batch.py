"""Instrumented OCR batch on the E2 dataset (#518, OCR baseline, layer A).

Runs the unchanged production OCR (``services.ocr.split_pdf_pages``,
``services.ocr.convert_page`` and ``views._extract_all_text``) on every
document of the dataset, one document per simulated upload, exactly in the
order and with the limits of ``views._run_ocr``:

- PDFs are split into 1-page PDFs and at most ``BESCHEID_MAX_PDF_PAGES``
  pages are converted (``convert_page(page, page_no=n, max_num_pages=1)``);
- an image is converted as one page;
- the text passed on to classification/extraction is
  ``views._extract_all_text(pages)``.

Input variants (decided statically, before any OCR):

- ``original_accepted``: the original file passes the production upload gate
  (``views._validate_files`` rules: extension, size, name) and is processed.
- ``prepared_copy``: the original is rejected by the upload gate; the
  prepared copy from ``prepared/preparation.json`` is processed instead,
  for controlled component evaluation only. Its success is NOT a successful
  production processing of the original file.

Batch state lives in ``<dataset>/runs/ocr_batches/<batch_id>/``:

- ``plan.json``: documents, gate results, variants, input hashes, page counts,
  fingerprint (library versions, model file hashes, settings, code hashes,
  hardware).
- ``pages/<doc>/p<nn>_a<k>.json``: one record per page attempt (text, HTML,
  paragraphs with boxes, duration, fallback flag, error). Never overwritten.
- ``document_text/<doc>.txt``: production text (``_extract_all_text``) of the
  successful pages, the downstream input for classifier and extractor runs.
- ``status.csv``: one appended row per page attempt.

Technical failures (exceptions) may be retried once (``--resume <id>
--retry-failed``). Nothing is scored here; see ``ocr_quality_analysis.py``.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import platform
import shutil
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path

import run_extractor as rx

BATCH_FOLDER = "ocr_batches"
MAX_ATTEMPTS = 2
LIBRARIES = ("docling", "docling-core", "docling-parse", "docling-ibm-models", "rapidocr",
             "torch", "torchvision", "pypdf", "pypdfium2", "beautifulsoup4", "lxml",
             "numpy", "pillow", "opencv-python", "opencv-python-headless", "Django")
CODE_FILES = ("integreat_chat/bescheidcheck/services/ocr.py",
              "integreat_chat/bescheidcheck/services/sanitizer.py",
              "integreat_chat/bescheidcheck/views.py",
              "integreat_chat/core/settings.py")
STATUS_FIELDS = ["document_id", "variant", "page_no", "attempt", "status", "paragraphs",
                 "fallback_html", "text_chars", "duration_s", "record", "started_at",
                 "finished_at", "error"]


@dataclass
class OcrBackend:
    """Production OCR entry points, injectable for offline tests."""

    split_pdf_pages: Callable[[str, int, str], list[str]]
    convert_page: Callable[..., object]
    extract_all_text: Callable[[list], str]
    count_pdf_pages: Callable[[str], int]
    allowed_exts: tuple[str, ...]
    pdf_ext: str
    max_files: int
    max_pdf_pages: int
    max_upload_bytes: int
    fingerprint: dict


def now() -> str:
    return datetime.now(UTC).isoformat()


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _version(name: str) -> str | None:
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return None


def _hardware() -> dict:
    cpu = None
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    mem = None
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal"):
                mem = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    info = {"platform": platform.platform(), "python": platform.python_version(),
            "cpu": cpu, "logical_cpus": os.cpu_count(), "memory": mem}
    try:
        import torch

        info["torch_cuda_available"] = bool(torch.cuda.is_available())
        info["torch_threads"] = torch.get_num_threads()
    except Exception as exc:  # noqa: BLE001 - recorded, not fatal for the fingerprint
        info["torch_probe_error"] = f"{type(exc).__name__}: {exc}"
    return info


def production_backend() -> OcrBackend:
    """Set up Django and return the unchanged production OCR functions."""
    sys.path.insert(0, str(rx.PROJECT))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "integreat_chat.core.settings")
    import django

    django.setup()
    import rapidocr
    from django.conf import settings
    from pypdf import PdfReader

    from integreat_chat.bescheidcheck import views
    from integreat_chat.bescheidcheck.services import ocr

    models_dir = Path(rapidocr.__file__).resolve().parent / "models"
    models = {p.name: file_sha256(p) for p in sorted(models_dir.iterdir()) if p.is_file()}
    fingerprint = {
        "libraries": {name: _version(name) for name in LIBRARIES},
        "rapidocr_models": models,
        "bescheid_ocr_settings": dict(getattr(settings, "BESCHEID_OCR", {}) or {}),
        "pipeline": {"ocr_engine": "RapidOcrOptions", "mode": "FULL_PAGE",
                     "do_table_structure": False,
                     "defaults_in_code": {"lang": "de", "scale": 2.0, "backend": "torch",
                                          "text_score": 0.5}},
        "limits": {"BESCHEID_MAX_PDF_PAGES": settings.BESCHEID_MAX_PDF_PAGES,
                   "BESCHEID_MAX_IMAGES": settings.BESCHEID_MAX_IMAGES,
                   "BESCHEID_MAX_UPLOAD_BYTES": settings.BESCHEID_MAX_UPLOAD_BYTES,
                   # read as production reads it (services/page_order.py)
                   "BESCHEID_PAGE_ORDERING": getattr(settings, "BESCHEID_PAGE_ORDERING",
                                                     "off")},
        "upload_gate": {"allowed_image_exts": list(views.ALLOWED_IMAGE_EXTS),
                        "allowed_pdf_ext": views.ALLOWED_PDF_EXT},
        "code_sha256": {f: file_sha256(rx.PROJECT / f) for f in CODE_FILES},
        **rx.git_state(),
        "hardware": _hardware(),
    }
    return OcrBackend(
        split_pdf_pages=lambda pdf, limit, out: ocr.split_pdf_pages(
            pdf, max_num_pages=limit, out_dir=out),
        convert_page=ocr.convert_page,
        extract_all_text=views._extract_all_text,
        count_pdf_pages=lambda pdf: len(PdfReader(pdf).pages),
        allowed_exts=(*views.ALLOWED_IMAGE_EXTS, views.ALLOWED_PDF_EXT),
        pdf_ext=views.ALLOWED_PDF_EXT,
        max_files=settings.BESCHEID_MAX_IMAGES,
        max_pdf_pages=settings.BESCHEID_MAX_PDF_PAGES,
        max_upload_bytes=settings.BESCHEID_MAX_UPLOAD_BYTES,
        fingerprint=fingerprint,
    )


# --------------------------------------------------------------------------
# Planning (static, no OCR)
# --------------------------------------------------------------------------

def upload_gate(path: Path, upload_name: str, backend: OcrBackend) -> dict:
    """Apply the ``views._validate_files`` rules to a single-file upload."""
    name = os.path.basename(upload_name.lower())
    ext = os.path.splitext(name)[1]
    size = path.stat().st_size
    reasons = []
    if ext not in backend.allowed_exts:
        reasons.append(f"unsupported file type '{ext or '?'}'")
    if size > backend.max_upload_bytes:
        reasons.append(f"{size} bytes > {backend.max_upload_bytes} bytes")
    return {"upload_name": name, "ext": ext, "bytes": size, "accepted": not reasons,
            "reasons": reasons}


def _source(path: Path, backend: OcrBackend) -> dict:
    is_pdf = path.suffix.lower() == backend.pdf_ext
    total = backend.count_pdf_pages(str(path)) if is_pdf else 1
    return {"path": path, "is_pdf": is_pdf, "total_pages": total,
            "processed_pages": min(total, backend.max_pdf_pages) if is_pdf else 1}


def plan_documents(dataset: Path, backend: OcrBackend,
                   only: list[str] | None = None) -> list[dict]:
    """Return one plan entry per manifest document (gate, variant, pages)."""
    with (dataset / "manifest.csv").open(encoding="utf-8-sig") as stream:
        manifest = list(csv.DictReader(stream))
    prep_path = dataset / "prepared" / "preparation.json"
    prepared = ({p["document_id"]: p for p in json.loads(prep_path.read_text(encoding="utf-8"))}
                if prep_path.is_file() else {})
    if only:
        unknown = sorted(set(only) - {r["document_id"] for r in manifest})
        if unknown:
            raise ValueError(f"Not in manifest.csv: {', '.join(unknown)}")
        manifest = [r for r in manifest if r["document_id"] in only]
    docs = []
    for row in manifest:
        doc_id = row["document_id"]
        original = dataset / "documents" / row["filename"]
        original_filename = Path(row.get("source_path") or row["filename"]).name
        gate = upload_gate(original, original_filename, backend)
        orig_src = _source(original, backend) if gate["ext"] == backend.pdf_ext or \
            gate["ext"] in backend.allowed_exts else {"total_pages": 1, "is_pdf": False}
        entry = {
            "document_id": doc_id,
            "original_filename": original_filename,
            "original_path": str(original.relative_to(dataset)),
            "original_sha256": file_sha256(original),
            "original_total_pages": orig_src["total_pages"],
            "upload_gate": gate,
        }
        if gate["accepted"]:
            src = orig_src
            entry["variant"] = "original_accepted"
        else:
            prep = prepared.get(doc_id)
            if not prep:
                entry.update(variant="rejected_no_copy", input_path=None, pages=[])
                docs.append(entry)
                continue
            path = dataset / prep["prepared"]
            src = _source(path, backend)
            entry["variant"] = "prepared_copy"
            entry["preparation"] = {k: prep.get(k) for k in ("method", "status", "pages")}
            entry["prepared_upload_gate"] = upload_gate(path, path.name, backend)
        entry.update({
            "input_path": str(src["path"].relative_to(dataset)),
            "input_sha256": file_sha256(src["path"]),
            "input_is_pdf": src["is_pdf"],
            "input_total_pages": src["total_pages"],
            "pages": list(range(1, src["processed_pages"] + 1)),
            "pages_beyond_limit": src["total_pages"] - src["processed_pages"],
        })
        docs.append(entry)
    return docs


def batch_root(dataset: Path) -> Path:
    return dataset / "runs" / BATCH_FOLDER


def create_batch(dataset: Path, backend: OcrBackend, only: list[str] | None = None,
                 batch_id: str | None = None) -> Path:
    docs = plan_documents(dataset, backend, only)
    batch_id = batch_id or "ocr_" + datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    batch = batch_root(dataset) / batch_id
    batch.mkdir(parents=True)
    for sub in ("pages", "document_text"):
        (batch / sub).mkdir()
    rx.write_json(batch / "plan.json", {
        "batch_id": batch_id,
        "created_at": now(),
        "purpose": "OCR baseline (#518): unchanged production OCR, one upload per document",
        "planned_page_conversions": sum(len(d["pages"]) for d in docs),
        "documents": docs,
        "fingerprint": backend.fingerprint,
    })
    return batch


def check_resumable(plan: dict, dataset: Path, backend: OcrBackend) -> None:
    keys = ("libraries", "rapidocr_models", "bescheid_ocr_settings", "limits",
            "code_sha256", "production_diff_sha256", "commit")
    changed = [k for k in keys if plan["fingerprint"].get(k) != backend.fingerprint.get(k)]
    if changed:
        raise ValueError(f"OCR configuration changed since planning: {', '.join(changed)}")
    for doc in plan["documents"]:
        if doc.get("input_path") and \
                file_sha256(dataset / doc["input_path"]) != doc["input_sha256"]:
            raise ValueError(f"input changed since planning: {doc['document_id']}")


# --------------------------------------------------------------------------
# Execution
# --------------------------------------------------------------------------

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


def _page_files(doc: dict, dataset: Path, backend: OcrBackend, tmp: str) -> dict[int, str]:
    """Write the upload like the view and split it; return {page_no: path}."""
    src = dataset / doc["input_path"]
    upload = Path(tmp) / os.path.basename(src.name.lower())
    shutil.copyfile(src, upload)
    if not doc["input_is_pdf"]:
        return {1: str(upload)}
    out = Path(tmp) / "pages-1"
    out.mkdir()
    paths = backend.split_pdf_pages(str(upload), backend.max_pdf_pages, str(out))
    return {i: p for i, p in enumerate(paths, start=1)}


def _ocr_page_dict(page) -> dict:
    return {"page_no": page.page_no, "html": page.html, "paragraphs": page.paragraphs}


def execute(batch: Path, dataset: Path, backend: OcrBackend, retry_failed: bool = False,
            log: Callable[[str], None] = print) -> dict:
    """Convert every pending page; write page records and document texts."""
    plan = json.loads((batch / "plan.json").read_text(encoding="utf-8"))
    check_resumable(plan, dataset, backend)
    counts = {"conversions": 0, "success": 0, "error": 0, "skipped_done": 0,
              "skipped_failed_no_retry": 0, "skipped_failed_max": 0}
    for doc in plan["documents"]:
        if not doc["pages"]:
            continue
        doc_id = doc["document_id"]
        rows = [r for r in read_status(batch) if r["document_id"] == doc_id]
        pending = []
        for page_no in doc["pages"]:
            attempts = [r for r in rows if int(r["page_no"]) == page_no]
            if any(r["status"] == "success" for r in attempts):
                counts["skipped_done"] += 1
            elif not attempts:
                pending.append((page_no, 1))
            elif len(attempts) >= MAX_ATTEMPTS:
                counts["skipped_failed_max"] += 1
            elif retry_failed:
                pending.append((page_no, len(attempts) + 1))
            else:
                counts["skipped_failed_no_retry"] += 1
        if pending:
            page_dir = batch / "pages" / doc_id
            page_dir.mkdir(exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="ocr-eval-") as tmp:
                files = _page_files(doc, dataset, backend, tmp)
                for page_no, attempt in pending:
                    record = {"document_id": doc_id, "variant": doc["variant"],
                              "page_no": page_no, "attempt": attempt,
                              "input_path": doc["input_path"], "started_at": now()}
                    t0 = time.monotonic()
                    try:
                        page = backend.convert_page(files[page_no], page_no=page_no,
                                                    max_num_pages=1)
                        record["duration_s"] = round(time.monotonic() - t0, 3)
                        record.update(_ocr_page_dict(page), status="success", error=None,
                                      fallback_html=not page.paragraphs,
                                      page_text=backend.extract_all_text([page]))
                    except Exception as exc:  # noqa: BLE001 - technical failure, recorded
                        record["duration_s"] = round(time.monotonic() - t0, 3)
                        record.update(status="error", error=f"{type(exc).__name__}: {exc}",
                                      paragraphs=[], fallback_html=None, page_text="")
                    record["finished_at"] = now()
                    name = f"p{page_no:02d}_a{attempt}.json"
                    rx.write_json(page_dir / name, record)
                    append_status(batch, {
                        "document_id": doc_id, "variant": doc["variant"], "page_no": page_no,
                        "attempt": attempt, "status": record["status"],
                        "paragraphs": len(record["paragraphs"]),
                        "fallback_html": record["fallback_html"],
                        "text_chars": len(record["page_text"]),
                        "duration_s": record["duration_s"],
                        "record": f"pages/{doc_id}/{name}",
                        "started_at": record["started_at"],
                        "finished_at": record["finished_at"], "error": record["error"] or ""})
                    counts["conversions"] += 1
                    counts[record["status"]] += 1
                    log(f"{doc_id} p{page_no} a{attempt}: {record['status']} "
                        f"{record['duration_s']}s {record['error'] or ''}")
        write_document_text(batch, doc, backend)
    return counts


class _Page:
    def __init__(self, record: dict):
        self.page_no = record["page_no"]
        self.html = record["html"]
        self.paragraphs = record["paragraphs"]


def successful_pages(batch: Path, doc_id: str) -> dict[int, dict]:
    pages = {}
    for row in read_status(batch):
        if row["document_id"] == doc_id and row["status"] == "success":
            pages[int(row["page_no"])] = json.loads(
                (batch / row["record"]).read_text(encoding="utf-8"))
    return pages


def write_document_text(batch: Path, doc: dict, backend: OcrBackend) -> None:
    """Production text of the document, only once every page succeeded."""
    pages = successful_pages(batch, doc["document_id"])
    if set(pages) != set(doc["pages"]):
        return
    text = backend.extract_all_text([_Page(pages[n]) for n in doc["pages"]])
    path = batch / "document_text" / f"{doc['document_id']}.txt"
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return
    if path.is_file():
        raise RuntimeError(f"document text would change: {path}")
    path.write_text(text, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--dataset", type=Path, default=rx.DEFAULT_DATASET)
    parser.add_argument("--documents", nargs="+", help="Limit to these document IDs")
    parser.add_argument("--resume", help="Batch ID to resume")
    parser.add_argument("--retry-failed", action="store_true",
                        help="Retry failed page conversions once (max 2 attempts)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print gate results and planned pages; no OCR, nothing written")
    args = parser.parse_args()
    os.umask(0o077)
    dataset = args.dataset.resolve()
    backend = production_backend()
    if args.dry_run:
        docs = plan_documents(dataset, backend, args.documents)
        fp = {k: v for k, v in backend.fingerprint.items() if k != "rapidocr_models"}
        print(json.dumps(fp, indent=2, ensure_ascii=False))
        for d in docs:
            gate = d["upload_gate"]
            print(f"{d['document_id']} {d['variant']:<18} gate={'ok' if gate['accepted'] else 'REJECT'}"
                  f" {gate['ext']:<6} {gate['bytes']:>9}B total={d.get('input_total_pages')}"
                  f" convert={len(d['pages'])} beyond={d.get('pages_beyond_limit')}"
                  f" {'; '.join(gate['reasons'])}")
        by = {}
        for d in docs:
            by[d["variant"]] = by.get(d["variant"], 0) + len(d["pages"])
        print(f"documents={len(docs)} conversions={sum(len(d['pages']) for d in docs)} by variant={by}")
        return 0
    if args.resume:
        batch = batch_root(dataset) / args.resume
    else:
        batch = create_batch(dataset, backend, args.documents)
        print(f"batch {batch.name}", flush=True)
    counts = execute(batch, dataset, backend, args.retry_failed)
    print(json.dumps({"batch": batch.name, **counts}, indent=2))
    return 0 if counts["error"] == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
