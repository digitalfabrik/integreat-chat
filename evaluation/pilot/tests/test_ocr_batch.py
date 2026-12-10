"""Offline tests for the OCR batch runner (#518). No OCR engine is loaded."""
import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import run_ocr_batch as rob


class FakePage:
    def __init__(self, page_no, paragraphs, html=""):
        self.page_no, self.paragraphs, self.html = page_no, paragraphs, html


def join_like_production(pages):
    parts = []
    for page in pages:
        text = "\n".join(p["text"] for p in page.paragraphs if p.get("text"))
        if not text:
            text = page.html.replace("<p>", "").replace("</p>", "")
        parts.append(text.strip())
    return "\n\n".join(p for p in parts if p)


class FakeBackend:
    def __init__(self, fail_once=()):
        self.fail_once = set(fail_once)
        self.calls = []

    def split(self, pdf, limit, out):
        n = int(Path(pdf).read_text().split()[0])
        paths = []
        for i in range(1, min(n, limit) + 1):
            p = Path(out) / f"page-{i:03d}.pdf"
            p.write_text(f"{Path(pdf).name} page {i}")
            paths.append(str(p))
        return paths

    def convert(self, path, page_no=1, max_num_pages=1):
        key = (Path(path).read_text().split()[0], page_no)
        self.calls.append(key)
        if key in self.fail_once:
            self.fail_once.discard(key)
            raise RuntimeError("docling crashed")
        if "empty" in path or Path(path).read_text().startswith("empty"):
            return FakePage(page_no, [], html="<p>fallback</p>")
        return FakePage(page_no, [{"id": "p1", "text": f"text {page_no}"}])

    def bundle(self, fingerprint="v1"):
        return rob.OcrBackend(
            split_pdf_pages=self.split, convert_page=self.convert,
            extract_all_text=join_like_production,
            count_pdf_pages=lambda p: int(Path(p).read_text().split()[0]),
            allowed_exts=(".png", ".jpg", ".pdf"), pdf_ext=".pdf", max_files=10,
            max_pdf_pages=3, max_upload_bytes=200,
            fingerprint={"libraries": {"docling": fingerprint}})


def make_dataset(root: Path) -> Path:
    for sub in ("documents", "prepared"):
        (root / sub).mkdir(parents=True)
    (root / "documents" / "D1.pdf").write_text("5 pages")
    (root / "documents" / "D2.PNG").write_text("1 image")
    (root / "documents" / "D3.webp").write_text("1 webp")
    (root / "documents" / "D4.pdf").write_text("2 big " + "x" * 300)
    (root / "documents" / "D5.webp").write_text("1 webp no copy")
    (root / "prepared" / "D3.png").write_text("empty image")
    (root / "prepared" / "D4.pdf").write_text("2 small")
    (root / "prepared" / "preparation.json").write_text(json.dumps([
        {"document_id": "D3", "prepared": "prepared/D3.png", "method": "webp_to_png"},
        {"document_id": "D4", "prepared": "prepared/D4.pdf", "method": "compress"}]))
    with (root / "manifest.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["document_id", "filename", "bescheid_type", "source_path"])
        for doc, name in [("D1", "D1.pdf"), ("D2", "D2.PNG"), ("D3", "D3.webp"),
                          ("D4", "D4.pdf"), ("D5", "D5.webp")]:
            w.writerow([doc, name, "x", f"folder/Original {doc}{Path(name).suffix}"])
    return root


class TestOcrBatch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ds = make_dataset(Path(self.tmp.name) / "ds")

    def tearDown(self):
        self.tmp.cleanup()

    def test_plan_gate_variants_and_page_limit(self):
        docs = {d["document_id"]: d for d in rob.plan_documents(self.ds, FakeBackend().bundle())}
        self.assertEqual(docs["D1"]["variant"], "original_accepted")
        self.assertEqual((docs["D1"]["pages"], docs["D1"]["pages_beyond_limit"]), ([1, 2, 3], 2))
        self.assertEqual(docs["D1"]["original_filename"], "Original D1.pdf")
        # Upper-case extension is accepted, as in production (name is lower-cased).
        self.assertTrue(docs["D2"]["upload_gate"]["accepted"])
        self.assertEqual(docs["D3"]["variant"], "prepared_copy")
        self.assertIn("unsupported file type '.webp'", docs["D3"]["upload_gate"]["reasons"])
        self.assertEqual(docs["D3"]["input_path"], "prepared/D3.png")
        self.assertEqual(docs["D4"]["variant"], "prepared_copy")
        self.assertIn("bytes >", docs["D4"]["upload_gate"]["reasons"][0])
        self.assertEqual((docs["D5"]["variant"], docs["D5"]["pages"]), ("rejected_no_copy", []))

    def test_execute_retry_and_document_text(self):
        fake = FakeBackend(fail_once={("d1.pdf", 2)})
        backend = fake.bundle()
        batch = rob.create_batch(self.ds, backend, batch_id="b")
        plan = json.loads((batch / "plan.json").read_text())
        self.assertEqual(plan["planned_page_conversions"], 3 + 1 + 1 + 2)
        counts = rob.execute(batch, self.ds, backend, log=lambda m: None)
        self.assertEqual((counts["conversions"], counts["error"]), (7, 1))
        # D1 has a failed page: no document text yet.
        self.assertFalse((batch / "document_text" / "D1.txt").exists())
        self.assertEqual((batch / "document_text" / "D3.txt").read_text(), "fallback")
        rec = json.loads((batch / "pages" / "D3" / "p01_a1.json").read_text())
        self.assertTrue(rec["fallback_html"])
        counts = rob.execute(batch, self.ds, backend, log=lambda m: None)
        self.assertEqual((counts["conversions"], counts["skipped_failed_no_retry"]), (0, 1))
        counts = rob.execute(batch, self.ds, backend, retry_failed=True, log=lambda m: None)
        self.assertEqual((counts["conversions"], counts["success"]), (1, 1))
        self.assertTrue((batch / "pages" / "D1" / "p02_a1.json").is_file())
        self.assertTrue((batch / "pages" / "D1" / "p02_a2.json").is_file())
        self.assertEqual((batch / "document_text" / "D1.txt").read_text(),
                         "text 1\n\ntext 2\n\ntext 3")
        self.assertEqual(len(rob.read_status(batch)), 8)

    def test_resume_refuses_changed_configuration_or_input(self):
        batch = rob.create_batch(self.ds, FakeBackend().bundle("v1"), batch_id="b")
        plan = json.loads((batch / "plan.json").read_text())
        with self.assertRaises(ValueError):
            rob.check_resumable(plan, self.ds, FakeBackend().bundle("v2"))
        (self.ds / "documents" / "D1.pdf").write_text("5 pages changed")
        with self.assertRaises(ValueError):
            rob.check_resumable(plan, self.ds, FakeBackend().bundle("v1"))


if __name__ == "__main__":
    unittest.main()
