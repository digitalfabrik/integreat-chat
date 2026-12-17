# Synthetic report

Report `synthetic-v1` (format bescheidcheck-evaluation-report v1, private). PRIVATE report: contains document-level evidence; keep it in protected storage. Generated from saved artifacts only; regenerate instead of editing. Figures: `report.json`; unit tables: `errors.csv`, `pending.csv`, `technical_failures.csv`, `coverage.csv`.

Invented fixture; every figure is checked in test_eval_library.

## 1. Scope and provenance

Dataset `synthetic_v1` version 1.0.0, reference version 2026-12-04; dataset fingerprint `774221a4def6fdb7`, reference fingerprint `7fea0dd28b347ada`.

| Section | Component | Mode | Result run | Configuration | Dataset / references |
|---|---|---|---|---|---|
| Classification | classification | controlled component run | classification-9ad7793f2e7e | 5a93d5781ad17fef | current |
| Extraction | extraction | controlled component run | extraction-bf87b8d68cdf | bdbc12d447faefa7 | current |
| Extraction without proposals | extraction | controlled component run | extraction-535bf5299dee | 58cec25ec0dfea1b | current |
| OCR | ocr | controlled component run | ocr-0311f36d7761 | 4867f0adf26a16c5 | current |
| End to end | end_to_end | production end to end (original document through the view) | e2e_synthetic | – | see the run's plan.json |

Recorded run configurations:

| Section | Model | Commit | Prompt | Schema | Experiment / type source |
|---|---|---|---|---|---|
| Classification | synthetic-model | – | – | – | – |
| Extraction | synthetic-model | syn | syn-prompt | syn-schema | B1 |
| Extraction without proposals | synthetic-model | syn | syn-prompt | syn-schema | B1 |

Inputs (sha256 in `report.json`): `saved/classification/results.json`, `saved/classification/metrics.json`, `saved/extraction/results.json`, `saved/extraction/metrics.json`, `saved/extraction_no_proposals/results.json`, `saved/extraction_no_proposals/metrics.json`, `saved/ocr/results.json`, `saved/ocr/metrics.json`, `saved/e2e_summary.json`, `annotations.json`, `saved/comparison/comparison.json`, `NOTES.md`.

## 2. Summary

| Section | Headline | Value | Context |
|---|---|---|---|
| Classification | accuracy (raw view) | 3/5 (0.6000) | macro-F1 0.6667; coverage 0.8333 |
| Extraction | strict field accuracy (approved only) | 15/22 (0.6818) | coverage 22/28 (0.7857); pending/unresolved 1; bounds [0.5357, 0.5714] |
| Extraction without proposals | strict field accuracy (approved only) | 15/22 (0.6818) | coverage 22/28 (0.7857); pending/unresolved 1; bounds [0.5357, 0.5714] |
| OCR | CER / WER micro, reliable pages | – / – (0 pages) | all scored pages 0.0645 / 0.3077 (3 pages) |
| End to end | processing success (completed / planned) | 1/3 (0.3333) | technical failures 1; production rejections 1 |

## 3. Classification

### Classification

Mode: controlled component run. Unit: (document, repetition); technical failures reduce coverage, invalid outputs are scored as wrong.

**View: raw (model output)** (primary)

| Metric | Value |
|---|---|
| accuracy | 3/5 (0.6000) |
| zero-one loss (error rate) | 0.4000 |
| micro P / R / F1 | 0.7500 / 0.6000 / 0.6667 |
| macro P / R / F1 | 0.8333 / 0.6667 / 0.6667 over 3 labels (rule: observed) |
| coverage (scored / eligible) | 5/6 (0.8333) |
| invalid outputs | 1/5 (0.2000) |
| technical-failure slots | 1 |
| accuracy 95% interval | [0.5000, 1.0000] (95% document-clustered percentile bootstrap, 3 documents, 2000 resamples, seed 518) |
| documents stable across repetitions | 0/3 (0.0000) |
| documents correct by majority vote | 0/3 (0.0000) |
| documents correct in all repetitions / without majority | 0 / 3 of 3 |
| attempts / technical-failure rate per attempt | 8 / 0.3750 |
| not-run slots | 0 |
| slots with reference `unsupported` | 2 |

