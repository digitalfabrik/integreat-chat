# Evaluation metrics (#518, stages S3–S5)

Definitions implemented by `eval_extraction.py`, `eval_classification.py`,
`eval_ocr.py` and `eval_stats.py`. Results are stored in the versioned format
of `eval_results.py` (`bescheidcheck-evaluation-results`, version 1). Every
ratio is `null` when its denominator is 0. Values are rounded to 4 digits.

## 1. Record states (never conflated)

| Question | Field | Values |
|---|---|---|
| Did the component produce a usable output? | `execution_status` | `success`, `invalid_output`, `technical_failure`, `not_run` |
| May the unit be scored? | `eligibility` | `eligible`, `excluded` (outside the scored scope, e.g. beyond the effective input), `unannotated` (`not_evaluated` in the reference), `unresolved_reference`, `not_in_cohort`, `no_reference` (no approved reference or reference page) |
| What is the decided result? | `outcome` + `outcome_basis` | outcome or `null`; basis `automatic`, `value_review` (bound value review in `reviews/`), `approved_assessment`, `pending_assessment`, `unresolved`, `not_scored` |
| Is a semantic decision approved? | `assessment.status` | `none`, `approved`, `pending` (proposal kept in `assessment.proposed_outcome`, never in `outcome`) |

`automatic_outcome` is the matcher's definitive result (`null` when the matcher
needs a semantic decision; its raw status is `details.matcher_status`).
**Approval policy.** Validated results (default) count only decisions approved
through an action of the assessment store; a result evaluated with
`legacy_reproduction` (historical decision files and imports, as recorded)
carries an `approval_policy` block labelled LEGACY REPRODUCTION and is never
compared with validated results (README sections 6 and 7).

Manual score corrections are *layers*: separate figures computed on copies;
stored records keep the original outcome. A correction counts only with an
approved assessment (human reviewer, date, source; `score_corrections.py`);
pending or unapproved corrections never change a figure.

## 2. Extraction

Unit: field slot = (document, repetition, field), one per field declared in
`dataset.json`. Field matching: `matching.compare_field` with kinds from the
field description (`exact`, `free_text`, `list`, `date`); normalisation
collapses whitespace, drops one final sentence period in free-text and list
fields and normalises dates. `false` and `0` are values; absent = `null`, `""`
or `[]`. Reference items listed in `extractor_only` are removed from the scored
list (scope `extraction_only`); a whole-field `extractor_only` rule makes the
slot `excluded`; `not_evaluated` makes it `unannotated`.

Sets (field slots): **S** = eligible; **X** = S with a usable response;
**R** = X with an outcome; **U** = X without an outcome (pending proposal or
unresolved); **N** = S \ X (not executed), split by cause into **T**
(technical failures), **I** (invalid or empty output) and **P** (not run by
production, e.g. an upload rejection): |N| = |T| + |I| + |P|.

| Metric | Formula | Denominator |
|---|---|---|
| strict accuracy | correct / \|R\| | resolved slots |
| strict error rate | (\|R\| − correct) / \|R\| | resolved slots |
| lower bound | correct / \|S\| (U and N count as wrong) | eligible slots |
| upper bound | (correct + \|U\|) / \|S\| (U counts as correct, N as wrong) | eligible slots |
| partial-inclusive accuracy | (correct + partial) / \|R\| — reported separately, no partial credit elsewhere | resolved slots |
| coverage (executed / resolved) | \|X\| / \|S\|, \|R\| / \|S\| | eligible slots |
| technical failure rate | \|T\| / \|S\| (`technical_failure_slots`) | eligible slots |
| invalid-output and not-run rates | \|I\| / \|S\|, \|P\| / \|S\| (`invalid_output_slots`, `not_run_slots`; `not_executed_slots` = \|N\|) | eligible slots |
| outcome counts | correct, partial, missing, incorrect, extra | R |
| correct absences, absence accuracy | correct ∧ empty reference; / slots in R with an empty reference | R with empty reference |
| present-value accuracy | correct ∧ non-empty reference / slots in R with a non-empty reference | R with non-empty reference |

