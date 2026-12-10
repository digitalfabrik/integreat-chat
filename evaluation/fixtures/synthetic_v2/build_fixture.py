"""Builds the synthetic_v2 dataset files from the table below (invented content).

Deterministic: running it again rewrites identical files. After a change, run
it and then ``python evaluation/pilot/bceval.py dataset lock
evaluation/fixtures/synthetic_v2``. The walkthrough files in ``walkthrough/``
are written by hand and are not generated here.

Usage (from the project root): python evaluation/fixtures/synthetic_v2/build_fixture.py
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent

# Invented letters of an invented authority ("Musterbehoerde Nord"). ASCII only,
# so the PDF text layer is extracted exactly. One line of text per page.
DOCUMENTS = {
    "MB-101": {
        "file": "brief_eins.pdf", "bundle": "einstellung", "type": "einstellungsbescheid",
        "pages": [("Musterbehoerde Nord, Az. MB-101. Bescheid: Das Asylverfahren wird "
                  "eingestellt. Einstellung des Asylverfahrens nach Paragraph 32. Es werden "
                  "keine Unterlagen angefordert.")],
        "gold": {"topic": "Einstellung des Asylverfahrens", "requested_documents": [],
                 "deadline_detected": False, "risk_level": "medium"},
    },
    "MB-102": {
        "file": "brief_zwei.pdf", "bundle": "ablehnung", "type": "ablehnung-einfach",
        "pages": [("Musterbehoerde Nord, Az. MB-102. Bescheid: Der Asylantrag wird als "
                  "unbegruendet abgelehnt. Gegen diesen Bescheid kann innerhalb von zwei "
                  "Wochen Klage erhoben werden."),
                  ("Seite 2 zu Az. MB-102. Bitte reichen Sie folgende Unterlagen ein: "
                  "Reisepass und Geburtsurkunde. Ohne diese Unterlagen kann keine weitere "
                  "Pruefung erfolgen.")],
        "gold": {"topic": "Ablehnung des Asylantrags",
                 "requested_documents": ["Reisepass", "Geburtsurkunde"],
                 "deadline_detected": True, "risk_level": "high"},
    },
    "MB-103": {
        "file": "brief_drei.pdf", "bundle": "sonstiges", "type": "unsupported",
        "pages": [("Az. MB-103. Sonderangebot der Stadtwerke Beispielstadt: Jetzt Ihren "
                  "Stromtarif wechseln und bis zu zwanzig Prozent sparen. Dieses Schreiben "
                  "ist eine Werbung ohne Fristen.")],
        "gold": {"topic": None, "requested_documents": [], "deadline_detected": False,
                 "risk_level": None},
    },
    "MB-104": {
        "file": "brief_vier.pdf", "bundle": "ablehnung", "type": "ablehnung-einfach",
        "pages": [("Musterbehoerde Nord, Az. MB-104. Der Antrag wird als offensichtlich "
                  "unbegruendet abgelehnt. Bitte legen Sie eine Meldebescheinigung vor. Die "
                  "Ausreisefrist betraegt eine Woche.")],
        "gold": {"topic": "Ablehnung als offensichtlich unbegruendet",
                 "requested_documents": ["Meldebescheinigung"], "deadline_detected": True,
                 "risk_level": "high"},
    },
    "MB-105": {
        "file": "brief_fuenf.txt", "bundle": "einstellung", "type": "einstellungsbescheid",
        "pages": [("Musterbehoerde Nord, Az. MB-105. Das Verfahren wird nach Ruecknahme des "
                  "Antrags eingestellt. Einstellung nach Antragsruecknahme. Keine weiteren "
                  "Schritte erforderlich.")],
        "gold": {"topic": "Einstellung nach Antragsruecknahme", "requested_documents": [],
                 "deadline_detected": False, "risk_level": None},
        "not_evaluated": {"risk_level": "risk not annotatable from this synthetic letter"},
    },
}

DATASET = {
    "format": "bescheidcheck-evaluation-dataset",
    "format_version": 1,
    "dataset_id": "synthetic_v2",
    "version": "1.0.0",
    "reference_version": "2026-12-06",
    "description": "Second synthetic dataset (S8): invented letters of an invented "
                   "authority, independent of E2 and synthetic_v1. No real documents.",
    "files": {"manifest": "register.csv", "source_documents": "originals",
              "references": "gold", "approval_queue": "signoff.csv"},
    "manifest_columns": {"document_id": "key", "filename": "upload"},
    "approval": {"id_column": "key", "status_column": "decision",
                 "approved_status": "final", "type_column": "doctype",
                 "provenance_columns": ["decision", "checked_by"]},
    "labels": {"unsupported": "unsupported",
               "supported": ["ablehnung-einfach", "einstellungsbescheid"]},
    "fields": {
        "topic": {"type": "string", "matching": "free_text"},
        "requested_documents": {"type": "list", "matching": "list"},
        "deadline_detected": {"type": "boolean", "matching": "exact"},
        "risk_level": {"type": "string", "matching": "exact"},
    },
    "text_inputs": {"typed": {"folder": "typed_text", "kind": "manual_transcription",
                              "independent_ground_truth": True,
                              "page_marker": "=== PAGE n ==="}},
    "classification_references": {
        "MB-104": {"status": "unresolved",
                   "reason": "two plausible types (synthetic case)"}},
    "cohorts": {
        "all": {"description": "Every document.", "exclude": {}},
        "classifiable": {"description": "Documents with a resolved type.",
                         "exclude": {"MB-104": "classification reference unresolved"}},
        "letters": {"description": "Letters with an extraction reference.",
                    "exclude": {"MB-103": "advertisement, no extraction reference"}},
    },
    "default_cohort": "all",
    "components": {"classifier": {"text_input": "typed", "cohort": "classifiable"},
                   "extractor": {"text_input": "typed", "cohort": "letters"},
                   "ocr": {"text_reference": "typed"},
                   "end_to_end": {}},
}


def make_pdf(path: Path, pages: list[str]) -> None:
    """A minimal valid PDF with one line of ASCII text per page."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>",
            "<< /Type /Pages /Kids [" + " ".join(f"{4 + 2 * i} 0 R" for i in range(len(pages)))
            + f"] /Count {len(pages)} >>",
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    for i, text in enumerate(pages):
        stream = f"BT /F1 9 Tf 20 720 Td ({text}) Tj ET"
        objs.append("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources "
                    f"<< /Font << /F1 3 0 R >> >> /Contents {5 + 2 * i} 0 R >>")
        objs.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
    out = b"%PDF-1.4\n"
    offsets = []
    for i, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{obj}\nendobj\n".encode("ascii")
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
            .encode())
    path.write_bytes(out)


