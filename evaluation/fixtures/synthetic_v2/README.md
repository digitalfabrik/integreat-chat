# synthetic_v2: second independent synthetic dataset

This is invented content: letters of an invented authority ("Musterbehoerde
Nord"). It contains no real documents and no personal data. It is
independent of E2 and of `synthetic_v1`: it uses its own IDs, file and column
names, labels, fields, reference structure, matching rules, cohorts and
exclusions.

It exists to show that the evaluation module needs **no dataset-specific code**.
Everything specific to this dataset is declared in `dataset.json` and the JSON
files in `walkthrough/`.

| ID | File | Type | Special case |
|---|---|---|---|
| MB-101 | `brief_eins.pdf` | einstellungsbescheid | OCR error scripted |
| MB-102 | `brief_zwei.pdf` | ablehnung-einfach | 2 pages; list field; OCR error on page 2 |
| MB-103 | `brief_drei.pdf` | unsupported | excluded from extraction (cohort `letters`) |
| MB-104 | `brief_vier.pdf` | ablehnung-einfach | classification reference unresolved (cohort `classifiable`) |
| MB-105 | `brief_fuenf.txt` | einstellungsbescheid | `risk_level` not evaluated; upload rejected by production |

- `build_fixture.py` regenerates the dataset files deterministically. After a
  change, run it and then `bceval dataset lock`.
- `walkthrough/` holds the following:
  - the offline script (scripted model replies and OCR);
  - the run, evaluation, comparison and report configurations;
  - the filled-in review decisions;
  - `expected_results.json`: the expected figures, derived by hand before the
    first run;
  - `walkthrough.sh`.

Run it from the project root:

```bash
bash evaluation/fixtures/synthetic_v2/walkthrough/walkthrough.sh
```

It is described step by step in [`evaluation/README.md`](../../README.md#2-walkthrough-on-synthetic-data-no-model-requests)
and tested by `evaluation/pilot/tests/test_synthetic_v2_walkthrough.py`.