**End-to-end view** (approved policy, review plan section 6; block
`end_to_end`, only for result sets from end-to-end runs). Extraction is
scored on the production-predicted type. A document attempt without usable
extracted data (N: technical failure, invalid or empty output, not run by
production) scores **every eligible field `missing`**, in a separate
denominator **E** = S: accuracy = correct / (|R| + |N|); bounds correct / |E|
and (correct + |U|) / |E|; failure slots are reported by cause and by
whether the reference has a value. The component figures above are
unchanged and never mixed with this view; component result sets have no
`end_to_end` block.

With no pending or failed slots, lower bound = strict accuracy = upper bound
(e.g. 90 correct of 100 scorable slots: all three are 0.90). Unannotated or excluded slots are never correct
absences.

**Field-level P/R/F1** (Document AI style; unit = field slot in R): TP =
correct with a non-empty reference; FP = incorrect, extra or partial with a
non-empty response; FN = incorrect, missing or partial with a non-empty
reference. Boolean `false` is a value (a correct `false` is a TP).

**Value-level P/R/F1** (strict; unit = value): scalar: correct → TP 1; a wrong
or partial value → FP 1 (if a value was returned) and FN 1 (if one was
expected); missing → FN 1; extra → FP 1; correct absence → nothing. Lists:
one-to-one item matching (`matching.list_scores`, duplicates matched once),
TP/FP/FN per item, only for deterministic outcomes; semantically assessed lists
have no item-level decision and are counted in `slots_not_determinable`
(coverage reported).

**Boolean fields**: confusion matrix per boolean field with `true` as the
positive class (TP/FP/FN/TN, precision, recall, F1, specificity).

**Fact level**: available only when approved fact annotations exist; none do
yet (`fact_level.available = false`).

**Pending assessments**: approved figures use only approved decisions; a
separate, labelled *provisional* block counts pending proposals as decided.
Bounds show the range the pending slots can produce.

**Assessment coverage** (`assessments` block, S4): semantic slots (matcher
needs a decision), approved (reused) slots and coverage, pending, unresolved,
resolution verdicts (`reused`, `pending`, `conflict`, `conflicting_proposals`,
`unconfirmed_approval`, `returned_to_review`, `no_assessment`), approved slots per decision kind,
conflicts and distinct values. Unresolved and pending slots are never counted
as correct or incorrect in approved figures.

## 3. Classification

Unit: slot = (document, repetition). Scored = eligible slot with a prediction
or an invalid output; technical failures are not scored (coverage). Raw view:
the model's own label; an invalid output is `<invalid_output>`, always wrong,
not a label. Effective view: the production label after fallback.

| Metric | Formula | Denominator |
|---|---|---|
| accuracy / error rate | correct / scored; 1 − accuracy | scored slots |
| per label TP/FP/FN, P/R/F1 | TP: ref = pred = L; FP: pred = L ≠ ref; FN: ref = L ≠ pred | per label |
| macro P/R/F1 | mean over *observed* labels (references ∪ valid predictions); undefined → 0 | observed labels |
| micro P/R/F1 | from summed TP/FP/FN (invalid outputs add FN, not FP) | — |
| `per_label_declared` | all labels from `dataset.json`, unused ones with null metrics | declared labels |
| unsupported detection | positive = `labels.unsupported` from `dataset.json` | scored slots |
| invalid output rate | invalid / scored | scored slots |
| coverage | scored / eligible slots | eligible slots |
| technical failure rate | failed attempts / attempts | attempts |
| examples per class | scored slots and unique documents per reference label | — |
| stability, majority vote | per document across repetitions (`documents_table`) | documents |

Unresolved references, cohort exclusions and documents without an approved
reference are listed separately (`units`), never scored.

## 4. OCR

Units: page (recognition), checkbox, critical item, document (limits). The
reference kind is `independent_transcription` only if the text input is
declared `independent_ground_truth`; otherwise `approximate_prepared_reference`
(agreement with a prepared text, not error against ground truth).

