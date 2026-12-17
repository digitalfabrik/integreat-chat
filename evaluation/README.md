# Bescheid-Check evaluation (#518)

The evaluation module measures how well the Bescheid-Check components work:
OCR, document classification, field extraction and the whole production
pipeline (end to end). Results are measured against reviewed reference
annotations. You can compare configurations (models, prompts, inputs), review
ambiguous outcomes and generate reports.

It exists because a quality claim about Bescheid-Check must be reproducible.
A claim has to be tied to a fixed dataset version, a recorded configuration
and saved responses. Every figure must be traceable to the unit (document,
field, page) it is computed from. Uncertain cases are never counted silently
as correct or wrong.

Everything below runs from the **project root**. The single entry point is:

```bash
.venv/bin/python evaluation/pilot/bceval.py --help
```

If you are new to the module, start with the [walkthrough](#2-walkthrough-on-synthetic-data-no-model-requests).
It runs the complete workflow on invented data, without model requests and
without access to confidential documents.

---

## Contents

1. [Architecture](#1-architecture)
2. [Walkthrough on synthetic data](#2-walkthrough-on-synthetic-data-no-model-requests)
3. [Installation and prerequisites](#3-installation-and-prerequisites)
4. [Datasets and reference annotations](#4-datasets-and-reference-annotations)
5. [Running components and end to end](#5-running-components-and-end-to-end)
6. [Evaluating saved responses](#6-evaluating-saved-responses)
7. [Reviewing ambiguous semantic outcomes](#7-reviewing-ambiguous-semantic-outcomes)
8. [Comparing configurations](#8-comparing-configurations)
9. [Reports](#9-reports)
10. [Metrics, denominators and coverage](#10-metrics-denominators-and-coverage)
11. [Technical failures and recovery](#11-technical-failures-and-recovery)
12. [Data protection and credentials](#12-data-protection-and-credentials)
13. [Tests, lint and the PR file set](#13-tests-lint-and-the-pr-file-set)
14. [Known limitations](#14-known-limitations)
15. [Supported workflow vs historical scripts](#15-supported-workflow-vs-historical-scripts)
16. [Command reference](#16-command-reference)

---

## 1. Architecture

```
 dataset.json ──► dataset_spec ──► eval_runner ──► run folder (plan, attempts, raw responses)
 (references,      (validate,       (classifier,        │   no scoring here
  cohorts,          describe,        extractor, OCR,    ▼
  fields, labels)   lock)            end to end)   evaluate ──► results.json + metrics.json
                                                       │         (versioned envelope)
                   eval_store ◄── eval_review ◄─────────┤
                   (assessment     (queue, decisions)   │ rescore (no requests)
                    store)                              ▼
                                                   eval_compare ──► comparison.json
                                                       ▼
                                                   eval_report ──► private / shareable report
```

There are three principles:

- **Execution and evaluation are separate.** A run only saves responses.
  Scoring reads saved run folders and never contacts a model, so any saved
  run can be re-evaluated later, for example with new review decisions.
- **Nothing dataset-specific lives in code.** Document IDs, labels, fields,
  cohorts and exclusions are declared in `dataset.json`. Run choices go into
  JSON configuration files.
- **Record states are never conflated.** These states are kept apart:
  - technical failure;
  - invalid output;
  - not eligible;
  - pending review;
  - correct;
  - wrong.

| Module (`evaluation/pilot/`) | Role |
|---|---|
| `bceval.py` | Single command line; dispatches to the modules below |
| `dataset_spec.py` | Dataset description: loading, validation, eligibility, fingerprints, lock |
| `eval_runner.py` | Generic runners (classifier, extractor, OCR, end to end): plan, dry run, execution, retry policy, resume, status |
| `eval_e2e.py` | Genuine end to end through the production view `bescheidcheck.views.analyze` |
| `eval_llm_trace.py` | Observes production LLM calls (purpose, transport class); never changes them |
| `eval_offline.py` | Controlled offline adapters: scripted model replies and OCR for synthetic datasets |
| `run_classifier_batch.py`, `run_extractor.py`, `run_ocr_batch.py` | Production wrappers used by the runner (also older command lines) |
| `evaluate.py` | Evaluation of saved runs, rescoring, review queue and decisions, comparison (command layer) |
| `eval_results.py` | Versioned result envelope (`bescheidcheck-evaluation-results` v1), layers |
| `eval_extraction.py`, `eval_classification.py`, `eval_ocr.py` | Records and metrics per component |
| `matching.py` | Field matching and normalisation |
| `eval_stats.py` | Ratios and document-clustered bootstrap intervals |
| `eval_store.py`, `eval_review.py`, `eval_assessments.py`, `eval_migrate.py` | Append-only assessment store, review queue and decision import, migration of older formats |
| `eval_compare.py` | Compatibility gate and paired comparison of two result sets |
| `eval_report.py` | Private and shareable reports from saved artifacts |
| `eval_credentials.py` | Configured credentials read from the configuration files (no Django, no network) for the credential scans |
| `score_corrections.py` | Manual score corrections: accepted only with an approved assessment (human reviewer, date, source) |
| `historical_profile.py` | Local profile of the historical experiments (dataset, batch IDs, document sets); never read by `bceval` |
| `pr_scope.py` | File set of an Evaluation PR and its safety checks (isolated Git index plus a read-only check of the staging area) |

Metric formulas: [`pilot/METRICS.md`](pilot/METRICS.md). Field matching and
review rules: [`pilot/EVALUATION_RULES.md`](pilot/EVALUATION_RULES.md).

---

## 2. Walkthrough on synthetic data (no model requests)

`fixtures/synthetic_v2/` is a small invented dataset. It has five letters of
an invented authority, with its own IDs, file names, folder and column names,
labels, fields, cohorts and exclusions. It is independent of real data and of
`fixtures/synthetic_v1/`.

The walkthrough runs the production classifier, extractor, OCR path and
Bescheid-Check view unchanged. Only the model and the OCR engine are replaced
by a scripted offline adapter (`--offline`), and every other network
connection is refused. The script and its expected results are in
`fixtures/synthetic_v2/walkthrough/`.

```bash
bash evaluation/fixtures/synthetic_v2/walkthrough/walkthrough.sh
```

It copies the dataset to `evaluation/datasets/walkthrough_v2/` (ignored by
Git) and runs these steps, all with `bceval`:

| Step | Command (shortened; see `walkthrough.sh`) | What to look at |
|---|---|---|
| Describe, validate | `dataset describe/validate $W --mode extractor` | fingerprints; `PERMITTED` = declared incompleteness |
| Dry run | `run --config run_classifier.json --dataset $W --dry-run --offline ...` | documents, skipped documents and reason, planned requests; nothing written |
| Classifier run + evaluation | `run ...`, `status ...`, `evaluate classification $W --batch .../cls_a` | `results/classifier/metrics.json`: 3/4 correct, one retried HTTP 500 |
| Extractor run A | `run --config run_extractor_a.json ...`, `review init`, `evaluate extraction $W --batches ext_a --config evaluation.json` | 5 of 9 resolved slots correct; 2 slots need a semantic decision |
| Review | `review queue ...`, `review apply review_decisions.csv ...`, `rescore ...` | `review/round1/queue.md`; one decision added; 6/10 after rescoring, 1 pending |
| Extractor run B | `run --config run_extractor_b.json ...`, `status`, `resume`, `evaluate extraction ... ext_b` | the B model fails on one letter: technical failure, final after one retry; `resume` repeats nothing |
| Comparison | `compare A B` (undeclared variable: reported); `--settings compare_strict.json` (refused, exit 1); `--settings compare_model.json` (compatible) | `comparisons/model_a_vs_b/COMPARISON.md`: 2 improved, 1 regressed, 3 new technical failures |
| OCR | `run --config run_ocr.json ...`, `evaluate ocr $W --batch ocr_a` | CER 0.0024 on 5 reliable pages; the `.txt` upload is rejected by production |
| End to end | `run --config run_e2e.json ...`, `evaluate e2e-summary`, `evaluate classification/extraction` on the e2e run | the production view; 2 of 3 processed, 1 upload rejected |
| Reports | `report --settings report_private.json` / `report_shareable.json` | `reports/private/REPORT.md`, `errors.csv`; `reports/shareable/` without IDs or values |

`expected_results.json` lists the figure each step must produce, with its
derivation. `evaluation/pilot/tests/test_synthetic_v2_walkthrough.py` executes
every `bceval` line of the script with the same arguments and exit codes and
compares the results, so the script, this table and the code cannot drift
apart. Remove `evaluation/datasets/walkthrough_v2` before running the script
again.

---

## 3. Installation and prerequisites

```bash
python3.13 -m venv .venv
.venv/bin/pip install -e ".[dev]"     # Django, pytest, pytest-django, ruff, ...
```

- **Evaluating saved runs, reviews, comparisons, reports and the walkthrough**
  need only the installed project. They need no credentials and no network
  access.
- **Real component or end-to-end runs** additionally need:
  - a configured `integreat-chat.ini` (LiteLLM server and key, region
    slugs). See [section 12](#12-data-protection-and-credentials);
  - the dataset in protected storage below `evaluation/datasets/<name>/`;
  - for OCR, the production OCR dependencies (RapidOCR models).

---

## 4. Datasets and reference annotations

A dataset is a folder with `dataset.json` (format
`bescheidcheck-evaluation-dataset` v1) next to its files. Folder and column
names are declared, not fixed. Complete examples:
`fixtures/synthetic_v1/dataset.json` and `fixtures/synthetic_v2/dataset.json`.

| Key | Meaning |
|---|---|
| `dataset_id`, `version`, `reference_version` | identity; change `reference_version` whenever a reference changes |
| `files` | `manifest` (CSV), `source_documents` (original uploads), `references` (one JSON per document), `approval_queue` (CSV), optional `prepared_documents` |
| `manifest_columns`, `approval` | column names; only documents whose approval status equals `approved_status` are evaluated |
| `labels` | `supported` document types and the `unsupported` label (classification taxonomy) |
| `fields` | extraction fields: `type` (`string`, `list`, `boolean`, `date`) and `matching` (`exact`, `free_text`, `list`, `date`) |
| `text_inputs` | prepared text inputs (folder, kind, `independent_ground_truth`, page marker) |
| `classification_references` | `unresolved` types (excluded from classification scoring, with reason) |
| `cohorts`, `default_cohort` | named document sets with exclusion reasons |
| `components` | per component: text input, cohort, OCR text reference |
| `acknowledged` | deviations accepted on purpose (validated as `permitted`) |

A reference file (`<references>/<document>.json`) has these keys:
- `classification.type`;
- `extracted_data`: one value per declared field. An absent value is `null`
  (scalar) or `[]` (list); `false` is a value;
- `scoring_exclusions`:
  - `not_evaluated`: field → reason. The field could not be annotated and is
    never scored;
  - `extractor_only`: items outside the scored input.

```bash
.venv/bin/python evaluation/pilot/bceval.py dataset validate evaluation/datasets/<name> --mode extractor
.venv/bin/python evaluation/pilot/bceval.py dataset describe evaluation/datasets/<name>
.venv/bin/python evaluation/pilot/bceval.py dataset lock evaluation/datasets/<name>   # after an intended change
```

Validation modes: `structure`, `classifier`, `extractor`, `ocr` and
`end_to_end`. Diagnostic levels:
- `error`: blocks evaluation, exit code 1;
- `warning`;
- `permitted`: declared incompleteness;
- `info`.

`dataset.lock.json` records file fingerprints. Every run and result records
the dataset and reference fingerprints, so results on different reference
versions are never compared by accident.

---

## 5. Running components and end to end

A run is described by a JSON run configuration. Relative paths are relative to
the project root. `--dataset` overrides the configuration's `dataset`.

```json
{
 "dataset": "evaluation/datasets/<name>",
 "component": "extractor",
 "cohort": null,
 "documents": null,
 "input": {"variant": null},
 "model": {"name": null, "parameters": {}},
 "document_type_source": "reference",
 "repetitions": 3,
 "output": {"execution_id": "extractor_v2_r3"},
 "retry": {"max_unsent_retries": 3, "max_response_retries": 1},
 "preflight": true,
 "label": "Extractor v2, three repetitions",
 "purpose": "baseline before the prompt change"
}
```

| Key | Values |
|---|---|
| `component` | `classifier`, `extractor`, `ocr`, `end_to_end` |
| `cohort`, `documents` | default: the component's cohort; `documents` restricts to a subset |
| `input.variant` | classifier/extractor: a `text_inputs` name (default: the component's) or `{"variant": "ocr_batch", "batch": <id>}`; OCR: `original` or `original_or_prepared`; end to end: `original` or `prepared_copy` |
| `model.name` | `null` = production model; otherwise overrides the production model setting. Parameters other than the production values are refused |
| `document_type_source` | extractor: `"reference"` or `{"predicted_from": <classifier run folder>, "slots": "all"}` |
| `component_configuration` | end to end: `region` (a region slug of the configuration), `language`, optional `extraction_enabled` (`true`/`false` overrides the production flag `BESCHEID_EXTRACTION_ENABLED`, which is off by default; absent = as configured). The effective value and its source are recorded in the plan fingerprint. With extraction off, documents count as `not_run` for extraction, not as invalid output. |
| `repetitions` | 1–20 (OCR: 1) |
| `output.execution_id` | run folder name below `<dataset>/runs/<component folder>/` |
| `retry`, `preflight` | see [section 11](#11-technical-failures-and-recovery) |

```bash
B=".venv/bin/python evaluation/pilot/bceval.py"
$B run --config my_run.json --dry-run    # validate and plan: nothing written, no request
$B run --config my_run.json              # execute (real model and OCR)
$B status evaluation/datasets/<name>/runs/batches/extractor_v2_r3
```

**End to end** (`component: end_to_end`) submits each original document to the
production view through Django's test client: real URL routing, upload
validation, OCR, classification, extraction, explanation and counselling. No
text is injected and no type is assigned. Production limits (file types,
size, page limit, truncation) apply unchanged. Classification and extraction
quality are then evaluated from the final responses with the same evaluators
(section 6). An end-to-end result is never compared with a component result
(the comparison refuses it).

**Offline execution** (`--offline <script>`) is for synthetic datasets only.
The script (format `bescheidcheck-evaluation-offline-script`, see
`eval_offline.py`) defines the model reply for each call (by production stage,
text in the prompt and model) and the OCR output per page. The run records the
script's fingerprint in `plan.json`. `resume` requires the same script and
refuses a script for a real run.

---

## 6. Evaluating saved responses

No command in this section contacts a model. Each writes `results.json`
(record envelope) and `metrics.json` and refuses to overwrite.

```bash
B=".venv/bin/python evaluation/pilot/bceval.py"; D=evaluation/datasets/<name>
$B evaluate classification $D --batch $D/runs/classifier_batches/<id> --out <dir>
$B evaluate extraction $D --batches <id> [<id> ...] --config evaluation.json --out <dir>
$B evaluate ocr $D --batch <id> --out <dir>
$B evaluate e2e-summary $D/runs/e2e_batches/<id> --out <file.json>
$B evaluate extraction $D --batches <id> --batches-dir $D/runs/e2e_batches --config evaluation.json --out <dir>
$B evaluate metrics <dir>/results.json --config evaluation.json --dataset $D   # recompute metrics
```

The evaluation configuration (`--config`) holds the dataset-specific choices:

```json
{"store": "assessments", "assessment_rules": "my-rules-v1", "value_reviews": "checked",
 "layers": {}, "store_layers": []}
```

- `store`: assessment store folder, relative to the dataset.
- `assessment_rules`: name of the semantic rule set decisions are bound to.
- `legacy_reproduction`: `true` only to reproduce historical figures (see
  below); default `false` (validated).
- `layers`: manual score corrections declared in the configuration, reported
  as separate labelled figures, never in the headline. The approval is
  self-declared, so they are accepted only in a legacy reproduction; validated
  corrections are `store_layers`. Each correction needs an **approved
  assessment with recorded provenance**; anything else is refused with an
  error:

  ```json
  {"match": {"document_id": "<id>", "field": "<field>"}, "from": "incorrect",
   "to": "correct", "reason": "<why>",
   "assessment": {"status": "approved", "reviewer": {"id": "<person>", "role": "<role>"},
                  "approved_at": "<ISO date>", "source": "<where the decision is recorded>"}}
  ```

  The reviewer must be a person (AI, model or system roles are refused, as in
  the assessment store). `store_layers` go through the same validation: a
  layer assessment counts only when a person approved it **in the store**
  (`approve`, `correct` or `decide`, which check the reviewer). Approval
  metadata that arrives with an imported version is a claim, not an
  authenticated approval: it is counted as `imported_unconfirmed` until a
  person confirms it (`approve` a pending import, `correct` an approved one).
  Pending, rejected, flagged, unconfirmed or incomplete approvals are counted
  in `not_applied` and never change a figure. Corrections are data of the dataset or the
  configuration (`score_corrections.py`); no document identifier is part of
  the code.

**Validated metrics vs legacy reproduction.** By default every evaluation is
*validated*: a decision counts only when a person approved it through an
action of the assessment store (section 7). Approvals taken from files or from
the configuration itself are refused with an error in this mode: `approved`
(decision record CSV), `proposals`, `reuse_rule`, `layers`, `value_reviews:
store | dataset`; review files of the dataset are not applied. To reproduce
historical figures, set `"legacy_reproduction": true`. The result is then
labelled *LEGACY REPRODUCTION* in its configuration, metrics and reports;
recorded approvals (files, imports) count as they were recorded, except
correction layers, which always need an approval made in the store. A legacy
result is never compared with a validated one (`bceval compare` refuses it)
and `rescore` keeps the mode of the saved result. `rescore` scores the saved
responses again through the same code as a fresh evaluation, so semantic
decisions and value reviews reflect the currently eligible assessments (a
revoked approval no longer counts); it refuses when the dataset or its
references changed. Reports identify legacy results from the results
themselves, also for artifacts written before this rule. Results saved before this
rule have no approval policy recorded and are treated as legacy.

---

## 7. Reviewing ambiguous semantic outcomes

Free-text values that are not identical to the reference need a human
decision. Until one exists, the slot is **unresolved**:
- it counts neither as correct nor as wrong;
- it lowers the resolved coverage;
- it widens the lower/upper bound.

Decisions are stored in an append-only, versioned **assessment store**
(`eval_store`). Each decision is bound to the following:
- the document, field and normalised value;
- the reference value;
- the evaluation rules;
- where the decision depends on it, the input text.

A decision is reused automatically only where all of these match.

```bash
B=".venv/bin/python evaluation/pilot/bceval.py"; D=evaluation/datasets/<name>
$B review init  --dataset $D --config evaluation.json                       # create the store (once)
$B review queue <dir>/results.json --dataset $D --config evaluation.json --out <review dir>
#   -> queue.md (to read), queue.json, decisions.csv (to fill in)
$B review apply <review dir>/decisions.csv --queue <review dir>/queue.json --dataset $D --config evaluation.json
$B rescore <dir>/results.json --dataset $D --config evaluation.json --out <dir2>
```

`decisions.csv` columns: `item_id`, `action`, `assessment_id`, `outcome`,
`reviewer`, `reviewer_role`, `date`, `rationale`. The actions are:
- `decide`: a new human decision for a queue item;
- `approve`, `reject` or `correct`: act on a pending proposal or an earlier
  decision;
- `flag`: send a decision back to review.

Rows without an action are skipped. Re-importing the same row is reported as
`duplicate`. AI proposals are imported only as **pending**, via dataset-specific
migration drivers (`eval_migrate`). Pending proposals never enter the approved
figures; they appear only in a separate, labelled *provisional* block.

**Approval policy (one rule for every path).** A stored decision changes a
result only when a person recorded its approval *in this store*: through
`review apply` (`decide`, `approve`, `correct`), with a human reviewer, a date
and the store's record of the action. It applies equally to primary metrics,
value reviews (checked and historical store mode), correction layers and
`rescore`. Versions that entered through `import_assessment` (migration of
older decision records, proposals) never count by themselves, whatever their
`status`, `action`, `reviewer` or dates say: the store records how each
version entered in its own log (`origins.jsonl`), independently of the
record's fields. Such slots show `unconfirmed_approval` and return to the
review queue; a person confirms an imported approved decision with `correct`
(same or another outcome) and a pending one with `approve`. Nothing is
re-approved automatically. A store created before this rule has no origins
log; none of its decisions count until they are confirmed.

**Migrating previously human-approved decisions** (owner authorisation
required; nothing is confirmed automatically):

1. Reproduce the historical figures for reference:
   `bceval evaluate extraction ... --config legacy.json` with
   `"legacy_reproduction": true`.
2. Import the historical records into the store with a dataset-specific driver
   of `eval_migrate` (decision records, value reviews, proposals). Imports keep
   their source file, key, recorded reviewer, dates and provenance gaps; they
   do not count yet, and proposals stay pending.
3. `bceval review confirmations --dataset $D --config evaluation.json --out <dir>`
   writes `confirmations.csv` (owner-only): one row per imported *approved*
   decision with its recorded provenance; `confirm` is empty.
4. The owner reviews each row and authorises it explicitly: `confirm = yes`,
   `reviewer`, `reviewer_role`, `date` (optionally another `outcome` and a
   `note`). Rows left empty are skipped; pending proposals are not listed.
5. `bceval review confirm <dir>/confirmations.csv --dataset $D --config evaluation.json`
   records each authorised row as a `correct` action of the store; the
   imported version stays in the history (`supersedes`).
6. Evaluate again (validated) and compare with step 1: once every decision is
   confirmed, the figures are equal (verified on `synthetic_v1` by
   `tests/test_migration_procedure.py`).

---

## 8. Comparing configurations

```bash
.venv/bin/python evaluation/pilot/bceval.py compare <baseline results.json> <candidate results.json> \
    --settings compare.json --dataset evaluation/datasets/<name> --out <dir>
```

`compare.json` contains, for example, `{"variables": ["model"]}`. It declares
what was varied on purpose: `model`, `prompt`, `schema`,
`component_version`, `component_configuration`, `input`,
`document_type_source`, `assessments`, `environment`, `experiment_label` or
`configuration`.

The compatibility gate classifies every difference:
- **Required equal**: dataset and reference versions, fields and matching,
  rules, taxonomy, scope, cohort. Any difference refuses the comparison
  (exit 1).
- **Experimental**: reported as `intentional` when declared, otherwise as
  `undeclared`. An undeclared difference is refused only with
  `"strict_variables": true`.
- **Different assessment states**: refused unless `assessments` is the
  declared variable, or both sets are rescored with one store snapshot
  (`--rescore-config`).

The result shows:
- per unit, the transition and category: improved, regressed,
  changed_error, unchanged, newly resolved, new technical failure, and so on;
- a transition matrix;
- paired metrics with numerators and denominators;
- document-clustered bootstrap intervals;
- the range the unresolved slots allow.

---

## 9. Reports

```bash
.venv/bin/python evaluation/pilot/bceval.py report --settings report.json --out <dir>
```

Report settings name the dataset, the sections (each with a `results.json` and
`metrics.json`, or an end-to-end summary), the store, comparisons, critical
fields, optional cause annotations, notes and limitations. See
`fixtures/synthetic_v2/walkthrough/report_private.json`.

Before rendering, every `metrics.json` is recomputed from its `results.json`;
an inconsistent pair is refused. A `metrics.json` written before a metric was
added (same figures, fewer keys) is refused too, with a hint. Recompute it
from the saved records, without model requests, into a new folder. Saved
artifacts are never changed:

```bash
mkdir -p <new folder>
.venv/bin/python evaluation/pilot/bceval.py evaluate metrics <results.json> --config evaluation.json \
    --dataset evaluation/datasets/<name> > <new folder>/metrics.json
```

Then point the section's `metrics` setting at the new file.

- **Private** (`"mode": "private"`, the default) contains document-level
  evidence:
  - `REPORT.md` and `report.json`;
  - `errors.csv`: the consolidated error table, with a stable `error_id` per
    distinct error and an observation per unit, expected and actual values,
    baseline and candidate values from the comparison, critical flag and its
    basis, cause (verified or hypothesis), downstream impact, proposed
    correction, resolution status and evidence;
  - `pending.csv`, `technical_failures.csv` and `coverage.csv`.

  It is written only to a Git-ignored folder or outside the repository, with
  owner-only permissions.
- **Shareable** (`"mode": "shareable"`) contains aggregate figures from an
  explicit allowlist: `REPORT.md`, `report.json`, `error_summary.csv` and
  `coverage.csv`. A leak scan refuses to write it if any of the following
  would appear:
  - a document identifier, filename, path or extracted value;
  - annotation text or an exclusion reason;
  - a configured credential.

  Even a shareable report of real data is published only with the dataset
  owner's approval.

**Critical errors** are marked `yes` only on a recorded basis:
- a field declared in `critical.fields`;
- a reviewer-recorded legal significance listed in
  `critical.legal_significance`;
- an OCR critical item.

Otherwise the value is `not assessed`; criticality is never inferred.

---

## 10. Metrics, denominators and coverage

All formulas: [`pilot/METRICS.md`](pilot/METRICS.md). The essentials:

| Component | Unit | Headline | Denominator | Always reported with |
|---|---|---|---|---|
| Extraction | field slot (document × repetition × field) | strict accuracy = correct / resolved | resolved slots (approved decisions only) | eligible, executed and resolved coverage; lower bound correct / eligible; upper bound (correct + unresolved) / eligible; partial-inclusive accuracy; absence vs present-value accuracy; field- and value-level P/R/F1; per field; bootstrap interval |
| Classification | slot (document × repetition) | accuracy = correct / scored | scored slots (predictions and invalid outputs) | coverage scored / eligible; per-label and macro/micro P/R/F1; unsupported detection; technical failure rate per attempt; stability across repetitions |
| OCR | page | CER and WER (micro: Σ edits / Σ reference characters or words) | reliable pages (≥ 100 reference characters) and all scored pages | macro, document macro, median, case-insensitive rates; completeness; critical items; limits (upload rejections, page limit, truncation) |
| End to end | document attempt | processing success | planned attempts | production rejections, technical failures, durations, model requests per stage; quality from the final responses with the evaluators above. Extraction adds an end-to-end view: a failed attempt scores every eligible field `missing` in a separate denominator |

These rules apply everywhere:
- Technical failures, invalid outputs and not-run units are counted
  separately. In the component figures they are never counted as wrong;
  they reduce coverage. Only the end-to-end extraction view counts them,
  as `missing`.
- Excluded and unannotated units are never correct absences.
- Repetitions are not independent samples: intervals resample whole
  documents.

---

## 11. Technical failures and recovery

- **Content outcomes are final.** Predictions, invalid outputs and production
  rejections are never retried.
- **Technical failures are retried within bounds** (`retry`):
  - `unsent` (the request demonstrably never left: DNS failure, refused
    connection) uses `max_unsent_retries`, with `unsent_backoff_s`;
  - an ambiguous timeout, an interrupted connection or a received error
    reply uses `max_response_retries`.

  `max_slot_seconds` and `max_run_seconds` bound every loop.
- **Preflight** (`preflight: true`) resolves the model host before each
  attempt. A network outage then stops the run instead of burning the retry
  allowance.
- `plan.json`, an append-only `attempts.jsonl` and a `.lock` make a run
  resumable:

  ```bash
  B=".venv/bin/python evaluation/pilot/bceval.py"
  $B status <run folder>            # done / pending / interrupted / technical_failure_final / ...
  $B resume <run folder>            # successful slots are never repeated
  ```

- `resume` recomputes the plan and refuses it if the configuration, a
  component fingerprint, the dataset or an input changed. An interrupted
  attempt is closed as technical and ambiguous; its folder is never reused.
- **Exit codes of every `bceval` command:**
  - 0: success;
  - 1: failed or refused (invalid input, validation errors, refused
    comparison, refused resume or report, review rows with errors);
  - 2: invalid command line;
  - 3: the run finished, but slots remain incomplete (resume possible).
- `--debug` prints the traceback of an error.

---

## 12. Data protection and credentials

**Trusted local operator.** The module has no authentication. It trusts the
person who runs `bceval` on this machine and the integrity of the dataset
folder: a reviewer entry names who decided, it does not prove it, and anyone
who can write the folder can forge store entries (including the origins log).
The approval policy (section 7) prevents imported data from acquiring
approval by itself; it does not protect against a local user who edits the
files. Keep datasets owner-only (below) and review store changes like code.

- `evaluation/.gitignore` **denies everything** below `evaluation/` and
  re-includes only code, tests, documentation and synthetic fixtures. The
  following must stay in `evaluation/datasets/<name>/` (ignored) or other
  protected storage:
  - real documents;
  - OCR text;
  - reference annotations;
  - model responses;
  - assessment stores;
  - review decisions;
  - reports, private or shareable.
- Private reports refuse a non-ignored location. Runs and reports are
  written with owner-only permissions.
- Every run checks its own folder for the configured credential
  (`credential_check` in the run summary). Every report is checked before it
  is written. The report check reads the credentials from the configuration
  files directly; it does not start Django, so `bceval report` makes no
  network request. An existing private report must have owner-only
  permissions, or it is refused.
- `eval_llm_trace` never sees the authorisation header.
- **Credentials** are read by the production settings from
  `/etc/integreat-chat.ini`, or else from the repository's
  `integreat-chat.ini`. The repository file is tracked and must contain only
  placeholders (`changeme`).

  Prefer `/etc/integreat-chat.ini` for real values. If you do keep local
  values in the repository file, never stage it: commit explicit paths only.
  `test_repository_safety.py` fails if the staged version contains a
  non-placeholder credential.
- Before preparing a PR:

  ```bash
  .venv/bin/python evaluation/pilot/pr_scope.py --markdown
  ```

  It builds the proposed file set in an *isolated temporary Git index* and
  also reads your real staging area. It never writes to either. It checks
  the following:
  - no proposed or staged path matches the ignore rules (this catches
    `git add -f`);
  - every proposed path is on the allowlist, and every staged path is in the
    PR scope;
  - documents exist only in synthetic fixtures;
  - no proposed file and no staged content contains a configured credential
    or a local absolute path;
  - `integreat-chat.ini` is never in the PR scope, and its staged and
    committed versions contain placeholders only.

  A real credential in your working-tree `integreat-chat.ini` is listed
  under "Release blockers": one `git add -A` would stage it.

---

## 13. Tests, lint and the PR file set

```bash
.venv/bin/pytest                                    # Django app tests + evaluation tests (pyproject testpaths)
.venv/bin/pytest evaluation/pilot/tests             # evaluation only (offline; no dataset, no credentials)
.venv/bin/ruff check .
.venv/bin/python evaluation/pilot/pr_scope.py       # PR file set and safety checks
```

The evaluation tests use synthetic data only. Model servers are local fakes or
scripted replies, and the OCR engine is a text-layer fake. Real datasets are
never needed.

The historical regression harnesses (`evaluation/datasets/<name>/regression/`)
are confidential, stay local and are not part of CI.

---

## 14. Known limitations

- **Production views and services.** End to end cannot observe non-model
  network calls (CMS explanation lookup, region names) or OCR internals. It
  records them as `not_observable`.
- **Production fallback.** Production falls back to `unsupported` when a
  classification request fails. The runner records this as a technical
  failure, not as a prediction.
- **Historical runs.** Old classifier runs carry no input fingerprints; none
  are invented. Old runners and analysis scripts are kept for reproducibility
  (section 15).
- **Metrics not available.** The end-to-end summary has median and maximum
  latency but no p90. There are no fact-level extraction metrics until
  approved fact annotations exist.
- **Owner decisions.**
  - Critical fields are not declared for the real dataset;
    criticality stays `not assessed` unless recorded.
  - Pending AI proposals are never approved automatically.
- **Offline adapters.** They replace only the model and OCR transport. They
  demonstrate the workflow and test the evaluation logic, not model quality.

---

## 15. Supported workflow vs historical scripts

| Kind | Files | Status |
|---|---|---|
| Supported (use these) | `bceval.py` and the modules in [section 1](#1-architecture) | maintained, tested, documented here |
| Historical, required for reproduction | `b1_analysis.py`, `compare.py`, `ocr_downstream_analysis.py`, and as metric helpers `classifier_baseline_analysis.py`, `ocr_quality_analysis.py` | used by the S1–S7 regression harnesses and the historical reports; do not change their behaviour. Dataset, batch IDs, document sets and expected sizes come from the local profile `evaluation/datasets/historical_profile.json` (git-ignored; format in `historical_profile.py`, path overridable with `BCEVAL_HISTORICAL_PROFILE`); without it these scripts refuse to run. A separate corrected layer in `ocr_downstream_analysis.py` needs approved score corrections (`--corrections`) |
| Historical, superseded | `run_batch.py`, `submit.py`, `run_extractor_batch.py`, `run_extractor_probes.py`, `run_with_dns_guard.py`, `compare_automated.py`, `compare_extractor_configs.py`, `build_review_table.py`, `stage_review_drafts.py`, `extractor_v2*_analysis.py`; `BATCH_RUN.md` | the experiment and review tooling of the pilot history. Superseded by `bceval run/resume/status` (runs), `bceval evaluate/compare` (analyses) and `bceval review` (reviews). Kept because historical reports and reproductions refer to them |
| Local only (ignored, never published) | `pilot/documents/`, `responses/`, `runs/`, `reviews/`, `reports/`, `diagnostics/`, `backups/`, `expected/`, `*.bak`, `FINDINGS.md` | development artifacts and evidence of the pilot phase |

---

## 16. Command reference

`B=".venv/bin/python evaluation/pilot/bceval.py"`; `<cmd> --help` shows all options.

| Command | Purpose |
|---|---|
| `$B dataset validate <ds> [--mode M] [--cohort C] [--quiet]` | validate a dataset (exit 1 on errors) |
| `$B dataset describe <ds>` / `dataset lock <ds>` | summary with fingerprints / record file fingerprints |
| `$B run --config C [--dataset D] [--dry-run] [--offline S]` | plan or execute a run |
| `$B status <run>` / `resume <run> [--dataset D] [--offline S]` | completeness / resume |
| `$B evaluate classification <ds> --batch <run> --out O` | classification results and metrics |
| `$B evaluate extraction <ds> --batches ID... [--batches-dir DIR] [--config C] --out O` | extraction results and metrics |
| `$B evaluate ocr <ds> --batch ID [--critical-fields F...] [--rules R] --out O` | OCR results and metrics |
| `$B evaluate e2e-summary <run> --out F` / `evaluate metrics <results>` | end-to-end summary / recompute metrics |
| `$B review init / queue / apply` | assessment store, review queue, decision import |
| `$B rescore <results> --dataset D --config C --out O` | re-apply the store (no requests) |
| `$B compare <base> <cand> [--settings S] [--dataset D] [--rescore-config C] --out O` | comparison |
| `$B report --settings S --out O` | private or shareable report |
