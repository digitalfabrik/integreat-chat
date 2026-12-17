# Evaluation datasets (not in git)

Each subfolder is one dataset, `evaluation/datasets/<name>/`. Datasets contain real
administrative documents with personal data, OCR output, private annotations,
model responses, review decisions and reports. They are excluded by
`evaluation/.gitignore` and must be kept in protected storage with restricted
access, never in this repository or other public locations.

To use a dataset, place it locally at `evaluation/datasets/<name>/` and pass
that path to `bceval` (it has no default dataset). The historical analysis
scripts read their dataset, batch IDs and document sets from the local
profile `evaluation/datasets/historical_profile.json` (see
`evaluation/pilot/historical_profile.py`); approved manual score corrections
live in the dataset as `bescheidcheck-score-corrections` files (see
`evaluation/pilot/score_corrections.py`). None of these is in git.

Each dataset is described by `dataset.json` and locked by `dataset.lock.json`
(see `evaluation/README.md`); validate it before use:

```bash
python evaluation/pilot/dataset_spec.py validate evaluation/datasets/<name> --mode extractor
```

Typical structure (folder and column names are declared in `dataset.json`):

| Path | Content |
|---|---|
| `manifest.csv` | Document IDs, filenames, reference types, source paths |
| `documents/` | Original uploads |
| `prepared/` | Converted copies for originals that production rejects |
| `b1_text/` | Prepared reference transcriptions (`=== PAGE n ===` markers) |
| `ocr_text/`, `ocr_text_full/` | Historical OCR output |
| `expected/<id>.json` | Approved references: `classification`, `extracted_data`, `scoring_exclusions`, `annotation_notes` |
| `expected_history/` | Previous reference versions |
| `reviews/<id>.json` | Value-bound semantic reviews |
| `reports/review_queue.csv` | Reference approval state |
| `runs/` | Run folders written by the runners (responses, raw replies, fingerprints) |
| `reports/` | Analysis outputs and reports |