| Metric | Formula |
|---|---|
| CER / WER per page | (insertions + deletions + substitutions) / reference characters or words; reference markers (`[REDACTED]`, `[UNREADABLE]`, handwriting, checkboxes) are gaps where insertions are free (`free_insertions`, not errors) |
| micro | Σ edits / Σ reference units over pages |
| macro | mean of exact page rates |
| document macro | mean over documents of the per-document micro rate |
| median | median exact page rate |
| case-insensitive | `cer_ci_micro`, `wer_ci_micro` |
| operation counts | `char_/word_insertions`, `_deletions`, `_substitutions` of one canonical minimum alignment (ties: match/substitution, deletion, insertion) |
| page completeness | converted / planned pages; token recall/precision (bag of words); missing/extra tokens |
| duplicated text | excess repeated 5-grams |
| reading order | lines out of order (longest increasing subsequence) / matched lines |
| checkbox state | recoverable / checkboxes |
| critical items | exact / in-scope items per kind; items only in approved fields (not in the reference pages) are `excluded` |
| technical failure rate | failed / planned pages |
| duration | total, median and maximum seconds per converted page |

Views: all scored pages and *reliable* pages (≥ 100 reference characters and
≤ 5 gaps per 100 words). Upload rejection, pages beyond the page limit and
truncation at the model input limit are reported under `limits`, not as
recognition errors.

## 5. Repetitions and uncertainty

Repetitions are not independent: every result reports unique documents,
unique document–field pairs and repetitions; metrics per repetition;
stability (identical normalised value / identical outcome across all
repetitions of a document–field pair); per-document results (input for paired
comparisons). Confidence intervals: document-clustered percentile bootstrap
(whole documents resampled with all repetitions; 2000 resamples, seed 518,
95 %).

## 6. Semantic assessment store (S4)

`eval_store.py`; one store per dataset (folder with `store.json` and the
append-only `assessments.jsonl`). An assessment version is bound to
(dataset, document, field, unit, normalised actual value) and records the
reference value and fingerprint, the rules (`matching.MATCHING_VERSION`,
field type and matching kind, scoring scope, named semantic rule set), the
input context it depends on, evidence, proposed and approved outcome,
decision kind (`human_decision`, `ai_proposal`, `ai_proposal_human_approved`,
`deterministic`, `unknown`), reviewer `{"id", "role"}`, timestamps, source,
provenance, provenance gaps, runs, an optional layer and the version it
supersedes. IDs are content hashes: re-imports are duplicates, edited lines
are detected.

Lifecycle: `pending` → `approved` / `rejected` / `needs_review`;
`approved` → `approved` (correction) / `needs_review`; `needs_review` →
`approved` / `rejected` / `pending`. Every action appends a version and
supersedes the previous one (once); approval, rejection, correction and
flagging need a human reviewer (non-human roles are refused) and a date. An
`ai_proposal` is never stored as approved; an approval turns it into
`ai_proposal_human_approved` (or `human_decision` if the outcome changes).

Reuse for a slot (`compatibility`): the reference fingerprint and the rules
fingerprint must be equal (else *incompatible*); then the context dependency
decides: `none` → compatible; `input_text` → same input hash; `input_truncation`
→ same input hash, or both inputs untruncated; `unknown` or missing facts →
*uncertain* (never reused, returned to review). The model configuration is not
part of the binding: compatible decisions are reused across models. Only
*eligible* approvals count (`AssessmentStore.eligibility`: approved by a person
through an action of this store; imported versions never count by themselves,
see README section 7). One compatible eligible approved outcome → reused; several different ones → conflict
(unresolved, reported); else a compatible pending proposal → pending; else
unresolved. Every slot records the verdict and the reasons per candidate
(`details.assessment_resolution`). Layers are store assessments applied only
to copies as separate, labelled figures (status shown).

Review workflow (`eval_review.py`, `evaluate.py review-queue / review-apply /
rescore`): queue from saved results (grouped by binding and input, slot
references kept, proposals and non-reusable prior decisions with reasons),
`queue.json` / `queue.md` / `decisions.csv`; decisions imported idempotently;
`rescore` re-resolves saved results without rerunning any model.