Per label (TN = scored units − TP − FP − FN):

| Label | Support | Predicted | TP | FP | FN | TN | Precision | Recall | F1 |
|---|---|---|---|---|---|---|---|---|---|
| invoice | 1 | 2 | 1 | 1 | 0 | 3 | 0.5000 | 1.0000 | 0.6667 |
| other | 2 | 1 | 1 | 0 | 1 | 3 | 1.0000 | 0.5000 | 0.6667 |
| reminder | 2 | 1 | 1 | 0 | 1 | 3 | 1.0000 | 0.5000 | 0.6667 |

Unsupported detection (`other` as positive class): TP 1, FP 0, FN 1, TN 3; precision 1.0000, recall 0.5000, F1 0.6667, specificity 1.0000.

Confusion matrix (rows: reference, columns: prediction):

| Reference | <invalid_output> | invoice | other | reminder |
|---|---|---|---|---|
| invoice | 0 | 1 | 0 | 0 |
| other | 1 | 0 | 1 | 0 |
| reminder | 0 | 1 | 0 | 1 |

Per repetition:

| Repetition | Accuracy |
|---|---|
| 1 | 3/3 (1.0000) |
| 2 | 0/2 (0.0000) |

**View: effective (after production fallback = final response)**

| Metric | Value |
|---|---|
| accuracy | 4/5 (0.8000) |
| zero-one loss (error rate) | 0.2000 |
| micro P / R / F1 | 0.8000 / 0.8000 / 0.8000 |
| macro P / R / F1 | 0.8333 / 0.8333 / 0.7778 over 3 labels (rule: observed) |
| coverage (scored / eligible) | 5/6 (0.8333) |
| invalid outputs | 1/5 (0.2000) |
| technical-failure slots | 1 |
| accuracy 95% interval | [0.5000, 1.0000] (95% document-clustered percentile bootstrap, 3 documents, 2000 resamples, seed 518) |
| documents stable across repetitions | 1/3 (0.3333) |
| documents correct by majority vote | 1/3 (0.3333) |
| documents correct in all repetitions / without majority | 1 / 2 of 3 |
| attempts / technical-failure rate per attempt | 8 / 0.3750 |
| not-run slots | 0 |
| slots with reference `unsupported` | 2 |

Metric availability: In `report.json` of the private report only: examples per class; per-label metrics over all declared labels.

## 4. Extraction

### Extraction

Mode: controlled component run. Unit: field slot (document, repetition, field); 40 planned slots, 3 documents, repetitions [1, 2]; eligibility {'eligible': 28, 'no_reference': 5, 'unannotated': 2, 'unresolved_reference': 5}; outcome basis {'approved_assessment': 1, 'automatic': 21, 'not_scored': 5, 'pending_assessment': 1}.

**Approval policy:** LEGACY REPRODUCTION - approvals as recorded in historical files and imports, not validated by the current approval policy; not comparable with validated results.

**Approved decisions only (headline):**

