# S6 live smoke run c (synthetic letter): end-to-end report

Report `synthetic-s6-live-c` (format bescheidcheck-evaluation-report v1, shareable). Shareable aggregate report: built from an allowlist of aggregate figures. It contains no document contents, extracted values, document identifiers, filenames, paths, raw responses or credentials. Figures: `report.json`; aggregates: `error_summary.csv`, `coverage.csv`.

One invented letter submitted through the production view (S6 live smoke run c). Aggregate figures from saved artifacts only; no new request.

## 1. Scope and provenance

Dataset `synthetic_s6_live` version 1.0.0, reference version 2026-12-04; dataset fingerprint `5fc6016023864fe8`, reference fingerprint `d1c782466e2a5720`.

| Section | Component | Mode | Result run | Configuration | Dataset / references |
|---|---|---|---|---|---|
| End to end (processing) | end_to_end | production end to end (original document through the view) | e2e_live_smoke_20261204c | – | see the run's plan.json |
| Classification (final response) | classification | production end to end (original document through the view) | classification-26e71e21cac5 | e844f9909faaaded | current |
| Extraction (final response) | extraction | production end to end (original document through the view) | extraction-f2cc509433b7 | b2c33faf593f5479 | current |

Recorded run configurations:

| Section | Model | Commit | Prompt | Schema | Experiment / type source |
|---|---|---|---|---|---|
| Classification (final response) | verdigado-think | 004394aeeccd | 1e2c99472229 | 09c4685feab1 | – |
| Extraction (final response) | verdigado-think | 004394aeeccd | c0d22658be4e | 09c4685feab1 | s6-live-smoke |

5 input files (sha256 in `report.json`; paths only in the private report).

## 2. Summary

| Section | Headline | Value | Context |
|---|---|---|---|
| End to end (processing) | processing success (completed / planned) | 1/1 (1.0000) | technical failures 0; production rejections 0 |
| Classification (final response) | accuracy (effective view) | 1/1 (1.0000) | macro-F1 1.0000; coverage 1.0000 |
| Extraction (final response) | strict field accuracy (approved only) | 1/1 (1.0000) | coverage 1/2 (0.5000); pending/unresolved 1; bounds [0.5000, 1.0000] |

## 3. Classification

### Classification (final response)

Mode: production end to end (original document through the view). Unit: (document, repetition); technical failures reduce coverage, invalid outputs are scored as wrong.

**View: raw (model output)**

| Metric | Value |
|---|---|
| accuracy | 1/1 (1.0000) |
| zero-one loss (error rate) | 0.0000 |
| micro P / R / F1 | 1.0000 / 1.0000 / 1.0000 |
| macro P / R / F1 | 1.0000 / 1.0000 / 1.0000 over 1 labels (rule: observed) |
| coverage (scored / eligible) | 1/1 (1.0000) |
| invalid outputs | 0/1 (0.0000) |
| technical-failure slots | 0 |
| accuracy 95% interval | no interval (not computed) |
| documents stable across repetitions | 1/1 (1.0000) |
| documents correct by majority vote | 1/1 (1.0000) |
| documents correct in all repetitions / without majority | 1 / 0 of 1 |
| attempts / technical-failure rate per attempt | 1 / 0.0000 |
| not-run slots | 0 |
| slots with reference `unsupported` | 0 |

**View: effective (after production fallback = final response)** (primary)

| Metric | Value |
|---|---|
| accuracy | 1/1 (1.0000) |
| zero-one loss (error rate) | 0.0000 |
| micro P / R / F1 | 1.0000 / 1.0000 / 1.0000 |
| macro P / R / F1 | 1.0000 / 1.0000 / 1.0000 over 1 labels (rule: observed) |
| coverage (scored / eligible) | 1/1 (1.0000) |
| invalid outputs | 0/1 (0.0000) |
| technical-failure slots | 0 |
| accuracy 95% interval | no interval (not computed) |
| documents stable across repetitions | 1/1 (1.0000) |
| documents correct by majority vote | 1/1 (1.0000) |
| documents correct in all repetitions / without majority | 1 / 0 of 1 |
| attempts / technical-failure rate per attempt | 1 / 0.0000 |
| not-run slots | 0 |
| slots with reference `unsupported` | 0 |

Per label (TN = scored units − TP − FP − FN):

| Label | Support | Predicted | TP | FP | FN | TN | Precision | Recall | F1 |
|---|---|---|---|---|---|---|---|---|---|
| ladung-anhörung | 1 | 1 | 1 | 0 | 0 | 0 | 1.0000 | 1.0000 | 1.0000 |

Unsupported detection (`unsupported` as positive class): TP 0, FP 0, FN 0, TN 1; precision –, recall –, F1 –, specificity 1.0000.

Confusion matrix (rows: reference, columns: prediction):

| Reference | ladung-anhörung |
|---|---|
| ladung-anhörung | 1 |

Per repetition:

| Repetition | Accuracy |
|---|---|
| 1 | 1/1 (1.0000) |

Metric availability: In `report.json` of the private report only: examples per class; per-label metrics over all declared labels. Not available: raw accuracy interval (not computed); effective accuracy interval (not computed).

## 4. Extraction

### Extraction (final response)

Mode: production end to end (original document through the view). Unit: field slot (document, repetition, field); 2 planned slots, 1 documents, repetitions [1]; eligibility {'eligible': 2}; outcome basis {'automatic': 1, 'unresolved': 1}.