Value reviews (S5): `value_reviews: "checked"` (default) passes every stored
value review through `eval_store.ValueReviewGate` before the matcher sees it:
it must be the only current approved non-layer value review of the
(document, field); its rule set must be listed in `value_review_rules`
(default: `assessment_rules`) and all other rules (matching version, field
type, matching kind, scope) must equal the slot's; `compatibility` must accept
the reference value and the input context. The matcher then applies it only to
identical normalised values: the reviewed value (`scope: exact_value`), and on
other values only approved variants and identical list items
(`scope: value_items`). Missing provenance is carried as recorded. Each slot
records the decision in `details.value_review_resolution`. `store` and
`dataset` are the historical S4/S3 bindings (matcher only), kept for
reproduction; their metrics carry a `value_reviews` warning label. `rescore`
keeps the value-review mode of the saved results.

## 7. Comparing two result sets (S5)

`eval_compare.compare(baseline, candidate, settings)`; CLI
`evaluate.py compare <baseline results.json> <candidate results.json> --out DIR
[--settings S] [--dataset D] [--candidate-dataset D2] [--rescore-config C]`.
Output: `comparison.json` (format `bescheidcheck-evaluation-comparison`,
version 1, deterministic, `comparison_id` = content hash) and a readable
`COMPARISON.md`. The consolidated report generator is S7.

**Compatibility.** Every condition is classified:
*required* (must be equal, else the comparison is refused with the reason):
result format and version, component, evaluator, scope, cohort (OCR also
reliability rule, model character limit, critical fields), dataset ID,
version, reference version and fingerprints, field types and matching kinds,
matching rule version, semantic rule set, classification taxonomy, OCR
reference kind, no duplicate units; *experimental* (may be the compared
variable): model, prompt, schema, component version, component configuration,
input and preprocessing (input fingerprints and variants per document),
document type source; differences are `intentional` when declared in
`settings.variables`, else `undeclared` (reported, refused only with
`strict_variables`); environment and experiment labels are informational; a
declared variable that the result sets do not record (e.g. the classifier
input folder) is `declared_not_recorded`; *assessment state* (store log
fingerprint and value-review mode, or assessment files): a difference refuses
the comparison unless `assessments` is the declared variable (same results
before and after review) or both sets are rescored with one common store
snapshot (`--rescore-config`).

**Matched subsets.** Different datasets or reference versions need
`settings.mode = "matched_subset"`: a unit is paired only when its reference
value, rules and unit are demonstrably equal (extraction: reference and rules
fingerprints of the slot binding; classification: the same reference label in
both taxonomies; OCR: critical items with the same expected value and kind;
pages are excluded because their reference identity is not recorded). The
artifact is labelled MATCHED-SUBSET and its figures are not dataset-level
results.

**Pairing.** Key (document, repetition, unit): classification = document +
repetition, extraction = document + repetition + field, OCR = document + page /
checkbox / critical item. Reported: planned, eligible, executed and resolved
units per side; paired, common eligible, common executed and common resolved
units and documents; units only in one set; eligibility changes; technical
failures, pending and unresolved units; exclusions with reasons.

**Metrics.** The S3 functions on the same units for both sides:
`mutually_resolved` (both have an approved or deterministic outcome) for
accuracy-type metrics (strict, partial-inclusive, error rate, non-empty
reference accuracy, absence accuracy, field and value P/R/F1 kept separate,
per field; classification accuracy, macro/micro, invalid-output rate; OCR
CER/WER micro, macro, document macro and median, token recall/precision,
reliable-page CER, checkbox and critical-item rates) and `common_eligible` for
lower/upper bound, coverage, technical-failure rate and pending counts. Each
row: baseline, candidate, difference (from exact counts when available),
percentage points, numerator and denominator, direction (higher / lower is
better, coverage, count) and change (improvement / deterioration / no change).
No composite score. Each side's own full figures are listed separately as
`unpaired` (not a paired comparison).