| Metric | Value |
|---|---|
| strict field accuracy (correct / resolved) | 15/22 (0.6818) |
| error rate | 0.3182 |
| partial-inclusive accuracy | 0.7273 |
| present-value accuracy (resolved non-empty references) | 11/15 (0.7333); 1 unresolved |
| absence accuracy (resolved empty references) | 4/7 (0.5714); 0 unresolved |
| statuses | correct 15, partial 1, incorrect 2, missing 1, extra 3 |
| coverage (resolved / scorable) | 22/28 (0.7857) |
| executed / scorable | 23/28 (0.8214) |
| technical-failure slots | 5/28 (0.1786) |
| invalid-output / not-run slots (not technical) | 0 / 0 |
| pending / unresolved slots | 1 pending, 1 without outcome (0 without proposal) |
| bounds (pending all wrong / all right) | [0.5357, 0.5714] |
| field-level P / R / F1 | 0.6471 / 0.7333 / 0.6875 (TP 11, FP 6, FN 4) |
| value-level P / R / F1 | 0.7059 / 0.7500 / 0.7273 (TP 12, FP 5, FN 4; 22 slots counted, 0 not determinable) |
| strict accuracy 95% interval | [0.5000, 0.8000] (95% document-clustered percentile bootstrap, 3 documents, 2000 resamples, seed 518) |
| lower bound 95% interval | [0.4000, 0.7000] (95% document-clustered percentile bootstrap, 3 documents, 2000 resamples, seed 518) |
| outcome stability across repetitions | 2/8 (0.2500) |

Boolean fields (positive class `true`):

| Field | TP | FP | FN | TN | Invalid or missing | Precision | Recall | F1 | Specificity |
|---|---|---|---|---|---|---|---|---|---|
| reply_required | 2 | 1 | 0 | 2 | 0 | 0.6667 | 1.0000 | 0.8000 | 0.6667 |

Fact-level metrics: not available (no approved fact-level annotations in this result set).

Semantic assessments: 2 slots need one; 1 approved, 1 pending, 0 unresolved, 0 conflicts; coverage 0.5000; by decision kind {"unknown": 1}; resolution {"pending": 1, "reused": 1}.

By decision basis (resolved slots):

| Decision basis | Correct / resolved |
|---|---|
| approved_assessment | 1/1 (1.0000) |
| automatic | 14/21 (0.6667) |

Per field:

| Field | Correct / resolved | Partial | Incorrect | Missing | Extra | Pending | Technical |
|---|---|---|---|---|---|---|---|
| due_date | 3/5 (0.6000) | 0 | 0 | 1 | 1 | 0 | 1 |
| items | 2/4 (0.5000) | 1 | 0 | 0 | 1 | 1 | 1 |
| reply_required | 4/5 (0.8000) | 0 | 1 | 0 | 0 | 0 | 1 |
| sender | 3/5 (0.6000) | 0 | 1 | 0 | 1 | 0 | 1 |
| subject | 3/3 (1.0000) | 0 | 0 | 0 | 0 | 0 | 1 |

Per repetition:

| Repetition | Correct / resolved | Pending | Technical |
|---|---|---|---|
| 1 | 12/14 (0.8571) | 0 | 0 |
| 2 | 3/8 (0.3750) | 1 | 5 |

**PROVISIONAL - pending (not approved) assessments counted as decided** (not a result; for historical comparability only):

| Metric | Value |
|---|---|
| strict field accuracy (correct / resolved) | 15/23 (0.6522) |
| error rate | 0.3478 |
| partial-inclusive accuracy | 0.7391 |
| present-value accuracy (resolved non-empty references) | 11/16 (0.6875); 0 unresolved |
| absence accuracy (resolved empty references) | 4/7 (0.5714); 0 unresolved |
| statuses | correct 15, partial 2, incorrect 2, missing 1, extra 3 |
| coverage (resolved / scorable) | 23/28 (0.8214) |

Metric availability: In `report.json` of the private report only: per-document results (`documents`). Not available: fact-level metrics (no approved fact-level annotations in this result set).

### Extraction without proposals

Mode: controlled component run. Unit: field slot (document, repetition, field); 40 planned slots, 3 documents, repetitions [1, 2]; eligibility {'eligible': 28, 'no_reference': 5, 'unannotated': 2, 'unresolved_reference': 5}; outcome basis {'approved_assessment': 1, 'automatic': 21, 'not_scored': 5, 'unresolved': 1}.

**Approval policy:** LEGACY REPRODUCTION - approvals as recorded in historical files and imports, not validated by the current approval policy; not comparable with validated results.

**Approved decisions only (headline):**

