"""Build the synthetic live smoke-test dataset (#518, S6). Invented content only.

One invented letter ("Musterbehoerde Teststadt", no real person, no real
authority, no real case). Used for the minimal live end-to-end smoke test;
safe to send to the configured model service.
"""

import csv
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
LINES = ["Synthetisches Testdokument ohne echte Daten",
         "Musterbehoerde Teststadt",
         "Einladung zur Anhoerung am 15.01.2030 um 10:00 Uhr",
         "Bitte bringen Sie Ihren Ausweis mit."]


def make_pdf(path: Path, lines: list[str]) -> None:
    ops = " ".join(f"BT /F1 14 Tf 72 {720 - 28 * i} Td ({t}) Tj ET" for i, t in enumerate(lines))
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            ("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources "
             "<< /Font << /F1 3 0 R >> >> /Contents 5 0 R >>"),
            f"<< /Length {len(ops)} >>\nstream\n{ops}\nendstream"]
    out, offsets = b"%PDF-1.4\n", []
    for i, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{obj}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    path.write_bytes(out)


def main() -> None:
    for sub in ("sources", "references", "transcripts"):
        (HERE / sub).mkdir(exist_ok=True)
    make_pdf(HERE / "sources" / "LIVE-1.pdf", LINES)
    (HERE / "transcripts" / "LIVE-1.txt").write_text(
        "=== PAGE 1 ===\n" + "\n".join(LINES) + "\n", encoding="utf-8")
    (HERE / "references" / "LIVE-1.json").write_text(json.dumps({
        "document_id": "LIVE-1", "filename": "LIVE-1.pdf",
        "classification": {"type": "ladung-anhörung"},
        "extracted_data": {"authority": "Musterbehoerde Teststadt",
                           "appointment": "15.01.2030 10:00"}}, ensure_ascii=False, indent=1),
        encoding="utf-8")
    for name, header, row in (("manifest.csv", ["id", "file"], ["LIVE-1", "LIVE-1.pdf"]),
                              ("approvals.csv", ["id", "state", "type"],
                               ["LIVE-1", "approved", "ladung-anhörung"])):
        with (HERE / name).open("w", encoding="utf-8", newline="") as stream:
            csv.writer(stream).writerows([header, row])
    (HERE / "dataset.json").write_text(json.dumps({
        "format": "bescheidcheck-evaluation-dataset", "format_version": 1,
        "dataset_id": "synthetic_s6_live", "version": "1.0.0",
        "reference_version": "2026-12-04",
        "description": "One invented letter for the S6 live end-to-end smoke test. "
                       "No real person, authority or case.",
        "files": {"manifest": "manifest.csv", "source_documents": "sources",
                  "references": "references", "approval_queue": "approvals.csv"},
        "manifest_columns": {"document_id": "id", "filename": "file"},
        "approval": {"id_column": "id", "status_column": "state",
                     "approved_status": "approved", "type_column": "type"},
        "labels": {"unsupported": "unsupported", "supported": ["ladung-anhörung"]},
        "fields": {"authority": {"type": "string", "matching": "exact"},
                   "appointment": {"type": "string", "matching": "free_text"}},
        "text_inputs": {"transcript": {"folder": "transcripts",
                                       "kind": "manual_transcription",
                                       "independent_ground_truth": True,
                                       "page_marker": "=== PAGE n ==="}},
        "components": {"end_to_end": {}, "ocr": {"text_reference": "transcript"},
                       "classifier": {"text_input": "transcript"},
                       "extractor": {"text_input": "transcript"}},
    }, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