**Individual changes.** Per paired unit: state (outcome, or `pending`,
`unresolved`, `technical_failure`, `not_run`, `not_eligible`, `not_scored`,
`absent`) on both sides and a category: `improved` / `regressed` /
`changed_error` (outcome rank, default correct < partial < missing = incorrect
= extra; configurable), `unchanged_output_changed`, `unchanged`,
`newly_resolved`, `newly_unresolved`, `unresolved_both`,
`new_technical_failure`, `technical_failure_resolved`,
`technical_failure_both`, `eligibility_changed`, `not_eligible_both`,
`not_scored_both`, `not_comparable`, `only_in_baseline`, `only_in_candidate`.
OCR pages compare the page CER (lower is better). Pending and unresolved
units are never correct or incorrect. A transition matrix (baseline state ×
candidate state) and a per-document table are included. Each unit carries
document, filename, unit, repetition, expected, both actual values and
outcomes, assessment provenance and evidence references. Causes are never
inferred: only `settings.annotations` are attached, `verified` causes apart
from `hypothesis`. `settings.provisional` adds a separately labelled view in
which pending proposals stand in for outcomes (historical comparability only).

**Statistics.** `eval_stats.paired_cluster_bootstrap`: whole documents are
resampled with replacement (all their paired fields, pages and repetitions
together); in each resample both ratios are recomputed on the drawn documents
and their difference taken (micro aggregation). Percentile interval, 2000
resamples, seed 518, level 0.95 (configurable). Fewer than two documents or an
undefined difference → no interval with the reason; resamples with a zero
denominator are counted as undefined; fewer than 10 documents → `small_sample`.
`interval_excludes_zero` is descriptive; no significance test is claimed.
Estimates: accuracy on mutually resolved units, lower bound on common eligible
units, non-empty reference accuracy (extraction), CER/WER micro (OCR). For
unresolved units, `unresolved_bounds` gives each side's [lower, upper] bound
and the range of the difference; the mutually resolved subset is not assumed
to represent the unresolved units.

## 8. Generic runners and end-to-end execution (S6)

Execution (`eval_runner.py`) is separate from evaluation (`evaluate.py`):
saved responses are evaluated, re-evaluated and rescored without any request.

**Interface.** `python eval_runner.py run --config <json> [--dry-run]`,
`resume <run dir> [--dataset <dir>]`, `status <run dir>`. Configuration keys:
`dataset` (relative paths resolve against the project root), `component`
(`classifier`, `extractor`, `ocr`, `end_to_end`), `cohort` / `documents`,
`input` (classifier/extractor: the dataset's text input or
`{"variant": "ocr_batch", "batch": <id>}`; OCR: `original` /
`original_or_prepared`; end to end: `original` / `prepared_copy`), `model`
(`name`, `parameters`; production default `temperature: 0`),
`document_type_source` (extractor: `reference` or
`{"predicted_from": <classifier run>, "slots": "all" | "misclassified"}`),
`component_configuration` (end to end: `region`, `language`, optional
`extraction_enabled`), `repetitions`,
`output` (`execution_id`), `retry`, `preflight`, `label`, `purpose`.
The configuration is validated against the dataset before anything runs;
`--dry-run` prints the plan and writes nothing.

**Run directory** (`runs/<component folder>/<execution_id>/`): `plan.json`
(format `bescheidcheck-evaluation-execution` v1: configuration, dataset and
reference fingerprints, per-document input sha256, model, component
fingerprint (code, prompt, schema, limits), evaluation code sha256 and git
state, runtime, retry policy, `execution_fingerprint`), `attempts.jsonl`
(append-only start/end events with execution and repetition IDs, duration,
status, transport class, number of LLM requests), per-attempt raw responses
and traces, and the status file the existing evaluators read. Classifier and
extractor outputs are read unchanged by `eval_classification` /
`eval_extraction`; OCR outputs by `eval_ocr`. No credential is written: every
run ends with a scan of its files for the configured secret values.