| Metric | Value |
|---|---|
| strict field accuracy (correct / resolved) | 15/22 (0.6818) |
| error rate | 0.3182 |
| partial-inclusive accuracy | 0.7273 |
| present-value accuracy (resolved non-empty references) | 11/15 (0.7333); 1 unresolved |
| absence accuracy (resolved empty references) | 4/7 (0.5714); 0 unresolved |
| statuses | correct 15, partial 1, incorrect 2, missing 1, extra 3 |
| coverage (resolved / scorable) | 22/28 (0.7857) |
| executed / scorable | 23/28 (0.8214) |
| technical-failure slots | 5/28 (0.1786) |
| invalid-output / not-run slots (not technical) | 0 / 0 |
| pending / unresolved slots | 0 pending, 1 without outcome (1 without proposal) |
| bounds (pending all wrong / all right) | [0.5357, 0.5714] |
| field-level P / R / F1 | 0.6471 / 0.7333 / 0.6875 (TP 11, FP 6, FN 4) |
| value-level P / R / F1 | 0.7059 / 0.7500 / 0.7273 (TP 12, FP 5, FN 4; 22 slots counted, 0 not determinable) |
| strict accuracy 95% interval | [0.5000, 0.8000] (95% document-clustered percentile bootstrap, 3 documents, 2000 resamples, seed 518) |
| lower bound 95% interval | [0.4000, 0.7000] (95% document-clustered percentile bootstrap, 3 documents, 2000 resamples, seed 518) |
| outcome stability across repetitions | 2/8 (0.2500) |

Boolean fields (positive class `true`):

| Field | TP | FP | FN | TN | Invalid or missing | Precision | Recall | F1 | Specificity |
|---|---|---|---|---|---|---|---|---|---|
| reply_required | 2 | 1 | 0 | 2 | 0 | 0.6667 | 1.0000 | 0.8000 | 0.6667 |

Fact-level metrics: not available (no approved fact-level annotations in this result set).

Semantic assessments: 2 slots need one; 1 approved, 0 pending, 1 unresolved, 0 conflicts; coverage 0.5000; by decision kind {"unknown": 1}; resolution {"no_assessment": 1, "reused": 1}.

By decision basis (resolved slots):

| Decision basis | Correct / resolved |
|---|---|
| approved_assessment | 1/1 (1.0000) |
| automatic | 14/21 (0.6667) |

Per field:

| Field | Correct / resolved | Partial | Incorrect | Missing | Extra | Pending | Technical |
|---|---|---|---|---|---|---|---|
| due_date | 3/5 (0.6000) | 0 | 0 | 1 | 1 | 0 | 1 |
| items | 2/4 (0.5000) | 1 | 0 | 0 | 1 | 1 | 1 |
| reply_required | 4/5 (0.8000) | 0 | 1 | 0 | 0 | 0 | 1 |
| sender | 3/5 (0.6000) | 0 | 1 | 0 | 1 | 0 | 1 |
| subject | 3/3 (1.0000) | 0 | 0 | 0 | 0 | 0 | 1 |

Per repetition:

| Repetition | Correct / resolved | Pending | Technical |
|---|---|---|---|
| 1 | 12/14 (0.8571) | 0 | 0 |
| 2 | 3/8 (0.3750) | 1 | 5 |

Metric availability: In `report.json` of the private report only: per-document results (`documents`). Not available: fact-level metrics (no approved fact-level annotations in this result set).

## 5. OCR

### OCR

Mode: controlled component run. Reference kind: independent_transcription. CER and WER measure agreement with this reference.

| Pages | Value |
|---|---|
| planned / converted | 5 / 4 |
| failed / empty / HTML fallback | 1 / 0 / 0 |
| scored / reliable / without reference | 3 / 0 / 1 |
| technical-failure rate | 0.2000 |

