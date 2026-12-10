# synthetic_v1_runs

Invented run folders for the S3 evaluation library tests (no real documents,
no model output). Copy `overlay/` onto a copy of `../synthetic_v1/` (the
tests do this in a temporary folder; `overlay/transcripts/SYN-A1.txt` adds a
second page, so re-lock the copy). `expected_metrics.json` holds metrics
computed by hand from the definitions in `evaluation/pilot/METRICS.md`, with
the derivation of each figure; the tests compare the library against them.

| Part | Content |
|---|---|
| `runs/batches/batch_syn_ext` + `runs/extractor_b1` | Extraction, 2 repetitions: normalised matches, date/period normalisation, exact mismatch, free-text value resolved by an approved assessment, list with a duplicate (pending proposal), partial list, boolean `false`, correct absences, extra values, missing key, technical failure with retry record, unresolved and unapproved references |
| `runs/classifier_batches/batch_syn_cls` | Classification: correct, wrong label, retry after a technical failure, slot with only technical failures, invalid output with production fallback |
| `runs/ocr_batches/ocr_syn` | OCR: deletion, substitution and insertion at character and word level, page without reference, failed page, upload rejection, page limit |
| `assessments/` | One approved and one unapproved value decision (CSV), one pending proposal (JSON) |

`report_golden/private/` and `report_golden/shareable/` are the golden S7
reports (both modes) generated from this fixture (plus an invented end-to-end
summary, invented cause annotations, a second extraction run without the
pending proposal and its comparison; see
`evaluation/pilot/tests/test_eval_report.py`). After an intended format change,
regenerate it with `REPORT_GOLDEN_UPDATE=1` and review the diff.