**Retry and resume.** Only technical failures are retried; a content
prediction (also an invalid or unsupported one) is never repeated. Transport
classes: `unsent` (connection never established, does not consume the
response allowance; `max_unsent_retries`, backoff), `timeout` /
`interrupted` / `partially_sent` / `received` / `unknown` (the model may have
processed the request; `max_response_retries`, default 1). Per-slot and
per-run time limits; a DNS preflight stops the run before any attempt. A
resume never repeats a successful attempt, closes interrupted attempts as
technical (`interrupted`), recovers attempts whose output was written but
not logged, and refuses when the recomputed plan differs from the stored one
(configuration, dataset, inputs, component fingerprint or model).

**End to end.** The original document is submitted through the production
view with the Django test client (no text injection, no type assignment);
production limits and rejections apply unchanged. Recorded per attempt: HTTP
status, server-sent events, every LLM call with purpose and duration, the
extracted text, the final classification and `extracted_data`, stage
durations, and a processing category: `completed`; `upload_rejected`,
`region_rejected`, `ocr_rejected` (not processed by production; never
converted); `ocr_failed`, `stream_incomplete`, `http_error`, `client_error`
(technical). A failed classification or extraction request is technical even
when production fell back to `unsupported`. Prepared copies run only with
`input.variant = prepared_copy` and are flagged `modified_input`. End-to-end
results carry `execution_mode: end_to_end`; comparisons refuse to pair them
with component runs. `evaluate.py e2e-summary` reports coverage, processing
success and quality separately. Not observable: OCR confidence and layout
internals, translation output before sanitising, the explanation page source,
and non-model network calls (CMS lookup, region names).

**Recorded inputs (S3/S5 limitations).** Classification records carry
`input_ref` (input variant, path, sha256, model-input sha256); OCR page
records carry `reference_sha256`, `input_sha256` and
`details.reference_quality`; matched-subset pairing compares OCR pages only
when the reference page text is identical. OCR critical patterns, the
reliability rule and the model character limit are configurable
(`evaluate.py ocr --rules`), the German defaults are unchanged and only
non-default rules enter the configuration. Historical runs without recorded
inputs are not given invented metadata.

**Old runners.** `run_classifier_batch.py`, `run_extractor_batch.py`,
`run_ocr_batch.py`, `submit.py`, `run_batch.py` and `run_with_dns_guard.py`
are kept: their attempt functions are reused by the adapters and they
produced the historical runs. They are superseded for new runs and can be
removed only after a separate decision.

## 9. Reports (S7)

`python eval_report.py --settings <json> --out <folder>` builds one report
from saved artifacts only (result envelopes, metrics, end-to-end summaries,
comparison artifacts, the assessment store read-only, cause annotations). No
request is made and no input changes. Regenerate instead of editing: an
existing folder is accepted only if every file would be byte-identical.

**Settings** (paths relative to the settings file): `title`, `report_id`,
`description`, `dataset`, `sections` (each: `name`, `component`
classification / extraction / ocr / end_to_end, `results` + `metrics` or, for
end to end, `summary`; optional `chain` component / composed / end_to_end,
`view` raw / effective, `description`), `store`, `critical` (`fields`,
`legal_significance`), `annotations`, `comparisons`, `notes`, `limitations`,
`mode` (private, the default, or shareable), `shareable_description`,
`shareable_limitations`.

**Modes.** *Private*: document-level evidence (`REPORT.md`, `report.json`,
`errors.csv`, `pending.csv`, `technical_failures.csv`, `coverage.csv`). It is
written only outside a Git working tree or to a Git-ignored folder (otherwise
refused); folder 0700, files 0600. *Shareable*: `REPORT.md`, `report.json`,
`error_summary.csv`, `coverage.csv`, built from an explicit allowlist of
aggregate figures (metric values with numerators and denominators, counts,
run and configuration IDs, comparison summaries and paired metrics, aggregate
dataset fingerprints without the per-file manifest). Section descriptions,
the private description and limitations, analyst note paths, rejection and
anomaly texts, exclusion reasons and every unit row are omitted. Before
writing, a scan refuses the report if any document identifier, filename
(or stem of 6+ characters), dataset / settings / home path, extracted or
reference value (12+ characters), annotation text or exclusion reason
occurs. In both modes the configured credential (`LLM_API_KEY`, compared in
memory) must not occur in any file.