| Pages | n | CER micro | WER micro | CER macro | CER median | Token recall / precision | CER 95% interval |
|---|---|---|---|---|---|---|---|
| reliable pages | 0 | – | – | – | – | – | – |
| all scored pages | 3 | 0.0645 | 0.3077 | 0.1045 | 0.0682 | 0.9231 / 0.8571 | [0.0612, 0.0682] (95% document-clustered percentile bootstrap, 2 documents, 2000 resamples, seed 518) |

Completeness: 2/3 documents complete. Duration: total 12.0000 s, per page median 3.0000 s, max 4.0000 s.

| Pages | WER macro | WER median | CER document macro | WER document macro | Documents |
|---|---|---|---|---|---|
| all scored pages | 0.5000 | 0.3333 | 0.0647 | 0.2976 | 2 |

Checkbox state recoverable: 0/0.

Production limits (reported apart from quality): documents_with_pages_beyond_limit 1; ocr_text_truncated_at_model_limit 0; pages_beyond_limit 1; reference_truncated_at_model_limit 0; upload_rejected 1.

Metric availability: In `report.json` of the private report only: character and word edit operations; reading order; gap-aware CER/WER variants (`*_ci_micro`); garbled lines and duplicated n-grams. Not available: reliable-page CER/WER (no reliable pages).

## 6. End to end

### End to end

Mode: production end to end (original document through the view). Execution `e2e_synthetic`, input variant `original`; run complete: yes.

| Processing | Value |
|---|---|
| coverage (completed / planned) | 1/3 (0.3333) |
| processing categories | {"completed": 1, "ocr_failed": 1, "upload_rejected": 1} |
| production rejections | 1 |
| technical failures | 1 |
| attempts / model requests | 3 / 2 {"classification": 1, "extraction": 1} |
| end-to-end duration median / max (s) | 12.5000 / 12.5000 |
| stage medians (s) | {"classification": 4.0, "extraction": 6.0, "ocr": 2.5} |
| degraded parts | {"explanation": 1} |
| limits | {"documents_beyond_page_limit": 0, "text_truncated_slots": 0, "upload_rejected_slots": 1} |

Quality of the final responses is reported in the classification and extraction sections of this run (effective view = final response); processing success, coverage and quality are separate figures.

Production rejections: SYN-C1 r1: upload_rejected.

Metric availability: Not available: end-to-end latency p90 (eval_e2e.summarise reports median and max); end-to-end quality in this block (it comes from the classification and extraction envelopes of the same run).

## 7. Individual errors

16 observations of wrong outcomes = 9 unique errors (same component, document, unit, expected and actual value and status); 0 unique errors repeat within a configuration (repetitions), 7 occur in more than one configuration. Critical: 4 yes, 0 no, 12 not assessed (rule: fields ['due_date']; legal significance none; OCR critical items). Change against an included comparison: {"no included comparison covers this run": 2, "unchanged": 14}.

Values are shortened to 120 characters here; `errors.csv` holds every column (baseline and candidate values, verified cause, hypothesis, downstream impact, proposed correction, resolution status, evidence) in full.