**Approved decisions only (headline):**

| Metric | Value |
|---|---|
| strict field accuracy (correct / resolved) | 1/1 (1.0000) |
| error rate | 0.0000 |
| partial-inclusive accuracy | 1.0000 |
| present-value accuracy (resolved non-empty references) | 1/1 (1.0000); 1 unresolved |
| absence accuracy (resolved empty references) | 0/0; 0 unresolved |
| statuses | correct 1, partial 0, incorrect 0, missing 0, extra 0 |
| coverage (resolved / scorable) | 1/2 (0.5000) |
| executed / scorable | 2/2 (1.0000) |
| technical-failure slots | 0/2 (0.0000) |
| pending / unresolved slots | 0 pending, 1 without outcome (1 without proposal) |
| bounds (pending all wrong / all right) | [0.5000, 1.0000] |
| field-level P / R / F1 | 1.0000 / 1.0000 / 1.0000 (TP 1, FP 0, FN 0) |
| value-level P / R / F1 | 1.0000 / 1.0000 / 1.0000 (TP 1, FP 0, FN 0; 1 slots counted, 0 not determinable) |
| strict accuracy 95% interval | no interval (not computed) |
| lower bound 95% interval | no interval (not computed) |
| outcome stability across repetitions | 0/0 |

Fact-level metrics: not available (no approved fact-level annotations in this result set).

Semantic assessments: 1 slots need one; 0 approved, 0 pending, 1 unresolved, 0 conflicts; coverage 0.0000; by decision kind {}; resolution {"no_assessment": 1}.

By decision basis (resolved slots):

| Decision basis | Correct / resolved |
|---|---|
| automatic | 1/1 (1.0000) |

Per field:

| Field | Correct / resolved | Partial | Incorrect | Missing | Extra | Pending | Technical |
|---|---|---|---|---|---|---|---|
| appointment | 0/0 | 0 | 0 | 0 | 0 | 1 | 0 |
| authority | 1/1 (1.0000) | 0 | 0 | 0 | 0 | 0 | 0 |

Per repetition:

| Repetition | Correct / resolved | Pending | Technical |
|---|---|---|---|
| 1 | 1/1 (1.0000) | 1 | 0 |

Metric availability: In `report.json` of the private report only: per-document results (`documents`). Not available: fact-level metrics (no approved fact-level annotations in this result set); lower_bound interval (not computed); strict_accuracy interval (not computed); boolean-field detection (no boolean field in this result set).

## 5. OCR

Not part of this report.

## 6. End to end

### End to end (processing)

Mode: production end to end (original document through the view). Execution `e2e_live_smoke_20261204c`, input variant `original`; run complete: yes.

| Processing | Value |
|---|---|
| coverage (completed / planned) | 1/1 (1.0000) |
| processing categories | {"completed": 1} |
| production rejections | 0 |
| technical failures | 0 |
| attempts / model requests | 1 / 2 {"classification": 1, "extraction": 1} |
| end-to-end duration median / max (s) | 95.2890 / 95.2890 |
| stage medians (s) | {"classify": 38.73, "extraction": 45.98, "ocr": 9.07, "translate": 0.0} |
| degraded parts | {"no explanation in the final response": 1} |
| limits | {"documents_beyond_page_limit": 0, "text_truncated_slots": 0, "upload_rejected_slots": 0} |

Quality of the final responses is reported in the classification and extraction sections of this run (effective view = final response); processing success, coverage and quality are separate figures.

Metric availability: Not available: end-to-end latency p90 (eval_e2e.summarise reports median and max); end-to-end quality in this block (it comes from the classification and extraction envelopes of the same run).

## 7. Individual errors

0 observations of wrong outcomes = 0 unique errors (same component, document, unit, expected and actual value and status); 0 unique errors repeat within a configuration (repetitions), 0 occur in more than one configuration. Critical: 0 yes, 0 no, 0 not assessed (rule: fields none; legal significance none; OCR critical items). Change against an included comparison: {}.

Aggregate only (shareable report; `error_summary.csv`):

| Section | Component | Unit | Status | Critical | Observations | Unique errors |
|---|---|---|---|---|---|---|

## 8. Technical failures

0 eligible units without a usable response (not counted as wrong; they reduce coverage).

## 9. Coverage and exclusions

Unit states per section:

| Section | State | Units |
|---|---|---|
| Classification (final response) | correct | 1 |
| Extraction (final response) | correct | 1 |
| Extraction (final response) | unresolved | 1 |

## 10. Pending items

1 unit(s) have no outcome. They are never counted as correct or wrong; an owner decision through the review import followed by regeneration resolves them.

| Section | Unit | State | Proposed outcome | Units |
|---|---|---|---|---|
| Extraction (final response) | field=appointment | unresolved | – | 1 |

## 11. Comparisons

No comparison artifacts were included.

## 12. Analyst notes

None linked.

## 13. Limitations

- End to end (processing): not observable in end-to-end runs: OCR confidence and layout analysis internals; translation model output before sanitising; explanation page source (only presence).
- Classification (final response): only 1 document(s); intervals are wide or not computed.
- Extraction (final response): 1 slots have no approved outcome; the headline is approved-only and the true accuracy lies between the bounds [0.5000, 1.0000].
- Extraction (final response): only 1 document(s); intervals are wide or not computed.
- Causes are shown only where an annotation was supplied; none are inferred.
- Repetitions of the same document are not independent samples; intervals resample whole documents.