**Checks before rendering.** Each `metrics.json` must belong to its
`results.json` (run ID) and equal a recomputation from the records (extraction
`approved`, `documents`, `provisional`; classification `raw` and `effective`;
all OCR metrics). Results must belong to the report's dataset. A section
whose records come from an end-to-end run must be declared `end_to_end`, and
component results cannot be declared end to end. When a store is given, the
store log fingerprint recorded at evaluation is compared with the current
store.

**Content.** `REPORT.md` sections: scope and provenance (dataset and
reference fingerprints, run IDs, configuration fingerprints, recorded model /
commit / prompt / schema), summary, classification (accuracy, zero-one loss,
micro and macro P/R/F1, per-label TP/FP/FN/TN with TN = scored − TP − FP − FN,
confusion matrix, unsupported detection, stability, majority vote, interval;
raw and effective views), extraction (approved-only headline, present-value and
absence accuracy, statuses, coverage, pending bounds, field- and value-level
P/R/F1, intervals, stability, by decision basis, per field, per repetition;
provisional figures and layers separately labelled), OCR (pages, CER/WER on
reliable and all pages with the reference kind, critical items, checkboxes,
production limits), end to end (processing success, rejections, technical
failures, durations, requests; quality comes from the final-response
envelopes), individual errors, technical failures, coverage and exclusions,
pending items, comparisons (overview, paired metrics with numerators,
denominators and units, intervals, unresolved-difference ranges), analyst
notes (linked, never merged) and generated plus declared limitations.

**Completeness.** Every metric block of the evaluation libraries is registered
in `METRIC_BLOCKS`; a block unknown to the report makes generation fail, so a
new library metric cannot be silently dropped. Each section ends with a
"Metric availability" line naming figures kept only in `report.json` and
metrics that are not available (for example end-to-end latency p90, as
`eval_e2e.summarise` reports median and maximum). No metric is recomputed by
the report beyond the consistency check.

**Unit tables.** `errors.csv` (consolidated error table): one row per
observation (an eligible unit with a wrong outcome) with a stable
`error_id` (hash of component, document, unit, expected, actual, status;
the same error in other repetitions or configurations shares it) and
`observation_id` (run ID and record ID); section, component, document,
filename, repetition, page where recorded, unit, expected, actual, status,
assessment status, decision basis and assessment ID, critical and its basis,
the reviewer-recorded error type; from the first included comparison that
covers the run, the comparison ID, baseline and candidate value and outcome
and the change (improved, regressed, unchanged, unchanged_output_changed, or
"no included comparison covers this run"); verified cause and hypothesis
(kept apart), annotation source, downstream impact (annotation, else the
reviewer-recorded legal category, labelled), proposed correction, resolution
status ("not recorded" unless annotated), `observations_of_error`,
`configurations_of_error`, evidence. `report.json` counts unique errors,
errors repeated within a configuration and errors in several
configurations; the shareable `error_summary.csv` aggregates per section,
unit and status.
Pending and unresolved units go to `pending.csv`, technical failures to
`technical_failures.csv`; neither is ever an error. `report.json` holds every
figure shown plus the input files with their sha256.

**Critical.** `yes` only on a recorded basis: the field is listed in
`critical.fields`; the assessment that decided the slot records a legal
significance listed in `critical.legal_significance`; or the unit is an OCR
critical item. A recorded legal significance not listed gives `no`; anything
else is `not assessed`. Criticality is never inferred.

**Causes.** Only from supplied annotations (`document_id`, `repetition`,
`unit`, `cause`, `status` verified / hypothesis, `source`, optional `section`,
`downstream_impact`, `proposed_correction`, `resolution_status`);
verified causes are shown before hypotheses and none are inferred.