| Error | Section | Document | Rep. | Page | Unit | Expected | Actual | Status | Critical | Assessment | Change | Cause |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| E-e51506f9d5e3 | Classification | SYN-A1 | 2 | – | document type | reminder | invoice | incorrect | not assessed | none | no included comparison covers this run | – |
| E-30f2b73657dd | Classification | SYN-A3 | 2 | – | document type | other | <invalid_output> | incorrect | not assessed | none | no included comparison covers this run | – |
| E-3850e61401f0 | Extraction | SYN-A1 | 2 | – | field=sender | Stadtwerke Musterstadt | Stadtwerke Beispielstadt | incorrect | not assessed | none | unchanged | verified: sender line split across two lines (synthetic) |
| E-bd003ce1010f | Extraction | SYN-A1 | 2 | – | field=due_date | 2030-01-15 | – | missing | yes (field declared critical in the report settings) | none | unchanged | – |
| E-30fefd759603 | Extraction | SYN-A2 | 1 | – | field=items | ["Posten A", "Posten B"] | ["Posten A"] | partial | not assessed | none | unchanged | – |
| E-813f0e229c7c | Extraction | SYN-A3 | 1 | – | field=sender | – | Irgendwer | extra | not assessed | none | unchanged | – |
| E-e2bb9baf61dc | Extraction | SYN-A3 | 2 | – | field=items | [] | ["Gutschein"] | extra | not assessed | none | unchanged | – |
| E-73919c3e7a42 | Extraction | SYN-A3 | 2 | – | field=reply_required | false | true | incorrect | not assessed | none | unchanged | – |
| E-571e2da12c4f | Extraction | SYN-A3 | 2 | – | field=due_date | – | 2030-03-01 | extra | yes (field declared critical in the report settings) | none | unchanged | hypothesis: possibly the relative date (synthetic) |
| E-3850e61401f0 | Extraction without proposals | SYN-A1 | 2 | – | field=sender | Stadtwerke Musterstadt | Stadtwerke Beispielstadt | incorrect | not assessed | none | unchanged | verified: sender line split across two lines (synthetic) |
| E-bd003ce1010f | Extraction without proposals | SYN-A1 | 2 | – | field=due_date | 2030-01-15 | – | missing | yes (field declared critical in the report settings) | none | unchanged | – |
| E-30fefd759603 | Extraction without proposals | SYN-A2 | 1 | – | field=items | ["Posten A", "Posten B"] | ["Posten A"] | partial | not assessed | none | unchanged | – |
| E-813f0e229c7c | Extraction without proposals | SYN-A3 | 1 | – | field=sender | – | Irgendwer | extra | not assessed | none | unchanged | – |
| E-e2bb9baf61dc | Extraction without proposals | SYN-A3 | 2 | – | field=items | [] | ["Gutschein"] | extra | not assessed | none | unchanged | – |
| E-73919c3e7a42 | Extraction without proposals | SYN-A3 | 2 | – | field=reply_required | false | true | incorrect | not assessed | none | unchanged | – |
| E-571e2da12c4f | Extraction without proposals | SYN-A3 | 2 | – | field=due_date | – | 2030-03-01 | extra | yes (field declared critical in the report settings) | none | unchanged | – |

## 8. Technical failures

13 eligible units without a usable response: 12 technical failures and 1 not run by production (a production outcome, for example an upload rejection). Neither is counted as wrong in the component figures; they reduce coverage.

| Section | Document | Rep. | Unit | State | Error | Attempts |
|---|---|---|---|---|---|---|
| Classification | SYN-A2 | 2 | document type | technical_failure | – | 2 |
| Extraction | SYN-A2 | 2 | field=sender | technical_failure | synthetic timeout | 2 |
| Extraction | SYN-A2 | 2 | field=subject | technical_failure | synthetic timeout | 2 |
| Extraction | SYN-A2 | 2 | field=items | technical_failure | synthetic timeout | 2 |
| Extraction | SYN-A2 | 2 | field=reply_required | technical_failure | synthetic timeout | 2 |
| Extraction | SYN-A2 | 2 | field=due_date | technical_failure | synthetic timeout | 2 |
| Extraction without proposals | SYN-A2 | 2 | field=sender | technical_failure | synthetic timeout | 2 |
| Extraction without proposals | SYN-A2 | 2 | field=subject | technical_failure | synthetic timeout | 2 |
| Extraction without proposals | SYN-A2 | 2 | field=items | technical_failure | synthetic timeout | 2 |
| Extraction without proposals | SYN-A2 | 2 | field=reply_required | technical_failure | synthetic timeout | 2 |
| Extraction without proposals | SYN-A2 | 2 | field=due_date | technical_failure | synthetic timeout | 2 |
| OCR | SYN-A3 | – | page=1 | technical_failure | page not converted | – |
| OCR | SYN-A3 | – | document=limits | not_run | not processed by production: upload rejected (synthetic size limit) | – |