def write_csv(path: Path, rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def main() -> None:
    for sub in ("originals", "typed_text", "gold"):
        (HERE / sub).mkdir(exist_ok=True)
    register, signoff = [], []
    for doc_id, d in DOCUMENTS.items():
        source = HERE / "originals" / d["file"]
        if source.suffix == ".pdf":
            make_pdf(source, d["pages"])
        else:  # a format production does not accept (upload rejected)
            source.write_text("\n".join(d["pages"]) + "\n", encoding="utf-8")
        (HERE / "typed_text" / f"{doc_id}.txt").write_text(
            "".join(f"=== PAGE {i} ===\n{t}\n" for i, t in enumerate(d["pages"], 1)),
            encoding="utf-8")
        gold = {"document_id": doc_id, "filename": d["file"],
                "classification": {"type": d["type"]}, "extracted_data": d["gold"],
                "scoring_exclusions": {"not_evaluated": d.get("not_evaluated", {})}}
        (HERE / "gold" / f"{doc_id}.json").write_text(
            json.dumps(gold, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        register.append({"key": doc_id, "upload": d["file"], "bundle": d["bundle"]})
        signoff.append({"key": doc_id, "decision": "final", "doctype": d["type"],
                        "checked_by": "synthetic"})
    write_csv(HERE / "register.csv", register)
    write_csv(HERE / "signoff.csv", signoff)
    (HERE / "dataset.json").write_text(json.dumps(DATASET, ensure_ascii=False, indent=1)
                                       + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