## 9. Coverage and exclusions

Unit states per section:

| Section | State | Units |
|---|---|---|
| Classification | correct | 3 |
| Classification | incorrect | 2 |
| Classification | not_eligible | 2 |
| Classification | technical_failure | 1 |
| Extraction | correct | 15 |
| Extraction | extra | 3 |
| Extraction | incorrect | 2 |
| Extraction | missing | 1 |
| Extraction | not_eligible | 12 |
| Extraction | partial | 1 |
| Extraction | pending | 1 |
| Extraction | technical_failure | 5 |
| Extraction without proposals | correct | 15 |
| Extraction without proposals | extra | 3 |
| Extraction without proposals | incorrect | 2 |
| Extraction without proposals | missing | 1 |
| Extraction without proposals | not_eligible | 12 |
| Extraction without proposals | partial | 1 |
| Extraction without proposals | technical_failure | 5 |
| Extraction without proposals | unresolved | 1 |
| OCR | not_eligible | 1 |
| OCR | not_run | 1 |
| OCR | not_scored | 2 |
| OCR | scored | 3 |
| OCR | technical_failure | 1 |

Not eligible:

| Section | Eligibility | Reason | Units |
|---|---|---|---|
| Classification | no_reference | state is 'pending' | 1 |
| Classification | unresolved_reference | classification reference unresolved | 1 |
| Extraction | no_reference | state is 'pending' | 5 |
| Extraction | unannotated | heading cut off in the synthetic scan (undeterminable, not absent) | 2 |
| Extraction | unresolved_reference | classification reference unresolved | 5 |
| Extraction without proposals | no_reference | state is 'pending' | 5 |
| Extraction without proposals | unannotated | heading cut off in the synthetic scan (undeterminable, not absent) | 2 |
| Extraction without proposals | unresolved_reference | classification reference unresolved | 5 |
| OCR | no_reference | – | 1 |

## 10. Pending items

2 unit(s) have no outcome. They are never counted as correct or wrong; an owner decision through the review import followed by regeneration resolves them (`pending.csv` lists each unit).

| Section | Unit | State | Proposed outcome | Units |
|---|---|---|---|---|
| Extraction | field=items | pending | partial | 1 |
| Extraction without proposals | field=items | unresolved | – | 1 |

## 11. Comparisons

| Comparison | Status | Baseline | Candidate | Declared variables | Changes | Details |
|---|---|---|---|---|---|---|
| C-43e71e0a8f48d3096044 | compatible | extraction-535bf5299dee | extraction-bf87b8d68cdf | assessments | {"not_eligible_both": 12, "technical_failure_both": 5, "unchanged": 22, "unresolved_both": 1} | saved/comparison/COMPARISON.md |

**C-43e71e0a8f48d3096044** (extraction, view None, status compatible): paired metrics with numerators and denominators (from the comparison artifact).

| Metric | Units | Baseline | Candidate | Difference | Baseline n/d | Candidate n/d | Change |
|---|---|---|---|---|---|---|---|
| strict_accuracy | mutually_resolved | 0.6818 | 0.6818 | 0.0000 | 15/22 | 15/22 | no_change |
| partial_inclusive_accuracy | mutually_resolved | 0.7273 | 0.7273 | 0.0000 | –/22 | –/22 | no_change |
| strict_error_rate | mutually_resolved | 0.3182 | 0.3182 | 0.0000 | –/22 | –/22 | no_change |
| non_empty_reference_accuracy | mutually_resolved | 0.7333 | 0.7333 | 0.0000 | 11/15 | 11/15 | no_change |
| absence_accuracy | mutually_resolved | 0.5714 | 0.5714 | 0.0000 | 4/7 | 4/7 | no_change |
| field_precision | mutually_resolved | 0.6471 | 0.6471 | 0.0000 | –/– | –/– | no_change |
| field_recall | mutually_resolved | 0.7333 | 0.7333 | 0.0000 | –/– | –/– | no_change |
| field_f1 | mutually_resolved | 0.6875 | 0.6875 | 0.0000 | –/– | –/– | no_change |
| value_precision | mutually_resolved | 0.7059 | 0.7059 | 0.0000 | –/– | –/– | no_change |
| value_recall | mutually_resolved | 0.7500 | 0.7500 | 0.0000 | –/– | –/– | no_change |
| value_f1 | mutually_resolved | 0.7273 | 0.7273 | 0.0000 | –/– | –/– | no_change |
| strict_accuracy[due_date] | mutually_resolved | 0.6000 | 0.6000 | 0.0000 | 3/5 | 3/5 | no_change |
| strict_accuracy[items] | mutually_resolved | 0.5000 | 0.5000 | 0.0000 | 2/4 | 2/4 | no_change |
| strict_accuracy[reply_required] | mutually_resolved | 0.8000 | 0.8000 | 0.0000 | 4/5 | 4/5 | no_change |
| strict_accuracy[sender] | mutually_resolved | 0.6000 | 0.6000 | 0.0000 | 3/5 | 3/5 | no_change |
| strict_accuracy[subject] | mutually_resolved | 1.0000 | 1.0000 | 0.0000 | 3/3 | 3/3 | no_change |
| lower_bound | common_eligible | 0.5357 | 0.5357 | 0.0000 | 15/28 | 15/28 | no_change |
| upper_bound | common_eligible | 0.5714 | 0.5714 | 0.0000 | –/28 | –/28 | no_change |
| coverage_resolved | common_eligible | 0.7857 | 0.7857 | 0.0000 | 22/28 | 22/28 | no_change |
| coverage_executed | common_eligible | 0.8214 | 0.8214 | 0.0000 | 23/28 | 23/28 | no_change |
| technical_failure_rate | common_eligible | 0.1786 | 0.1786 | 0.0000 | 5/28 | 5/28 | no_change |
| pending_slots | common_eligible | 0 | 1 | 1 | –/– | –/– | increase |
| unresolved_without_proposal | common_eligible | 1 | 0 | -1 | –/– | –/– | decrease |

| Estimate | Units | Documents | Difference | 95% interval |
|---|---|---|---|---|
| accuracy | mutually_resolved | 3 | 0.0000 | [0.0000, 0.0000] |
| lower_bound | common_eligible | 3 | 0.0000 | [0.0000, 0.0000] |
| non_empty_reference_accuracy | mutually_resolved | 3 | 0.0000 | [0.0000, 0.0000] |

Difference range with undecided units: [-0.0357, 0.0357].

## 12. Analyst notes

Kept separately and not part of the generated figures:

- `NOTES.md`

## 13. Limitations

- Classification: only 3 document(s); intervals are wide or not computed.
- Extraction: 1 slots have no approved outcome; the headline is approved-only and the true accuracy lies between the bounds [0.5357, 0.5714].
- Extraction: LEGACY REPRODUCTION - approvals as recorded in historical files and imports, not validated by the current approval policy; not comparable with validated results.
- Extraction: only 3 document(s); intervals are wide or not computed.
- Extraction without proposals: 1 slots have no approved outcome; the headline is approved-only and the true accuracy lies between the bounds [0.5357, 0.5714].
- Extraction without proposals: LEGACY REPRODUCTION - approvals as recorded in historical files and imports, not validated by the current approval policy; not comparable with validated results.
- Extraction without proposals: only 3 document(s); intervals are wide or not computed.
- OCR: only 3 document(s); intervals are wide or not computed.
- End to end: not observable in end-to-end runs: OCR confidence and layout analysis internals.
- 12 of 16 errors have no recorded basis for criticality (`not assessed`); criticality is never inferred.
- Causes are shown only where an annotation was supplied; none are inferred.
- Repetitions of the same document are not independent samples; intervals resample whole documents.
- Declared in the report settings: Synthetic data; figures say nothing about real documents.
